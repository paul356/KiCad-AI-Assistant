"""
KiCad schematic netlist extraction utilities.

Net **membership and names** come from ``kicad-cli sch export netlist
--format kicadsexpr``.  The s-expression pass in this module supplies only
geometry (per-unit placement, pin world coordinates, body bboxes, wires,
buses, labels, junctions, power symbols) and the geometric ``point_to_net``
table used for wire naming.
"""

from collections import OrderedDict, defaultdict
from collections.abc import Iterator, Mapping, Sequence
import contextlib
import os
import re
import subprocess  # nosec B404 -- controlled command execution, no user input
import tempfile
import threading
from typing import Any

import sexpdata

from kcaa.utils.kicad_cli import find_kicad_cli
from kcaa.utils.project_resolution import find_project_file
from kcaa.utils.sexp_utils import sym_str
from kcaa.utils.skip_compat import safe_schematic
from kcaa.utils.skip_helpers import sym_pin_world_coords
from kcaa.utils.symbol_geometry import (
    BBox,
    compute_unit_bboxes,
    lib_bbox_to_world,
    union_bboxes,
)

#: Error text used by every CLI-backed tool when no KiCad installation is found.
KICAD_CLI_NOT_FOUND = "kicad-cli not found; set KICAD_APP_PATH or install KiCad"


def net_name_leaf(net_name: str) -> str:
    """Return a KiCad net name with its sheet path removed.

    KiCad prefixes local labels with the full sheet path (``/GND``,
    ``/Sub/AGND``); heuristics that recognise circuit names must match the
    leaf, never the raw name.
    """
    return net_name.lstrip("/").rsplit("/", 1)[-1]


#: Number of schematic exports kept in the in-process cache.
_NETLIST_CACHE_MAX_ENTRIES = 8

# Frozen hierarchical fingerprint -> parsed export.  Only the export is
# cached: the geometry pass is cheap enough and keeps its existing behaviour.
_netlist_export_cache: OrderedDict[tuple[tuple[str, int, int, int], ...], dict[str, Any]] = (
    OrderedDict()
)
_netlist_cache_lock = threading.Lock()


class NetlistExportError(RuntimeError):
    """Raised when the KiCad CLI netlist export cannot be produced or parsed."""


def clear_netlist_cache() -> None:
    """Drop every cached ``kicad-cli`` export.

    Callers that rewrite a schematic in place must invalidate the cache;
    tests call this between cases so payloads do not leak across modules.
    """
    with _netlist_cache_lock:
        _netlist_export_cache.clear()


def _sexp_child(node: Any, name: str) -> Any:
    """Return the first child list of *node* whose head is *name*."""
    if not isinstance(node, list):
        return None
    for child in node:
        if isinstance(child, list) and child and sym_str(child[0]) == name:
            return child
    return None


def _sexp_children(node: Any, name: str) -> list[Any]:
    """Return every child list of *node* whose head is *name*."""
    if not isinstance(node, list):
        return []
    return [
        child for child in node if isinstance(child, list) and child and sym_str(child[0]) == name
    ]


def _sexp_atom(node: Any) -> str:
    """Return the value of a ``(key "value")`` pair, or ``""``."""
    if isinstance(node, list):
        return sym_str(node[1]) if len(node) > 1 else ""
    if node is None:
        return ""
    return sym_str(node)


def parse_kicadsexpr_netlist(text: str) -> dict[str, Any]:
    """Parse a ``kicad-cli sch export netlist --format kicadsexpr`` document.

    Only the two sections the netlist consumer needs are read: the list of
    component references and the ``(nets …)`` block.  Pin coordinates and
    wires do not exist in this format.

    Returns:
        ``{"components": [ref, …], "nets": [{"name": str,
        "nodes": [{"ref": str, "pin": str}, …]}, …]}``.

    Raises:
        ValueError: the text is not a KiCad netlist export.
    """
    try:
        tree = sexpdata.loads(text)
    except Exception as exc:  # sexpdata raises several unrelated types
        raise ValueError(f"malformed s-expression: {exc}") from exc
    if not isinstance(tree, list) or not tree or sym_str(tree[0]) != "export":
        raise ValueError("not a KiCad netlist export (missing 'export' root)")

    components_block = _sexp_child(tree, "components")
    component_refs: list[str] = []
    if components_block is not None:
        for comp in _sexp_children(components_block, "comp"):
            ref = _sexp_atom(_sexp_child(comp, "ref"))
            if ref:
                component_refs.append(ref)

    nets_block = _sexp_child(tree, "nets")
    if nets_block is None:
        raise ValueError("netlist export has no '(nets …)' section")

    nets: list[dict[str, Any]] = []
    for net in _sexp_children(nets_block, "net"):
        name = _sexp_atom(_sexp_child(net, "name"))
        nodes: list[dict[str, str]] = []
        for node in _sexp_children(net, "node"):
            ref = _sexp_atom(_sexp_child(node, "ref"))
            pin = _sexp_atom(_sexp_child(node, "pin"))
            if ref and pin:
                nodes.append({"ref": ref, "pin": pin})
        nets.append({"name": name, "nodes": nodes})

    return {"components": component_refs, "nets": nets}


# ``(property "Sheetfile" "child.kicad_sch")`` is what this plugin writes;
# KiCad itself and older files use ``Sheet file`` / ``Sheet_File``.  The
# optional separator must not extend to ``Sheetname``.  The value may contain
# KiCad-escaped quotes, backslashes, newlines and carriage returns.
_SHEET_FILE_PROPERTY = re.compile(
    r'\(property\s+"Sheet[ _]?File"\s+"((?:\\.|[^"\\])+)"', re.IGNORECASE
)


