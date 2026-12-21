"""Ground-truth collection pipeline for placement evaluation (plan §2).

The module implements plan stages 0-6 for the two record states defined in
§2.1: ``author`` (as-is measurement of a ``routed-reference`` board) and
``auto-placed`` (clean working copy with author copper removed before
placement and in-repo routing).  Corpus files are read-only; every stage
runs on a temporary working copy outside the corpus root.

No absolute paths are written into records.  The corpus root is always a
caller-supplied argument, and working/corpus path prefixes are sanitized
before a record is returned.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import json
import math
import os
import platform
import shutil
import subprocess  # nosec B404 -- fixed literal git rev-parse HEAD, no user input
import tempfile
import time
from typing import Any

from kcaa.placement.analytic import apply_positions
from kcaa.placement.legality import (
    BLOCKING_RULES,
    hard_gate,
    legality_payload,
    measure_violations,
    outline_geometry,
    resolve_edge_clearance_mm,
)
from kcaa.placement.objective import (
    ObjectiveBaseline,
    ObjectiveWeights,
    net_weights_for_board,
)
from kcaa.placement.planner import plan_placement
from kcaa.placement.refinement import RefinementConfig
from kcaa.tools.pcb_placement_helpers import board_net_names
from kcaa.utils.file_utils import get_project_files
from kcaa.utils.pcb_design_rules import (
    _KICAD_DEFAULT_DESIGN_RULES,
    get_effective_design_rules_from_file,
)
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb
from kcaa.utils.project_resolution import find_project_file
from kcaa.utils.sexp_utils import sym_str as _sym

SCHEMA_VERSION = "b2-ground-truth-v1"
PIPELINE_VERSION = "b2-placement-truth-v1"

BOARD_STATES = ("author", "auto-placed", "conversion_gap")
PRODUCT_CLASSES = ("A", "B", "C", "D", "E")
EXCLUDED_CLASS = "qa"

#: Pinned DRC argument policy (plan §2.2 stage 4, §2.6).
DRC_ARGUMENTS: dict[str, Any] = {
    "severity": "all",
    "schematic_parity": False,
    "all_track_errors": True,
    "refill_zones": True,
    "persist_refill": False,
}

#: Defaults used only when the board declares no project design rules
#: (the corpus boards have no ``.kicad_pro``).  Recorded in the routing
#: options source so the fallback is never implicit.
DEFAULT_TRACK_WIDTH_MM = 0.25
DEFAULT_CLEARANCE_MM = 0.2
DEFAULT_ROUTE_TIMEOUT_S = 600.0

#: §2.5 instrumentation-boundary gaps recorded on every board.
BASE_GAPS: tuple[dict[str, str], ...] = (
    {
        "code": "filled_copper_area",
        "detail": (
            "No in-repo instrument measures filled copper area; zones record "
            "counts and per-zone fill state only."
        ),
    },
    {
        "code": "si_beyond_length_skew_delay_impedance",
        "detail": (
            "No in-repo SI simulation or field solver for insertion loss, eye "
            "diagrams or crosstalk."
        ),
    },
    {
        "code": "emc",
        "detail": "No in-repo EMC/emissions instrument.",
    },
    {
        "code": "quantitative_ir_drop_and_loop_inductance",
        "detail": (
            "No in-repo power-integrity solver; quantitative IR drop and PDN "
            "loop inductance are unavailable."
        ),
    },
    {
        "code": "thermal",
        "detail": "No in-repo thermal simulator.",
    },
    {
        "code": "assembly_test_accessibility",
        "detail": "No dedicated numeric assembly/test accessibility instrument.",
    },
)

_LEGACY_FILL_WARNING_MARKER = "legacy zone fill strategy"
_LEGACY_FILL_FAMILIES = (
    "c4puter__motherboard__",
    "freedsp__freedsp-aurora__",
    "reform__reform__reform2-",
    "johnnygox17__4ch-rf-fe__",
    "anavitechnology__anavi-flex__",
)
LEGACY_FILL_BOARD_COUNT = 8


# ---------------------------------------------------------------------------
# Corpus metadata
# ---------------------------------------------------------------------------


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_json(path: str) -> Any:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _manifest_board_map(manifest: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Index manifest board entries by the basename stored in ``stored_as``."""
    mapped: dict[str, dict[str, Any]] = {}
    for repo in manifest:
        repo_name = repo.get("repo")
        commit = repo.get("commit")
        licence = repo.get("license")
        for board in repo.get("boards", []) or []:
            stored = str(board.get("stored_as") or "").replace("\\", "/")
            name = stored.rsplit("/", 1)[-1]
            if not name:
                path = str(board.get("path") or "").replace("\\", "/")
                if not path:
                    continue
                prefix = str(repo_name or "").replace("/", "__")
                name = f"{prefix}__{path.replace('/', '__')}".strip("_")
            mapped[name] = {
                "repository": repo_name,
                "commit": commit,
                "licence": licence,
                "source_path": board.get("path"),
                "source_url": board.get("source_url"),
            }
    return mapped


def is_legacy_zone_fill_warning(conversion_entry: dict[str, Any] | None) -> bool:
    """Return whether the conversion entry carries the legacy-zone-fill warning.

    The eight §2.6 boards are exactly the conversion records whose warning
    text contains "Legacy zone fill strategy is not supported anymore"; the
    filename fallback keeps the flag stable if a synthetic metadata snapshot
    omits warning text for one of those families.
    """
    entry = conversion_entry or {}
    warnings = entry.get("warnings") or []
    for warning in warnings:
        if _LEGACY_FILL_WARNING_MARKER in str(warning).lower():
            return True
    file_name = str(entry.get("file") or "").lower()
    return bool(file_name) and any(marker in file_name for marker in _LEGACY_FILL_FAMILIES)


def load_corpus_metadata(corpus_root: str) -> dict[str, Any]:
    """Load the corpus metadata files without modifying the corpus.

    Returns a dictionary containing per-board label/tier/conversion/provenance
    maps plus content SHA-256 snapshot identifiers for the metadata files.
    Both ``manifest.json`` and, when present, ``manifest-kicad9.json`` are
    consulted because the earlier batch and converted-board names split the
    provenance across the two manifests.
    """
    root = os.path.abspath(corpus_root)
    manifest_paths = [
        os.path.join(root, name)
        for name in ("manifest.json", "manifest-kicad9.json")
        if os.path.isfile(os.path.join(root, name))
    ]
    if not manifest_paths:
        raise FileNotFoundError(f"manifest.json not found under corpus root: {corpus_root}")
    manifest_boards: dict[str, dict[str, Any]] = {}
    for path in manifest_paths:
        manifest_boards.update(_manifest_board_map(_load_json(path)))

    testset_path = os.path.join(root, "testset.json")
    labels_path = os.path.join(root, "class-labels.json")
    conversion_path = os.path.join(root, "conversion.json")
    testset_raw = _load_json(testset_path)
    accepted = testset_raw.get("accepted", []) if isinstance(testset_raw, dict) else testset_raw
    testset = {str(entry["file"]): entry for entry in accepted if "file" in entry}
    labels = {str(entry["file"]): entry for entry in _load_json(labels_path) if "file" in entry}
    conversion = {
        str(entry["file"]): entry for entry in _load_json(conversion_path) if "file" in entry
    }

    snapshot = {
        "manifest_files": [
            {"name": os.path.basename(path), "sha256": _sha256_file(path)}
            for path in manifest_paths
        ],
        "testset_sha256": _sha256_file(testset_path),
        "class_labels_sha256": _sha256_file(labels_path),
        "conversion_sha256": _sha256_file(conversion_path),
    }
    return {
        "corpus_root": root,
        "manifest_boards": manifest_boards,
        "testset": testset,
        "labels": labels,
        "conversion": conversion,
        "snapshot": snapshot,
    }


