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


def _parse_comp_properties(comp: Any) -> dict[str, str]:
    """Return the ``(property (name …) (value …))`` map of an export comp."""
    properties: dict[str, str] = {}
    for prop in _sexp_children(comp, "property"):
        name = _sexp_atom(_sexp_child(prop, "name"))
        if name:
            properties[name] = _sexp_atom(_sexp_child(prop, "value"))
    return properties


def _parse_comp_info(comp: Any) -> dict[str, str]:
    """Return normalized metadata for one exported ``(comp …)`` node.

    KiCad 10 emits the sheet association on each component as
    ``(property (name "Sheetname") (value …))`` /
    ``(property (name "Sheetfile") (value …))`` and the hierarchy path as
    ``(sheetpath (names "/Power/") (tstamps "/<sheet-uuid>/"))``.  The
    ``tstamps`` value is the sheet-link ``path`` value used by
    ``sync_pcb_from_schematic``; ``names`` is the human-readable sheet path.
    Any field absent from a minimal payload normalizes to ``""``.
    """
    properties = _parse_comp_properties(comp)
    sheetpath = _sexp_child(comp, "sheetpath")
    footprint = _sexp_atom(_sexp_child(comp, "footprint")).strip()
    if not footprint:
        footprint = properties.get("Footprint", "").strip()
    sheet_file = properties.get("Sheetfile") or properties.get("Sheet file") or ""
    sheet_name = properties.get("Sheetname") or properties.get("Sheet name") or ""
    return {
        "value": _sexp_atom(_sexp_child(comp, "value")),
        "footprint": footprint,
        "sheet_name": sheet_name,
        "sheet_file": sheet_file,
        "sheet_path": _sexp_atom(_sexp_child(sheetpath, "tstamps")),
        "sheet_name_path": _sexp_atom(_sexp_child(sheetpath, "names")),
    }


def _parse_design_sheets(tree: Any) -> list[dict[str, str]]:
    """Return the ``(design (sheet …))`` list with raw exported fields.

    Each entry is ``{"number", "sheet_path", "sheet_name_path",
    "sheet_file"}`` where ``sheet_path`` is the ``(tstamps …)`` value
    (e.g. ``"/"`` or ``"/<sheet-uuid>/"``), ``sheet_name_path`` is the
    ``(name …)`` value (e.g. ``"/Power/"``), and ``sheet_file`` is the
    title block ``(source …)`` value.  ``source`` is informational only;
    the authoritative per-component ``Sheetfile`` lives in ``component_info``.
    """
    design = _sexp_child(tree, "design")
    sheets: list[dict[str, str]] = []
    for sheet in _sexp_children(design, "sheet"):
        title_block = _sexp_child(sheet, "title_block")
        sheets.append(
            {
                "number": _sexp_atom(_sexp_child(sheet, "number")),
                "sheet_path": _sexp_atom(_sexp_child(sheet, "tstamps")),
                "sheet_name_path": _sexp_atom(_sexp_child(sheet, "name")),
                "sheet_file": _sexp_atom(_sexp_child(title_block, "source")),
            }
        )
    return sheets


