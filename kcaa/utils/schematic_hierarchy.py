"""Recursive KiCad schematic hierarchy enumeration for read-only reviews.

The helper is intentionally small and dependency-free (apart from the
``sexpdata`` parser already used across the repository).  It walks every
``(sheet ...)`` symbol from a root schematic, resolves each ``Sheetfile``
property relative to its parent file, detects cycles and returns stable
per-sheet identities:

* ``sheet_path`` — ``/<root_uuid>/<sheet_uuid>...`` chain using the KiCad
  file/instance UUIDs (the root component is ``/<root_uuid>``);
* ``sheet_file`` — POSIX path relative to the hierarchy root directory.

No file is modified and no absolute host path is exposed in report fields.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
import re
from typing import Any

import sexpdata

from kcaa.utils.project_resolution import PROJECT_SUFFIX

_MAX_SCAN_CANDIDATES = 200
_MAX_ANCESTOR_LEVELS = 8
_MAX_DEPTH = 32


def _tag(node: Any) -> str | None:
    if not isinstance(node, list) or not node:
        return None
    head = node[0]
    value = getattr(head, "value", None)
    if callable(value):
        try:
            return str(value())
        except Exception:  # noqa: BLE001
            return None
    return str(head)


def _child(node: Any, tag: str) -> list | None:
    for item in node[1:] if isinstance(node, list) else []:
        if _tag(item) == tag:
            return item
    return None


def _children(node: Any, tag: str) -> list[list]:
    return [item for item in (node[1:] if isinstance(node, list) else []) if _tag(item) == tag]


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, sexpdata.Symbol):
        return str(value.value())
    return str(value or "")


def parse_raw_tree(path: str) -> list:
    """Read and parse one ``.kicad_sch`` file as a raw S-expression tree."""
    with open(path, "rb") as fh:
        data = fh.read()
    text = data.decode("utf-8-sig")
    tree = sexpdata.loads(text)
    if not isinstance(tree, list):
        raise ValueError(f"Invalid schematic S-expression: {path!r}")
    return tree


def raw_tree_uuid(tree: list, fallback: str = "root") -> str:
    """Return the file's top-level ``(uuid ...)`` value (or *fallback*)."""
    node = _child(tree, "uuid")
    if node is not None and len(node) > 1:
        value = _text(node[1]).strip()
        if value:
            return value
    return fallback


def extract_sheet_symbols(tree: list) -> list[dict[str, Any]]:
    """Return raw sheet-symbol geometry/properties/pins from *tree*."""
    sheets: list[dict[str, Any]] = []
    for index, item in enumerate(tree[1:] if isinstance(tree, list) else []):
        if _tag(item) != "sheet":
            continue
        uuid_node = _child(item, "uuid")
        sheet_uuid = _text(uuid_node[1]) if uuid_node is not None and len(uuid_node) > 1 else ""
        if not sheet_uuid:
            sheet_uuid = f"sheet-{index + 1}"
        sheet_name = ""
        sheet_file = ""
        placement_group: str | None = None
        for prop in _children(item, "property"):
            if len(prop) < 3:
                continue
            key = re.sub(r"[^a-z0-9]", "", _text(prop[1]).lower())
            value = _text(prop[2])
            if key == "sheetname":
                sheet_name = value
            elif key == "sheetfile":
                sheet_file = value
            elif key == "placementgroup":
                placement_group = value or None
        at = _child(item, "at")
        x = _num(at[1]) if at is not None and len(at) > 1 else 0.0
        y = _num(at[2]) if at is not None and len(at) > 2 else 0.0
        size = _child(item, "size")
        width = _num(size[1]) if size is not None and len(size) > 1 else 0.0
        height = _num(size[2]) if size is not None and len(size) > 2 else 0.0
        pins: list[dict[str, Any]] = []
        for pin in _children(item, "pin"):
            pin_name = _text(pin[1]) if len(pin) > 1 else ""
            pin_at = _child(pin, "at")
            pin_x = _num(pin_at[1]) if pin_at is not None and len(pin_at) > 1 else x
            pin_y = _num(pin_at[2]) if pin_at is not None and len(pin_at) > 2 else y
            pin_uuid = ""
            pin_uuid_node = _child(pin, "uuid")
            if pin_uuid_node is not None and len(pin_uuid_node) > 1:
                pin_uuid = _text(pin_uuid_node[1])
            pin_shape = ""
            shape_node = _child(pin, "shape")
            if shape_node is not None and len(shape_node) > 1:
                pin_shape = _text(shape_node[1])
            elif len(pin) > 2 and not isinstance(pin[2], list):
                pin_shape = _text(pin[2])
            pins.append(
                {
                    "name": pin_name,
                    "x": pin_x,
                    "y": pin_y,
                    "uuid": pin_uuid,
                    "shape": pin_shape,
                }
            )
        sheets.append(
            {
                "uuid": sheet_uuid,
                "sheet_name": sheet_name or sheet_uuid,
                "sheet_file": sheet_file,
                "placement_group": placement_group,
                "at": {"x_mm": x, "y_mm": y},
                "size": {"width_mm": width, "height_mm": height},
                "x": x,
                "y": y,
                "width": width,
                "height": height,
                "bbox": {
                    "min_x": round(x, 4),
                    "min_y": round(y, 4),
                    "max_x": round(x + width, 4),
                    "max_y": round(y + height, 4),
                },
                "pins": pins,
            }
        )
    return sheets


