"""Shared hierarchical-sheet model for placement and wiring plan tools.

This module is internal (it registers no MCP tools).  It resolves any
``.kicad_sch`` path (a project root or one of its child sheets) to the whole
reachable hierarchy, parses sheet symbols/pins and computes a deterministic
hierarchy fingerprint.

Rules implemented here:

* A root schematic is identified by its ``(sheet_instances (path "/" ...))``
  record or by the owning ``.kicad_pro`` ``schematic.top_level_sheets`` entry.
  A child input is resolved to its unique owning project root through the
  project metadata; unresolvable or contradictory metadata is an explicit
  ``unsupported`` error instead of a guess.
* The root sheet path is ``"/<root-uuid>"`` where the root UUID comes from
  the project ``top_level_sheets`` entry (falling back to the file's own
  ``(uuid ...)`` only for standalone schematics without a project file).
  Each child sheet path is ``<parent-sheet-path>/<sheet-symbol-uuid>``.
* Recursion follows sheet declarations in file order depth-first with
  ``max_depth = 10``.  Missing/unparseable child files, depth overflow,
  ancestor cycles and reuse of the same ``.kicad_sch`` by more than one sheet
  symbol are explicit ``unsupported`` errors naming the sheet paths.
* KiCad 10 writes sheet-pin ``(at x y rot)`` coordinates relative to the
  sheet symbol ``(at x y)`` origin; absolute pin positions add the sheet
  origin.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import os
from typing import Any

import sexpdata

from kcaa.tools.sheet_tools import (
    _is_root_schematic,
    _project_root_sheet_uuid,
    _resolve_sheet_parent_path,
    _sheet_file_from_node,
)
from kcaa.utils.file_utils import load_project_json
from kcaa.utils.project_resolution import find_project_file

MAX_HIERARCHY_DEPTH = 10


# ---------------------------------------------------------------------------
# Raw S-expression helpers
# ---------------------------------------------------------------------------


def _tag(node: Any) -> str | None:
    if isinstance(node, list) and node and isinstance(node[0], sexpdata.Symbol):
        return node[0].value()
    return None


def _child(node: Any, tag: str) -> list[Any] | None:
    if not isinstance(node, list):
        return None
    for item in node[1:]:
        if _tag(item) == tag:
            return item
    return None


def _children(node: Any, tag: str) -> list[list[Any]]:
    if not isinstance(node, list):
        return []
    return [item for item in node[1:] if _tag(item) == tag]


def _text(value: Any) -> str:
    if isinstance(value, sexpdata.Symbol):
        return value.value()
    return str(value) if value is not None else ""


def _number(value: Any, default: float = 0.0) -> float:
    try:
        if isinstance(value, bool):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _property_key(name: Any) -> str:
    if not isinstance(name, str):
        return ""
    return name.replace(" ", "").replace("_", "").lower()


def _sheet_property(node: list[Any], key: str) -> str | None:
    for child in _children(node, "property"):
        if len(child) > 2 and _property_key(child[1]) == key and isinstance(child[2], str):
            return child[2]
    return None


def _node_uuid(node: list[Any]) -> str | None:
    child = _child(node, "uuid")
    if child is not None and len(child) > 1 and isinstance(child[1], str):
        return child[1]
    return None


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class SheetPinInfo:
    name: str
    electrical_type: str
    rel_x: float
    rel_y: float
    angle: float
    uuid: str | None
    abs_x: float = 0.0
    abs_y: float = 0.0
    relative: bool = True


@dataclass
class SheetSymbolInfo:
    uuid: str
    sheet_name: str
    sheet_file: str
    target_sheet_file: str
    child_sheet_path: str
    target_abs_path: str
    at_x: float
    at_y: float
    width: float
    height: float
    rotation: float
    group: str | None
    pins: list[SheetPinInfo] = field(default_factory=list)

    def bbox(self) -> tuple[float, float, float, float]:
        return (self.at_x, self.at_y, self.at_x + self.width, self.at_y + self.height)


@dataclass
class PageInfo:
    sheet_path: str
    sheet_file: str
    sheet_name: str
    is_root: bool
    depth: int
    abs_path: str
    fingerprint: str
    text: str
    tree: Any
    parent_sheet_path: str | None = None
    sheets: list[SheetSymbolInfo] = field(default_factory=list)


@dataclass
class HierarchyModel:
    source_path: str
    root_path: str
    root_uuid: str
    project_file: str | None
    project_fingerprint: str | None
    fingerprint: str
    pages: list[PageInfo]
    page_by_path: dict[str, PageInfo] = field(default_factory=dict)

    @property
    def is_multi_page(self) -> bool:
        return len(self.pages) > 1 or bool(self.pages and self.pages[0].sheets)

    def page_paths(self) -> list[str]:
        return [page.sheet_path for page in self.pages]


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _load_raw(path: str) -> tuple[str, str, Any]:
    with open(path, "rb") as fh:
        data = fh.read()
    fingerprint = hashlib.sha256(data).hexdigest()
    text = data.decode("utf-8-sig")
    tree = sexpdata.loads(text)
    return fingerprint, text, tree


def _parse_sheet_symbol(
    node: list[Any], parent_page: PageInfo, root_dir: str
) -> SheetSymbolInfo | None:
    sheet_uuid = _node_uuid(node)
    sheet_file = _sheet_file_from_node(node) or _sheet_property(node, "sheetfile")
    if not sheet_uuid or not sheet_file:
        return None
    at = _child(node, "at")
    size = _child(node, "size")
    if at is None or size is None or len(at) < 3 or len(size) < 3:
        return None
    at_x, at_y = _number(at[1]), _number(at[2])
    rotation = _number(at[3]) if len(at) > 3 else 0.0
    width, height = _number(size[1]), _number(size[2])
    if os.path.isabs(sheet_file):
        target_abs = sheet_file
    else:
        target_abs = os.path.join(os.path.dirname(parent_page.abs_path), sheet_file)
    target_abs = os.path.normpath(target_abs)
    try:
        target_rel = os.path.relpath(target_abs, root_dir).replace(os.sep, "/")
    except ValueError:
        target_rel = sheet_file
    sheet_name = (
        _sheet_property(node, "sheetname")
        or _sheet_property(node, "sheet_name")
        or _sheet_property(node, "sheetname")
        or ""
    )
    group = _sheet_property(node, "placementgroup")
    pins: list[SheetPinInfo] = []
    eps = 1e-6

    def _near(value: float, target: float) -> bool:
        return abs(value - target) <= eps

    def _pin_is_relative(px: float, py: float) -> bool:
        """Detect whether a sheet pin (at) is sheet-relative or absolute.

        KiCad 10 files store absolute coordinates (and ``sheet_tools`` follows
        that), while some fixtures/tests use sheet-relative coordinates.  A
        pin coordinate lies on/inside exactly one of the two rectangles unless
        the sheet sits near the origin, so choose by containment and boundary.
        """
        if _near(at_x, 0.0) and _near(at_y, 0.0):
            return True
        in_rel = -eps <= px <= width + eps and -eps <= py <= height + eps
        in_abs = at_x - eps <= px <= at_x + width + eps and at_y - eps <= py <= at_y + height + eps
        if in_rel and not in_abs:
            return True
        if in_abs and not in_rel:
            return False
        rel_edge = _near(px, 0.0) or _near(px, width) or _near(py, 0.0) or _near(py, height)
        abs_edge = (
            _near(px, at_x)
            or _near(px, at_x + width)
            or _near(py, at_y)
            or _near(py, at_y + height)
        )
        if rel_edge and not abs_edge:
            return True
        if abs_edge and not rel_edge:
            return False
        return True

    for pin_node in _children(node, "pin"):
        if len(pin_node) < 2:
            continue
        pin_name = _text(pin_node[1])
        electrical = _text(pin_node[2]) if len(pin_node) > 2 else ""
        pin_at = _child(pin_node, "at")
        if pin_at is None or len(pin_at) < 3:
            rel_x = rel_y = angle = 0.0
        else:
            rel_x = _number(pin_at[1])
            rel_y = _number(pin_at[2])
            angle = _number(pin_at[3]) if len(pin_at) > 3 else 0.0
        relative = _pin_is_relative(rel_x, rel_y)
        if relative:
            abs_x = at_x + rel_x
            abs_y = at_y + rel_y
        else:
            abs_x = rel_x
            abs_y = rel_y
        pins.append(
            SheetPinInfo(
                name=pin_name,
                electrical_type=electrical,
                rel_x=rel_x,
                rel_y=rel_y,
                angle=angle,
                uuid=_node_uuid(pin_node),
                abs_x=abs_x,
                abs_y=abs_y,
                relative=relative,
            )
        )
    return SheetSymbolInfo(
        uuid=sheet_uuid,
        sheet_name=sheet_name,
        sheet_file=sheet_file,
        target_sheet_file=target_rel,
        child_sheet_path=f"{parent_page.sheet_path}/{sheet_uuid}",
        target_abs_path=target_abs,
        at_x=at_x,
        at_y=at_y,
        width=width,
        height=height,
        rotation=rotation,
        group=group,
        pins=pins,
    )


# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------


def _collect_pages(
    root_path: str,
    root_uuid: str,
    *,
    max_depth: int = MAX_HIERARCHY_DEPTH,
) -> tuple[list[PageInfo] | None, dict[str, Any] | None]:
    root_abs = os.path.abspath(root_path)
    root_dir = os.path.dirname(root_abs)
    pages: list[PageInfo] = []
    visited: dict[str, str] = {}
    ancestors: list[str] = []

    def walk(
        abs_path: str,
        sheet_path: str,
        sheet_name: str,
        parent_sheet_path: str | None,
        depth: int,
        is_root: bool,
    ) -> dict[str, Any] | None:
        if depth > max_depth:
            return {
                "error": (
                    f"Hierarchy depth limit ({max_depth}) exceeded at sheet path "
                    f"{sheet_path!r} ({abs_path!r})"
                ),
                "hierarchy_error": "max_depth",
                "sheet_path": sheet_path,
                "sheet_file": os.path.relpath(abs_path, root_dir).replace(os.sep, "/"),
            }
        real = os.path.realpath(abs_path)
        if real in ancestors:
            chain = ancestors[ancestors.index(real) :] + [real]
            return {
                "error": (
                    "Hierarchical sheet cycle detected: "
                    + " -> ".join(os.path.basename(p) for p in chain)
                ),
                "hierarchy_error": "hierarchy_cycle",
                "sheet_path": sheet_path,
                "cycle": chain,
            }
        if real in visited:
            return {
                "error": (
                    f"Reused child schematic {os.path.basename(abs_path)!r} is referenced by "
                    f"multiple sheet symbols ({visited[real]!r} and {sheet_path!r}); "
                    "shared child-file instances are not supported"
                ),
                "hierarchy_error": "sheet_reuse",
                "first_sheet_path": visited[real],
                "sheet_path": sheet_path,
            }
        if not os.path.isfile(abs_path):
            return {
                "error": f"Sheet file not found: {abs_path!r} (sheet path {sheet_path!r})",
                "hierarchy_error": "missing_file",
                "sheet_path": sheet_path,
                "sheet_file": abs_path,
            }
        try:
            fingerprint, text, tree = _load_raw(abs_path)
        except Exception as exc:
            return {
                "error": f"Failed to parse sheet file {abs_path!r}: {exc}",
                "hierarchy_error": "parse_error",
                "sheet_path": sheet_path,
                "sheet_file": abs_path,
            }
        try:
            rel_file = (
                os.path.basename(abs_path)
                if is_root
                else os.path.relpath(abs_path, root_dir).replace(os.sep, "/")
            )
        except ValueError:
            rel_file = os.path.basename(abs_path)
        page = PageInfo(
            sheet_path=sheet_path,
            sheet_file=rel_file,
            sheet_name=sheet_name,
            is_root=is_root,
            depth=depth,
            abs_path=abs_path,
            fingerprint=fingerprint,
            text=text,
            tree=tree,
            parent_sheet_path=parent_sheet_path,
        )
        visited[real] = sheet_path
        pages.append(page)
        ancestors.append(real)
        try:
            for item in tree[1:] if isinstance(tree, list) else []:
                if _tag(item) != "sheet":
                    continue
                sheet = _parse_sheet_symbol(item, page, root_dir)
                if sheet is None:
                    return {
                        "error": (
                            f"Malformed sheet declaration in {os.path.basename(abs_path)!r} "
                            f"(sheet path {sheet_path!r})"
                        ),
                        "hierarchy_error": "malformed_sheet",
                        "sheet_path": sheet_path,
                    }
                page.sheets.append(sheet)
                err = walk(
                    sheet.target_abs_path,
                    sheet.child_sheet_path,
                    sheet.sheet_name,
                    page.sheet_path,
                    depth + 1,
                    False,
                )
                if err is not None:
                    return err
        finally:
            ancestors.pop()
        return None

    err = walk(root_abs, "/" + root_uuid, "Root", None, 0, True)
    if err is not None:
        return None, err
    return pages, None


# ---------------------------------------------------------------------------
# Fingerprint
# ---------------------------------------------------------------------------


def _hierarchy_fingerprint(
    pages: list[PageInfo], project_file: str | None, project_fp: str | None
) -> str:
    digest = hashlib.sha256()
    for page in pages:
        digest.update(b"page\0")
        digest.update(page.sheet_path.encode("utf-8"))
        digest.update(b"\0")
        digest.update(page.fingerprint.encode("ascii"))
        digest.update(b"\0")
    if project_file is not None and project_fp is not None:
        digest.update(b"project\0")
        digest.update(project_fp.encode("ascii"))
        digest.update(b"\0")
    return digest.hexdigest()


def _project_fingerprint(project_file: str | None) -> str | None:
    if not project_file or not os.path.isfile(project_file):
        return None
    with open(project_file, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


# ---------------------------------------------------------------------------
# Public resolution
# ---------------------------------------------------------------------------


def _unsupported(
    message: str, hierarchy_error: str = "hierarchy_error", **extra: Any
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "error": message,
        "reason": "unsupported",
        "hierarchy_error": hierarchy_error,
    }
    payload.update(extra)
    return payload


def _project_root_entries(project_file: str) -> tuple[list[tuple[str, str, str]], str | None]:
    """Return ``[(abs_path, uuid, filename), ...]`` from the project file."""
    data = load_project_json(project_file)
    if not isinstance(data, dict):
        return (
            [],
            f"project file {os.path.basename(project_file)!r} could not be read or is not valid JSON",
        )
    schematic = data.get("schematic")
    if not isinstance(schematic, dict):
        return [], f"project file {os.path.basename(project_file)!r} has no 'schematic' object"
    sheets = schematic.get("top_level_sheets")
    if not isinstance(sheets, list) or not sheets:
        return [], (
            f"project file {os.path.basename(project_file)!r} has no "
            "'schematic.top_level_sheets' entries"
        )
    project_dir = os.path.dirname(project_file)
    entries: list[tuple[str, str, str]] = []
    for entry in sheets:
        if not isinstance(entry, dict):
            continue
        filename = entry.get("filename")
        if not isinstance(filename, str) or not filename:
            continue
        entry_uuid = entry.get("uuid")
        if (
            not isinstance(entry_uuid, str)
            or not entry_uuid.strip()
            or entry_uuid != entry_uuid.strip()
            or any(ch.isspace() for ch in entry_uuid)
        ):
            return [], (
                f"project file {os.path.basename(project_file)!r} top_level_sheets entry "
                f"for {filename!r} has no valid string 'uuid'"
            )
        abs_path = os.path.realpath(os.path.join(project_dir, filename))
        entries.append((abs_path, entry_uuid, filename))
    if not entries:
        return [], (
            f"project file {os.path.basename(project_file)!r} has no usable "
            "'schematic.top_level_sheets' entries"
        )
    return entries, None


def _reaches_path(root_path: str, target_real: str, max_depth: int) -> bool:
    """Best-effort walk used only to locate which top-level root owns *target*."""
    seen: set[str] = set()

    def walk(path: str, depth: int) -> bool:
        real = os.path.realpath(path)
        if real == target_real:
            return True
        if real in seen or depth > max_depth:
            return False
        seen.add(real)
        if not os.path.isfile(path):
            return False
        try:
            _fp, _text, tree = _load_raw(path)
        except Exception:
            return False
        for item in tree[1:] if isinstance(tree, list) else []:
            if _tag(item) != "sheet":
                continue
            sheet_file = _sheet_file_from_node(item) or _sheet_property(item, "sheetfile")
            if not sheet_file:
                continue
            if os.path.isabs(sheet_file):
                child = sheet_file
            else:
                child = os.path.join(os.path.dirname(path), sheet_file)
            if walk(os.path.normpath(child), depth + 1):
                return True
        return False

    return walk(root_path, 0)


def _root_uuid_for_root(
    root_path: str, tree: Any, project_file: str | None
) -> tuple[str | None, dict[str, Any] | None]:
    if project_file is not None:
        uuid_value, error = _project_root_sheet_uuid(root_path)
        if error:
            return None, _unsupported(error, "project_metadata")
        if uuid_value:
            return uuid_value, None
        return None, _unsupported(
            f"Cannot resolve the root sheet UUID for {os.path.basename(root_path)!r}",
            "project_metadata",
        )
    # No project file: root marker or standalone file fallback to its own UUID.
    path_value, path_error = _resolve_sheet_parent_path(root_path, tree)
    if path_error is None and path_value:
        return path_value[1:], None
    uuid_node = _child(tree, "uuid")
    if uuid_node is not None and len(uuid_node) > 1 and isinstance(uuid_node[1], str):
        return uuid_node[1], None
    return None, _unsupported(
        f"Cannot resolve the root sheet UUID for {os.path.basename(root_path)!r}: "
        "the file has no (uuid ...) and no sheet instances",
        "project_metadata",
    )


def resolve_schematic_hierarchy(
    schematic_path: str,
    *,
    max_depth: int = MAX_HIERARCHY_DEPTH,
) -> tuple[HierarchyModel | None, dict[str, Any] | None]:
    """Resolve *schematic_path* to a full :class:`HierarchyModel`.

    Returns ``(model, None)`` on success or ``(None, error_payload)`` with
    ``reason: "unsupported"`` and ``hierarchy_error`` details on failure.
    """
    try:
        if not isinstance(schematic_path, str) or not schematic_path.endswith(".kicad_sch"):
            return None, _unsupported(
                f"Not a .kicad_sch file: {schematic_path!r}", "invalid_schematic"
            )
        if not os.path.isfile(schematic_path):
            return None, _unsupported(f"Schematic not found: {schematic_path}", "missing_file")
        source_real = os.path.realpath(os.path.abspath(schematic_path))
        _fp, _text, tree = _load_raw(schematic_path)
    except Exception as exc:
        return None, _unsupported(f"Failed to read schematic: {exc}", "parse_error")

    project_file = find_project_file(schematic_path)
    if project_file is not None and not os.path.isfile(project_file):
        project_file = None

    root_marker = bool(isinstance(tree, list) and _is_root_schematic(tree))
    has_sheets = bool(isinstance(tree, list) and any(_tag(i) == "sheet" for i in tree[1:]))
    is_standalone_root = root_marker or (
        project_file is None and not has_sheets and _child(tree, "sheet_instances") is None
    )

    root_path: str | None = None
    root_uuid: str | None = None

    if project_file is not None:
        entries, entries_error = _project_root_entries(project_file)
        proj_stem = os.path.splitext(os.path.basename(project_file))[0]
        src_stem = os.path.splitext(os.path.basename(schematic_path))[0]
        if entries_error is not None:
            if root_marker or is_standalone_root:
                project_data = load_project_json(project_file)
                empty_project = isinstance(project_data, dict) and not project_data.get("schematic")
                if proj_stem == src_stem and not empty_project:
                    return None, _unsupported(entries_error, "project_metadata")
                # An unrelated/empty .kicad_pro in an ancestor directory is not
                # an owning project for a standalone/root schematic; fall back
                # to the schematic's own UUID for single-page compatibility.
                project_file = None
                root_path = source_real
                root_uuid = None
            else:
                return None, _unsupported(entries_error, "project_metadata")
        else:
            matched_input = [entry for entry in entries if entry[0] == source_real]
            if matched_input:
                root_path = source_real
                root_uuid = matched_input[0][1]
            elif root_marker or is_standalone_root:
                if proj_stem == src_stem:
                    return None, _unsupported(
                        f"Project {os.path.basename(project_file)!r} does not list "
                        f"{os.path.basename(schematic_path)!r} in schematic.top_level_sheets",
                        "project_metadata",
                    )
                project_file = None
                root_path = source_real
                root_uuid = None
            else:
                candidates: list[tuple[str, str]] = []
                for abs_path, uuid_value, _filename in entries:
                    if os.path.isfile(abs_path) and _reaches_path(abs_path, source_real, max_depth):
                        candidates.append((abs_path, uuid_value))
                if len(candidates) == 0:
                    return None, _unsupported(
                        f"Cannot resolve a project root schematic containing "
                        f"{os.path.basename(schematic_path)!r}",
                        "unresolved_root",
                    )
                if len(candidates) > 1:
                    return None, _unsupported(
                        f"Multiple project root schematics reach "
                        f"{os.path.basename(schematic_path)!r}",
                        "ambiguous_root",
                    )
                root_path, root_uuid = candidates[0]
    else:
        if not is_standalone_root:
            return None, _unsupported(
                f"Cannot resolve the project root for child schematic "
                f"{os.path.basename(schematic_path)!r}: no .kicad_pro file was found",
                "unresolved_root",
            )
        root_path = source_real
        root_uuid = None

    if root_path is None:
        return None, _unsupported("Cannot resolve the project root schematic", "unresolved_root")
    try:
        _root_fp, _root_text, root_tree = _load_raw(root_path)
    except Exception as exc:
        return None, _unsupported(f"Failed to read root schematic: {exc}", "parse_error")

    if root_uuid is None:
        resolved_uuid, error = _root_uuid_for_root(root_path, root_tree, project_file)
        if error is not None:
            return None, error
        root_uuid = resolved_uuid
    else:
        # Validate project UUID metadata through the shared helper when the
        # root carries the root marker; contradictory metadata is rejected.
        if project_file is not None:
            uv, uerr = _project_root_sheet_uuid(root_path)
            if uerr:
                return None, _unsupported(uerr, "project_metadata")
            if uv and uv != root_uuid:
                return None, _unsupported(
                    f"Conflicting root sheet UUIDs in {os.path.basename(project_file)!r}",
                    "project_metadata",
                )

    if root_uuid is None:
        return None, _unsupported(
            f"Cannot resolve the root sheet UUID for {os.path.basename(root_path)!r}",
            "project_metadata",
        )

    pages, collect_error = _collect_pages(root_path, root_uuid, max_depth=max_depth)
    if collect_error is not None:
        # Ensure the error always uses the public unsupported reason.
        payload = dict(collect_error)
        payload["reason"] = "unsupported"
        return None, payload
    if pages is None:
        return None, _unsupported("Hierarchy collection returned no pages", "parse_error")
    project_fp = _project_fingerprint(project_file)
    model = HierarchyModel(
        source_path=source_real,
        root_path=os.path.realpath(os.path.abspath(root_path)),
        root_uuid=root_uuid,
        project_file=project_file,
        project_fingerprint=project_fp,
        fingerprint=_hierarchy_fingerprint(pages, project_file, project_fp),
        pages=pages,
        page_by_path={page.sheet_path: page for page in pages},
    )
    return model, None


def verify_hierarchy_fingerprint(model: HierarchyModel) -> bool:
    """Return True when every page and the project file still match *model*."""
    for page in model.pages:
        try:
            with open(page.abs_path, "rb") as fh:
                digest = hashlib.sha256(fh.read()).hexdigest()
        except OSError:
            return False
        if digest != page.fingerprint:
            return False
    current_project = find_project_file(model.root_path)
    if current_project != model.project_file:
        return False
    if model.project_file is not None:
        if _project_fingerprint(model.project_file) != model.project_fingerprint:
            return False
    return True


__all__ = [
    "HierarchyModel",
    "PageInfo",
    "SheetPinInfo",
    "SheetSymbolInfo",
    "MAX_HIERARCHY_DEPTH",
    "resolve_schematic_hierarchy",
    "verify_hierarchy_fingerprint",
]