def _board_file_for_corpus(corpus_root: str, file_name: str) -> tuple[str | None, str]:
    """Return (absolute source path, corpus-relative path/status)."""
    current_rel = f"boards-current/{file_name}"
    current_abs = os.path.join(corpus_root, "boards-current", file_name)
    if os.path.isfile(current_abs):
        return current_abs, current_rel
    raw_abs = os.path.join(corpus_root, "boards", file_name)
    if os.path.isfile(raw_abs):
        return raw_abs, f"boards/{file_name}"
    return None, f"boards/{file_name}"


def _project_file_for_board(metadata: dict[str, Any], file_name: str) -> str | None:
    root = metadata["corpus_root"]
    for sub in ("boards-current", "boards"):
        board_path = os.path.join(root, sub, file_name)
        if os.path.isfile(board_path):
            project_file = find_project_file(board_path)
            if project_file is not None:
                return project_file
    return None


def corpus_identity_for_board(
    metadata: dict[str, Any],
    file_name: str,
    *,
    board_state: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build the §2.3 ``corpus_identity`` block and board-specific gaps."""
    root = metadata["corpus_root"]
    label = metadata["labels"].get(file_name, {})
    testset_entry = metadata["testset"].get(file_name, {})
    conversion_entry = metadata["conversion"].get(file_name)
    manifest_entry = metadata["manifest_boards"].get(file_name, {})
    source_abs, relative_path = _board_file_for_corpus(root, file_name)
    has_current = source_abs is not None and relative_path.startswith("boards-current/")
    warning = is_legacy_zone_fill_warning(conversion_entry)

    identity = {
        "board_file": relative_path,
        "class": label.get("class"),
        "family": label.get("family"),
        "tier": testset_entry.get("tier"),
        "sha256": _sha256_file(source_abs) if source_abs and os.path.isfile(source_abs) else None,
        "source_sha256": testset_entry.get("sha256"),
        "repository": manifest_entry.get("repository"),
        "commit": manifest_entry.get("commit"),
        "licence": manifest_entry.get("licence"),
        "conversion_status": ("upgraded" if has_current else "not_available_in_boards_current"),
        "legacy_zone_fill_warning": warning,
    }
    gaps: list[dict[str, str]] = []
    if not has_current:
        gaps.append(
            {
                "code": "missing_boards_current",
                "detail": (
                    "No boards-current/ copy (conversion gap); the board exists only in "
                    "boards/ and has no auto-placed pipeline record."
                ),
            }
        )
    if warning:
        gaps.append(
            {
                "code": "legacy_zone_fill_reverification",
                "detail": (
                    "Conversion emitted the legacy-zone-fill warning; copper-length and "
                    "DRC results require fill re-verification before calibration."
                ),
            }
        )
    if not manifest_entry:
        gaps.append(
            {
                "code": "missing_corpus_provenance",
                "detail": "No manifest entry found for this board file.",
            }
        )
    return identity, {
        "gaps": gaps,
        "has_current": has_current,
        "source_abs": source_abs,
        "project_abs": _project_file_for_board(metadata, file_name),
    }


def _project_commit() -> str | None:
    try:
        result = subprocess.run(  # nosec B603 B607 -- fixed literal git command, no user input
            ["git", "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = result.stdout.strip()
    return value or None


def _kicad_cli_version() -> str | None:
    try:
        from kcaa.utils.kicad_cli import get_kicad_version
    except Exception:  # noqa: BLE001 - record null rather than failing import
        return None
    try:
        return get_kicad_version()
    except Exception:  # noqa: BLE001
        return None


def _run_identity(
    board_state: str,
    *,
    project_commit: str | None,
    kicad_cli_version: str | None,
) -> dict[str, Any]:
    return {
        "kcaa_commit": project_commit if project_commit is not None else _project_commit(),
        "python": platform.python_version(),
        "kicad_cli": (kicad_cli_version if kicad_cli_version is not None else _kicad_cli_version()),
        "pipeline_version": PIPELINE_VERSION,
        "board_state": board_state,
    }


def _has_kicad_pro(metadata: dict[str, Any], file_name: str) -> bool:
    return _project_file_for_board(metadata, file_name) is not None


def _base_gaps() -> list[dict[str, str]]:
    return [dict(entry) for entry in BASE_GAPS]


def _project_gaps(metadata: dict[str, Any], file_name: str) -> list[dict[str, str]]:
    gaps: list[dict[str, str]] = []
    if not _has_kicad_pro(metadata, file_name):
        gaps.append(
            {
                "code": "missing_kicad_pro",
                "detail": (
                    "No .kicad_pro project file found; design rules fall back to "
                    "documented defaults and netclass data is absent."
                ),
            }
        )
        gaps.append(
            {
                "code": "inert_netclass_weighting",
                "detail": (
                    "No .kicad_pro netclasses; HPWL netclass weighting is inert "
                    "(every net uses the default weight)."
                ),
            }
        )
    return gaps


# ---------------------------------------------------------------------------
# Working copy preparation and helpers
# ---------------------------------------------------------------------------


def prepare_working_copy(
    source_pcb: str,
    work_dir: str,
    *,
    remove_author_copper: bool,
    project_source: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Copy *source_pcb* into *work_dir* and optionally strip author copper.

    The source file is never modified.  When *remove_author_copper* is true,
    top-level ``segment``, ``arc``, ``via`` and ``zone`` nodes are removed
    deterministically before the working copy is written (the same node
    classes targeted by the in-repo ``pcb_delete_tracks``, ``pcb_delete_vias``
    and ``delete_zone`` tools).  The preparation counts are returned for the
    record's metadata.
    """
    os.makedirs(work_dir, exist_ok=True)
    target = os.path.join(work_dir, "board.kicad_pcb")
    shutil.copy2(source_pcb, target)
    source_project = (
        project_source
        if project_source and os.path.isfile(project_source)
        else find_project_file(source_pcb)
    )
    copied_project: str | None = None
    if source_project:
        shutil.copy2(source_project, work_dir)
        copied_project = get_project_files(target).get("project")
    project_file_copied = bool(copied_project and os.path.isfile(copied_project))
    removed = {"segments": 0, "arcs": 0, "vias": 0, "zones": 0}
    if not remove_author_copper:
        return target, {
            "author_copper_removed": False,
            "removed": removed,
            "method": "author_as_is_preserved",
            "project_file_copied": project_file_copied,
        }

    data = load_pcb(target)
    kept: list[Any] = []
    for node in data:
        tag = _sym(node[0]) if isinstance(node, list) and node else ""
        if tag == "segment":
            removed["segments"] += 1
        elif tag == "arc":
            removed["arcs"] += 1
        elif tag == "via":
            removed["vias"] += 1
        elif tag == "zone":
            removed["zones"] += 1
        else:
            kept.append(node)
    save_pcb(target, kept)
    backup = target + ".bak"
    if os.path.exists(backup):
        os.remove(backup)
    return target, {
        "author_copper_removed": True,
        "removed": removed,
        "method": "strip_top_level_segment_arc_via_zone_before_placement",
        "project_file_copied": project_file_copied,
    }


def _json_hash(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _positions_hash(positions: dict[str, tuple[float, float]]) -> str:
    payload = {
        str(ref): [float(coords[0]), float(coords[1])] for ref, coords in sorted(positions.items())
    }
    return _json_hash(payload)


def _rotations_hash(rotations: dict[str, float]) -> str:
    payload = {str(ref): float(value) for ref, value in sorted(rotations.items())}
    return _json_hash(payload)


@contextlib.contextmanager
def _working_directory(work_root: str | None):
    """Yield a temporary working directory trusted by the kicad-cli path validator.

    The default root is the server's private temp directory
    (``<kcaa data dir>/tmp``) so headless ``kicad-cli`` accepts the working
    copy path; tests may pass an explicit *work_root*.  The directory is
    always removed on exit and never points into the corpus.
    """
    if work_root is None:
        from kcaa.utils.config import config

        temp_root = os.path.join(config.get_kcaa_data_dir(), "tmp")
        os.makedirs(temp_root, mode=0o700, exist_ok=True)
    else:
        temp_root = work_root
        os.makedirs(temp_root, exist_ok=True)
    work_dir = tempfile.mkdtemp(prefix="placement-truth-", dir=temp_root)
    try:
        yield work_dir
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _sanitize_paths(value: Any, roots: list[tuple[str, str]]) -> Any:
    if isinstance(value, str):
        text = value
        for root, label in roots:
            if root:
                text = text.replace(root, label)
        return text
    if isinstance(value, list):
        return [_sanitize_paths(item, roots) for item in value]
    if isinstance(value, dict):
        return {str(key): _sanitize_paths(item, roots) for key, item in value.items()}
    return value


# ---------------------------------------------------------------------------
# In-repo callable adapters (shared entry points only)
# ---------------------------------------------------------------------------


class _ToolCollector:
    """Minimal FastMCP stand-in that captures registered tool callables."""

    def __init__(self) -> None:
        self.tools: dict[str, Any] = {}

    def tool(self, *args: Any, **kwargs: Any):
        del args, kwargs

        def decorator(fn: Any) -> Any:
            self.tools[fn.__name__] = fn
            return fn

        return decorator


_TOOLS: dict[str, Any] | None = None


def _get_tool(name: str) -> Any:
    """Return a registered MCP tool callable without spinning up a server."""
    global _TOOLS
    if _TOOLS is None:
        collector = _ToolCollector()
        from kcaa.tools.pcb_query_tools import register_pcb_query_tools
        from kcaa.tools.pcb_routing_tools import register_pcb_routing_tools
        from kcaa.tools.pcb_zone_tools import register_pcb_zone_tools

        register_pcb_query_tools(collector)
        register_pcb_routing_tools(collector)
        register_pcb_zone_tools(collector)
        _TOOLS = collector.tools
    if name not in _TOOLS:
        raise KeyError(f"tool not registered: {name}")
    return _TOOLS[name]


async def _score_panel(
    pcb_path: str,
    *,
    baseline: dict[str, float | None] | None,
) -> dict[str, Any]:
    fn = _get_tool("score_placement")
    return await fn(
        pcb_path,
        baseline=baseline,
        include_indicators=True,
    )


async def _drc_check(pcb_path: str) -> dict[str, Any]:
    from kcaa.tools.drc_tools import run_drc_check_impl

    raw = await run_drc_check_impl(
        project_path=pcb_path,
        **DRC_ARGUMENTS,
    )
    violations = raw.get("violations") if raw.get("success") else None
    if isinstance(violations, list):
        # kicad-cli emits violations in a non-stable order between runs; sort
        # canonically so re-run comparison reflects the violation set.
        violations = sorted(
            violations,
            key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":")),
        )
    record: dict[str, Any] = {
        "callable": "run_drc_check",
        "implementation": "kcaa.tools.drc_tools.run_drc_check_impl",
        "arguments": dict(DRC_ARGUMENTS),
        "success": bool(raw.get("success")),
        "violation_count": raw.get("violation_count"),
        "error_count": raw.get("error_count"),
        "warning_count": raw.get("warning_count"),
        "exclusion_count": raw.get("exclusion_count"),
        "violations": violations,
        "refill_applied": bool(raw.get("refill_applied")),
        "board_written": bool(raw.get("board_written")),
        "kicad_version": raw.get("kicad_version"),
    }
    if not raw.get("success"):
        record["error"] = raw.get("error")
    return record