def _resolve_child(parent_file: str, child_file: str) -> str:
    child = child_file.replace("\\", os.sep)
    if os.path.isabs(child):
        return os.path.realpath(child)
    return os.path.realpath(os.path.join(os.path.dirname(parent_file), child))


def _direct_references(path: str) -> list[str]:
    try:
        tree = parse_raw_tree(path)
    except Exception:  # noqa: BLE001 - tolerate externally edited/invalid bytes while searching
        try:
            text = open(path, encoding="utf-8", errors="replace").read()
        except OSError:
            return []
        refs: list[str] = []
        for match in re.finditer(
            r'\(property\s+"Sheet\s*file"\s+"([^"]+)"', text, flags=re.IGNORECASE
        ):
            refs.append(_resolve_child(path, match.group(1)))
        return refs
    refs: list[str] = []
    for sheet in extract_sheet_symbols(tree):
        sheet_file = str(sheet.get("sheet_file") or "").strip()
        if sheet_file:
            refs.append(_resolve_child(path, sheet_file))
    return refs


def _can_reach(start: str, target_real: str) -> bool:
    seen: set[str] = set()
    pending = [os.path.realpath(start)]
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        if current == target_real:
            return True
        for ref in _direct_references(current):
            if ref not in seen:
                pending.append(ref)
    return False


def find_hierarchy_root(schematic_path: str) -> str:
    """Best-effort discovery of the hierarchy root for root/child paths.

    Looks for owning project state first, then scans a bounded number of
    ancestor directories for a ``.kicad_sch`` file that reaches the requested
    schematic through sheet references.  Falls back to *schematic_path* itself.
    """
    target = os.path.realpath(os.path.abspath(schematic_path))
    candidates: list[str] = [target]

    # Project state (same source the PathValidator trusts) narrows the search.
    state_file = os.environ.get("KCAA_PROJECT_STATE_FILE")
    if state_file:
        try:
            from kcaa.utils import project_state

            record = project_state.read_state(state_file)
            if record:
                project_root = os.path.realpath(record["project_root"])
                try:
                    common = os.path.commonpath([project_root, target])
                except ValueError:
                    common = ""
                if common == project_root:
                    for rel in record.get("schematic_files", []) or []:
                        candidate = os.path.realpath(os.path.join(project_root, rel))
                        if os.path.isfile(candidate) and candidate not in candidates:
                            candidates.append(candidate)
        except Exception:  # noqa: BLE001 - optional hint only
            record = None

    # Ancestor directory scan bounded to a few levels.
    directory = os.path.dirname(target)
    for _level in range(_MAX_ANCESTOR_LEVELS):
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            names = []
        scanned = 0
        for name in names:
            if not name.endswith(".kicad_sch"):
                continue
            scanned += 1
            if scanned > _MAX_SCAN_CANDIDATES:
                break
            candidate = os.path.realpath(os.path.join(directory, name))
            if candidate not in candidates and os.path.isfile(candidate):
                candidates.append(candidate)
        if os.path.isfile(os.path.join(directory, PROJECT_SUFFIX)) or any(
            name.endswith(PROJECT_SUFFIX) for name in names
        ):
            break
        parent = os.path.dirname(directory)
        if parent == directory:
            break
        directory = parent

    reaching = [cand for cand in candidates if os.path.isfile(cand) and _can_reach(cand, target)]
    if not reaching:
        return target
    # A root is not itself referenced by another reaching candidate.  When
    # every reaching candidate is referenced (a true cycle has no root), keep
    # the caller-supplied target so cycle detection walks from that page.
    top = [
        cand
        for cand in reaching
        if not any(other != cand and cand in _direct_references(other) for other in reaching)
    ]
    if not top:
        return target
    pool = top

    # Prefer a file next to the project file, then a shallow path, then lexical order.
    def _key(path: str) -> tuple[int, int, str]:
        directory_name = os.path.dirname(path)
        has_project = any(
            name.endswith(PROJECT_SUFFIX) for name in (os.listdir(directory_name) or [])
        )
        return (0 if has_project else 1, path.count(os.sep), path)

    try:
        return os.path.realpath(sorted(pool, key=_key)[0])
    except OSError:
        return os.path.realpath(sorted(pool)[0])


@dataclass
class HierarchySheet:
    sheet_path: str
    sheet_file: str
    abs_path: str
    sheet_name: str
    parent_sheet_path: str | None
    parent_sheet_file: str | None
    sheet_symbol_uuid: str | None
    is_root: bool
    depth: int
    readable: bool = True
    error: str | None = None

    def public_dict(self) -> dict[str, Any]:
        return {
            "sheet_path": self.sheet_path,
            "sheet_file": self.sheet_file,
            "sheet_name": self.sheet_name,
            "parent_sheet_path": self.parent_sheet_path,
            "parent_sheet_file": self.parent_sheet_file,
            "sheet_symbol_uuid": self.sheet_symbol_uuid,
            "is_root": self.is_root,
            "depth": self.depth,
            "readable": self.readable,
            "error": self.error,
        }