def _unescape_kicad_string(value: str) -> str:
    r"""Decode the escape set KiCad's writer emits.

    KiCad escapes quotes, backslashes, newlines and carriage returns
    (``\"``, ``\\``, ``\n``, ``\r``).  Other backslash sequences are
    left untouched: they only appear in hand-edited or third-party files,
    so this is deliberately not a generic string unescaper.
    """
    result: list[str] = []
    index = 0
    while index < len(value):
        char = value[index]
        if char == "\\" and index + 1 < len(value):
            escaped = value[index + 1]
            if escaped in ('"', "\\", "n", "r"):
                result.append({'"': '"', "\\": "\\", "n": "\n", "r": "\r"}[escaped])
                index += 2
                continue
        result.append(char)
        index += 1
    return "".join(result)


def _hierarchical_dependencies(schematic_path: str) -> set[str]:
    """Return every file whose content can change this schematic's netlist.

    Walks the ``Sheetfile`` / ``Sheet file`` / ``Sheet_File`` properties
    recursively (relative to the sheet that references them) and adds the
    owning project file resolved by
    :func:`~kcaa.utils.project_resolution.find_project_file` when present.
    """
    root = os.path.realpath(schematic_path)
    seen: set[str] = set()
    pending = [root]
    while pending:
        path = pending.pop()
        if path in seen or not os.path.isfile(path):
            continue
        seen.add(path)
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            continue
        for raw_reference in _SHEET_FILE_PROPERTY.findall(text):
            referenced = _unescape_kicad_string(raw_reference)
            if not referenced or referenced.startswith("${"):
                continue
            # KiCad accepts a backslash as a path separator on every platform;
            # normalise it so the dependency resolves to the file KiCad reads.
            relative = referenced.replace("\\", os.sep)
            child = os.path.realpath(os.path.join(os.path.dirname(path), relative))
            if child not in seen:
                pending.append(child)

    project_file = find_project_file(root)
    if project_file is not None:
        seen.add(os.path.realpath(project_file))
    return seen


def _export_cache_key(schematic_path: str) -> tuple[tuple[str, int, int, int], ...]:
    """Return a hierarchical ``(realpath, mtime_ns, size, inode)`` fingerprint.

    The key covers the root sheet, every recursively referenced sub-sheet and
    the project file, so editing any of them invalidates the cached export.
    ``st_ino`` is included so an in-place rewrite that preserves mtime and
    size is still detected in practice.
    """
    os.stat(os.path.realpath(schematic_path))  # fail early for a missing root
    fingerprint: list[tuple[str, int, int, int]] = []
    for path in sorted(_hierarchical_dependencies(schematic_path)):
        try:
            stat = os.stat(path)
        except OSError:
            continue
        fingerprint.append((path, stat.st_mtime_ns, stat.st_size, stat.st_ino))
    return tuple(fingerprint)