def _measure_ratsnest(pcb_path: str) -> dict[str, Any]:
    from kcaa.tools.pcb_query_tools import compute_ratsnest

    raw = compute_ratsnest(pcb_path)
    return {
        "callable": "get_ratsnest",
        "implementation": "kcaa.tools.pcb_query_tools.compute_ratsnest",
        "unconnected_count": raw.get("unconnected_count"),
        "fully_routed": raw.get("fully_routed"),
    }


def _measure_board_length(pcb_path: str, data: list[Any] | None = None) -> dict[str, Any]:
    from kcaa.tools.pcb_length_tools import compute_length_report

    raw = compute_length_report(
        pcb_path,
        "board",
        names=None,
        options={"pad_to_pad": True, "per_layer": True},
        data=data,
    )
    if not isinstance(raw, dict) or not raw.get("success"):
        error = (
            raw.get("error", "length report failed") if isinstance(raw, dict) else "image result"
        )
        return {"success": False, "error": error}
    return raw


def _measure_pairs(pcb_path: str, data: list[Any] | None = None) -> dict[str, Any]:
    from kcaa.tools.pcb_length_tools import compute_length_report, detect_board_pairs

    try:
        names = detect_board_pairs(pcb_path, data=data)
    except Exception as exc:  # noqa: BLE001 - record unavailability honestly
        return {
            "applicability": "unavailable",
            "skew_mm": None,
            "uncoupled_mm": None,
            "coupled_ratio": None,
            "pair_count": None,
            "measured_pair_count": None,
            "error": str(exc),
        }
    if not names:
        return {
            "applicability": "no_pairs",
            "skew_mm": None,
            "uncoupled_mm": None,
            "coupled_ratio": None,
            "pair_count": 0,
            "measured_pair_count": 0,
        }
    report = compute_length_report(
        pcb_path,
        "pair",
        names=names,
        options={"pad_to_pad": True},
        data=data,
    )
    if not isinstance(report, dict) or not report.get("success"):
        error = report.get("error", "pair report failed") if isinstance(report, dict) else "image"
        return {
            "applicability": "unavailable",
            "skew_mm": None,
            "uncoupled_mm": None,
            "coupled_ratio": None,
            "pair_count": None,
            "measured_pair_count": None,
            "error": error,
        }
    rows = report.get("pairs", []) or []
    measured = [
        row
        for row in rows
        if isinstance(row.get("length_p_mm"), int | float)
        and not isinstance(row.get("length_p_mm"), bool)
        and isinstance(row.get("length_n_mm"), int | float)
        and not isinstance(row.get("length_n_mm"), bool)
    ]
    if not measured:
        return {
            "applicability": "unrouted",
            "skew_mm": None,
            "uncoupled_mm": None,
            "coupled_ratio": None,
            "pair_count": len(rows),
            "measured_pair_count": 0,
        }
    skew = [
        row["skew_mm"]
        for row in measured
        if isinstance(row.get("skew_mm"), int | float) and not isinstance(row.get("skew_mm"), bool)
    ]
    uncoupled = [
        row["uncoupled_mm"]
        for row in measured
        if isinstance(row.get("uncoupled_mm"), int | float)
        and not isinstance(row.get("uncoupled_mm"), bool)
    ]
    ratio = [
        row["coupled_ratio"]
        for row in measured
        if isinstance(row.get("coupled_ratio"), int | float)
        and not isinstance(row.get("coupled_ratio"), bool)
    ]
    return {
        "applicability": "measured",
        "skew_mm": max(skew) if skew else None,
        "uncoupled_mm": max(uncoupled) if uncoupled else None,
        "coupled_ratio": min(ratio) if ratio else None,
        "pair_count": len(rows),
        "measured_pair_count": len(measured),
    }