def parse_kicadsexpr_netlist(text: str) -> dict[str, Any]:
    """Parse a ``kicad-cli sch export netlist --format kicadsexpr`` document.

    The legacy keys keep their exact semantics: ``components`` is the
    ordered list of component references and ``nets`` is the list of
    ``(net (name …) (node (ref …) (pin …)))`` entries.  Two additive keys
    expose KiCad 10 hierarchy metadata:

    - ``component_info`` maps each component reference to
      ``{"value", "footprint", "sheet_name", "sheet_file", "sheet_path",
      "sheet_name_path"}``.  ``sheet_path`` is the measured KiCad 10
      ``(sheetpath (tstamps …))`` value: root ``"/"``, a direct child
      ``"/<sheet-symbol-uuid>/"``, a grandchild
      ``"/<parent-sheet-symbol-uuid>/<child-sheet-symbol-uuid>/"`` (no root
      UUID prefix; trailing slash preserved).  ``sheet_name_path`` is the
      matching ``(names …)`` text path (``"/Power/Nested/"``).
      ``sheet_file`` is the exported ``Sheetfile`` value; missing fields are
      ``""``.  ``footprint`` reads the export's ``(footprint …)`` atom (or a
      ``Footprint`` property fallback).
    - ``sheets`` lists ``(design (sheet …))`` entries with ``number``,
      ``sheet_path`` (``tstamps``), ``sheet_name_path`` (``name``) and
      ``sheet_file`` (title-block ``source``, informational).  A minimal
      payload without ``(design …)`` yields an empty list; missing fields
      normalize to ``""``.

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
    component_info: dict[str, dict[str, str]] = {}
    if components_block is not None:
        for comp in _sexp_children(components_block, "comp"):
            ref = _sexp_atom(_sexp_child(comp, "ref"))
            if ref:
                component_refs.append(ref)
                component_info[ref] = _parse_comp_info(comp)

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

    return {
        "components": component_refs,
        "nets": nets,
        "component_info": component_info,
        "sheets": _parse_design_sheets(tree),
    }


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
                cmd,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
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


def _relative_sheet_file(path: str, root_dir: str) -> str | None:
    """Return *path* as a POSIX path relative to *root_dir*, or ``None``.

    ``None`` covers absolute paths outside the root's tree, drive changes
    and ``..`` traversal, so a host path can never leak into a sheet link.
    """
    try:
        real_root = os.path.realpath(root_dir)
        real_path = os.path.realpath(path)
        rel = os.path.relpath(real_path, real_root)
    except (OSError, ValueError):
        return None
    if rel in (os.curdir, os.pardir) or rel.startswith(os.pardir + os.sep):
        return None
    if os.path.isabs(rel):
        return None
    return rel.replace(os.sep, "/")


def _normalize_sheet_file(raw: str, root_dir: str) -> str:
    """Normalize a raw sheet file value for safe output/sync use.

    Relative values are kept as exported (backslashes become ``/`` and
    redundant segments are removed) unless they try to escape the root
    directory.  KiCad exports a nested child's ``Sheetfile`` relative to its
    parent page's directory, so a relative value is intentionally not joined
    to *root_dir* here; component-level ``sheet_file`` preserves that
    export semantics.  An absolute value is converted relative to *root_dir*
    when it lies inside the root's tree; otherwise the result is ``""`` so
    the sync reports the item as unmatched without leaking the host path.
    """
    value = (raw or "").strip().replace("\\", "/")
    if not value:
        return ""
    is_absolute = (
        value.startswith("/") or os.path.isabs(raw) or bool(re.match(r"^[A-Za-z]:/", value))
    )
    if is_absolute:
        candidate = raw if os.path.isabs(raw) else value
        rel = _relative_sheet_file(candidate, root_dir)
        return rel or ""
    normalized = os.path.normpath(value).replace(os.sep, "/")
    if normalized in (".", "..") or normalized.startswith("../") or normalized.startswith("/"):
        return ""
    return normalized


def _sheet_property_map(sheet_wrapper: Any) -> dict[str, Any]:
    """Return normalized properties of one sheet-symbol wrapper.

    Keys are lower-cased with spaces/underscores removed, so ``Sheetname``,
    ``Sheetfile``, ``Sheet file`` and ``Sheet_File`` all resolve through the
    same lookup.  Shared by :func:`_sheet_children` (hierarchy walk) and
    :meth:`SchematicParser._extract_sheet_components` so sheet property
    parsing lives in one place.
    """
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
    return prop_map


def _sheet_children(schematic_path: str) -> list[dict[str, str]]:
    """Return direct sheet-symbol references of *schematic_path*.

    Each entry has ``uuid`` (the sheet symbol's UUID), ``name`` (its
    ``Sheetname`` property) and ``file`` (its ``Sheetfile`` property,
    accepting the ``Sheet file`` / ``Sheet_File`` legacy spellings via
    :func:`_sheet_property_map`).  Raises on a file that cannot be loaded or
    parsed.
    """
    sch = safe_schematic(schematic_path)
    raw_sheets = getattr(sch, "sheet", None)
    children: list[dict[str, str]] = []
    for sheet_wrapper in _normalize_iterable(raw_sheets):
        prop_map = _sheet_property_map(sheet_wrapper)
        try:
            sheet_uuid = str(sheet_wrapper.uuid.value)
        except (AttributeError, TypeError):
            sheet_uuid = ""
        children.append(
            {
                "uuid": sheet_uuid,
                "name": str(prop_map.get("sheetname") or ""),
                "file": str(prop_map.get("sheetfile") or ""),
            }
        )
    return children


def schematic_has_child_sheets(schematic_path: str) -> bool:
    """Return True when *schematic_path* declares any hierarchical sheet symbol.

    ``sync_pcb_from_schematic`` uses this to route multi-sheet roots to
    :func:`extract_hierarchy_netlist` while keeping the single-page path on
    :func:`extract_netlist`.  A file that cannot be parsed returns False so
    the legacy extraction path reports the parse/CLI error as before.
    """
    try:
        return bool(_sheet_children(schematic_path))
    except Exception:
        return False


def _read_symbol_instances(sym: Any) -> list[tuple[str, str, int | None]]:
    """Return ``(path, reference, unit)`` entries from a placed symbol.

    KiCad stores each placed symbol's per-sheet-instance reference/unit in
    its ``(instances (project … (path "/<root-uuid>/<sheet-uuid>"
    (reference …) (unit …))))`` block.  Missing or malformed entries are
    skipped; callers fall back to the symbol's ``Reference`` property and
    ``(unit …)`` field when no entry matches the current page.
    """
    try:
        raw_instances = sym.instances
    except AttributeError:
        return []
    projects = getattr(raw_instances, "value", raw_instances)
    if not isinstance(projects, list):
        projects = [projects]
    entries: list[tuple[str, str, int | None]] = []
    for project in projects:
        paths = getattr(project, "path", None)
        if paths is None:
            continue
        path_entries = paths if isinstance(paths, list) else [paths]
        for path_entry in path_entries:
            try:
                raw_path = str(path_entry.value)
            except (AttributeError, TypeError):
                continue
            if not raw_path:
                continue
            normalized_path = raw_path.rstrip("/") or "/"
            reference = ""
            try:
                reference = str(path_entry.reference.value)
            except (AttributeError, TypeError):
                reference = ""
            unit: int | None = None
            try:
                unit = int(path_entry.unit.value)
            except (AttributeError, TypeError, ValueError):
                unit = None
            entries.append((normalized_path, reference, unit))
    return entries


def _collect_hierarchy_pages(
    root_path: str,
) -> tuple[list[dict[str, str]], list[str]]:
    """Walk *root_path* and collect every reachable schematic page instance.

    Returns ``(pages, errors)``.  A page is
    ``{"file", "sheet_path", "sheet_name", "sheet_file"}`` where ``file`` is
    the absolute page path, ``sheet_path`` is the KiCad 10 ``tstamps`` link
    path (``"/"``, ``"/<sheet-uuid>/"``, ``"/<parent>/<child>/"``),
    ``sheet_name`` is the owning sheet's ``Sheetname`` (root ``"Root"``),
    and ``sheet_file`` is the POSIX path relative to the root schematic's
    directory.  Repeated references to the same ``Sheetfile`` by sibling or
    otherwise non-ancestor sheet symbols are legal KiCad complex hierarchy:
    each sheet instance produces its own page with its own ``sheet_path``.
    A reference back to a file already on the current ancestor branch is a
    cycle and is reported in *errors*, as are missing files, unreadable
    pages, references leaving the root directory and malformed sheet
    symbols.
    """
    root_abs = os.path.abspath(root_path)
    root_dir = os.path.dirname(root_abs)
    try:
        root_real = os.path.realpath(root_abs)
    except OSError:
        root_real = root_abs
    pages: list[dict[str, str]] = [
        {
            "file": root_abs,
            "sheet_path": "/",
            "sheet_name": "Root",
            "sheet_file": os.path.basename(root_abs),
        }
    ]
    errors: list[str] = []
    max_depth = 32

    def walk(parent: dict[str, str], depth: int, ancestor_reals: frozenset[str]) -> None:
        if depth > max_depth:
            errors.append(f"sheet hierarchy exceeds maximum depth at {parent['sheet_file']}")
            return
        try:
            children = _sheet_children(parent["file"])
        except Exception as exc:
            errors.append(f"failed to parse sheet {parent['sheet_file']}: {type(exc).__name__}")
            return
        for child in children:
            raw_file = child["file"].strip()
            if not raw_file:
                errors.append(f"sheet symbol in {parent['sheet_file']} has no Sheetfile property")
                continue
            file_norm = raw_file.replace("\\", os.sep)
            parent_dir = os.path.dirname(parent["file"])
            candidate = (
                file_norm if os.path.isabs(file_norm) else os.path.join(parent_dir, file_norm)
            )
            candidate = os.path.abspath(candidate)
            rel = _relative_sheet_file(candidate, root_dir)
            if rel is None:
                errors.append(
                    "sheet file escapes the root schematic directory: "
                    f"{os.path.basename(file_norm)}"
                )
                continue
            if not os.path.isfile(candidate):
                errors.append(f"sheet file not found: {rel}")
                continue
            try:
                real = os.path.realpath(candidate)
            except OSError:
                real = candidate
            if real in ancestor_reals:
                errors.append(f"cyclic or repeated sheet reference: {rel}")
                continue
            sheet_uuid = child["uuid"].strip()
            if not sheet_uuid:
                errors.append(f"sheet symbol for {rel} in {parent['sheet_file']} has no uuid")
                continue
            sheet_name = child["name"].strip()
            if not sheet_name:
                errors.append(
                    f"sheet symbol for {rel} in {parent['sheet_file']} has no Sheetname property"
                )
                continue
            page = {
                "file": candidate,
                "sheet_path": f"{parent['sheet_path']}{sheet_uuid}/",
                "sheet_name": sheet_name,
                "sheet_file": rel,
            }
            pages.append(page)
            walk(page, depth + 1, ancestor_reals | {real})

    walk(pages[0], 0, frozenset({root_real}))
    return pages, errors


def _schematic_file_uuid(schematic_path: str) -> str:
    """Return the root schematic's ``(uuid …)`` value, or ``""``."""
    try:
        sch = safe_schematic(schematic_path)
        value = getattr(getattr(sch, "uuid", None), "value", "")
    except Exception:
        return ""
    return str(value or "").strip()


