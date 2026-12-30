"""Schematic-to-PCB synchronisation tools for KiCad MCP server.

``sync_pcb_from_schematic`` is the sole schematic-to-board sync entry.  It
rewrites the ``.kicad_pcb`` file directly from the schematic netlist with no
running KiCad instance, so the result is a deterministic, assertable board
state.  Single-page roots keep the legacy root-page path; hierarchical
multi-sheet roots sync every reachable page with per-component sheet links
and full hierarchical net names.
"""

from collections.abc import Iterable
import os
import re
import tempfile
from typing import Any
import uuid

from fastmcp import Context, FastMCP
import sexpdata

from kcaa.tools.pcb_library_tools import (
    _find_footprint_mod_path,
    _place_many_footprints,
)
from kcaa.utils import netlist_parser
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
from kcaa.utils.pcb_library_utils import (
    build_effective_library_list,
    parse_kicad_mod,
)
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb
from kcaa.utils.project_resolution import find_project_file, project_name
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


def _footprint_pad_numbers(mod_path: str, *, include_unnumbered: bool = False) -> list[str]:
    """Return the pad numbers declared by the ``.kicad_mod`` at *mod_path*.

    Unnumbered pads (KiCad mechanical/non-plated pads such as mounting holes,
    whose pad number is ``""``) are not schematic pins and are omitted unless
    *include_unnumbered* is True.
    """
    info = parse_kicad_mod(mod_path)
    numbers = [pad["number"] for pad in info.get("pads") or []]
    if include_unnumbered:
        return numbers
    return [number for number in numbers if number]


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


# Known POSIX roots outside a project that may appear in host diagnostics.
# Matching is case-sensitive (KiCad/macOS roots use their real casing).
# Explicit system roots allow one path segment after the root; short names
# that can collide with hierarchical net names require two segments.
_SYSTEM_ROOT_NAMES = (
    "Applications",
    "Volumes",
    "snap",
    "nix",
    "run",
    "media",
    "boot",
    "usr",
    "var",
    "private",
    "tmp",
    "etc",
    "mnt",
    "dev",
    "proc",
    "sys",
    "home",
    "Users",
    "workspace",
)
_SHORT_SYSTEM_ROOT_NAMES = (
    "Library",
    "System",
    "bin",
    "sbin",
    "lib",
    "lib64",
    "opt",
    "srv",
    "root",
    "data",
)
# Path grammar shared by POSIX/Windows patterns: an ordinary segment may
# contain interior dots but never ends with sentence punctuation.  A phrase
# of space-separated segments is only part of a path when another separator
# follows it; the final segment never absorbs trailing prose.  A suffix may
# anchor a spaced file name (e.g. "My pretty.pretty").
_PATH_SEG = r"[^\s/;,:()\[\]{}='\"<>!?]*[^\s/;,:()\[\]{}='\"<>!?.]"
_PATH_SPACED = _PATH_SEG + r"(?: " + _PATH_SEG + r")+"
_PATH_MIDDLE = r"(?:" + _PATH_SPACED + r"|" + _PATH_SEG + r")/"
_PATH_TAIL_ANY = r"(?:" + _PATH_MIDDLE + r")*" + _PATH_SEG + r"/?"
_PATH_TAIL_MIN2 = r"(?:" + _PATH_MIDDLE + r")+" + _PATH_SEG + r"/?"
_PATH_BOUNDARY = r"(?=$|[\s;,:()\[\]{}='\"<>!?]|\.(?!\w))"
_POSIX_ROOT_PARTS: list[str] = []
# Fixed multi-word macOS directory; the phrase is explicit and its optional
# tail only consumes path segments, so trailing diagnostics prose is never
# eaten.
_POSIX_ROOT_PARTS.append(
    re.escape("/Library/Application Support")
    + r"(?:/(?:"
    + _PATH_TAIL_ANY
    + r")?)?"
    + _PATH_BOUNDARY
)
for _name in _SHORT_SYSTEM_ROOT_NAMES:
    _POSIX_ROOT_PARTS.append(re.escape(f"/{_name}/") + _PATH_TAIL_MIN2 + _PATH_BOUNDARY)