async def _list_zones(pcb_path: str) -> dict[str, Any]:
    raw = await _get_tool("list_zones")(pcb_path, None)
    return {
        "callable": "list_zones",
        "count": raw.get("count"),
        "copper_pour_count": raw.get("copper_pour_count"),
        "keepout_count": raw.get("keepout_count"),
        "per_zone": raw.get("zones", []),
    }


async def _board_info(pcb_path: str) -> dict[str, Any]:
    raw = await _get_tool("get_board_info")(pcb_path, None)
    return {
        "callable": "get_board_info",
        "segment_count": raw.get("segment_count"),
        "via_count": raw.get("via_count"),
        "footprint_count": raw.get("footprint_count"),
        "net_count": raw.get("net_count"),
        "copper_layer_count": raw.get("copper_layer_count"),
        "generator_version": raw.get("generator_version"),
    }


def _resolve_route_options(pcb_path: str) -> tuple[dict[str, float], dict[str, Any]]:
    """Resolve routing track width / clearance from the board design rules."""
    result = get_effective_design_rules_from_file(pcb_path)
    design_rules = result.get("design_rules") if isinstance(result, dict) else None
    design_rules = design_rules if isinstance(design_rules, dict) else {}
    default_class = {}
    if isinstance(result, dict):
        for entry in result.get("net_classes", []) or []:
            if isinstance(entry, dict) and entry.get("name") == "Default":
                default_class = entry
                break

    def _positive(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        return number if math.isfinite(number) and number > 0.0 else None

    track_width = _positive(default_class.get("track_width"))
    track_source = "netclass.Default.track_width"
    if track_width is None:
        track_width = _positive(design_rules.get("min_track_width"))
        track_source = "design_rules.min_track_width"
    if track_width is None:
        track_width = DEFAULT_TRACK_WIDTH_MM
        track_source = "fallback_no_project_rules"

    clearance = _positive(default_class.get("clearance"))
    clearance_source = "netclass.Default.clearance"
    if clearance is None:
        clearance = _positive(design_rules.get("min_clearance"))
        clearance_source = "design_rules.min_clearance"
    if clearance is None:
        clearance = DEFAULT_CLEARANCE_MM
        clearance_source = "fallback_no_project_rules"

    options = {
        "track_width_mm": float(track_width),
        "clearance_mm": float(clearance),
    }
    source = {
        "track_width_mm": {"value": options["track_width_mm"], "source": track_source},
        "clearance_mm": {"value": options["clearance_mm"], "source": clearance_source},
        "kicad_default_min_track_width_mm": float(
            _KICAD_DEFAULT_DESIGN_RULES.get("min_track_width", DEFAULT_TRACK_WIDTH_MM)
        ),
    }
    return options, source


async def _run_global_route(
    pcb_path: str,
    options: dict[str, float],
    *,
    timeout_s: float | None = DEFAULT_ROUTE_TIMEOUT_S,
) -> dict[str, Any]:
    effective_timeout = DEFAULT_ROUTE_TIMEOUT_S if timeout_s is None else float(timeout_s)
    if not math.isfinite(effective_timeout) or effective_timeout <= 0.0:
        raise ValueError(f"route timeout must be a positive finite number, got {timeout_s!r}")
    route_fn = _get_tool("pcb_route_global")
    status_fn = _get_tool("get_global_route_status")
    started = await route_fn(
        pcb_path=pcb_path,
        nets=None,
        dry_run=False,
        options=options,
    )
    if "error" in started:
        return {
            "state": "failed",
            "error": started.get("error"),
            "timeout_s": effective_timeout,
            "total_overflow": None,
            "subnets_total": None,
            "subnets_done": None,
            "per_subnet": [],
        }
    job_id = started.get("job_id")
    deadline = time.monotonic() + effective_timeout
    while True:
        status = await status_fn(job_id)
        if status.get("error") and "state" not in status:
            return {
                "state": "failed",
                "error": status.get("error"),
                "timeout_s": effective_timeout,
                "total_overflow": None,
                "subnets_total": None,
                "subnets_done": None,
                "per_subnet": [],
            }
        if status.get("state") in ("done", "failed", "cancelled"):
            status["timeout_s"] = effective_timeout
            return status
        if time.monotonic() >= deadline:
            try:
                cancel_fn = _get_tool("cancel_global_route")
                await cancel_fn(job_id)
            except Exception:  # noqa: BLE001 - timeout reporting must not mask the timeout
                pass  # nosec B110 -- timeout reporting must not mask the timeout
            return {
                "state": "timeout",
                "error": f"global routing timed out after {effective_timeout:g}s",
                "timeout_s": effective_timeout,
                "total_overflow": status.get("total_overflow"),
                "subnets_total": status.get("subnets_total"),
                "subnets_done": status.get("subnets_done"),
                "per_subnet": status.get("per_subnet", []),
            }
        await asyncio.sleep(0.05)


def _routing_record(
    status: dict[str, Any],
    options: dict[str, float],
    options_source: dict[str, Any],
    *,
    timeout_s: float = DEFAULT_ROUTE_TIMEOUT_S,
) -> dict[str, Any]:
    per_subnet: list[dict[str, Any]] = []
    for entry in status.get("per_subnet", []) or []:
        if not isinstance(entry, dict):
            continue
        slim = {
            key: entry[key]
            for key in ("net", "status", "from", "to", "reason", "retries")
            if key in entry
        }
        per_subnet.append(slim)
    result = status.get("result")
    record: dict[str, Any] = {
        "callable": "pcb_route_global",
        "arguments": {
            "nets": None,
            "dry_run": False,
            "options": dict(options),
        },
        "options": dict(options),
        "options_source": options_source,
        "timeout_s": timeout_s,
        "state": status.get("state"),
        "total_overflow": status.get("total_overflow"),
        "subnets_total": status.get("subnets_total"),
        "subnets_done": status.get("subnets_done"),
        "per_subnet": per_subnet,
        "ratsnest": {
            "callable": "get_ratsnest",
            "unconnected_count": None,
            "fully_routed": None,
        },
    }
    if isinstance(result, dict):
        record["result_converged"] = result.get("converged")
    if status.get("state") in ("failed", "timeout"):
        record["error"] = status.get("error")
    return record


def _copper_record(
    length_report: dict[str, Any],
    zones: dict[str, Any],
    board_info: dict[str, Any],
    pairs: dict[str, Any],
) -> dict[str, Any]:
    if length_report.get("success"):
        totals_raw = length_report.get("totals") or {}
        nets = length_report.get("nets") or []
        via_count = sum(int(net.get("via_count", 0)) for net in nets)
        track_length = round(math.fsum(float(net.get("track_length_mm", 0.0)) for net in nets), 6)
        arc_length = round(math.fsum(float(net.get("arc_length_mm", 0.0)) for net in nets), 6)
        via_length = round(math.fsum(float(net.get("via_length_mm", 0.0)) for net in nets), 6)
        totals = {
            "length_mm": totals_raw.get("length_mm"),
            "copper_length_mm": totals_raw.get("copper_length_mm"),
            "delay_ps": totals_raw.get("delay_ps"),
            "routed_nets": totals_raw.get("routed_nets"),
            "unrouted_nets": totals_raw.get("unrouted_nets"),
        }
        per_net = nets
        error = None
    else:
        via_count = None
        track_length = None
        arc_length = None
        via_length = None
        totals = {
            "length_mm": None,
            "copper_length_mm": None,
            "delay_ps": None,
            "routed_nets": None,
            "unrouted_nets": None,
        }
        per_net = None
        error = length_report.get("error")
    copper = {
        "callables": {
            "length_report": "pcb_get_length_report",
            "length_report_scope": "board",
            "zones": "list_zones",
            "board_info": "get_board_info",
            "pairs": "pcb_get_length_report",
            "pairs_scope": "pair",
        },
        "arguments": {
            "length_report": {
                "scope": "board",
                "names": None,
                "options": {"pad_to_pad": True, "per_layer": True},
            },
            "pairs": {
                "scope": "pair",
                "options": {"pad_to_pad": True},
            },
        },
        "totals": totals,
        "per_net": per_net,
        "track_length_mm": track_length,
        "arc_length_mm": arc_length,
        "via_length_mm": via_length,
        "via_count": via_count,
        "zones": zones,
        "board_info": board_info,
        "pairs": pairs,
        "copper_area_mm2": None,
    }
    if error is not None:
        copper["error"] = error
    return copper


def _legality_record(
    data: list[Any],
    *,
    positions: dict[str, tuple[float, float]] | None,
    rotations: dict[str, float] | None,
    edge_clearance_mm: float,
    movable: list[str] | frozenset[str] | None,
) -> dict[str, Any]:
    violations = measure_violations(
        data,
        positions or {},
        edge_clearance_mm=edge_clearance_mm,
        movable=movable or (),
        rotations=rotations,
    )
    if movable is None:
        blocking = [v for v in violations if v.rule in BLOCKING_RULES]
    else:
        blocking = hard_gate(violations, movable)
    payload = legality_payload(
        violations,
        gate_passed=not blocking,
        edge_clearance_mm=edge_clearance_mm,
        outline_mode=outline_geometry(data).mode,
    )
    payload["callable"] = "measure_violations+hard_gate"
    payload["arguments"] = {
        "edge_clearance_mm": edge_clearance_mm,
        "movable": "movable_refs" if movable is not None else "all_references_blocking",
    }
    return payload


# ---------------------------------------------------------------------------
# Record skeleton and collection
# ---------------------------------------------------------------------------


def _empty_placement(appicability: str) -> dict[str, Any]:
    return {
        "callable": "plan_placement",
        "apply_callable": "apply_positions",
        "applicability": appicability,
        "config": None,
        "positions_hash": None,
        "rotations_hash": None,
        "objective_before": None,
        "objective_after": None,
        "actions_attempted": None,
        "actions_accepted": None,
        "passes_completed": None,
        "stopped_reason": None,
        "legality_before": None,
        "legality_after": None,
    }


def _empty_legality(appicability: str) -> dict[str, Any]:
    return {
        "callable": "measure_violations+hard_gate",
        "applicability": appicability,
        "gate_passed": None,
        "violation_count": None,
        "violations": None,
        "edge_clearance_mm": None,
        "outline_mode": None,
    }


def _empty_record(
    identity: dict[str, Any],
    run: dict[str, Any],
    *,
    stopped_reason: str | None,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "corpus_identity": identity,
        "run_identity": run,
        "placement": _empty_placement("not_run"),
        "panel": {
            "callable": "score_placement",
            "applicability": "not_run",
            "score_placement": None,
        },
        "legality": _empty_legality("not_run"),
        "drc": {"pre_route": None, "post_route": None},
        "routing": {
            "callable": "pcb_route_global",
            "applicability": "not_run",
            "options": None,
            "options_source": None,
            "state": None,
            "total_overflow": None,
            "subnets_total": None,
            "subnets_done": None,
            "per_subnet": None,
            "ratsnest": {
                "callable": "get_ratsnest",
                "unconnected_count": None,
                "fully_routed": None,
            },
        },
        "copper": {
            "totals": {
                "length_mm": None,
                "copper_length_mm": None,
                "delay_ps": None,
                "routed_nets": None,
                "unrouted_nets": None,
            },
            "per_net": None,
            "track_length_mm": None,
            "arc_length_mm": None,
            "via_length_mm": None,
            "via_count": None,
            "zones": {
                "count": None,
                "copper_pour_count": None,
                "keepout_count": None,
                "per_zone": None,
            },
            "board_info": {"segment_count": None, "via_count": None},
            "pairs": None,
            "arguments": None,
            "copper_area_mm2": None,
        },
        "preparation": {
            "author_copper_removed": False,
            "removed": None,
            "method": "not_run",
        },
        "gaps": [],
        "stopped_reason": stopped_reason,
        "reproducible": True,
    }


NON_REPRODUCIBLE_STOPPED_REASONS = frozenset({"time_limit", "routing_timeout"})


def _non_reproducible_reason(record: dict[str, Any]) -> str | None:
    stopped = record.get("stopped_reason")
    if stopped in NON_REPRODUCIBLE_STOPPED_REASONS:
        return stopped
    placement = record.get("placement")
    if (
        isinstance(placement, dict)
        and placement.get("stopped_reason") in NON_REPRODUCIBLE_STOPPED_REASONS
    ):
        return placement["stopped_reason"]
    return None


def is_reproducible(record: dict[str, Any]) -> bool:
    """Return False for records stopped by a wall-clock budget (refinement or routing)."""
    return _non_reproducible_reason(record) is None


def require_reproducible(record: dict[str, Any]) -> None:
    """Raise ``ValueError`` when *record* is not reproducible."""
    reason = _non_reproducible_reason(record)
    if reason is not None:
        identity = record.get("corpus_identity") or {}
        raise ValueError(
            f"non-reproducible record (stopped_reason={reason}): "
            f"{identity.get('board_file', '<unknown>')}"
        )


def _refresh_reproducible(record: dict[str, Any]) -> dict[str, Any]:
    record["reproducible"] = is_reproducible(record)
    return record


async def _collect_author(
    metadata: dict[str, Any],
    file_name: str,
    source_abs: str,
    identity: dict[str, Any],
    run: dict[str, Any],
    gaps: list[dict[str, str]],
    *,
    work_root: str | None = None,
    project_source: str | None = None,
) -> dict[str, Any]:
    record = _empty_record(identity, run, stopped_reason="author_as_is")
    record["gaps"] = gaps
    root = metadata["corpus_root"]
    with _working_directory(work_root) as work_dir:
        working_path, preparation = prepare_working_copy(
            source_abs,
            work_dir,
            remove_author_copper=False,
            project_source=project_source,
        )
        record["preparation"] = preparation
        # Stage 2 legality, stage 3 panel and stage 6 measurements on the as-is board.
        data = load_pcb(working_path)
        clearance = resolve_edge_clearance_mm(working_path, None)
        record["legality"] = _legality_record(
            data,
            positions=None,
            rotations=None,
            edge_clearance_mm=clearance,
            movable=None,
        )
        panel = await _score_panel(working_path, baseline=None)
        record["panel"] = {
            "callable": "score_placement",
            "applicability": "author_as_is",
            "arguments": {
                "baseline": None,
                "weights": None,
                "edge_clearance_mm": None,
                "include_indicators": True,
            },
            "score_placement": panel,
        }
        record["drc"] = {
            "pre_route": None,
            "post_route": await _drc_check(working_path),
        }
        ratsnest = _measure_ratsnest(working_path)
        record["routing"]["applicability"] = "not_run_author_as_is"
        record["routing"]["ratsnest"] = ratsnest
        length_report = _measure_board_length(working_path, data)
        zones = await _list_zones(working_path)
        info = await _board_info(working_path)
        pairs = _measure_pairs(working_path, data)
        record["copper"] = _copper_record(length_report, zones, info, pairs)
        record = _sanitize_paths(record, [(work_dir, "<work>"), (root, "<corpus>")])
    return _refresh_reproducible(record)


async def _collect_auto_placed(
    metadata: dict[str, Any],
    file_name: str,
    source_abs: str,
    identity: dict[str, Any],
    run: dict[str, Any],
    gaps: list[dict[str, str]],
    *,
    work_root: str | None = None,
    project_source: str | None = None,
    refinement_time_limit_s: float | None = None,
    route_timeout_s: float | None = None,
) -> dict[str, Any]:
    record = _empty_record(identity, run, stopped_reason=None)
    record["gaps"] = gaps
    root = metadata["corpus_root"]
    with _working_directory(work_root) as work_dir:
        working_path, preparation = prepare_working_copy(
            source_abs,
            work_dir,
            remove_author_copper=True,
            project_source=project_source,
        )
        record["preparation"] = preparation
        data = load_pcb(working_path)
        weights_used = ObjectiveWeights()
        net_names = board_net_names(data)
        net_weights = net_weights_for_board(working_path, net_names, weights_used)
        baseline = ObjectiveBaseline.from_board(data, net_weights)
        baseline_mapping = baseline.as_dict()
        clearance = resolve_edge_clearance_mm(working_path, None)

        config = (
            RefinementConfig(time_limit_s=refinement_time_limit_s)
            if refinement_time_limit_s is not None
            else RefinementConfig()
        )
        plan = plan_placement(
            data,
            refine=True,
            refinement=config,
            net_weights=net_weights,
            edge_clearance_mm=clearance,
        )
        refinement = plan.refinement
        if refinement is None:
            raise RuntimeError("plan_placement(refine=True) returned no refinement result")
        apply_positions(data, plan.positions, rotations=refinement.rotations)
        record["placement"] = {
            "callable": "plan_placement",
            "apply_callable": "apply_positions",
            "arguments": {
                "refine": True,
                "refinement": config.as_dict(),
                "net_weights": "resolved from board netclasses",
                "edge_clearance_mm": clearance,
            },
            "config": refinement.as_dict()["config"],
            "positions_hash": _positions_hash(plan.positions),
            "rotations_hash": _rotations_hash(refinement.rotations),
            "objective_before": refinement.objective_before,
            "objective_after": refinement.objective_after,
            "actions_attempted": refinement.actions_attempted,
            "actions_accepted": refinement.actions_accepted,
            "actions_rejected": refinement.actions_rejected,
            "accepted_moves": refinement.accepted_moves,
            "accepted_swaps": refinement.accepted_swaps,
            "accepted_rotations": refinement.accepted_rotations,
            "passes_completed": refinement.passes_completed,
            "stopped_reason": refinement.stopped_reason,
            "legality_before": refinement.legality_before,
            "legality_after": refinement.legality_after,
        }
        record["stopped_reason"] = refinement.stopped_reason

        # Stage 2: hard legality gate at the placed positions.
        legality = _legality_record(
            data,
            positions=None,
            rotations=None,
            edge_clearance_mm=clearance,
            movable=plan.movable,
        )
        record["legality"] = legality
        save_pcb(working_path, data)
        backup_path = working_path + ".bak"
        if os.path.exists(backup_path):
            os.remove(backup_path)

        # Stage 3: placement panel with baseline captured before optimisation.
        panel = await _score_panel(working_path, baseline=baseline_mapping)
        record["panel"] = {
            "callable": "score_placement",
            "applicability": "auto-placed",
            "arguments": {
                "baseline": baseline_mapping,
                "weights": None,
                "edge_clearance_mm": None,
                "include_indicators": True,
            },
            "baseline": baseline_mapping,
            "score_placement": panel,
        }

        if not legality.get("gate_passed"):
            record["stopped_reason"] = "legality_gate_failed"
            record = _sanitize_paths(record, [(work_dir, "<work>"), (root, "<corpus>")])
            return _refresh_reproducible(record)

        # Stage 4: pre-route DRC (read-only pinned arguments).
        record["drc"]["pre_route"] = await _drc_check(working_path)

        # Stage 5: in-repo global routing with resolved options.
        route_options, route_source = _resolve_route_options(working_path)
        effective_timeout = (
            DEFAULT_ROUTE_TIMEOUT_S if route_timeout_s is None else float(route_timeout_s)
        )
        route_status = await _run_global_route(
            working_path, route_options, timeout_s=effective_timeout
        )
        routing = _routing_record(
            route_status, route_options, route_source, timeout_s=effective_timeout
        )
        if route_status.get("state") != "done":
            record["routing"] = routing
            record["drc"]["post_route"] = None
            record["stopped_reason"] = (
                "routing_timeout" if route_status.get("state") == "timeout" else "routing_failed"
            )
            record = _sanitize_paths(record, [(work_dir, "<work>"), (root, "<corpus>")])
            return _refresh_reproducible(record)

        # Stage 6: completion, copper, post-route DRC, zones and board info.
        ratsnest = _measure_ratsnest(working_path)
        routing["ratsnest"] = ratsnest
        record["routing"] = routing
        post_data = load_pcb(working_path)
        record["drc"]["post_route"] = await _drc_check(working_path)
        length_report = _measure_board_length(working_path, post_data)
        zones = await _list_zones(working_path)
        info = await _board_info(working_path)
        pairs = _measure_pairs(working_path, post_data)
        record["copper"] = _copper_record(length_report, zones, info, pairs)
        record = _sanitize_paths(record, [(work_dir, "<work>"), (root, "<corpus>")])
    return _refresh_reproducible(record)


async def collect_board_record(
    corpus_root: str,
    file_name: str,
    *,
    state: str,
    metadata: dict[str, Any] | None = None,
    project_commit: str | None = None,
    kicad_cli_version: str | None = None,
    work_root: str | None = None,
    refinement_time_limit_s: float | None = None,
    route_timeout_s: float | None = None,
) -> dict[str, Any]:
    """Collect one §2.3 record for *file_name* in ``author``, ``auto-placed`` or gap state."""
    if state not in BOARD_STATES:
        raise ValueError(f"state must be one of {BOARD_STATES}, got {state!r}")
    meta = metadata if metadata is not None else load_corpus_metadata(corpus_root)
    identity, board_meta = corpus_identity_for_board(meta, file_name, board_state=state)
    gaps = _base_gaps() + board_meta["gaps"] + _project_gaps(meta, file_name)
    source_abs = board_meta["source_abs"]
    if state == "author":
        if identity.get("tier") != "routed-reference":
            raise ValueError(
                f"author state requires a routed-reference board, got tier "
                f"{identity.get('tier')!r} for {file_name}"
            )
        if identity.get("class") == EXCLUDED_CLASS:
            raise ValueError(f"qa board {file_name} is excluded from product classes")
    if not board_meta["has_current"] or source_abs is None:
        # Conversion gap: explicit gap state, never silently dropped or labelled author/auto.
        run = _run_identity(
            "conversion_gap",
            project_commit=project_commit,
            kicad_cli_version=kicad_cli_version,
        )
        record = _empty_record(identity, run, stopped_reason="conversion_gap")
        record["gaps"] = gaps
        record["placement"]["applicability"] = "not_run_conversion_gap"
        record["panel"]["applicability"] = "not_run_conversion_gap"
        record["legality"] = _empty_legality("not_run_conversion_gap")
        record["routing"]["applicability"] = "not_run_conversion_gap"
        record["preparation"] = {
            "author_copper_removed": False,
            "removed": None,
            "method": "not_run_conversion_gap",
            "project_file_copied": False,
        }
        record["corpus_snapshot"] = copy.deepcopy(meta["snapshot"])
        return _refresh_reproducible(record)
    if state == "conversion_gap":
        raise ValueError(
            f"conversion_gap state requires a missing boards-current copy: {file_name}"
        )
    run = _run_identity(
        state,
        project_commit=project_commit,
        kicad_cli_version=kicad_cli_version,
    )
    if state == "author":
        record = await _collect_author(
            meta,
            file_name,
            source_abs,
            identity,
            run,
            gaps,
            work_root=work_root,
            project_source=board_meta.get("project_abs"),
        )
    else:
        record = await _collect_auto_placed(
            meta,
            file_name,
            source_abs,
            identity,
            run,
            gaps,
            work_root=work_root,
            project_source=board_meta.get("project_abs"),
            refinement_time_limit_s=refinement_time_limit_s,
            route_timeout_s=route_timeout_s,
        )
    record["corpus_snapshot"] = copy.deepcopy(meta["snapshot"])
    return _refresh_reproducible(record)


def _board_matches(token: str, file_name: str, label: dict[str, Any]) -> bool:
    if token == file_name:
        return True
    if token == label.get("family") or token == label.get("class"):
        return True
    return token in file_name


def build_corpus_version(
    snapshot: dict[str, Any],
    board_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build the deterministic corpus version from snapshot ids and board rows.

    Rows are deduplicated by ``board_file`` and sorted, so record state and
    record order never change the version for the same corpus selection.
    """
    if not isinstance(snapshot, dict) or not snapshot:
        raise ValueError("corpus snapshot identifiers are required")
    rows_by_file: dict[str, dict[str, Any]] = {}
    for row in board_rows:
        if not isinstance(row, dict):
            continue
        board_file = str(row.get("board_file") or "")
        if not board_file:
            continue
        rows_by_file[board_file] = {
            "board_file": board_file,
            "repository": row.get("repository"),
            "commit": row.get("commit"),
            "sha256": row.get("sha256"),
            "tier": row.get("tier"),
        }
    boards = [rows_by_file[key] for key in sorted(rows_by_file)]
    version = {
        "snapshot": copy.deepcopy(snapshot),
        "boards": boards,
    }
    version["version_id"] = _json_hash({"snapshot": version["snapshot"], "boards": boards})
    return version


def _board_version_row(identity: dict[str, Any]) -> dict[str, Any]:
    return {
        "board_file": identity.get("board_file"),
        "repository": identity.get("repository"),
        "commit": identity.get("commit"),
        "sha256": identity.get("sha256"),
        "tier": identity.get("tier"),
    }


def _corpus_version(metadata: dict[str, Any], board_files: list[str]) -> dict[str, Any]:
    rows = []
    for file_name in sorted(board_files):
        identity, _ = corpus_identity_for_board(metadata, file_name)
        rows.append(_board_version_row(identity))
    return build_corpus_version(metadata["snapshot"], rows)


def corpus_version_from_records(
    records: list[dict[str, Any]],
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the shared corpus version from records and their embedded snapshot."""
    snapshots: dict[str, dict[str, Any]] = {}
    rows: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        embedded = record.get("corpus_snapshot")
        if isinstance(embedded, dict) and embedded:
            snapshots[_json_hash(embedded)] = embedded
        identity = record.get("corpus_identity") or {}
        if isinstance(identity, dict) and identity.get("board_file"):
            rows.append(_board_version_row(identity))
    if snapshot is None:
        if not snapshots:
            raise ValueError(
                "corpus snapshot identifiers are required (pass corpus_version or records "
                "carrying corpus_snapshot)"
            )
        if len(snapshots) > 1:
            raise ValueError("records carry conflicting corpus_snapshot identifiers")
        snapshot = next(iter(snapshots.values()))
    return build_corpus_version(snapshot, rows)


async def collect_corpus(
    corpus_root: str,
    *,
    classes: list[str] | tuple[str, ...] | None = None,
    boards: list[str] | tuple[str, ...] | None = None,
    states: tuple[str, ...] = ("author", "auto-placed"),
    include_qa: bool = False,
    project_commit: str | None = None,
    kicad_cli_version: str | None = None,
    work_root: str | None = None,
    refinement_time_limit_s: float | None = None,
    route_timeout_s: float | None = None,
) -> dict[str, Any]:
    """Collect records for the corpus subset selected by class/board filters.

    ``author`` records are emitted only for ``routed-reference`` product
    boards; ``auto-placed`` records are emitted for product boards with a
    ``boards-current/`` copy, plus an explicit conversion-gap record for the
    boards that lack one.  ``qa`` boards are excluded unless requested.
    """
    metadata = load_corpus_metadata(corpus_root)
    labels = metadata["labels"]
    selected_classes = set(classes) if classes else None
    selected_files: list[str] = []
    for file_name in sorted(labels):
        label = labels[file_name]
        cls = label.get("class")
        if selected_classes is not None:
            if cls not in selected_classes:
                continue
        elif cls == EXCLUDED_CLASS and not include_qa:
            continue
        if boards and not any(_board_matches(token, file_name, label) for token in boards):
            continue
        selected_files.append(file_name)

    records: list[dict[str, Any]] = []
    for file_name in selected_files:
        identity_probe, board_meta = corpus_identity_for_board(metadata, file_name)
        if not board_meta["has_current"]:
            emit_gap = "auto-placed" in states or "conversion_gap" in states
            if (
                not emit_gap
                and "author" in states
                and identity_probe.get("tier") == "routed-reference"
                and identity_probe.get("class") != EXCLUDED_CLASS
            ):
                emit_gap = True
            if emit_gap:
                records.append(
                    await collect_board_record(
                        corpus_root,
                        file_name,
                        state="conversion_gap",
                        metadata=metadata,
                        project_commit=project_commit,
                        kicad_cli_version=kicad_cli_version,
                        work_root=work_root,
                    )
                )
            continue
        if "author" in states and identity_probe.get("tier") == "routed-reference":
            if identity_probe.get("class") != EXCLUDED_CLASS:
                records.append(
                    await collect_board_record(
                        corpus_root,
                        file_name,
                        state="author",
                        metadata=metadata,
                        project_commit=project_commit,
                        kicad_cli_version=kicad_cli_version,
                        work_root=work_root,
                        refinement_time_limit_s=refinement_time_limit_s,
                        route_timeout_s=route_timeout_s,
                    )
                )
        if "auto-placed" in states:
            if identity_probe.get("class") == EXCLUDED_CLASS and not include_qa:
                continue
            records.append(
                await collect_board_record(
                    corpus_root,
                    file_name,
                    state="auto-placed",
                    metadata=metadata,
                    project_commit=project_commit,
                    kicad_cli_version=kicad_cli_version,
                    work_root=work_root,
                    refinement_time_limit_s=refinement_time_limit_s,
                    route_timeout_s=route_timeout_s,
                )
            )
    records.sort(
        key=lambda rec: (
            str((rec.get("corpus_identity") or {}).get("board_file") or ""),
            str((rec.get("run_identity") or {}).get("board_state") or ""),
        )
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "pipeline_version": PIPELINE_VERSION,
        "corpus_version": _corpus_version(metadata, selected_files),
        "records": records,
    }


# ---------------------------------------------------------------------------
# Determinism comparison
# ---------------------------------------------------------------------------

_TIMING_KEYS = frozenset(
    {
        "elapsed_s",
        "elapsed_ms",
        "duration_s",
        "duration_ms",
        "runtime_s",
        "runtime_ms",
        "wall_time_s",
        "timestamp",
        "created_at",
        "started_at",
        "finished_at",
        "time_s",
        "time_ms",
    }
)
_PATH_KEYS = frozenset(
    {
        "pcb_path",
        "project_path",
        "board_path",
        "working_path",
        "working_copy",
        "temp_dir",
        "backup_path",
        "archive_path",
        "output_path",
        "source_path",
        "stored_as",
        "pcb_file",
        "path",
    }
)


def _strip_volatile(value: Any) -> Any:
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if key in _TIMING_KEYS or key in _PATH_KEYS:
                continue
            if key.endswith("_path") or key.endswith("_elapsed") or key.endswith("_duration"):
                continue
            cleaned[key] = _strip_volatile(item)
        return cleaned
    if isinstance(value, list):
        return [_strip_volatile(item) for item in value]
    return value


def _diff_json(a: Any, b: Any, path: str, out: list[str]) -> None:
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b)):
            child = f"{path}.{key}" if path else str(key)
            if key not in a or key not in b:
                out.append(child)
            else:
                _diff_json(a[key], b[key], child, out)
        return
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append(f"{path}[length]")
            return
        for index, (left, right) in enumerate(zip(a, b)):
            _diff_json(left, right, f"{path}[{index}]", out)
        return
    if a != b:
        out.append(path or "<root>")