def _instances_path_for_page(root_file_uuid: str, sheet_path: str) -> str | None:
    """Return the KiCad symbol-instances path for an API page path.

    Symbol ``(instances …)`` paths start with the root schematic's file UUID
    (``/<root-uuid>/<sheet-uuid>/…``), while the parser's public
    ``sheet_path`` is root-relative (``/<sheet-uuid>/…``).  Returns ``None``
    when the root has no UUID so callers keep the legacy property fallback.
    """
    root = root_file_uuid.strip().strip("/")
    if not root:
        return None
    relative = sheet_path.strip("/")
    return f"/{root}/{relative}" if relative else f"/{root}"


def _attach_page_metadata(
    comp: dict[str, Any],
    page: Mapping[str, str],
    export_meta: Mapping[str, Any] | None,
    *,
    root_dir: str,
) -> dict[str, Any]:
    """Merge export sheet metadata and hierarchy fallback onto *comp*.

    Component-level sheet fields use the exported association (falling back
    to *page* when the export has no metadata for this reference).  A
    relative exported ``sheet_file`` stays relative to the parent page's
    directory when KiCad exports a nested sheet, while unit-level fields
    always describe *page* with a root-relative ``sheet_file``; this matters
    for a multi-unit symbol whose units live on different pages while KiCad
    exports only one component-level association.  The cross-page merge in
    :func:`extract_hierarchy_netlist` keeps the exported component fields and
    each unit's own page fields.
    """
    meta = export_meta or {}

    def pick(export_value: Any, fallback: str) -> str:
        text = str(export_value or "").strip()
        return text if text else fallback

    sheet_path = pick(meta.get("sheet_path"), page["sheet_path"])
    sheet_name = pick(meta.get("sheet_name"), page["sheet_name"])
    raw_file = pick(meta.get("sheet_file"), page["sheet_file"])
    sheet_file = _normalize_sheet_file(raw_file, root_dir)
    sheet_name_path = str(meta.get("sheet_name_path") or "")
    exported_footprint = str(meta.get("footprint") or "").strip()
    parser_footprint = str(comp.get("footprint") or "").strip()
    comp["footprint"] = parser_footprint or exported_footprint
    if not comp.get("value") and meta.get("value"):
        comp["value"] = str(meta.get("value"))
    comp["sheet_path"] = sheet_path
    comp["sheet_file"] = sheet_file
    comp["sheet_name"] = sheet_name
    comp["sheet_name_path"] = sheet_name_path
    page_sheet_file = _normalize_sheet_file(page["sheet_file"], root_dir)
    units = comp.get("units")
    if isinstance(units, dict):
        for unit_data in units.values():
            if isinstance(unit_data, dict):
                unit_data["sheet_path"] = page["sheet_path"]
                unit_data["sheet_file"] = page_sheet_file
                unit_data["sheet_name"] = page["sheet_name"]
    return comp