for _name in _SYSTEM_ROOT_NAMES:
    _POSIX_ROOT_PARTS.append(re.escape(f"/{_name}/") + _PATH_TAIL_ANY + _PATH_BOUNDARY)
_POSIX_PATH_PATTERN = re.compile(r"(?<![\w.>:/])(?:" + "|".join(_POSIX_ROOT_PARTS) + r")")
# Software/library/project suffixes identify host paths regardless of parent
# root.  Text suffixes (.md/.txt) are deliberately excluded so hierarchical
# net names such as /Power/LOCAL.md are not mistaken for files.
_FILE_PATH_SUFFIXES = (
    "pretty",
    "kicad_sch",
    "kicad_sym",
    "kicad_mod",
    "kicad_pro",
    "kicad_wks",
    "kicad_pcb",
    "py",
    "pyc",
    "so",
    "dylib",
    "dll",
    "exe",
    "app",
    "json",
    "toml",
    "yaml",
    "yml",
    "sh",
    "whl",
    "zip",
    "step",
    "wrl",
    "stp",
)
_SUFFIX_ALTERNATION = "|".join(
    re.escape(suffix) for suffix in sorted(_FILE_PATH_SUFFIXES, key=len, reverse=True)
)
_PATH_FINAL_SPACED = r"(?:" + _PATH_SPACED + r"|" + _PATH_SEG + r")"
_SUFFIXED_PATH_PATTERN = re.compile(
    r"(?<![\w.>:/])/(?:"
    + _PATH_MIDDLE
    + r")*"
    + _PATH_FINAL_SPACED
    + r"\.(?:"
    + _SUFFIX_ALTERNATION
    + r")"
    + _PATH_BOUNDARY
)
_APP_PATH_PATTERN = re.compile(
    r"(?<![\w.>:/])/(?:"
    + _PATH_MIDDLE
    + r")*"
    + _PATH_FINAL_SPACED
    + r"\.app/"
    + r"(?:"
    + _PATH_MIDDLE
    + r")*(?:"
    + _PATH_SEG
    + r"/?)?"
    + _PATH_BOUNDARY
)
# Windows path grammar mirrors the POSIX intermediate-space rule; the fixed
# Program Files roots are handled explicitly (including bare forms).
_WIN_SEG = r"[^\s/\\;,:()\[\]{}='\"<>!?]*[^\s/\\;,:()\[\]{}='\"<>!?.]"
_WIN_SPACED = _WIN_SEG + r"(?: " + _WIN_SEG + r")+"
_WIN_MIDDLE = r"(?:" + _WIN_SPACED + r"|" + _WIN_SEG + r")[\\/]"
_WIN_TAIL_ANY = r"(?:" + _WIN_MIDDLE + r")*" + _WIN_SEG + r"[\\/]?"
_WINDOWS_PROGRAM_FILES_PATTERN = re.compile(
    r"(?<![\w/:])[A-Za-z]:[\\/]Program Files(?: \(x86\))?"
    + r"(?:[\\/](?:"
    + _WIN_TAIL_ANY
    + r")?)?"
    + _PATH_BOUNDARY
)
_DRIVE_PATH_PATTERN = re.compile(r"(?<![\w/:])[A-Za-z]:[\\/]" + _WIN_TAIL_ANY + _PATH_BOUNDARY)
# UNC paths only at a token start (not after ':' or '/', so http://, https://
# and file:// URLs stay intact).
_UNC_PATH_PATTERN = re.compile(r"(?<![\w.>:/])(?:\\\\|//)[^\s;,:()\[\]{}='\"<>]+")


