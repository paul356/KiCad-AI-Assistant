"""Agent workflow tools: affected-net copper cleanup and board checkpoints.

Two explicit helpers support the agent-owned PCB outer loop:

* ``pcb_clear_affected_nets`` reports the nets owned by moved footprints and,
  only with an explicit ``dry_run=False``, removes just those nets'
  ``(segment ...)`` / ``(arc ...)`` / ``(via ...)`` records.  Other nets,
  footprints and all zones are left byte-identical; no replanning or routing
  is started automatically.
* ``save_pcb_checkpoint`` / ``list_pcb_checkpoints`` /
  ``restore_pcb_checkpoint`` maintain lightweight, bounded, byte-exact board
  checkpoints outside the project tree (see
  :mod:`kcaa.utils.checkpoint_manager` for the storage and retention rules).

No tool here decides which round to keep or restores automatically.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
from typing import Any

from fastmcp import Context, FastMCP
import sexpdata

from kcaa.router.length import pads_connected
from kcaa.utils import checkpoint_manager as _ckpt
from kcaa.utils.atomic_io import atomic_write_with
from kcaa.utils.board_locks import route_lock_for
from kcaa.utils.pcb_footprint_utils import get_fp_property, iter_footprint_nodes
from kcaa.utils.pcb_sexp_utils import load_pcb
from kcaa.utils.sexp_utils import balanced_close, read_token, scan_string
from kcaa.utils.sexp_utils import sym_str as _sym

log = logging.getLogger(__name__)

BOARD_LOCK_TIMEOUT_S = 3.0
_COPPER_TAGS = frozenset({"segment", "arc", "via"})


class _BoardBusyError(RuntimeError):
    """Another placement/routing operation holds the board lock."""


@contextlib.contextmanager
def _board_lock(pcb_path: str):
    lock = route_lock_for(pcb_path)
    if not lock.acquire(timeout=BOARD_LOCK_TIMEOUT_S):
        raise _BoardBusyError(
            f"Board {pcb_path!r} is busy: another operation is modifying it. "
            "Wait for that operation to finish and retry."
        )
    try:
        yield
    finally:
        lock.release()


def _error(message: str, reason: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "success": False,
        "error": message,
        "reason": reason,
        "written": False,
        "backup_path": None,
    }
    payload.update(extra)
    return payload


def _child(node: list[Any], name: str) -> list[Any] | None:
    for sub in node[1:]:
        if isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == name:
            return sub
    return None


def _net_of(node: list[Any]) -> str | None:
    net_node = _child(node, "net")
    if net_node is None:
        return None
    for value in net_node[1:]:
        if isinstance(value, str):
            name = _sym(value)
            if name:
                return name
    return None


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _xy_child(node: list[Any], name: str) -> tuple[float, float] | None:
    sub = _child(node, name)
    if sub is None or len(sub) < 3:
        return None
    x, y = _number(sub[1]), _number(sub[2])
    if x is None or y is None:
        return None
    return x, y


def _layer_of(node: list[Any]) -> str | None:
    sub = _child(node, "layer")
    if sub is None or len(sub) < 2:
        return None
    value = sub[1]
    return _sym(value) if isinstance(value, str) and _sym(value) else None


def _layers_of(node: list[Any]) -> list[str]:
    sub = _child(node, "layers")
    layers: list[str] = []
    if sub is not None:
        for value in sub[1:]:
            if isinstance(value, str):
                name = _sym(value)
                if name and name not in layers:
                    layers.append(name)
    layer = _layer_of(node)
    if layer and layer not in layers:
        layers.append(layer)
    return layers


def _coord(value: tuple[float, float] | None) -> list[float] | None:
    return None if value is None else [round(value[0], 6), round(value[1], 6)]


def _summarize_copper(node: list[Any], kind: str, net: str | None) -> dict[str, Any]:
    record: dict[str, Any] = {"kind": kind, "net": net}
    if kind == "via":
        at = _xy_child(node, "at")
        layers = _layers_of(node)
        record["at"] = _coord(at)
        record["layers"] = layers
        record["layer"] = layers[0] if len(layers) == 1 else None
        size = _child(node, "size")
        drill = _child(node, "drill")
        record["size_mm"] = _number(size[1]) if size is not None and len(size) > 1 else None
        record["drill_mm"] = _number(drill[1]) if drill is not None and len(drill) > 1 else None
    else:
        layer = _layer_of(node)
        start = _xy_child(node, "start")
        end = _xy_child(node, "end")
        record["layer"] = layer
        record["layers"] = [layer] if layer else []
        record["start"] = _coord(start)
        record["end"] = _coord(end)
        if kind == "arc":
            record["mid"] = _coord(_xy_child(node, "mid"))
        width = _child(node, "width")
        record["width_mm"] = _number(width[1]) if width is not None and len(width) > 1 else None
    return record


def _copper_layers(record: dict[str, Any]) -> list[str]:
    return [layer for layer in record.get("layers") or [] if layer]


def _copper_coords(record: dict[str, Any]) -> list[tuple[float, float]]:
    points: list[tuple[float, float]] = []
    for key in ("start", "mid", "end", "at"):
        value = record.get(key)
        if isinstance(value, list) and len(value) == 2:
            try:
                points.append((float(value[0]), float(value[1])))
            except (TypeError, ValueError):
                pass
    return points


def _root_child_spans(text: str) -> list[tuple[int, int]] | None:
    """Return exclusive ``(start, end)`` spans of the root node's children."""
    n = len(text)
    index = 0
    while index < n:
        char = text[index]
        if char == ";":
            newline = text.find("\n", index)
            index = n if newline == -1 else newline + 1
        elif char == "(":
            break
        else:
            index += 1
    if index >= n:
        return None
    root_close = balanced_close(text, index)
    if root_close is None:
        return None
    limit = root_close - 1
    spans: list[tuple[int, int]] = []
    cursor = index + 1
    while cursor < limit:
        char = text[cursor]
        if char == ";":
            newline = text.find("\n", cursor)
            cursor = limit if newline == -1 or newline >= limit else newline + 1
        elif char == '"':
            close = scan_string(text, cursor, end=limit)
            if close is None:
                return None
            cursor = close
        elif char == "(":
            close = balanced_close(text, cursor, end=limit)
            if close is None or close > limit:
                return None
            spans.append((cursor, close))
            cursor = close
        else:
            cursor += 1
    return spans