def _unit_sort_key(item: Any) -> tuple[int, int, str]:
    """Sort numeric unit keys first in numeric order, then other keys."""
    key = item[0] if isinstance(item, tuple) else item
    try:
        return (0, int(key), str(key))
    except (TypeError, ValueError):
        return (1, 0, str(key))


def _compatible_component_field(first: Any, second: Any) -> tuple[bool, str]:
    """Merge two optional identity fields; an empty side defers to the other."""
    left = str(first or "").strip()
    right = str(second or "").strip()
    if left and right and left != right:
        return False, ""
    return True, left or right


def _merge_split_unit_component(existing: dict[str, Any], other: dict[str, Any]) -> bool:
    """Merge *other* into *existing* when they are distinct units of one part.

    A reference may legally be placed on multiple sheets as different units
    of the same multi-unit symbol.  ``existing`` keeps its component-level
    sheet fields (KiCad export association, or first-page fallback) and the
    units are merged into one mapping, each retaining its own page metadata.
    Returns ``False`` for overlapping unit keys, mismatched ``lib_id`` or
    ``footprint``, non-component entries, or missing unit maps.
    """
    if existing.get("type") == "sheet" or other.get("type") == "sheet":
        return False
    existing_units = existing.get("units")
    other_units = other.get("units")
    if (
        not isinstance(existing_units, dict)
        or not isinstance(other_units, dict)
        or not existing_units
        or not other_units
        or set(existing_units) & set(other_units)
    ):
        return False
    ok, lib_id = _compatible_component_field(existing.get("lib_id"), other.get("lib_id"))
    if not ok:
        return False
    ok, footprint = _compatible_component_field(existing.get("footprint"), other.get("footprint"))
    if not ok:
        return False
    if lib_id:
        existing["lib_id"] = lib_id
    if footprint:
        existing["footprint"] = footprint
    if not existing.get("value") and other.get("value"):
        existing["value"] = other.get("value")
    merged_units = dict(existing_units)
    merged_units.update(other_units)
    existing["units"] = dict(sorted(merged_units.items(), key=_unit_sort_key))
    return True