def _collect_local_path_roots(schematic_path: str, pcb_path: str) -> tuple[str, ...]:
    """Collect literal host paths/roots that may appear in diagnostics.

    Only reads input-adjacent state: input schematic/PCB files and their
    directories, all reachable hierarchy pages, project files, home and the
    temp directory, expanded ``fp-lib-table`` library URIs (``${KIPRJMOD}`` /
    ``${KICAD*}`` with spaces allowed), and the resolved ``kicad-cli`` path,
    its directory and its ``Contents``/``.app`` bundle roots when derivable.
    Longest-first literal replacement then redacts whole paths (including
    spaced ones) before any regex runs.  Any lookup failure is ignored so
    diagnostics are still produced with missing or malformed configuration.
    """
    roots: set[str] = set()

    def add_candidate(value: object) -> None:
        if not value:
            return
        text = str(value)
        if not text or text == os.sep:
            return
        roots.add(text)
        try:
            real = os.path.realpath(text)
        except OSError:
            real = ""
        if real and real != text:
            roots.add(real)
        if os.path.isfile(text):
            parent = os.path.dirname(text)
            if parent:
                roots.add(parent)

    input_paths = [path for path in (schematic_path, pcb_path) if path]
    for path in input_paths:
        add_candidate(path)
        abs_path = os.path.abspath(path)
        add_candidate(abs_path)
        add_candidate(os.path.dirname(abs_path))
        try:
            add_candidate(os.path.dirname(os.path.realpath(abs_path)))
        except OSError:
            pass

    try:
        pages, _page_errors = netlist_parser._collect_hierarchy_pages(schematic_path)
    except Exception:
        pages = []
    for page in pages:
        page_file = page.get("file")
        if page_file:
            add_candidate(page_file)
            add_candidate(os.path.abspath(page_file))
            try:
                add_candidate(os.path.realpath(page_file))
            except OSError:
                pass

    project_files: list[str] = []
    for path in input_paths:
        try:
            project_file = find_project_file(path)
        except Exception:
            project_file = None
        if project_file:
            project_files.append(project_file)
            add_candidate(project_file)
            add_candidate(os.path.abspath(project_file))
            try:
                add_candidate(os.path.realpath(project_file))
            except OSError:
                pass
            add_candidate(os.path.dirname(os.path.abspath(project_file)))

    scopes = {
        os.path.dirname(os.path.abspath(schematic_path)),
        os.path.dirname(os.path.abspath(pcb_path)),
    }
    for project_file in project_files:
        scopes.add(os.path.dirname(os.path.abspath(project_file)))
    for scope in scopes:
        add_candidate(scope)
        try:
            add_candidate(os.path.realpath(scope))
        except OSError:
            pass

    home = os.path.expanduser("~")
    if home:
        add_candidate(home)
        try:
            add_candidate(os.path.realpath(home))
        except OSError:
            pass
    temp_dir = tempfile.gettempdir()
    if temp_dir:
        add_candidate(temp_dir)
        try:
            add_candidate(os.path.realpath(temp_dir))
        except OSError:
            pass

    env = {key: value for key, value in os.environ.items() if key.startswith("KICAD")}

    def expand_uri(raw: str, scope: str) -> str:
        value = os.path.expanduser(str(raw or "").strip())
        if not value or "${" not in value:
            return value
        local_env = dict(env)
        local_env["KIPRJMOD"] = scope

        def replace(match: re.Match[str]) -> str:
            name = match.group(1)
            return local_env.get(name, match.group(0))

        return re.sub(r"\$\{([^}]+)\}", replace, value)

    def is_absolute_path(value: str) -> bool:
        return bool(
            os.path.isabs(value)
            or value.startswith(("\\\\", "//"))
            or re.match(r"^[A-Za-z]:[\\/]", value)
        )

    for scope in scopes:
        try:
            libraries = build_effective_library_list(scope)
        except Exception:
            libraries = []
        for library in libraries:
            for key in ("uri", "raw_uri"):
                raw = str(library.get(key) or "").strip()
                if not raw:
                    continue
                expanded = expand_uri(raw, scope)
                if "${" in expanded or not is_absolute_path(expanded):
                    continue
                normalized = os.path.normpath(expanded)
                add_candidate(expanded)
                add_candidate(normalized)
                try:
                    add_candidate(os.path.realpath(normalized))
                except OSError:
                    pass
                if os.path.isfile(normalized):
                    add_candidate(os.path.dirname(normalized))

    def add_cli_candidates(cli_path: object) -> None:
        raw = str(cli_path or "").strip()
        if not raw or not is_absolute_path(raw):
            return
        variants = {raw}
        try:
            variants.add(os.path.abspath(raw))
        except OSError:
            pass
        try:
            variants.add(os.path.realpath(raw))
        except OSError:
            pass
        for variant in variants:
            add_candidate(variant)
            current = os.path.dirname(variant)
            add_candidate(current)
            for _ in range(8):
                if not current or current == os.sep:
                    break
                base = os.path.basename(current)
                lower_base = base.lower()
                if base in ("Contents", "MacOS", "Resources", "Frameworks") or lower_base.endswith(
                    ".app"
                ):
                    add_candidate(current)
                if lower_base.endswith(".app"):
                    add_candidate(os.path.join(current, "Contents"))
                    add_candidate(os.path.join(current, "Contents", "MacOS"))
                    break
                parent = os.path.dirname(current)
                if parent == current:
                    break
                current = parent

    cli_path = None
    try:
        cli_path = netlist_parser.find_kicad_cli()
    except Exception:
        cli_path = None
    add_cli_candidates(cli_path)

    return tuple(
        sorted(
            (root for root in roots if root and root != os.sep),
            key=len,
            reverse=True,
        )
    )