@dataclass
class SchematicHierarchy:
    root_path: str
    root_dir: str
    root_sheet_path: str
    sheets: list[HierarchySheet] = field(default_factory=list)
    cycles: list[dict[str, Any]] = field(default_factory=list)

    @property
    def root(self) -> HierarchySheet:
        return self.sheets[0]

    def sheet_paths(self) -> list[str]:
        return [sheet.sheet_path for sheet in self.sheets]

    def find_by_path(self, sheet_path: str) -> HierarchySheet | None:
        for sheet in self.sheets:
            if sheet.sheet_path == sheet_path:
                return sheet
        return None


def enumerate_schematic_hierarchy(
    schematic_path: str,
    *,
    root_path: str | None = None,
    max_depth: int = _MAX_DEPTH,
) -> SchematicHierarchy:
    """Recursively enumerate root + reachable child schematic sheets.

    Raises:
        FileNotFoundError: root or a referenced child file is missing.
        ValueError: root or a referenced child could not be parsed.
    """
    root = os.path.realpath(os.path.abspath(root_path or find_hierarchy_root(schematic_path)))
    if not os.path.isfile(root):
        raise FileNotFoundError(f"Schematic file not found: {schematic_path!r}")
    root_tree = parse_raw_tree(root)
    root_uuid = raw_tree_uuid(root_tree, fallback=os.path.splitext(os.path.basename(root))[0])
    root_sheet_path = f"/{root_uuid}"
    root_dir = os.path.dirname(root)
    hierarchy = SchematicHierarchy(
        root_path=root,
        root_dir=root_dir,
        root_sheet_path=root_sheet_path,
    )

    def _sheet_file_for(path: str) -> str:
        rel = os.path.relpath(path, root_dir)
        return rel.replace(os.sep, "/")

    def _walk(
        path: str,
        sheet_path: str,
        sheet_name: str,
        depth: int,
        parent_sheet_path: str | None,
        parent_sheet_file: str | None,
        sheet_symbol_uuid: str | None,
        tree_override: list | None = None,
        ancestors: frozenset[str] | None = None,
    ) -> None:
        ancestors = ancestors or frozenset()
        real = os.path.realpath(path)
        entry = HierarchySheet(
            sheet_path=sheet_path,
            sheet_file=_sheet_file_for(real),
            abs_path=real,
            sheet_name=sheet_name,
            parent_sheet_path=parent_sheet_path,
            parent_sheet_file=parent_sheet_file,
            sheet_symbol_uuid=sheet_symbol_uuid,
            is_root=parent_sheet_path is None,
            depth=depth,
        )
        hierarchy.sheets.append(entry)
        ancestors = ancestors | {real}
        if depth >= max_depth:
            entry.readable = False
            entry.error = f"hierarchy depth limit {max_depth} reached"
            return
        try:
            tree = tree_override if tree_override is not None else parse_raw_tree(real)
        except Exception as exc:  # noqa: BLE001
            entry.readable = False
            entry.error = f"Failed to parse schematic: {exc}"
            return
        for symbol in extract_sheet_symbols(tree):
            child_file = str(symbol.get("sheet_file") or "").strip()
            if not child_file:
                continue
            child_path = _resolve_child(real, child_file)
            child_uuid = str(symbol.get("uuid") or os.path.splitext(child_file)[0])
            child_sheet_path = f"{sheet_path}/{child_uuid}"
            if child_path in ancestors:
                hierarchy.cycles.append(
                    {
                        "sheet_path": child_sheet_path,
                        "parent_sheet_path": sheet_path,
                        "sheet_file": _sheet_file_for(child_path),
                        "sheet_symbol_uuid": child_uuid,
                    }
                )
                continue
            if not os.path.isfile(child_path):
                missing = HierarchySheet(
                    sheet_path=child_sheet_path,
                    sheet_file=_sheet_file_for(child_path),
                    abs_path=child_path,
                    sheet_name=str(symbol.get("sheet_name") or child_uuid),
                    parent_sheet_path=sheet_path,
                    parent_sheet_file=entry.sheet_file,
                    sheet_symbol_uuid=child_uuid,
                    is_root=False,
                    depth=depth + 1,
                    readable=False,
                    error=f"Child schematic not found: {_sheet_file_for(child_path)}",
                )
                hierarchy.sheets.append(missing)
                continue
            _walk(
                child_path,
                child_sheet_path,
                str(symbol.get("sheet_name") or child_uuid),
                depth + 1,
                sheet_path,
                entry.sheet_file,
                child_uuid,
                ancestors=ancestors,
            )

    _walk(
        root,
        root_sheet_path,
        os.path.splitext(os.path.basename(root))[0],
        0,
        None,
        None,
        None,
        tree_override=root_tree,
    )
    return hierarchy