def export_kicad_netlist(schematic_path: str) -> dict[str, Any]:
    """Export *schematic_path* through KiCad and return its parsed netlist.

    The export is cached per hierarchical fingerprint (root sheet, recursively
    referenced sub-sheets, project file; ``mtime_ns``/``size``/``inode``), so
    repeated calls on an unchanged design do not spawn ``kicad-cli`` again.
    Any edit to the design changes the key and forces a fresh export.

    Raises:
        NetlistExportError: no CLI, a non-zero exit, or an unparseable output.
    """
    abs_path = os.path.abspath(schematic_path)
    try:
        key = _export_cache_key(abs_path)
    except OSError as exc:
        raise NetlistExportError(f"Failed to inspect schematic: {exc}") from exc

    with _netlist_cache_lock:
        cached = _netlist_export_cache.get(key)
        if cached is not None:
            _netlist_export_cache.move_to_end(key)
            return cached

    cli = find_kicad_cli()
    if not cli:
        raise NetlistExportError(KICAD_CLI_NOT_FOUND)

    handle, output_path = tempfile.mkstemp(prefix="kcaa-netlist-", suffix=".net")
    os.close(handle)
    try:
        cmd = [
            cli,
            "sch",
            "export",
            "netlist",
            "--format",
            "kicadsexpr",
            "-o",
            output_path,
            abs_path,
        ]
        try:
            process = subprocess.run(  # nosec B603 -- controlled argv, no shell
                cmd, capture_output=True, text=True, timeout=60
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise NetlistExportError(f"kicad-cli netlist export failed: {exc}") from exc

        if process.returncode != 0:
            detail = (process.stderr or process.stdout or "").strip()
            suffix = f": {detail}" if detail else ""
            raise NetlistExportError(
                f"kicad-cli netlist export failed with exit code {process.returncode}{suffix}"
            )

        try:
            with open(output_path, encoding="utf-8") as handle:
                text = handle.read()
        except OSError as exc:
            raise NetlistExportError(f"Failed to read kicad-cli output: {exc}") from exc

        try:
            exported = parse_kicadsexpr_netlist(text)
        except ValueError as exc:
            raise NetlistExportError(f"Failed to parse kicad-cli netlist export: {exc}") from exc
    finally:
        with contextlib.suppress(OSError):
            os.unlink(output_path)

    with _netlist_cache_lock:
        _netlist_export_cache[key] = exported
        while len(_netlist_export_cache) > _NETLIST_CACHE_MAX_ENTRIES:
            _netlist_export_cache.popitem(last=False)
    return exported


def _nets_for_components(
    exported: Mapping[str, Any], component_refs: Mapping[str, Any]
) -> dict[str, list[dict[str, str]]]:
    """Filter an export to this file's component references.

    Hierarchical exports carry nodes belonging to other sheets; a node whose
    reference is not in *component_refs* is dropped.  Nets left with no nodes
    are dropped entirely.
    """
    nets: dict[str, list[dict[str, str]]] = {}
    for net in exported.get("nets", []):
        members = [
            {"component": node["ref"], "pin": node["pin"]}
            for node in net.get("nodes", [])
            if node.get("ref") in component_refs and node.get("pin")
        ]
        if members:
            nets[net.get("name", "")] = members
    return nets


def _angle_to_direction_screen(angle_deg: float) -> str:
    """Convert a pin wire-exit angle to a human-readable direction string.

    Angles use the KiCad file-angle convention (CCW on screen):
      0   → "right"  (+X)
      90  → "up"     (-Y screen)
      180 → "left"   (-X)
      270 → "down"   (+Y screen)
    """
    a = int(round(float(angle_deg))) % 360
    return {0: "right", 90: "up", 180: "left", 270: "down"}.get(a, f"{a}deg")


def _normalize_iterable(value: Any) -> list[Any]:
    """Return skip collections and single wrappers as a regular list."""
    if value is None:
        return []
    elements = getattr(value, "_elements", None)
    if elements is not None:
        return list(elements)
    if isinstance(value, list):
        return value
    if hasattr(value, "entity_type"):
        return [value]
    try:
        length = len(value)
    except TypeError:
        return [value]
    return [value[i] for i in range(length)]


def iter_component_pins(comp: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield ``(unit, pin)`` for every pin of every unit in a component.

    ``units`` (added for issue #89) nests pins per unit; callers that need
    a flat pin view (netlist tracing, reports) iterate this instead of
    reading a top-level ``pins`` list.
    """
    for unit_key, unit_data in (comp.get("units") or {}).items():
        for pin in unit_data.get("pins", []):
            yield unit_key, pin


def first_unit_position(comp: dict[str, Any]) -> dict[str, Any]:
    """Anchor of the lowest-numbered unit, as a deterministic summary.

    Single-unit consumers (power symbols, placement fallbacks) previously
    read a top-level ``position``; with units nested per reference the
    anchor of unit 1 (or the first unit present) is the equivalent.
    """
    units = comp.get("units") or {}
    first = units.get("1") or next(iter(units.values()), None) or {}
    pos = first.get("position") if isinstance(first, dict) else None
    return pos if isinstance(pos, dict) else {}


def component_body_bbox(comp: dict[str, Any]) -> dict[str, float] | None:
    """World-space union bbox covering every unit of a component.

    The netlist schema keeps one ``body_bbox`` per unit, nested under
    ``units[unit]`` (the merged top-level bbox was removed — the union of
    two far-apart units is meaningless for per-unit reasoning). Consumers
    that need the component's whole occupied region (overlap avoidance,
    group membership) fuse the unit bboxes here. Returns ``None`` when no
    unit has a bbox (e.g. graphics-less symbols like PWR_FLAG).
    """
    boxes: list[BBox] = []
    for unit_data in (comp.get("units") or {}).values():
        bb = unit_data.get("body_bbox") if isinstance(unit_data, dict) else None
        if not bb:
            continue
        try:
            boxes.append(
                BBox(
                    float(bb["min_x"]),
                    float(bb["min_y"]),
                    float(bb["max_x"]),
                    float(bb["max_y"]),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    merged = union_bboxes(boxes)
    return merged.to_dict() if merged is not None else None


class SchematicParser:
    """Parser for KiCad schematic files to extract netlist information."""

    def __init__(self, schematic_path: str):
        """Initialize the schematic parser.

        Args:
            schematic_path: Path to the KiCad schematic file (.kicad_sch)
        """
        self.schematic_path = schematic_path
        self._sch = None
        self.components: list[dict[str, Any]] = []
        self.labels: list[dict[str, Any]] = []
        self.wires: list[dict[str, Any]] = []
        self.buses: list[dict[str, Any]] = []
        self.junctions: list[dict[str, Any]] = []
        self.no_connects: list[dict[str, Any]] = []
        self.power_symbols: list[dict[str, Any]] = []
        # (net name, world x, world y) for every power-symbol pin tip —
        # collected straight from the placed symbols so custom/imported
        # libraries (ref "#PWR?" but no "power:" lib_id) are covered too.
        self._power_connections: list[dict[str, Any]] = []
        self.hierarchical_labels: list[dict[str, Any]] = []
        self.global_labels: list[dict[str, Any]] = []

        # Netlist information
        self.nets: dict[str, list] = defaultdict(list)
        self.point_to_net: dict[tuple, str] = {}

        # Component information
        self.component_info: dict[str, dict[str, Any]] = {}

        self._load_schematic()

    def _load_schematic(self) -> None:
        """Load the schematic using the skip library."""
        if not os.path.exists(self.schematic_path):
            print(f"Schematic file not found: {self.schematic_path}")
            raise FileNotFoundError(f"Schematic file not found: {self.schematic_path}")
        try:
            self._sch = safe_schematic(self.schematic_path)
            print(f"Successfully loaded schematic: {self.schematic_path}")
        except Exception as e:
            print(f"Error reading schematic file: {str(e)}")
            raise

    def parse(self) -> dict[str, Any]:
        """Run the s-expression geometry pass.

        Connectivity is deliberately not built here: ``nets`` and
        ``point_to_net`` stay empty until :meth:`apply_nets` installs the
        ``kicad-cli`` export.  ``extract_netlist`` is the public entry point
        that does both.

        Returns:
            Dictionary with the geometry payload (same schema as before).
        """
        self._extract_geometry()
        print(
            f"Schematic parsing complete: found {len(self.component_info)} components and "
            f"{len(self.wires)} wires"
        )
        return self.to_dict()

    def _extract_geometry(self) -> None:
        """Collect the geometry-only parts of the schematic."""
        print("Starting schematic parsing")

        self._extract_components()
        self._extract_sheet_components()
        self._extract_wires()
        self._extract_buses()
        self._extract_junctions()
        self._extract_labels()
        self._extract_power_symbols()
        self._extract_no_connects()

    def apply_nets(self, nets: Mapping[str, Sequence[Mapping[str, str]]]) -> None:
        """Install KiCad's nets and derive the geometric ``point_to_net`` table.

        *nets* maps a KiCad net name to ``{component, pin}`` members.  The
        geometric wire graph is still used to map coordinates (wire ends,
        junction dots, label anchors) to a name, but it never changes which
        pins share a net.
        """
        self.nets = defaultdict(list)
        for name, members in nets.items():
            self.nets[name].extend(
                {"component": member["component"], "pin": member["pin"]} for member in members
            )
        self._build_point_to_net()

    def to_dict(self) -> dict[str, Any]:
        """Return the parser payload in its public schema."""
        return {
            "components": self.component_info,
            "nets": dict(self.nets),
            "labels": self.labels,
            "wires": self.wires,
            "buses": self.buses,
            "junctions": self.junctions,
            "power_symbols": self.power_symbols,
            "component_count": len(self.component_info),
            "net_count": len(self.nets),
            "point_to_net": self.point_to_net,
            "dangling_points": list(self._compute_dangling_points()),
        }

    def _extract_components(self) -> None:
        """Extract component information from schematic.

        skip/schematic yields one Symbol per placed unit, so a multi-unit
        symbol appears as several symbols sharing one reference.  Each unit
        is nested under that reference in ``units[unit]`` with its own
        anchor, pins, and world ``body_bbox``; there is no ambiguous
        top-level ``position``/flat ``pins`` and unit membership never has
        to be guessed from coordinates (issue #89).  There is no merged
        top-level bbox — the union of far-apart units is meaningless, so
        each unit reports its own footprint.
        """
        print("Extracting components")
        try:
            symbols = self._sch.symbol
        except AttributeError:
            print("No symbols found in schematic")
            return

        # Cache per-lib_id unit bboxes (lib Y-up coords).
        lib_bbox_cache: dict[str, dict[int, BBox]] = {}

        def _lib_unit_bboxes(lib_id: str) -> dict[int, BBox]:
            if lib_id in lib_bbox_cache:
                return lib_bbox_cache[lib_id]
            try:
                wrapper = self._sch.lib_symbols._libsyms_by_id.get(lib_id)
            except AttributeError:
                wrapper = None
            # _libsyms_by_id values are skip LibSymbol wrappers (or raw lists
            # if injected via _add_lib_symbol before write+reload). Reach
            # through to the underlying sexpdata tree either way.
            raw = None
            if wrapper is not None:
                if isinstance(wrapper, list):
                    raw = wrapper
                else:
                    pv = getattr(wrapper, "_pv", None)
                    raw = getattr(pv, "_tree", None) if pv is not None else None
            bboxes: dict[int, BBox] = {}
            if raw is not None:
                try:
                    bboxes = compute_unit_bboxes(raw)
                except Exception:
                    bboxes = {}
            lib_bbox_cache[lib_id] = bboxes
            return bboxes

        # World bboxes accumulated per (reference, unit) — each unit keeps
        # its own footprint bbox under units[unit]["body_bbox"].
        world_bbox_per_unit: dict[tuple[str, str], list[BBox]] = defaultdict(list)

        for sym in symbols:
            comp: dict[str, Any] = {}

            # Reference is required; skip entries that don't have one
            try:
                ref = sym.property.Reference.value
            except AttributeError:
                continue
            if not ref:
                continue
            comp["reference"] = ref

            with contextlib.suppress(AttributeError):
                comp["lib_id"] = sym.lib_id.value

            with contextlib.suppress(AttributeError):
                comp["value"] = sym.property.Value.value

            with contextlib.suppress(AttributeError):
                comp["footprint"] = sym.property.Footprint.value

            # sym.at.value -> [x, y, angle]; the anchor of THIS unit.
            sym_x = sym_y = sym_rot = None
            try:
                at_val = sym.at.value
                sym_x = float(at_val[0])
                sym_y = float(at_val[1])
                sym_rot = float(at_val[2]) if len(at_val) > 2 else 0.0
            except (AttributeError, IndexError, TypeError):
                pass

            # Unit number of this placed instance; symbols without an
            # explicit `unit` field are unit 1.
            unit_no = 1
            with contextlib.suppress(AttributeError, ValueError, TypeError):
                unit_no = int(sym.unit.value)

            # Mirror flag (rare; "x" or "y") so the world bbox is correct
            # even when the user has flipped a placed instance in KiCad.
            mirror_val: str | None = None
            try:
                mv = sym.mirror.value
                mirror_val = mv.value() if hasattr(mv, "value") else mv
            except AttributeError:
                pass

            # Per-unit world bbox: look up this unit's lib bbox, transform.
            if comp.get("lib_id") and sym_x is not None and sym_y is not None:
                bboxes = _lib_unit_bboxes(comp["lib_id"])
                lib_bb = bboxes.get(unit_no) or bboxes.get(1)
                if lib_bb is not None:
                    rot_int = int(round(sym_rot or 0.0))
                    world_bb = lib_bbox_to_world(
                        lib_bb,
                        sym_x,
                        sym_y,
                        rot_int,
                        mirror_val,
                    )
                    world_bbox_per_unit[(ref, str(unit_no))].append(world_bb)

            # Pins of this unit via the shared helper (handles the skip bug
            # for single-pin symbols: power nets, PWR_FLAG, TestPoint, etc.)
            pins_summary: list[dict[str, str]] = []
            for pin in sym_pin_world_coords(sym):
                pins_summary.append(
                    {
                        "num": pin.number,
                        "name": pin.name,
                        "electrical": pin.electrical_type,
                        "x": str(pin.x),
                        "y": str(pin.y),
                        "direction": _angle_to_direction_screen(pin.angle),
                    }
                )

            unit_entry: dict[str, Any] = {}
            if sym_x is not None and sym_y is not None:
                unit_entry["position"] = {"x": sym_x, "y": sym_y, "rotation": sym_rot}
            if pins_summary:
                unit_entry["pins"] = pins_summary

            # KiCad marks every power symbol with the fixed Reference
            # "#PWR?" (lib_id "power:*" is only the KiCad-library spelling;
            # custom / Altium-imported libraries use arbitrary lib_ids, so
            # it must NOT be the gate). The net name is the Value property
            # and the connection point is the pin tip. Collect all of them
            # here so _build_point_to_net can declare these nets by name.
            power_name = comp.get("value") or ""
            if (ref == "#PWR?" or str(comp.get("lib_id", "")).startswith("power:")) and power_name:
                # Power-symbol pins are hidden by convention, so
                # sym_pin_world_coords does not surface them; the pin sits at
                # the library origin, which rotation/mirror leaves unchanged,
                # so the placement anchor IS the pin tip in world space.
                tips: list[tuple[float, float]] = [
                    (float(pin["x"]), float(pin["y"])) for pin in pins_summary
                ]
                if not tips and sym_x is not None and sym_y is not None:
                    tips = [(sym_x, sym_y)]
                for tx, ty in tips:
                    self._power_connections.append(
                        {
                            "name": power_name,
                            "x": tx,
                            "y": ty,
                        }
                    )

            prev = self.component_info.get(ref)
            if prev is not None:
                # Multi-unit symbol: this is another placed unit of the same
                # reference — nest it under the existing entry.
                prev_units = prev.setdefault("units", {})
                unit_key = str(unit_no)
                if unit_key in prev_units:
                    # Defensive merge if a unit number repeats: keep the
                    # first anchor, append pins not already present.
                    existing = prev_units[unit_key]
                    seen = {(p["num"], p["x"], p["y"]) for p in existing.get("pins", [])}
                    for pin in pins_summary:
                        key = (pin["num"], pin["x"], pin["y"])
                        if key not in seen:
                            seen.add(key)
                            existing.setdefault("pins", []).append(pin)
                else:
                    prev_units[unit_key] = unit_entry
                # Deterministic output: unit "1" first regardless of the
                # order skip yields units.
                prev["units"] = dict(sorted(prev_units.items(), key=lambda kv: int(kv[0])))
            else:
                comp["units"] = {str(unit_no): unit_entry}
                self.components.append(comp)
                self.component_info[ref] = comp

        # Attach each unit's world bbox; units with no graphics (e.g.
        # PWR_FLAG) simply have none.
        for (ref, unit_key), bbs in world_bbox_per_unit.items():
            merged = union_bboxes(bbs)
            if merged is None or ref not in self.component_info:
                continue
            unit_entry = (self.component_info[ref].get("units") or {}).get(unit_key)
            if unit_entry:
                unit_entry["body_bbox"] = merged.to_dict()

        print(f"Extracted {len(self.components)} components")

    def _extract_sheet_components(self) -> None:
        """Extract hierarchical sheet symbols as opaque components."""
        print("Extracting sheet symbols")
        try:
            raw_sheets = self._sch.sheet
        except AttributeError:
            print("No sheet symbols found in schematic")
            return

        sheet_count = 0
        for sheet_wrapper in _normalize_iterable(raw_sheets):
            prop_map: dict[str, Any] = {}
            try:
                raw_props = sheet_wrapper.property
            except AttributeError:
                raw_props = None
            for prop in _normalize_iterable(raw_props):
                raw_tree = getattr(getattr(prop, "_pv", None), "_tree", None)
                if not isinstance(raw_tree, list) or len(raw_tree) < 3:
                    continue
                prop_name = raw_tree[1]
                if not isinstance(prop_name, str):
                    continue
                prop_map[prop_name.replace(" ", "").replace("_", "").lower()] = raw_tree[2]

            sheet_name = prop_map.get("sheetname")
            sheet_file = prop_map.get("sheetfile")
            try:
                sheet_uuid = sheet_wrapper.uuid.value
            except AttributeError:
                sheet_uuid = None

            try:
                at_vals = list(sheet_wrapper.at)
                sheet_x = float(at_vals[0])
                sheet_y = float(at_vals[1])
            except (AttributeError, IndexError, TypeError, ValueError):
                sheet_x = sheet_y = None

            try:
                size_vals = list(sheet_wrapper.size)
                sheet_width = float(size_vals[0])
                sheet_height = float(size_vals[1])
            except (AttributeError, IndexError, TypeError, ValueError):
                sheet_width = sheet_height = None

            reference = str(sheet_name or sheet_uuid or f"sheet-{sheet_count + 1}")
            unique_reference = reference
            duplicate_index = 2
            while unique_reference in self.component_info:
                unique_reference = f"{reference}#{duplicate_index}"
                duplicate_index += 1

            pins: list[dict[str, Any]] = []
            try:
                raw_pins = sheet_wrapper.pin
            except AttributeError:
                raw_pins = None
            for pin_wrapper in _normalize_iterable(raw_pins):
                pin_value = getattr(pin_wrapper, "value", None)
                if isinstance(pin_value, list) and pin_value:
                    pin_name = str(pin_value[0])
                elif pin_value is not None:
                    pin_name = str(pin_value)
                else:
                    continue
                try:
                    pin_at = list(pin_wrapper.at)
                    pin_x = float(pin_at[0])
                    pin_y = float(pin_at[1])
                except (AttributeError, IndexError, TypeError, ValueError):
                    continue
                pins.append(
                    {
                        "num": pin_name,
                        "number": pin_name,
                        "name": pin_name,
                        "x": pin_x,
                        "y": pin_y,
                    }
                )

            # Sheets are opaque single-unit placeholders: nest their anchor
            # and pins under units["1"] so every component entry shares one
            # schema.
            sheet_unit: dict[str, Any] = {}
            if pins:
                sheet_unit["pins"] = pins
            if sheet_x is not None and sheet_y is not None:
                sheet_unit["position"] = {"x": sheet_x, "y": sheet_y}
            comp: dict[str, Any] = {
                "reference": unique_reference,
                "value": str(sheet_file or ""),
                "type": "sheet",
                "units": {"1": sheet_unit},
            }
            if None not in (sheet_x, sheet_y, sheet_width, sheet_height):
                sheet_unit["body_bbox"] = {
                    "min_x": sheet_x,
                    "min_y": sheet_y,
                    "max_x": sheet_x + sheet_width,
                    "max_y": sheet_y + sheet_height,
                }

            self.components.append(comp)
            self.component_info[unique_reference] = comp
            sheet_count += 1

        print(f"Extracted {sheet_count} sheet symbols")

    def _extract_wires(self) -> None:
        """Extract wire information from schematic."""
        print("Extracting wires")
        try:
            for wire in self._sch.wire:
                try:
                    xys = wire.pts.xy
                    s, e = xys[0].value, xys[1].value
                    self.wires.append(
                        {
                            "start": {"x": float(s[0]), "y": float(s[1])},
                            "end": {"x": float(e[0]), "y": float(e[1])},
                        }
                    )
                except (AttributeError, IndexError, TypeError):
                    continue
        except AttributeError:
            pass
        print(f"Extracted {len(self.wires)} wires")

    def _extract_buses(self) -> None:
        """Extract bus-segment information from schematic.

        Buses use the same ``(bus (pts (xy …) (xy …)))`` geometry as wires.
        A schematic with exactly one bus exposes the bare node rather than a
        collection, so ``_normalize_iterable`` handles both shapes.
        """
        print("Extracting buses")
        try:
            for bus in _normalize_iterable(self._sch.bus):
                try:
                    xys = bus.pts.xy
                    s, e = xys[0].value, xys[1].value
                    self.buses.append(
                        {
                            "start": {"x": float(s[0]), "y": float(s[1])},
                            "end": {"x": float(e[0]), "y": float(e[1])},
                        }
                    )
                except (AttributeError, IndexError, TypeError):
                    continue
        except AttributeError:
            pass
        print(f"Extracted {len(self.buses)} buses")

    def _extract_junctions(self) -> None:
        """Extract junction information from schematic."""
        print("Extracting junctions")
        try:
            for junc in self._sch.junction._elements:
                try:
                    at_val = junc.at.value
                    self.junctions.append(
                        {
                            "x": float(at_val[0]),
                            "y": float(at_val[1]),
                        }
                    )
                except (AttributeError, IndexError, TypeError):
                    continue
        except AttributeError:
            pass
        print(f"Extracted {len(self.junctions)} junctions")

    def _extract_labels(self) -> None:
        """Extract label information from schematic."""
        print("Extracting labels")

        # Local labels: (label "NAME" (at x y angle) ...)
        try:
            for label in _normalize_iterable(self._sch.label):
                try:
                    at_val = label.at.value
                    self.labels.append(
                        {
                            "type": "local",
                            "text": str(label.value),
                            "position": {
                                "x": float(at_val[0]),
                                "y": float(at_val[1]),
                                "angle": float(at_val[2]) if len(at_val) > 2 else 0.0,
                            },
                        }
                    )
                except (AttributeError, IndexError, TypeError):
                    continue
        except AttributeError:
            pass

        # Global labels
        try:
            for label in _normalize_iterable(self._sch.global_label):
                try:
                    at_val = label.at.value
                    self.global_labels.append(
                        {
                            "type": "global",
                            "text": str(label.value),
                            "position": {
                                "x": float(at_val[0]),
                                "y": float(at_val[1]),
                                "angle": float(at_val[2]) if len(at_val) > 2 else 0.0,
                            },
                        }
                    )
                except (AttributeError, IndexError, TypeError):
                    continue
        except AttributeError:
            pass

        # Hierarchical labels.  A schematic with one hierarchical label makes
        # skip expose the label node itself instead of a collection, so
        # ``_normalize_iterable`` is required here (same wrapper handling as
        # sheet pins).
        try:
            for label in _normalize_iterable(self._sch.hierarchical_label):
                try:
                    at_val = label.at.value
                    self.hierarchical_labels.append(
                        {
                            "type": "hierarchical",
                            "text": str(label.value),
                            "position": {
                                "x": float(at_val[0]),
                                "y": float(at_val[1]),
                                "angle": float(at_val[2]) if len(at_val) > 2 else 0.0,
                            },
                        }
                    )
                except (AttributeError, IndexError, TypeError):
                    continue
        except AttributeError:
            pass

        print(
            f"Extracted {len(self.labels)} local labels, "
            f"{len(self.global_labels)} global labels, "
            f"and {len(self.hierarchical_labels)} hierarchical labels"
        )

    def _extract_power_symbols(self) -> None:
        """Extract power symbol information from schematic.

        Power symbols are identified by their fixed Reference ``#PWR?``
        (with ``power:`` lib_id as the KiCad-standard-library spelling) —
        never by lib_id prefix alone, because custom / Altium-imported
        libraries use arbitrary library names. The net name is the symbol's
        Value property; the connection point is its pin tip (power-symbol
        pins sit at the library origin, so the world tip equals the anchor
        for unrotated placements).
        """
        print("Extracting power symbols")
        seen: set[tuple[str, float, float]] = set()
        for pc in self._power_connections:
            key = (pc["name"], pc["x"], pc["y"])
            if key in seen:
                continue
            seen.add(key)
            self.power_symbols.append(
                {
                    "type": pc["name"],
                    "position": {"x": pc["x"], "y": pc["y"]},
                }
            )
        print(f"Extracted {len(self.power_symbols)} power symbols")

    @property
    def power_pin_points(self) -> list[tuple[float, float]]:
        """World coordinates of every power-symbol pin tip.

        One entry per power-symbol pin, coincident duplicates preserved:
        two power symbols stacked on the same coordinate are two connection
        points.  Populated by ``_extract_components``; empty before
        ``parse()`` runs.  Distinct from :attr:`power_symbols`, which merges
        identical ``(net, x, y)`` entries for reporting.
        """
        return [(float(c["x"]), float(c["y"])) for c in self._power_connections]

    def _extract_no_connects(self) -> None:
        """Extract no-connect information from schematic."""
        print("Extracting no-connects")
        try:
            nc_coll = self._sch.no_connect
            if nc_coll is not None:
                for nc in _normalize_iterable(nc_coll):
                    try:
                        at_val = nc.at.value
                        self.no_connects.append(
                            {
                                "x": float(at_val[0]),
                                "y": float(at_val[1]),
                            }
                        )
                    except (AttributeError, IndexError, TypeError):
                        continue
        except AttributeError:
            pass
        print(f"Extracted {len(self.no_connects)} no-connects")

    def _build_point_to_net(self) -> None:
        """Build the geometric ``point -> net name`` table for wire naming.

        Net membership is already fixed by KiCad (``self.nets``); this pass
        only groups coordinates geometrically so wire endpoints, junction
        dots and label anchors can report the net they belong to:

        * wire endpoints are joined to each other;
        * coincident pin tips are one group;
        * an anchor (pin tip, label, power tip, sheet pin) lying anywhere on
          a wire segment joins that wire;
        * a junction dot joins every wire passing through it.

        Each group takes its name from a member pin's KiCad net (pins are
        visited in ``(reference, pin)`` order, so the choice is stable).  A
        group whose pins carry no KiCad net falls back to a
        local/global/hierarchical label, a sheet-pin name, or a power-symbol
        value — this keeps pure label/power groups named even though they
        contain no component pin.  Groups with neither produce no entries.
        """
        print("Building point-to-net table from schematic geometry")

        ROUND = 4

        def pt(x: float, y: float) -> tuple[float, float]:
            return (round(float(x), ROUND), round(float(y), ROUND))

        # --- Union-Find over coordinates ---
        uf: dict[tuple, tuple] = {}

        def find(p: tuple) -> tuple:
            uf.setdefault(p, p)
            root = p
            while uf[root] != root:
                root = uf[root]
            node = p
            while uf[node] != root:
                uf[node], node = root, uf[node]
            return root

        def union(p1: tuple, p2: tuple) -> None:
            r1, r2 = find(p1), find(p2)
            if r1 != r2:
                uf[r1] = r2

        # Step 1: wire endpoints.
        for wire in self.wires:
            union(
                pt(wire["start"]["x"], wire["start"]["y"]),
                pt(wire["end"]["x"], wire["end"]["y"]),
            )

        # Step 2: register every component pin's world tip.
        placed_pin_world: dict[tuple[str, str], tuple] = {}
        for ref, comp in self.component_info.items():
            if ref.startswith("#"):
                continue
            for _unit, pin_data in iter_component_pins(comp):
                pin_number = str(pin_data.get("num", pin_data.get("number", "")))
                if not pin_number:
                    continue
                world_pt = pt(pin_data["x"], pin_data["y"])
                find(world_pt)
                placed_pin_world[(ref, pin_number)] = world_pt

        # Step 2b: coincident pin tips share one geometric group.
        first_at_pos: dict[tuple, tuple] = {}
        for world_pt in placed_pin_world.values():
            if world_pt in first_at_pos:
                union(first_at_pos[world_pt], world_pt)
            else:
                first_at_pos[world_pt] = world_pt

        # Step 2c: attach point items that land anywhere on a wire segment.
        wire_segments = [
            (pt(w["start"]["x"], w["start"]["y"]), pt(w["end"]["x"], w["end"]["y"]))
            for w in self.wires
        ]

        def _on_segment(p, seg, eps=1e-6):
            """True when *p* is collinear with and inside *seg* (closed ends)."""
            (ax, ay), (bx, by) = seg
            px, py = p
            if abs((bx - ax) * (py - ay) - (by - ay) * (px - ax)) > eps:
                return False  # not collinear
            if (px - ax) * (px - bx) > eps or (py - ay) * (py - by) > eps:
                return False  # outside the segment bbox
            return True

        anchor_points: set[tuple] = set(placed_pin_world.values())
        for label in self.labels + self.global_labels + self.hierarchical_labels:
            anchor_points.add(pt(label["position"]["x"], label["position"]["y"]))
        for pc in self._power_connections:
            anchor_points.add(pt(pc["x"], pc["y"]))
        for comp in self.component_info.values():
            if comp.get("type") == "sheet":
                for _unit, pin_data in iter_component_pins(comp):
                    anchor_points.add(pt(pin_data["x"], pin_data["y"]))

        for p in anchor_points:
            find(p)
            for seg in wire_segments:
                if p == seg[0] or p == seg[1]:
                    continue
                if _on_segment(p, seg):
                    union(p, seg[0])
                    break

        # Step 2d: a junction dot joins every wire through its point.
        for junc in self.junctions:
            jp = pt(junc["x"], junc["y"])
            hits = [seg for seg in wire_segments if _on_segment(jp, seg)]
            if not hits:
                continue
            root = hits[0][0]
            union(jp, root)
            for seg in hits[1:]:
                union(seg[0], root)

        # Label/sheet-pin/power declarations, used only when a group has no
        # component pin carrying a KiCad net name.
        declared_names: dict[tuple, str] = {}

        def declare_point(p: tuple, name: str) -> None:
            root = find(p)
            if root not in declared_names or name.upper() in ("GND", "VCC", "VDD", "VSS", "VEE"):
                declared_names[root] = name

        for label in self.labels:
            declare_point(pt(label["position"]["x"], label["position"]["y"]), label["text"])
        for label in self.global_labels:
            declare_point(pt(label["position"]["x"], label["position"]["y"]), label["text"])
        for label in self.hierarchical_labels:
            declare_point(pt(label["position"]["x"], label["position"]["y"]), label["text"])
        for comp in self.component_info.values():
            if comp.get("type") != "sheet":
                continue
            for _unit, pin_data in iter_component_pins(comp):
                pin_name = str(
                    pin_data.get("name") or pin_data.get("number") or pin_data.get("num")
                )
                if pin_name:
                    declare_point(pt(pin_data["x"], pin_data["y"]), pin_name)
        for pc in self._power_connections:
            declare_point(pt(pc["x"], pc["y"]), pc["name"])

        # Pin -> KiCad net name, straight from the export.
        pin_net: dict[tuple[str, str], str] = {}
        for net_name, members in self.nets.items():
            for member in members:
                pin_net[(member["component"], str(member["pin"]))] = net_name

        pins_by_root: dict[tuple, list[tuple[str, str]]] = defaultdict(list)
        for ref_pin, world_pt in placed_pin_world.items():
            pins_by_root[find(world_pt)].append(ref_pin)

        root_names: dict[tuple, str] = {}
        for root, ref_pins in pins_by_root.items():
            name = next(
                (pin_net[ref_pin] for ref_pin in sorted(ref_pins) if ref_pin in pin_net),
                None,
            )
            if name is None:
                name = declared_names.get(root)
            if name is not None:
                root_names[root] = name
        # Pure label/power groups without any component pin.
        for root, name in declared_names.items():
            root_names.setdefault(root, name)

        for p in list(uf.keys()):
            root = find(p)
            if root in root_names:
                self.point_to_net[p] = root_names[root]

        print(
            f"Built point-to-net table: {len(root_names)} groups, {len(self.point_to_net)} points"
        )

    def _compute_dangling_points(self) -> set[tuple[float, float]]:
        """Return wire endpoints that have no other connections.

        A point is dangling when exactly one wire touches it AND no component
        pin, net label, or junction sits at that coordinate.  A no-connect
        marker at a wire endpoint is intentionally omitted from the anchored
        set: a wire landing on a no-connect is a schematic contradiction and
        should still be flagged.
        """
        ROUND = 4

        def rpt(x: float, y: float) -> tuple[float, float]:
            return (round(float(x), ROUND), round(float(y), ROUND))

        endpoint_count: dict[tuple, int] = {}
        for wire in self.wires:
            sp = rpt(wire["start"]["x"], wire["start"]["y"])
            ep = rpt(wire["end"]["x"], wire["end"]["y"])
            endpoint_count[sp] = endpoint_count.get(sp, 0) + 1
            endpoint_count[ep] = endpoint_count.get(ep, 0) + 1

        anchored: set[tuple] = set()
        for cdata in self.component_info.values():
            for _unit, pin in iter_component_pins(cdata):
                anchored.add(rpt(pin["x"], pin["y"]))
        for label in self.labels + self.global_labels + self.hierarchical_labels:
            pos = label["position"]
            anchored.add(rpt(pos["x"], pos["y"]))
        for junc in self.junctions:
            anchored.add(rpt(junc["x"], junc["y"]))
        # Power-symbol pin tips anchor their wires like labels/junctions do.
        for pc in self._power_connections:
            anchored.add(rpt(pc["x"], pc["y"]))

        return {pt for pt, count in endpoint_count.items() if count == 1 and pt not in anchored}


def extract_netlist(schematic_path: str) -> dict[str, Any]:
    """Extract geometry and KiCad's netlist from a schematic file.

    Net membership and net names come from
    ``kicad-cli sch export netlist --format kicadsexpr``; the s-expression
    pass supplies the geometry (units, pin coordinates, wires, buses,
    junctions, labels, power symbols) and the geometric ``point_to_net``
    table.  ``kicad-cli`` is a hard dependency: when it is missing the
    payload is an error dictionary, never a geometry-derived fallback.

    Args:
        schematic_path: Path to the KiCad schematic file (.kicad_sch)

    Returns:
        Dictionary with netlist information, or ``{"error": …}`` on failure.
    """
    try:
        # Export first so a missing CLI fails before the geometry pass runs.
        exported = export_kicad_netlist(schematic_path)
        parser = SchematicParser(schematic_path)
        parser._extract_geometry()
        parser.apply_nets(_nets_for_components(exported, parser.component_info))
        return parser.to_dict()
    except Exception as e:
        print(f"Error extracting netlist: {str(e)}")
        return {"error": str(e), "components": {}, "nets": {}, "component_count": 0, "net_count": 0}


def analyze_netlist(netlist_data: dict[str, Any]) -> dict[str, Any]:
    """Analyze netlist data to provide insights.

    Args:
        netlist_data: Dictionary with netlist information

    Returns:
        Dictionary with analysis results
    """
    results = {
        "component_count": netlist_data.get("component_count", 0),
        "net_count": netlist_data.get("net_count", 0),
        "component_types": defaultdict(int),
        "power_nets": [],
    }

    # Analyze component types
    for ref, component in netlist_data.get("components", {}).items():
        # Extract component type from reference (e.g., R1 -> R)
        comp_type = re.match(r"^([A-Za-z_]+)", ref)
        if comp_type:
            results["component_types"][comp_type.group(1)] += 1

    # Identify power nets; KiCad prefixes local labels with the sheet path
    # (``/GND``), so match the leaf.
    for net_name in netlist_data.get("nets", {}):
        leaf = net_name_leaf(net_name)
        if any(leaf.startswith(prefix) for prefix in ["VCC", "VDD", "GND", "+5V", "+3V3", "+12V"]):
            results["power_nets"].append(net_name)

    # Count pin connections
    total_pins = sum(len(pins) for pins in netlist_data.get("nets", {}).values())
    results["total_pin_connections"] = total_pins

    return results