def _redact_local_paths(
    message: str,
    schematic_path: str,
    pcb_path: str,
    *,
    extra_roots: Iterable[str] = (),
) -> str:
    """Redact host-specific paths in a multi-page diagnostic.

    Two stages keep diagnostics free of local absolute paths without harming
    hierarchical net names, URLs, or ordinary text:

    1. Known schematic/PCB directories, their realpaths and the user's home
       directory are replaced with ``.``; all literal root/path candidates
       collected from input-adjacent state (``extra_roots`` — pages, project
       files, libraries, temp directory, CLI/bundle roots) are replaced with
       ``<path>``.  Longest candidates are replaced first so nested or spaced
       paths cannot leak fragments.
    2. Remaining tokens are redacted at a token boundary (not after a letter,
       digit, ``.``, ``:`` or ``/``) when they are:
       - a known case-sensitive POSIX root.  Explicit system roots (``/tmp``,
         ``/home``, ``/Users``, ``/Applications``, ``/snap``, ``/nix``, …)
         need one segment; short collision-prone roots (``/Library``,
         ``/lib``, ``/bin``, ``/sbin``, ``/System``, ``/opt``, ``/srv``,
         ``/data``, ``/root``) need at least two segments, so
         ``/Library/CLK`` and ``/lib/SIG`` stay net names.  Arbitrary
         space-joined phrase segments are part of a path only when a
         separator follows them (``/Users/John Doe/proj/...``,
         ``/Applications/Google Chrome.app/...``,
         ``/Library/Application Support/My Vendor/...``,
         ``/custom/My Libs/My pretty.pretty``); the final segment never
         absorbs trailing prose (``Some Text``, ``The schematic is broken``,
         ``NOTE``).  The fixed ``/Library/Application Support`` and Windows
         ``Program Files`` / ``Program Files (x86)`` roots match even bare or
         followed by sentence punctuation;
       - a path ending in the software/library/project suffix whitelist
         (``.pretty``, ``.kicad_*``, ``.py``, ``.so``, ``.app``, …;
         ``.md``/``.txt`` are excluded) with sentence punctuation ``. ! ?``
         left outside the path, or containing ``.app/`` followed by arbitrary
         segments (including ``Contents/MacOS/...``);
       - a Windows drive path (same intermediate-space rule, plus fixed
         ``Program Files`` handling including the bare root) or a UNC path at
         token start (``http://``, ``https://``, ``file://`` are not
         rewritten).

    Net names such as ``/Power/LOCAL``, ``/Amp/LOCAL``, ``/CROSS/``,
    ``/SIG``, ``/Power/LOCAL.md`` and ``/U10_A`` remain intact.
    """
    base_directories: set[str] = set()
    for path in (schematic_path, pcb_path):
        base_directories.add(os.path.dirname(os.path.abspath(path)))
        try:
            base_directories.add(os.path.dirname(os.path.realpath(path)))
        except OSError:
            pass
    home = os.path.expanduser("~")
    base_directories.add(home)
    try:
        base_directories.add(os.path.realpath(home))
    except OSError:
        pass

    replacements: dict[str, str] = {}
    for candidate in base_directories:
        if candidate and candidate != os.sep:
            replacements[candidate] = "."
    for candidate in extra_roots:
        if candidate and candidate != os.sep:
            replacements.setdefault(candidate, "<path>")

    text = message
    for candidate in sorted(replacements, key=len, reverse=True):
        text = text.replace(candidate, replacements[candidate])
    text = _WINDOWS_PROGRAM_FILES_PATTERN.sub("<path>", text)
    text = _POSIX_PATH_PATTERN.sub("<path>", text)
    text = _APP_PATH_PATTERN.sub("<path>", text)
    text = _SUFFIXED_PATH_PATTERN.sub("<path>", text)
    text = _DRIVE_PATH_PATTERN.sub("<path>", text)
    return _UNC_PATH_PATTERN.sub("<path>", text)