def extract_hierarchy_netlist(schematic_path: str) -> dict[str, Any]:
    """Extract every page's geometry and the full hierarchical netlist.

    Unlike :func:`extract_netlist` (which stays a root-page local view), this
    entry walks the complete sheet hierarchy from *schematic_path*:

    - the root plus every reachable sheet *instance* (a ``Sheetfile``
      referenced by multiple sheet symbols yields one page per instance with
      its own ``sheet_path``/``sheet_name``) is parsed with
      :class:`SchematicParser`; matching symbols resolve their per-instance
      reference/unit from KiCad's ``(instances …)`` block for that page's
      path, falling back to the ``Reference`` property for legacy files.
      All components/units are merged under their reference and annotated
      with ``sheet_path`` (the KiCad 10
      ``tstamps`` path: ``"/"``, ``"/<sheet-uuid>/"``,
      ``"/<parent-uuid>/<child-uuid>/"``), ``sheet_file`` (the ``Sheetfile``
      value) and ``sheet_name`` (the owning sheet's name; root components
      report ``"Root"``).  For a component, ``sheet_file`` is the exported
      value as sync writes it: for a nested child page KiCad exports it
      relative to that child's **parent page directory** (e.g.
      ``nested.kicad_sch`` for ``sub/power.kicad_sch`` referencing
      ``sub/nested.kicad_sch``); a relative value is kept in that form.
      An exported ``Sheetfile`` that is absolute is converted relative to
      the root directory when inside its tree; if it cannot be made
      relative, ``sheet_file`` is left empty so the sync reports that
      reference unmatched without leaking host paths.  Each unit entry
      carries root-relative page fields for the page where that unit is
      placed, and ``sheets`` entries also use root-relative ``sheet_file``
      (fallback metadata).  Per-component values from the KiCad export
      (``(sheetpath …)`` / ``Sheetname`` / ``Sheetfile``) are authoritative;
      when export metadata is missing the component falls back to the first
      page (page traversal order) where the reference appears.
    - a reference placed on multiple pages as different units of the same
      multi-unit symbol (disjoint unit keys and compatible ``lib_id`` /
      ``footprint``; an empty side defers to the other) is merged into one
      component.  Its ``units`` mapping contains every unit with that unit's
      own page fields, while the component-level sheet fields stay the
      export association (or first-page fallback) so sync writes one sheet
      link for the whole reference.  Overlapping unit keys, mismatched
      identity, or non-unit duplicates still fail as duplicate references.
    - ``footprint`` prefers the schematic symbol's ``Footprint`` property
      and falls back to the export's ``(footprint …)`` atom.
    - ``nets`` is the full hierarchical export filtered to all collected
      component references; net names stay exactly as exported (sheet-local
      nets such as ``/Power/LOCAL`` and ``/Amp/LOCAL`` stay separate, while
      globals/power nets merge as exported).
    - ``sheets`` lists every visited page as
      ``{"sheet_path", "sheet_file", "sheet_name"}``.
    - ``component_count`` and ``net_count`` match the merged payload.

    Missing/broken child files, cycles, overlapping-unit or incompatible
    duplicate real component references and parse/export failures return an
    error dictionary (same shell as :func:`extract_netlist`) and never a
    root-only fallback.
    """
    error_payload: dict[str, Any] = {
        "error": "",
        "components": {},
        "nets": {},
        "component_count": 0,
        "net_count": 0,
        "sheets": [],
    }

    def fail(message: str) -> dict[str, Any]:
        payload = dict(error_payload)
        payload["error"] = message
        return payload

    pages, page_errors = _collect_hierarchy_pages(schematic_path)
    if page_errors:
        return fail("; ".join(page_errors))
    try:
        exported = export_kicad_netlist(schematic_path)
    except Exception as exc:
        return fail(str(exc))

    root_dir = os.path.dirname(os.path.abspath(schematic_path))
    root_file_uuid = _schematic_file_uuid(schematic_path)
    export_info = exported.get("component_info") or {}
    merged: dict[str, dict[str, Any]] = {}
    sheet_records: list[dict[str, str]] = []
    for page in pages:
        sheet_records.append(
            {
                "sheet_path": page["sheet_path"],
                "sheet_file": page["sheet_file"],
                "sheet_name": page["sheet_name"],
            }
        )
        try:
            parser = SchematicParser(
                page["file"],
                instance_path=_instances_path_for_page(root_file_uuid, page["sheet_path"]),
            )
            parser._extract_geometry()
        except Exception as exc:
            return fail(f"failed to parse sheet {page['sheet_file']}: {type(exc).__name__}")
        for ref, comp in parser.component_info.items():
            annotated = _attach_page_metadata(
                comp,
                page,
                export_info.get(ref),
                root_dir=root_dir,
            )
            key = ref
            if key in merged:
                if annotated.get("type") == "sheet":
                    suffix = 2
                    while f"{ref}#{suffix}" in merged:
                        suffix += 1
                    key = f"{ref}#{suffix}"
                    annotated["reference"] = key
                elif _merge_split_unit_component(merged[key], annotated):
                    continue
                else:
                    return fail(f"duplicate component reference: {ref}")
            merged[key] = annotated

    real_refs = {
        ref
        for ref, comp in merged.items()
        if not ref.startswith("#") and comp.get("type") != "sheet"
    }
    nets = _nets_for_components(exported, real_refs)
    nets = dict(sorted(nets.items()))
    sorted_components = dict(sorted(merged.items()))
    return {
        "components": sorted_components,
        "nets": nets,
        "sheets": sheet_records,
        "component_count": len(sorted_components),
        "net_count": len(nets),
    }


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

    def __init__(self, schematic_path: str, *, instance_path: str | None = None):
        """Initialize the schematic parser.

        Args:
            schematic_path: Path to the KiCad schematic file (.kicad_sch)
            instance_path: Optional KiCad symbol ``(instances …)`` path for
                the sheet instance being parsed (for example
                ``"/<root-uuid>/<sheet-uuid>"``).  When given, matching
                symbols resolve their reference/unit from that instance
                entry; unmatched or legacy symbols fall back to their
                ``Reference`` property and placed ``unit`` field.
        """
        self.schematic_path = schematic_path
        self._instance_path = instance_path.rstrip("/") if instance_path else None
        if self._instance_path == "":
            self._instance_path = "/"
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

    def parse_geometry(self) -> dict[str, Any]:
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

            # Reference/unit come from the per-page ``instances`` entry when
            # this page's path matches; legacy files without instances (or
            # without a matching path) fall back to the symbol property and
            # placed-unit fields.
            try:
                ref = str(sym.property.Reference.value)
            except AttributeError:
                ref = ""

            # Unit number of this placed instance; symbols without an
            # explicit `unit` field are unit 1.
            unit_no = 1
            with contextlib.suppress(AttributeError, ValueError, TypeError):
                unit_no = int(sym.unit.value)

            if self._instance_path:
                for path, instance_ref, instance_unit in _read_symbol_instances(sym):
                    if path != self._instance_path:
                        continue
                    if instance_ref:
                        ref = instance_ref
                    if instance_unit is not None:
                        unit_no = instance_unit
                    break

            # Reference is required; skip entries that don't have one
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
            prop_map = _sheet_property_map(sheet_wrapper)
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
        ``parse_geometry()`` runs.  Distinct from :attr:`power_symbols`, which merges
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

        Each placed pin tip is its own connection point (a shared unit-0 pin
        is drawn once per unit), so every placement joins its own group.
        A group is named from, in order:

        * the single KiCad net the group's member pins export, when together
          they export exactly one distinct net name;
        * the group's own declared name — the single name retained per
          geometric group from a local/global/hierarchical label, sheet-pin
          name or power-symbol value — when the member pins export several
          nets and that name's leaf matches one of them.  The first
          declaration is retained; only a later ``GND``/``VCC``/``VDD``/
          ``VSS``/``VEE`` overwrites it.  Power symbols are declared after
          labels, so only those five keywords override an earlier label
          (``+3V3`` or ``PGND`` does not);
        * ``pin_net`` for the lowest ``(ref, pin)`` member among those that
          appear in ``pin_net``, when the member pins export several nets but
          the group has no matching declared name (e.g. the group has no
          declared name at all, or the group's retained name matches none of
          the candidates).  Members absent from the exported nets — sheet-symbol
          pins join the geometry but not the net nodes — are skipped, so the
          lookup cannot raise ``KeyError``.  ``pin_net`` is last-wins over the
          export order, so distinct placements of one shared pin can report
          the same name;
        * the group's declared name alone — possibly none — when no member pin
          exports a net, which keeps pure label/power groups named.

        Groups with neither produce no entries.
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

        # Step 2: register every component pin's world tip.  A unit-0 pin is
        # drawn once per placed unit, so one ``(ref, pin)`` can occupy several
        # world points; each is a separate connection point and must join its
        # own geometric group.  Duplicate points for one pin collapse.
        placed_pin_world: dict[tuple[str, str], list[tuple]] = defaultdict(list)
        for ref, comp in self.component_info.items():
            if ref.startswith("#"):
                continue
            for _unit, pin_data in iter_component_pins(comp):
                pin_number = str(pin_data.get("num", pin_data.get("number", "")))
                if not pin_number:
                    continue
                world_pt = pt(pin_data["x"], pin_data["y"])
                find(world_pt)
                points = placed_pin_world[(ref, pin_number)]
                if world_pt not in points:
                    points.append(world_pt)

        # Step 2b: coincident pin tips share one geometric group.
        first_at_pos: dict[tuple, tuple] = {}
        for points in placed_pin_world.values():
            for world_pt in points:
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

        anchor_points: set[tuple] = {
            world_pt for points in placed_pin_world.values() for world_pt in points
        }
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

        # Pin -> KiCad net name, straight from the export.  A shared unit-0
        # pin appears in every net that carries it, so keep the full set for
        # group disambiguation while ``pin_net`` stays the last-wins lookup.
        pin_net: dict[tuple[str, str], str] = {}
        pin_net_names: dict[tuple[str, str], set[str]] = defaultdict(set)
        for net_name, members in self.nets.items():
            for member in members:
                ref_pin = (member["component"], str(member["pin"]))
                pin_net[ref_pin] = net_name
                pin_net_names[ref_pin].add(net_name)

        pins_by_root: dict[tuple, list[tuple[str, str]]] = defaultdict(list)
        for ref_pin, points in placed_pin_world.items():
            for world_pt in points:
                pins_by_root[find(world_pt)].append(ref_pin)

        root_names: dict[tuple, str] = {}
        for root, ref_pins in pins_by_root.items():
            candidates: set[str] = set()
            for ref_pin in ref_pins:
                candidates |= pin_net_names.get(ref_pin, set())
            declared = declared_names.get(root)
            if len(candidates) == 1:
                name = next(iter(candidates))
            elif (
                candidates
                and declared is not None
                and any(
                    net_name_leaf(declared) == net_name_leaf(candidate) for candidate in candidates
                )
            ):
                # A shared pin is a member of several nets; only the group's
                # own label can say which placement this point is.
                name = declared
            elif candidates:
                name = pin_net[min(ref_pin for ref_pin in ref_pins if ref_pin in pin_net)]
            else:
                name = declared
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