def _removal_interval(text: str, start: int, end: int) -> tuple[int, int]:
    """Return the text interval to delete for a top-level record span."""
    line_start = text.rfind("\n", 0, start) + 1
    if text[line_start:start].strip() == "":
        cursor = end
        while cursor < len(text) and text[cursor] in " \t":
            cursor += 1
        if cursor < len(text) and text[cursor] == "\r":
            cursor += 1
        if cursor < len(text) and text[cursor] == "\n":
            return line_start, cursor + 1
    return start, end


def _merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _footprint_pad_entries(fp_node: list[Any]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for sub in fp_node:
        if not (isinstance(sub, list) and len(sub) >= 2 and _sym(sub[0]) == "pad"):
            continue
        pad_num = _sym(sub[1])
        net = _net_of(sub)
        entries.append({"pad": pad_num, "net": net})
    return entries


def _all_pad_ids_by_net(data: list[Any]) -> dict[str, list[tuple[str, str]]]:
    by_net: dict[str, list[tuple[str, str]]] = {}
    for fp in iter_footprint_nodes(data):
        ref = get_fp_property(fp, "Reference")
        if not ref:
            continue
        for entry in _footprint_pad_entries(fp):
            net = entry["net"]
            if not net:
                continue
            key = (ref, str(entry["pad"]))
            bucket = by_net.setdefault(net, [])
            if key not in bucket:
                bucket.append(key)
    for ids in by_net.values():
        ids.sort()
    return by_net


def _net_connectivity(
    pcb_path: str, data: list[Any], net: str, pad_ids: list[tuple[str, str]]
) -> tuple[bool | None, list[dict[str, str]], str | None]:
    """Check pad-to-pad connectivity for one net.

    Returns ``(connected, unconnected_pads, connectivity_error)``.  When
    the shared router connectivity graph raises, ``connected`` is ``None``
    (unknown, not disconnected evidence), ``unconnected_pads`` is empty and
    ``connectivity_error`` explains the failure.
    """
    if len(pad_ids) <= 1:
        return True, [], None
    first = pad_ids[0]
    unconnected: list[dict[str, str]] = []
    for other in pad_ids[1:]:
        try:
            connected = pads_connected(pcb_path, net, first, other, data=data)
        except Exception as exc:  # noqa: BLE001 - report failure as unknown connectivity
            message = f"{type(exc).__name__}: {exc}"
            log.warning("Connectivity check failed for net %r: %s", net, message)
            return None, [], message
        if not connected:
            unconnected.append({"ref": other[0], "pad": other[1]})
    return not unconnected, unconnected, None


def _validate_refs_arg(refs: Any) -> tuple[list[str] | None, str | None]:
    if not isinstance(refs, list) or not refs:
        return None, "refs must be a non-empty list of footprint references"
    if not all(isinstance(ref, str) and ref for ref in refs):
        return None, "refs must contain non-empty strings"
    if len(set(refs)) != len(refs):
        return None, "refs must not contain duplicate references"
    return refs, None


def _board_identity(pcb_path: str) -> tuple[int, str] | None:
    digest = hashlib.sha256()
    size = 0
    try:
        with open(pcb_path, "rb") as fh:
            for chunk in iter(lambda: fh.read(256 * 1024), b""):
                size += len(chunk)
                digest.update(chunk)
    except OSError:
        return None
    return (size, digest.hexdigest())


def _analyze_board(pcb_path: str, refs: list[str]) -> tuple[dict[str, Any] | None, str | None]:
    """Read and analyze the board; returns ``(analysis, error_message)``."""
    try:
        with open(pcb_path, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        return None, f"Cannot read PCB: {exc}"
    bom = raw.startswith(b"\xef\xbb\xbf")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        return None, f"Cannot decode PCB as UTF-8: {exc}"
    try:
        data = load_pcb(pcb_path)
    except ValueError as exc:
        return None, str(exc)
    except OSError as exc:
        return None, f"Cannot read PCB: {exc}"

    footprints: dict[str, list[Any]] = {}
    for fp in iter_footprint_nodes(data):
        ref = get_fp_property(fp, "Reference")
        if ref and ref not in footprints:
            footprints[ref] = fp
    unknown = [ref for ref in refs if ref not in footprints]
    if unknown:
        return {
            "unknown_refs": unknown,
            "raw": raw,
            "text": text,
            "bom": bom,
            "data": data,
        }, None

    footprint_report: dict[str, Any] = {}
    affected: set[str] = set()
    for ref in refs:
        pad_entries = _footprint_pad_entries(footprints[ref])
        nets = sorted({entry["net"] for entry in pad_entries if entry.get("net")})
        affected.update(nets)
        footprint_report[ref] = {"pads": pad_entries, "nets": nets}

    spans = _root_child_spans(text)
    if spans is None:
        return None, "Failed to scan PCB top-level records"
    net_records: dict[str, dict[str, list[dict[str, Any]]]] = {
        net: {"segment": [], "arc": [], "via": []} for net in affected
    }
    target_spans: list[tuple[int, int]] = []
    for start, end in spans:
        keyword, _, _, _ = read_token(text, start + 1, end=end)
        if keyword not in _COPPER_TAGS:
            continue
        # The whole board was validated/upgraded by load_pcb above; parse
        # only this validated top-level copper record for its summary spans.
        try:
            child = sexpdata.loads(text[start:end])
        except Exception as exc:  # noqa: BLE001 - malformed top-level record
            return None, f"Failed to parse PCB copper record: {exc}"
        if not isinstance(child, list) or not child:
            continue
        net = _net_of(child)
        if not net or net not in affected:
            continue
        summary = _summarize_copper(child, keyword, net)
        net_records[net][keyword].append(summary)
        target_spans.append((start, end))

    all_pads = _all_pad_ids_by_net(data)
    net_reports: list[dict[str, Any]] = []
    total_segments = total_arcs = total_vias = 0
    for net in sorted(affected):
        records = net_records[net]
        segments = records["segment"]
        arcs = records["arc"]
        vias = records["via"]
        total_segments += len(segments)
        total_arcs += len(arcs)
        total_vias += len(vias)
        combined = segments + arcs + vias
        layer_counts: dict[str, int] = {}
        for record in combined:
            for layer in _copper_layers(record):
                layer_counts[layer] = layer_counts.get(layer, 0) + 1
        points = [point for record in combined for point in _copper_coords(record)]
        bounds = None
        if points:
            xs = [point[0] for point in points]
            ys = [point[1] for point in points]
            bounds = {
                "min_x": round(min(xs), 6),
                "min_y": round(min(ys), 6),
                "max_x": round(max(xs), 6),
                "max_y": round(max(ys), 6),
            }
        pad_ids = all_pads.get(net, [])
        connected, unconnected, connectivity_error = _net_connectivity(pcb_path, data, net, pad_ids)
        net_reports.append(
            {
                "net": net,
                "tracks": len(segments),
                "segments": len(segments),
                "arcs": len(arcs),
                "vias": len(vias),
                "total_objects": len(combined),
                "layers": sorted(layer_counts),
                "layer_counts": dict(sorted(layer_counts.items())),
                "bounds": bounds,
                "pad_count": len(pad_ids),
                "connected": connected,
                "unconnected_pads": unconnected,
                "connectivity_error": connectivity_error,
                "objects": combined,
            }
        )

    return {
        "raw": raw,
        "text": text,
        "bom": bom,
        "data": data,
        "footprints": footprint_report,
        "affected_nets": net_reports,
        "target_spans": target_spans,
        "total_segments": total_segments,
        "total_arcs": total_arcs,
        "total_vias": total_vias,
    }, None


def register_pcb_workflow_tools(mcp: FastMCP) -> None:
    """Register PCB workflow tools (copper cleanup and checkpoints)."""

    @mcp.tool()
    async def pcb_clear_affected_nets(
        pcb_path: str,
        refs: list[str],
        dry_run: bool = True,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Report/remove copper on nets owned by moved footprints (dry run by default).

        Read-only when ``dry_run=True`` (the default): the board bytes and
        mtime are unchanged and no ``.bak`` is created.  It lists the nets of
        the given footprints' pads and, per affected net, its segment/arc/via
        counts, layer/coordinate summary, pad count and whether the net is
        currently connected (reusing the shared router connectivity graph).
        If that check raises, ``connected`` is ``None`` and
        ``connectivity_error`` carries the failure message instead of
        reporting the net as disconnected.

        Only an explicit ``dry_run=False`` removes that net set's top-level
        ``(segment ...)``, ``(arc ...)`` and ``(via ...)`` records.  Other
        nets' copper, footprints and all zones are left byte-identical; the
        write uses the per-board single-writer lock, an external-change check,
        an atomic write and a ``.bak`` backup.  No routing/replanning is
        started automatically: call ``pcb_route_plan`` / ``pcb_route_execute``
        or ``pcb_route_points`` afterwards when ready.  When there are no
        affected nets or nothing to delete the call is a no-op (``written:
        False``, no backup).

        Args:
            pcb_path: Path to the .kicad_pcb file.
            refs: Non-empty list of moved footprint references (unique).
            dry_run: ``True`` (default) reports only; ``False`` deletes the
                affected nets' copper records.
            ctx: MCP context (unused).

        Returns:
            Dict with ``success``, ``pcb_path``, ``refs``, ``dry_run``,
            ``footprints`` (per-ref pads and nets), ``affected_nets``
            (per-net counts/layers/bounds/connectivity), ``counts``,
            ``written``, ``backup_path`` and, for writes, ``deleted_counts``
            / ``deleted_objects``.
        """
        del ctx
        validated, error = _validate_refs_arg(refs)
        if error is not None or validated is None:
            return _error(error or "Invalid refs", "invalid_argument", pcb_path=pcb_path)
        if not isinstance(pcb_path, str) or not pcb_path:
            return _error("pcb_path must be a non-empty path string", "invalid_argument")
        board_path = os.path.abspath(pcb_path)
        if not os.path.isfile(board_path):
            return _error(f"PCB not found: {pcb_path}", "pcb_not_found", pcb_path=board_path)
        if not isinstance(dry_run, bool):
            return _error("dry_run must be a boolean", "invalid_argument", pcb_path=board_path)

        try:
            with _board_lock(board_path):
                analysis, analysis_error = _analyze_board(board_path, validated)
                if analysis is None:
                    return _error(
                        analysis_error or "Cannot analyze PCB", "invalid_board", pcb_path=board_path
                    )
                if analysis.get("unknown_refs"):
                    unknown = analysis["unknown_refs"]
                    return _error(
                        f"Unknown footprint reference(s): {', '.join(unknown)}",
                        "unknown_reference",
                        pcb_path=board_path,
                        unknown_refs=unknown,
                    )

                counts = {
                    "tracks": analysis["total_segments"],
                    "segments": analysis["total_segments"],
                    "arcs": analysis["total_arcs"],
                    "vias": analysis["total_vias"],
                    "total": (
                        analysis["total_segments"] + analysis["total_arcs"] + analysis["total_vias"]
                    ),
                }
                base_payload: dict[str, Any] = {
                    "success": True,
                    "pcb_path": board_path,
                    "refs": list(validated),
                    "dry_run": dry_run,
                    "footprints": analysis["footprints"],
                    "affected_nets": analysis["affected_nets"],
                    "counts": counts,
                    "written": False,
                    "backup_path": None,
                }
                if not analysis["affected_nets"] or counts["total"] == 0:
                    base_payload["noop"] = True
                    base_payload["reason"] = (
                        "no_affected_nets" if not analysis["affected_nets"] else "nothing_to_delete"
                    )
                    return base_payload

                deleted_objects = [
                    obj for net_report in analysis["affected_nets"] for obj in net_report["objects"]
                ]
                if dry_run:
                    base_payload["noop"] = False
                    base_payload["would_delete"] = {
                        "counts": dict(counts),
                        "objects": deleted_objects,
                    }
                    return base_payload

                snapshot_identity = (
                    len(analysis["raw"]),
                    hashlib.sha256(analysis["raw"]).hexdigest(),
                )
                if _board_identity(board_path) != snapshot_identity:
                    return _error(
                        "Board changed while affected-net cleanup was reading it; "
                        "nothing written. Retry against the current board.",
                        "external_conflict",
                        pcb_path=board_path,
                    )
                intervals = [
                    _removal_interval(analysis["text"], start, end)
                    for start, end in analysis["target_spans"]
                ]
                new_text = analysis["text"]
                for start, end in sorted(
                    _merge_intervals(intervals), key=lambda interval: interval[0], reverse=True
                ):
                    new_text = new_text[:start] + new_text[end:]
                new_raw = (b"\xef\xbb\xbf" if analysis["bom"] else b"") + new_text.encode("utf-8")

                def _write(tmp_path: str) -> None:
                    with open(tmp_path, "wb") as fh:
                        fh.write(new_raw)

                try:
                    backup_path = atomic_write_with(board_path, _write, create_backup=True)
                except OSError as exc:
                    return _error(
                        f"Failed to write PCB file: {exc}",
                        "write_failed",
                        pcb_path=board_path,
                    )

                base_payload.update(
                    {
                        "written": True,
                        "noop": False,
                        "backup_path": backup_path,
                        "deleted_counts": dict(counts),
                        "deleted_objects": deleted_objects,
                    }
                )
                return base_payload
        except _BoardBusyError as exc:
            return _error(str(exc), "board_busy", pcb_path=board_path)
        except OSError as exc:
            return _error(f"PCB workflow operation failed: {exc}", "io_error", pcb_path=board_path)

    @mcp.tool()
    async def save_pcb_checkpoint(
        pcb_path: str,
        label: str | None = None,
        note: str | None = None,
        iteration: int | None = None,
        keep: int | None = None,
        storage_dir: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Save a byte-exact board checkpoint bound to the current sha256.

        One JSON checkpoint is written atomically under the user-data
        checkpoint root (``KCAA_PCB_CHECKPOINT_DIR`` or the platform user data
        directory's ``kcaa/pcb_checkpoints``; never inside the project or
        repository), in a per-board subdirectory keyed by a hash of the
        canonical board path.  Only the newest 20 checkpoints per board are
        retained by default (override with ``keep``); older ones are pruned on
        save.  The board file itself is never modified and no ``.bak`` is
        created.  No checkpoint is selected or restored automatically.

        Args:
            pcb_path: Path to the .kicad_pcb file.
            label: Optional short label (for example the round or plan id).
            note: Optional note (plan id, review summary, decision reason).
            iteration: Optional non-negative round/iteration number.
            keep: Optional retention count for this board (default 20).
            storage_dir: Optional explicit checkpoint root override.
            ctx: MCP context (unused).

        Returns:
            Dict with ``success``, ``checkpoint_id``, ``sha256``,
            ``size_bytes``, ``created_at``, ``pcb_path``, ``label``, ``note``,
            ``iteration``, ``storage_dir``, ``retained_count`` and ``keep``.
        """
        del ctx
        try:
            meta = _ckpt.save_checkpoint(
                pcb_path,
                label=label,
                note=note,
                iteration=iteration,
                keep=keep,
                storage_dir=storage_dir,
            )
        except _ckpt.CheckpointError as exc:
            return {"success": False, "error": str(exc), "reason": exc.reason}
        except (OSError, ValueError) as exc:
            return {"success": False, "error": str(exc), "reason": "error"}
        return {"success": True, **meta}

    @mcp.tool()
    async def list_pcb_checkpoints(
        pcb_path: str,
        storage_dir: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """List saved board checkpoints newest-first with id, time, label, note and hash.

        Read-only for the board: the board bytes and mtime are unchanged and
        no ``.bak`` is created.  Storage is the same bounded user-data
        checkpoint root used by ``save_pcb_checkpoint`` (overridable with
        ``KCAA_PCB_CHECKPOINT_DIR`` or ``storage_dir``).

        Args:
            pcb_path: Path to the .kicad_pcb file.
            storage_dir: Optional explicit checkpoint root override.
            ctx: MCP context (unused).

        Returns:
            Dict with ``success``, ``pcb_path``, ``checkpoints`` (list of
            metadata dicts) and ``count``.
        """
        del ctx
        try:
            entries = _ckpt.list_checkpoints(pcb_path, storage_dir=storage_dir)
        except _ckpt.CheckpointError as exc:
            return {"success": False, "error": str(exc), "reason": exc.reason}
        except (OSError, ValueError) as exc:
            return {"success": False, "error": str(exc), "reason": "error"}
        return {
            "success": True,
            "pcb_path": os.path.abspath(pcb_path),
            "checkpoints": entries,
            "count": len(entries),
        }

    @mcp.tool()
    async def restore_pcb_checkpoint(
        pcb_path: str,
        checkpoint_id: str,
        storage_dir: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Restore one saved checkpoint's exact board bytes with a pre-restore backup.

        The checkpoint id, board binding, JSON archive and content sha256 are
        validated before writing; an unknown id, invalid id, corrupted archive
        or hash mismatch returns a structured error and writes nothing.  A
        valid restore serializes on the per-board lock, keeps the current
        board state in ``<pcb_path>.bak`` (returned as ``backup_path``) and
        replaces the board atomically with the saved bytes.  Restore is always
        explicit; nothing picks a \"best\" round automatically.

        Args:
            pcb_path: Path to the .kicad_pcb file.
            checkpoint_id: The ``checkpoint_id`` from ``list_pcb_checkpoints``.
            storage_dir: Optional explicit checkpoint root override.
            ctx: MCP context (unused).

        Returns:
            Dict with ``success``, ``checkpoint_id``, ``pcb_path``, ``sha256``,
            ``size_bytes``, ``restored_at``, ``backup_path`` and recorded
            metadata.
        """
        del ctx
        try:
            result = _ckpt.restore_checkpoint(pcb_path, checkpoint_id, storage_dir=storage_dir)
        except _ckpt.CheckpointError as exc:
            return {
                "success": False,
                "error": str(exc),
                "reason": exc.reason,
                "written": False,
                "backup_path": None,
            }
        except (OSError, ValueError) as exc:
            return {
                "success": False,
                "error": str(exc),
                "reason": "error",
                "written": False,
                "backup_path": None,
            }
        return {"success": True, "written": True, **result}