def _synthesize_fp_property(fp_node: list[Any], name: str, value: str) -> None:
    """Create a full KiCad-shaped hidden property for a footprint with no Value.

    A minimal board footprint may carry no ``(property "Value" ...)`` even
    after legacy ``fp_text`` normalization, so ``create_fp_property`` has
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
    association).  A footprint with no ``Value`` to clone (for example a
    minimal board footprint carrying no Value property) gets an equivalent
    full-shape node built directly.  An existing property is updated in
    place, and a value that already matches is left alone so a re-sync is
    byte-idempotent.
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
        redaction_roots = (
            _collect_local_path_roots(schematic_path, pcb_path) if hierarchical else ()
        )
        if hierarchical:
            try:
                netlist = extract_hierarchy_netlist(schematic_path)
            except Exception as exc:
                message = _redact_local_paths(
                    str(exc),
                    schematic_path,
                    pcb_path,
                    extra_roots=redaction_roots,
                )
                return _result(False, dry_run, errors=[message])
        else:
            netlist = extract_netlist(schematic_path)
        if netlist.get("error"):
            message = str(netlist["error"])
            if hierarchical:
                message = _redact_local_paths(
                    message,
                    schematic_path,
                    pcb_path,
                    extra_roots=redaction_roots,
                )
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
        placement_nets: dict[str, dict[str, str]] = {}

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
                    reason = _redact_local_paths(
                        reason,
                        schematic_path,
                        pcb_path,
                        extra_roots=redaction_roots,
                    )
                item = {"ref": ref, "footprint": footprint, "reason": reason}
                if hierarchical:
                    item.update(sheet_fields or {})
                unmatched.append(item)
                continue
            pad_numbers = _footprint_pad_numbers(mod_path, include_unnumbered=True)
            missing = sorted(
                (pad for pad in pad_numbers if pad and pad not in pad_net),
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
            # Unnumbered mechanical pads (mounting holes) stay unconnected;
            # add_footprints_to_pcb requires every pad number to be covered,
            # so plan ``"" -> ""`` only for the placement call, not in the
            # public ``added`` pads map.
            placement_nets[ref] = {
                **pad_net,
                **{pad: "" for pad in pad_numbers if not pad},
            }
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
                    "nets": placement_nets[item["ref"]],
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
                        _redact_local_paths(
                            error,
                            schematic_path,
                            pcb_path,
                            extra_roots=redaction_roots,
                        )
                        for error in errors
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
                errors = [
                    _redact_local_paths(
                        error,
                        schematic_path,
                        pcb_path,
                        extra_roots=redaction_roots,
                    )
                    for error in errors
                ]
            result["success"] = False
            result["errors"] = errors
        return result


def _find_fp(data: list[Any], reference: str) -> list[Any] | None:
    """Return the footprint node for *reference*, or ``None`` when absent."""
    try:
        return find_footprint(data, reference)
    except KeyError:
        return None