def compare_records(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """Compare two records after stripping timing and path fields.

    Returns ``{"identical": bool, "differing_fields": [...], "differences":
    [...]}``; a non-identical result is a determinism failure that blocks
    threshold adoption.
    """
    left = _strip_volatile(a)
    right = _strip_volatile(b)
    differing: list[str] = []
    _diff_json(left, right, "", differing)
    details = [
        {
            "field": field,
            "a": _value_at_path(left, field),
            "b": _value_at_path(right, field),
        }
        for field in differing
    ]
    return {
        "identical": not differing,
        "differing_fields": differing,
        "differences": details,
    }


def _value_at_path(value: Any, field: str) -> Any:
    if field == "<root>":
        return value
    current = value
    for part in field.split("."):
        if "[" in part and part.endswith("]"):
            key, index_text = part[:-1].split("[", 1)
            if key:
                if not isinstance(current, dict) or key not in current:
                    return None
                current = current[key]
            try:
                current = current[int(index_text)]
            except (IndexError, TypeError, ValueError):
                return None
            continue
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def verify_collection(existing_payload: Any, fresh_payload: dict[str, Any]) -> dict[str, Any]:
    """Compare an existing collection payload against a fresh re-run."""
    existing_records = (
        existing_payload.get("records", [])
        if isinstance(existing_payload, dict)
        else existing_payload
    )
    if not isinstance(existing_records, list):
        existing_records = []
    existing = {
        _record_compare_key(record): record
        for record in existing_records
        if isinstance(record, dict)
    }
    fresh = {_record_compare_key(record): record for record in fresh_payload.get("records", [])}
    all_keys = sorted(set(existing) | set(fresh))
    results: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for key in all_keys:
        left = existing.get(key)
        right = fresh.get(key)
        if left is None or right is None:
            entry = {
                "board_file": key[0],
                "board_state": key[1],
                "identical": False,
                "differing_fields": ["<missing_record>"],
            }
        else:
            comparison = compare_records(left, right)
            entry = {
                "board_file": key[0],
                "board_state": key[1],
                "identical": comparison["identical"],
                "differing_fields": comparison["differing_fields"],
            }
        results.append(entry)
        if not entry["identical"]:
            failures.append(entry)
    return {
        "identical": not failures,
        "record_count": len(all_keys),
        "compared": results,
        "determinism_failures": failures,
    }


def _record_compare_key(record: dict[str, Any]) -> tuple[str, str]:
    identity = record.get("corpus_identity") or {}
    run = record.get("run_identity") or {}
    return (
        str(identity.get("board_file") or ""),
        str(run.get("board_state") or ""),
    )
