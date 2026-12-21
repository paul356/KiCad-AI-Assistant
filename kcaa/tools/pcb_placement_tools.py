"""
PCB footprint placement tools for KiCad MCP server.

Provides tools to reposition, flip, align, distribute, and move footprints
on a .kicad_pcb board.  All mutation tools create a .kicad_pcb.bak backup
before writing.
"""

import asyncio
import contextlib
from dataclasses import dataclass, field
import logging
import threading
import time
from typing import Any
import uuid

from fastmcp import Context, FastMCP

from kcaa.placement.analytic import apply_positions
from kcaa.placement.legality import (
    hard_gate,
    legality_payload,
    measure_violations,
    outline_geometry,
    resolve_edge_clearance_mm,
)
from kcaa.placement.legalizer import PlacementLegalizationError
from kcaa.placement.objective import (
    ObjectiveBaseline,
    ObjectiveResult,
    ObjectiveWeights,
    PlacementObjective,
    net_weights_for_board,
    netclass_report_for_board,
)
from kcaa.placement.planner import PlacementPlan, plan_placement
from kcaa.tools.pcb_placement_helpers import (
    board_net_names,
    find_collisions,
    find_nearest_free_position,
)
from kcaa.tools.pcb_routing_tools import _board_identity
from kcaa.utils.board_locks import route_lock_for
from kcaa.utils.cancellation import CancelToken, RouteCancelled, check_cancel
from kcaa.utils.pcb_footprint_utils import (
    find_footprint,
    flip_fp_geometry,
    flip_fp_layers,
    get_copper_layer_stack,
    get_fp_at,
    get_fp_layer,
    set_fp_at,
)
from kcaa.utils.pcb_sexp_utils import load_pcb, save_pcb

log = logging.getLogger(__name__)


def _objective_terms(result: ObjectiveResult) -> dict[str, float | None]:
    """Return the three normalized objective components, with ``None`` preserved."""
    return {
        "hpwl": result.hpwl_term,
        "density": result.density_term,
        "decap": result.decap_term,
    }


def _objective_metrics(result: ObjectiveResult) -> dict[str, float | int | None]:
    """Return the raw objective metrics for reporting.

    ``hpwl_mm`` is the unweighted diagnostic; ``hpwl_weighted_mm`` is the
    netclass-weighted value the objective normalizes (issue #434).  They are
    equal on an all-default board.  ``peak_density``/``mean_density`` are
    courtyard area fractions (issue #433), rounded only here;
    ``peak_component_count`` is the legacy count diagnostic.
    """
    return {
        "hpwl_mm": round(result.hpwl_mm, 3),
        "hpwl_weighted_mm": round(result.hpwl_weighted_mm, 3),
        "peak_density": round(result.peak_density, 6),
        "mean_density": round(result.mean_density, 6),
        "peak_component_count": result.peak_component_count,
        "decap_proximity_mm": (
            None if result.decap_proximity_mm is None else round(result.decap_proximity_mm, 3)
        ),
    }


# ---------------------------------------------------------------------------
# Background placement jobs
# ---------------------------------------------------------------------------


@dataclass
class _PlacementJob:
    """One background analytic-placement run."""

    job_id: str
    pcb_path: str
    weights: ObjectiveWeights
    iterations: int
    dry_run: bool
    locked_refs: tuple[str, ...]
    edge_clearance_mm: float | None = None
    refine: bool = True
    cancel: CancelToken = field(default_factory=CancelToken)
    state: str = "queued"
    phase: str = "solve"
    iteration: int = 0
    cancel_requested: bool = False
    result: dict[str, Any] | None = None
    error: str | None = None
    report_error: str | None = None
    violations: list[dict[str, Any]] = field(default_factory=list)
    legality: dict[str, Any] | None = None
    created_at: float = field(default_factory=time.time)


_PLACEMENT_JOBS: dict[str, _PlacementJob] = {}
_PLACEMENT_JOBS_LOCK = threading.Lock()
_PLACEMENT_TASKS: set[Any] = set()

_PLACEMENT_JOB_LIMIT = 64
_PLACEMENT_JOB_TTL_SECONDS = 3600.0
_PLACEMENT_TERMINAL_STATES = frozenset({"done", "cancelled", "failed", "conflict"})


class _BoardConflictError(RuntimeError):
    """The board changed externally while the job held its snapshot."""


def _prune_placement_jobs(now: float | None = None) -> None:
    """Drop old terminal jobs; never evict queued/running work."""
    current_time = time.time() if now is None else now
    with _PLACEMENT_JOBS_LOCK:
        for job_id, job in list(_PLACEMENT_JOBS.items()):
            if (
                job.state in _PLACEMENT_TERMINAL_STATES
                and current_time - job.created_at > _PLACEMENT_JOB_TTL_SECONDS
            ):
                _PLACEMENT_JOBS.pop(job_id, None)
        while len(_PLACEMENT_JOBS) > _PLACEMENT_JOB_LIMIT:
            candidates = [
                (job.created_at, job_id)
                for job_id, job in _PLACEMENT_JOBS.items()
                if job.state in _PLACEMENT_TERMINAL_STATES
            ]
            if not candidates:
                break
            _, oldest = min(candidates)
            _PLACEMENT_JOBS.pop(oldest, None)


def _set_placement_state(job_id: str, **fields: Any) -> None:
    with _PLACEMENT_JOBS_LOCK:
        job = _PLACEMENT_JOBS.get(job_id)
        if job is None:
            return
        for key, value in fields.items():
            setattr(job, key, value)


def _placement_status_payload(job: _PlacementJob) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "job_id": job.job_id,
        "state": job.state,
        "phase": job.phase,
        "iteration": job.iteration,
        "iterations_total": job.iterations,
        "cancel_requested": job.cancel_requested,
        "dry_run": job.dry_run,
        "pcb_path": job.pcb_path,
        "locked_refs": list(job.locked_refs),
        "weights": job.weights.as_dict(),
        "refine": job.refine,
    }
    if job.state == "done":
        if job.result is not None:
            payload["result"] = job.result
        elif job.report_error is not None:
            payload["report_error"] = job.report_error
    if job.state in {"failed", "conflict"}:
        payload["error"] = job.error or (
            "placement job failed" if job.state == "failed" else "board changed externally"
        )
        payload["violations"] = list(job.violations)
    return payload


def _placement_payload(
    job: _PlacementJob,
    plan: PlacementPlan,
    before: ObjectiveResult,
    after: ObjectiveResult,
    backup_path: str | None,
    data: list[Any],
) -> dict[str, Any]:
    """Build the done-job result: the exact shared objective before and after."""
    improved = before.j is not None and after.j is not None and after.j < before.j
    refinement = getattr(plan, "refinement", None)
    return {
        "success": True,
        "improved": improved,
        "dry_run": job.dry_run,
        "objective_before": None if before.j is None else round(before.j, 6),
        "objective_after": None if after.j is None else round(after.j, 6),
        "terms_before": _objective_terms(before),
        "terms_after": _objective_terms(after),
        "metrics_before": _objective_metrics(before),
        "metrics_after": _objective_metrics(after),
        "netclass_hpwl": netclass_report_for_board(
            job.pcb_path, board_net_names(data), job.weights
        ),
        "effective_weight_sum": after.effective_weight_sum,
        "locked_refs": list(job.locked_refs),
        "placement": {
            "movable_count": len(plan.movable),
            "moved_count": plan.legalization.moved,
            "max_displacement_mm": round(plan.legalization.max_displacement_mm, 3),
            "iterations": plan.analytic.iterations,
            "smooth_objective_before": round(plan.analytic.smooth_objective_initial, 6),
            "smooth_objective_after": round(plan.analytic.smooth_objective, 6),
            "outside_fixed": list(plan.legalization.outside_fixed),
            "refinement": None if refinement is None else refinement.as_dict(),
        },
        "backup_path": backup_path,
        "pcb_path": job.pcb_path,
        "legality": job.legality,
    }


def _run_placement_job(job_id: str) -> None:
    """Worker-thread target: solve, legalize, and optionally write the board.

    The board is written once at the end, atomically, and only after a final
    cancellation check.  A cancelled job therefore leaves the board file
    byte-identical (and creates no backup).
    """
    with _PLACEMENT_JOBS_LOCK:
        job = _PLACEMENT_JOBS.get(job_id)
        if job is None:
            return
        board_lock = route_lock_for(job.pcb_path)
        cancel = job.cancel

    while not board_lock.acquire(blocking=False):
        if cancel.is_set():
            _set_placement_state(job_id, state="cancelled", cancel_requested=True)
            return
        time.sleep(0.005)

    try:
        with _PLACEMENT_JOBS_LOCK:
            job = _PLACEMENT_JOBS.get(job_id)
            if job is None:
                return
            if cancel.is_set():
                job.state = "cancelled"
                job.cancel_requested = True
                return
            job.state = "running"
            job.phase = "solve"

        check_cancel(cancel, "placement-start")
        expected_identity = _board_identity(job.pcb_path)
        data = load_pcb(job.pcb_path)
        if _board_identity(job.pcb_path) != expected_identity:
            raise _BoardConflictError(
                f"Board {job.pcb_path!r} changed while the placement job was reading it; "
                "nothing written. Re-dispatch the job against the current board."
            )
        net_weights = net_weights_for_board(job.pcb_path, board_net_names(data), job.weights)
        baseline = ObjectiveBaseline.from_board(data, net_weights)
        objective = PlacementObjective(job.weights, baseline, net_weights=net_weights)
        before = objective.evaluate(data)

        def _progress(completed: int) -> None:
            _set_placement_state(job_id, iteration=completed)

        clearance = resolve_edge_clearance_mm(job.pcb_path, job.edge_clearance_mm)
        plan = plan_placement(
            data,
            iterations=job.iterations,
            weights=job.weights,
            locked_refs=job.locked_refs,
            cancel=cancel,
            progress=_progress,
            net_weights=net_weights,
            refine=job.refine,
            edge_clearance_mm=clearance,
        )
        refinement = getattr(plan, "refinement", None)
        refinement_rotations = refinement.rotations if refinement is not None else None

        # Hard legality gate between the plan and the single write.  The
        # legalizer already enforces the same rules; this is the job-level
        # backstop, and it runs before ``apply_positions`` so a refused plan
        # never reaches the board tree, the writer or the backup path.
        gate_violations = measure_violations(
            data,
            plan.positions,
            edge_clearance_mm=clearance,
            movable=plan.movable,
            rotations=refinement_rotations,
        )
        blocking = hard_gate(gate_violations, plan.movable)
        # Surface the full diagnostic set (including non-blocking
        # edge_clearance findings) on the job, so ``edge_clearance_mm`` has an
        # observable effect on done results.
        _set_placement_state(
            job_id,
            legality=legality_payload(
                gate_violations,
                # Job gate semantics: only movable findings block.
                gate_passed=not blocking,
                edge_clearance_mm=clearance,
                outline_mode=outline_geometry(data).mode,
            ),
        )
        if blocking:
            details = "; ".join(
                f"{violation.reference} {violation.rule} {violation.value:.6g}"
                for violation in blocking
            )
            _set_placement_state(
                job_id,
                state="failed",
                error=f"Hard legality gate failed: {details}",
                violations=[violation.to_dict() for violation in blocking],
            )
            return

        check_cancel(cancel, "placement-legalize")
        apply_positions(data, plan.positions, rotations=refinement_rotations)
        after = objective.evaluate(data)

        _set_placement_state(job_id, phase="write")
        check_cancel(cancel, "placement-write")
        if _board_identity(job.pcb_path) != expected_identity:
            raise _BoardConflictError(
                f"Board {job.pcb_path!r} changed externally during placement; refusing "
                "to write. Re-dispatch the job against the current board."
            )
        backup_path: str | None = None
        if not job.dry_run:
            backup_path = save_pcb(job.pcb_path, data)

        # The write (or the dry-run decision) is final at this point.  Build
        # the report first, best-effort, then publish ``result``/``report_error``
        # and ``state="done"`` together so a poller can never observe a done
        # job without its report or the reason it is missing.  A reporter
        # failure still leaves the committed board ``done`` (never ``failed``).
        report_error: str | None = None
        result: dict[str, Any] | None = None
        try:
            result = _placement_payload(job, plan, before, after, backup_path, data)
        except Exception as exc:
            log.exception(
                "placement job %s committed the board but failed to build its report", job_id
            )
            report_error = str(exc)
        with _PLACEMENT_JOBS_LOCK:
            current = _PLACEMENT_JOBS.get(job_id)
            if current is None:
                return
            current.result = result
            current.report_error = report_error
            current.state = "done"
            current.phase = "done"
            current.iteration = plan.analytic.iterations
    except _BoardConflictError as exc:
        with _PLACEMENT_JOBS_LOCK:
            job = _PLACEMENT_JOBS.get(job_id)
            if job is not None:
                job.state = "conflict"
                job.error = str(exc)
    except PlacementLegalizationError as exc:
        with _PLACEMENT_JOBS_LOCK:
            job = _PLACEMENT_JOBS.get(job_id)
            if job is not None:
                job.state = "failed"
                job.error = str(exc)
                job.violations = list(exc.violations)
    except RouteCancelled:
        with _PLACEMENT_JOBS_LOCK:
            job = _PLACEMENT_JOBS.get(job_id)
            if job is not None:
                job.state = "cancelled"
                job.cancel_requested = True
    except Exception as exc:  # noqa: BLE001 - job failures are reported, not raised
        log.exception("placement job %s failed", job_id)
        with _PLACEMENT_JOBS_LOCK:
            job = _PLACEMENT_JOBS.get(job_id)
            if job is not None:
                job.state = "failed"
                job.error = str(exc)
    finally:
        board_lock.release()


async def _run_placement_job_async(job_id: str) -> None:
    """Run the blocking placement job on a worker thread."""
    try:
        await asyncio.to_thread(_run_placement_job, job_id)
    except asyncio.CancelledError:
        with _PLACEMENT_JOBS_LOCK:
            job = _PLACEMENT_JOBS.get(job_id)
            if job is not None:
                job.cancel_requested = True
                job.cancel.cancel()
        raise


#: Seconds a synchronous placement mutator waits for a busy board before
#: returning an error.  A placement job can hold the board for seconds to
#: minutes (about 8 s on the benchmark in this environment at the default
#: budget); quick concurrent edits contend for milliseconds, so a few seconds
#: keeps normal serialisation transparent without hanging the caller behind a
#: full job.
BOARD_LOCK_TIMEOUT_S: float = 3.0


class _BoardBusyError(RuntimeError):
    """Another placement operation holds the board lock."""


@contextlib.contextmanager
def _board_lock(pcb_path: str):
    """Serialize one board's read-modify-write critical section.

    The lock is the same per-board ``route_lock_for`` lock the placement job
    uses.  Ownership boundary: the tool function owns the lock; no helper
    called from inside the critical section may acquire it again
    (``threading.Lock`` is not reentrant).
    """
    lock = route_lock_for(pcb_path)
    if not lock.acquire(timeout=BOARD_LOCK_TIMEOUT_S):
        raise _BoardBusyError(
            f"Board {pcb_path!r} is busy: a placement or routing operation is "
            f"modifying it. Wait for that operation to finish and retry; if it is a "
            f"placement job, poll get_placement_job_status."
        )
    try:
        yield
    finally:
        lock.release()


def register_pcb_placement_tools(mcp: FastMCP) -> None:
    """Register PCB footprint placement tools with the MCP server."""

    @mcp.tool()
    async def set_footprint_position(
        pcb_path: str,
        items: list[dict[str, Any]],
        ctx: Context | None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Move and/or rotate footprints on the PCB board.

        PCB coordinates are mm with +X right, **+Y down**, and rotation
        is in degrees, **CCW-positive on screen** (KiCad PCB convention —
        the same CCW convention as the .kicad_sym library data; 0=right,
        90=up). This tool does NOT auto-snap; pass coordinates
        already aligned to your board grid (typical SMD work uses
        0.1 mm or 0.05 mm; through-hole often 1.27 mm / 50 mil).

        Each item in *items* is ``{"reference": ..., "x"?: ...,
        "y"?: ..., "rotation"?: ...}``; an omitted coordinate key leaves
        that value unchanged.  At least one of x/y/rotation must be
        provided per item.

        By default (``force=False``) the tool automatically adjusts the
        position when the requested coordinates would cause a courtyard
        overlap: it scans outward on a 1.27 mm grid (up to 20 mm radius)
        and places the footprint at the nearest collision-free spot.
        If no free spot is found within 20 mm, the footprint is **not**
        moved and an error is returned.
        **Do NOT set ``force=True`` as a routine workaround.** Only use
        it when overlap is genuinely intentional and unavoidable (e.g.
        edge connectors flush with the board edge, press-fit connectors,
        or fiducials deliberately placed near other features).

        All items are processed in one parse + one save (single ``.bak``),
        each with its own coordinates.  The courtyard collision guard is
        evaluated per footprint against the board state at that point in
        the batch (earlier items in this call have already been moved).
        Partial-apply: a footprint that cannot be found or placed keeps its
        own error in ``results`` while the remaining footprints are still
        applied and saved.  Empty or duplicate items are rejected up
        front, and malformed items (non-numeric coordinates) are
        rejected before anything is applied.

        Board access is serialized per file with the analytic-placement job:
        if a placement job or a routing operation holds the board, this tool waits up
        to ``BOARD_LOCK_TIMEOUT_S`` (3 s) and then returns a ``busy`` error
        naming the file.  No partial write or backup is left behind.  A manual
        edit is therefore refused during a job instead of being silently
        overwritten by the job's final write.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            items: List of per-footprint specs, e.g. ``[{"reference":
                "U1", "x": 10.0, "y": 20.0}, {"reference": "R2",
                "rotation": 45.0}]``.  Keys: ``reference`` (str,
                required, unique), ``x``/``y`` (float, mm world),
                ``rotation`` (float, degrees, CCW-positive on screen;
                any value; KiCad normalises).  Omitted coordinate keys
                leave that value unchanged; each item needs at least one
                of x/y/rotation.
            force: Override the courtyard collision guard.  **Default
                False — only set True when overlap is genuinely
                intentional** (e.g. edge connectors, fiducials).  A
                warning is added to the result when overlaps are
                detected and force is True.
            ctx: MCP context for progress reporting.

        Returns:
            dict with:

            - ``success``: True when every footprint was placed.
            - ``results``: per-footprint dicts — success entries carry the
              single-target fields (``status``: ``"placed"`` or
              ``"placed_at_adjusted_position"``; ``reference``;
              ``moved_from`` ``{x, y, rotation}``; ``placed_at``
              ``{x, y, rotation}``; ``requested_position`` when adjusted;
              ``warnings`` when ``force=True`` and overlaps exist), failed
              entries carry ``{reference, error, ...}``.
            - ``count``, ``applied_count``, ``failure_count``.
            - ``backup_path`` (None when nothing was moved), ``pcb_path``.
        """
        _ITEM_KEYS = {"reference", "x", "y", "rotation"}
        if not items:
            return {"error": "items must not be empty"}
        for item in items:
            if not isinstance(item, dict):
                return {"error": "each item must be a dict with reference and coordinates"}
            unknown = set(item) - _ITEM_KEYS
            if unknown:
                return {
                    "error": f"Unknown item fields: {sorted(unknown)}. Valid: {sorted(_ITEM_KEYS)}"
                }
            ref = item.get("reference")
            if not isinstance(ref, str) or not ref:
                return {"error": "items must not contain empty or missing references"}
            if all(item.get(key) is None for key in ("x", "y", "rotation")):
                return {"error": f"Item for '{ref}' must provide at least one of x, y, rotation"}
            for key in ("x", "y", "rotation"):
                val = item.get(key)
                if val is not None and not isinstance(val, int | float):
                    return {"error": f"Item for '{ref}' has non-numeric {key}: {val!r}"}
        refs = [item["reference"] for item in items]
        if len(set(refs)) != len(refs):
            return {"error": "items must not contain duplicate references"}

        try:
            with _board_lock(pcb_path):
                data = load_pcb(pcb_path)

                def place_one(item: dict[str, Any]) -> dict[str, Any]:
                    ref = item["reference"]
                    x = item.get("x")
                    y = item.get("y")
                    rotation = item.get("rotation")
                    try:
                        fp = find_footprint(data, ref)
                    except KeyError as exc:
                        return {"error": str(exc), "reference": ref}

                    old_x, old_y, old_rot = get_fp_at(fp)
                    new_x = old_x if x is None else float(x)
                    new_y = old_y if y is None else float(y)
                    new_rot = old_rot if rotation is None else float(rotation)
                    req_x, req_y = new_x, new_y  # save before possible auto-adjustment

                    # Collision check (footprint vs footprint only; board bounds not enforced)
                    collisions = find_collisions(data, [(ref, new_x, new_y, new_rot)])
                    adjusted_position: tuple[float, float] | None = None
                    if collisions and not force:
                        free = find_nearest_free_position(data, ref, new_x, new_y, new_rot)
                        if free is None:
                            overlapping = collisions[0]["overlapping_with"]
                            return {
                                "error": "Placement rejected: courtyard would overlap at the proposed position. Footprint was NOT moved.",
                                "reference": ref,
                                "proposed_position_overlaps": overlapping,
                                "proposed_position": {"x": new_x, "y": new_y, "rotation": new_rot},
                                "current_position": {"x": old_x, "y": old_y, "rotation": old_rot},
                                "hint": "No free spot found within 20 mm. You may need to move the interfering component first.",
                            }
                        adjusted_position = free
                        new_x, new_y = free

                    set_fp_at(fp, new_x, new_y, new_rot)

                    result: dict[str, Any] = {
                        "success": True,
                        "status": "placed",
                        "reference": ref,
                        "moved_from": {"x": old_x, "y": old_y, "rotation": old_rot},
                        "placed_at": {"x": new_x, "y": new_y, "rotation": new_rot},
                    }
                    if adjusted_position is not None:
                        result["status"] = "placed_at_adjusted_position"
                        result["requested_position"] = {"x": req_x, "y": req_y, "rotation": new_rot}
                    if collisions and force:
                        result["warnings"] = {
                            "courtyard_overlaps": collisions[0]["overlapping_with"],
                            "message": "Footprint placed successfully at the new position. Courtyard overlaps detected (force=True was used).",
                        }
                    return result

                results: list[dict[str, Any]] = []
                for item in items:
                    ref = item["reference"]
                    try:
                        results.append(place_one(item))
                    except Exception as exc:
                        log.warning("set_footprint_position: reference %r failed: %s", ref, exc)
                        results.append({"error": f"{ref}: {exc}", "reference": ref})

                applied_count = sum(1 for r in results if r.get("success"))

                backup_path: str | None = None
                if applied_count > 0:
                    try:
                        backup_path = save_pcb(pcb_path, data)
                    except OSError as exc:
                        return {
                            "error": f"Failed to write PCB file: {exc}",
                            "success": False,
                            "results": results,
                            "count": len(results),
                            "applied_count": applied_count,
                            "failure_count": len(results) - applied_count,
                            "backup_path": None,
                            "pcb_path": pcb_path,
                        }

                return {
                    "success": applied_count == len(results) and len(results) > 0,
                    "results": results,
                    "count": len(results),
                    "applied_count": applied_count,
                    "failure_count": len(results) - applied_count,
                    "backup_path": backup_path,
                    "pcb_path": pcb_path,
                }

        except _BoardBusyError as exc:
            return {"error": str(exc), "pcb_path": pcb_path}

    @mcp.tool()
    async def flip_footprint(
        pcb_path: str,
        reference: str,
        ctx: Context | None,
    ) -> dict[str, Any]:
        """Flip a footprint from the front copper layer to the back, or vice-versa.

        Toggles the primary layer (F.Cu ↔ B.Cu) and flips all child element
        layers (silkscreen, courtyard, fab, mask, paste) accordingly.

        The geometry is mirrored the same way KiCad 10 does for a
        ``FOOTPRINT::Flip``: the footprint is reflected about its own X axis,
        so its board position does not move but pad local coordinates,
        graphic shapes, text positions and the footprint/pad/text rotations
        are all updated, and text gains/loses its ``mirror`` justify token.
        Layer tokens including inner copper are mirrored across the stackup
        (``In1.Cu`` ↔ ``In2.Cu`` on a 4-layer board, or the corresponding
        renamed layers).  Flipping twice restores the component orientation;
        text angles are stored modulo 180, so a stored 270 comes back as 90
        (same orientation, different serialized value).

        A .kicad_pcb.bak backup is created before writing.

        Board access is serialized per file with the analytic-placement job:
        if a placement job or a routing operation holds the board, this tool waits up
        to ``BOARD_LOCK_TIMEOUT_S`` (3 s) and then returns a ``busy`` error
        naming the file.  No partial write or backup is left behind.  A manual
        edit is therefore refused during a job instead of being silently
        overwritten by the job's final write.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            reference: Footprint reference designator, e.g. ``"U1"``.
            ctx: MCP context for progress reporting.

        Returns:
            dict with reference, previous_layer, new_layer, backup_path.
        """
        try:
            with _board_lock(pcb_path):
                data = load_pcb(pcb_path)
                try:
                    fp = find_footprint(data, reference)
                except KeyError as exc:
                    return {"error": str(exc)}

                old_layer = get_fp_layer(fp) or "unknown"
                fp_x, fp_y, _ = get_fp_at(fp)
                copper_stack = get_copper_layer_stack(data)
                # Mirror the geometry first (this also rewrites the footprint's own
                # rotation to (180 - rot) % 360), then move every layer token — inner
                # copper layers mirror across the stackup when the board declares them.
                flip_fp_geometry(fp)
                flip_fp_layers(fp, len(copper_stack) or None, copper_stack or None)
                new_layer = get_fp_layer(fp) or "unknown"
                _, _, new_rot = get_fp_at(fp)

                # Collision check: the flipped footprint now lives on the destination
                # layer with its mirrored geometry and new rotation, so only same-side
                # footprints can conflict — and the bbox must be computed from the
                # flipped node, not the pre-flip shape.
                collisions = find_collisions(
                    data,
                    [(reference, fp_x, fp_y, new_rot)],
                    layer=new_layer,
                )
                if collisions:
                    overlapping = collisions[0]["overlapping_with"]
                    return {
                        "error": (
                            f"Collision detected: flipping '{reference}' to {new_layer} would "
                            "overlap existing footprint(s) on that layer."
                        ),
                        "overlapping_with": overlapping,
                    }

                try:
                    backup_path = save_pcb(pcb_path, data)
                except OSError as exc:
                    return {"error": f"Failed to write PCB file: {exc}"}

                return {
                    "reference": reference,
                    "previous_layer": old_layer,
                    "new_layer": new_layer,
                    "backup_path": backup_path,
                    "pcb_path": pcb_path,
                }

        except _BoardBusyError as exc:
            return {"error": str(exc), "pcb_path": pcb_path}

    @mcp.tool()
    async def align_footprints(
        pcb_path: str,
        references: list[str],
        axis: str,
        coordinate: float | None,
        ctx: Context | None,
    ) -> dict[str, Any]:
        """Align a list of footprints to the same X or Y coordinate.

        Sets all listed footprints to the same ``x`` (if ``axis="x"``) or
        the same ``y`` (if ``axis="y"``).  The target coordinate may be
        specified explicitly, or omitted (``None``) to use the mean of the
        current positions.

        PCB coordinates: mm, +X right, **+Y down**.
        A .kicad_pcb.bak backup is created before writing.

        Board access is serialized per file with the analytic-placement job:
        if a placement job or a routing operation holds the board, this tool waits up
        to ``BOARD_LOCK_TIMEOUT_S`` (3 s) and then returns a ``busy`` error
        naming the file.  No partial write or backup is left behind.  A manual
        edit is therefore refused during a job instead of being silently
        overwritten by the job's final write.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            references: List of reference designators to align,
                e.g. ``["C1", "C2", "C3"]``.
            axis: ``"x"`` to align horizontally (same X) or ``"y"`` to
                align vertically (same Y).
            coordinate: Target coordinate in mm.  Pass ``null`` to use the
                mean of the current footprint positions along the chosen axis.
            ctx: MCP context (unused).

        Returns:
            dict with aligned (list of {reference, old_x, old_y, new_x,
            new_y}), target_coordinate, backup_path, pcb_path, and any
            not_found references.
        """
        if axis not in ("x", "y"):
            return {"error": "axis must be 'x' or 'y'."}
        if not references:
            return {"error": "references list must not be empty."}

        try:
            with _board_lock(pcb_path):
                data = load_pcb(pcb_path)

                fps = {}
                not_found = []
                for ref in references:
                    try:
                        fps[ref] = find_footprint(data, ref)
                    except KeyError:
                        not_found.append(ref)

                if not fps:
                    return {
                        "error": "None of the specified footprints were found.",
                        "not_found": not_found,
                    }

                positions = {ref: get_fp_at(fp) for ref, fp in fps.items()}

                if coordinate is None:
                    if axis == "x":
                        target = sum(p[0] for p in positions.values()) / len(positions)
                    else:
                        target = sum(p[1] for p in positions.values()) / len(positions)
                else:
                    target = float(coordinate)

                aligned = []
                proposals = []
                for ref, fp in fps.items():
                    ox, oy, rot = positions[ref]
                    nx = target if axis == "x" else ox
                    ny = target if axis == "y" else oy
                    proposals.append((ref, nx, ny, rot))
                    aligned.append(
                        {"reference": ref, "old_x": ox, "old_y": oy, "new_x": nx, "new_y": ny}
                    )

                collisions = find_collisions(data, proposals)
                if collisions:
                    details = [
                        {"ref": c["ref"], "overlapping_with": c["overlapping_with"]}
                        for c in collisions
                    ]
                    return {
                        "error": "Collision detected: one or more footprints would overlap after alignment.",
                        "collisions": details,
                    }

                for ref, nx, ny, rot in proposals:
                    set_fp_at(fps[ref], nx, ny, rot)

                try:
                    backup_path = save_pcb(pcb_path, data)
                except OSError as exc:
                    return {"error": f"Failed to write PCB file: {exc}"}

                return {
                    "aligned": aligned,
                    "target_coordinate": round(target, 4),
                    "axis": axis,
                    "not_found": not_found,
                    "backup_path": backup_path,
                    "pcb_path": pcb_path,
                }

        except _BoardBusyError as exc:
            return {"error": str(exc), "pcb_path": pcb_path}

    @mcp.tool()
    async def distribute_footprints(
        pcb_path: str,
        references: list[str],
        axis: str,
        ctx: Context | None,
    ) -> dict[str, Any]:
        """Evenly space footprints along the X or Y axis.

        Keeps the two outermost footprint positions fixed and redistributes
        the intermediate ones at equal intervals.  At least three
        footprints are needed; two footprints are returned unchanged.

        Footprints are sorted by their current position along the chosen
        axis before spacing.

        PCB coordinates: mm, +X right, **+Y down**.
        A .kicad_pcb.bak backup is created before writing.

        Board access is serialized per file with the analytic-placement job:
        if a placement job or a routing operation holds the board, this tool waits up
        to ``BOARD_LOCK_TIMEOUT_S`` (3 s) and then returns a ``busy`` error
        naming the file.  No partial write or backup is left behind.
        """
        if axis not in ("x", "y"):
            return {"error": "axis must be 'x' or 'y'."}
        if len(references) < 2:
            return {"error": "At least 2 references are required."}

        try:
            with _board_lock(pcb_path):
                data = load_pcb(pcb_path)

                fps = {}
                not_found = []
                for ref in references:
                    try:
                        fps[ref] = find_footprint(data, ref)
                    except KeyError:
                        not_found.append(ref)

                if len(fps) < 2:
                    return {"error": "Fewer than 2 footprints found.", "not_found": not_found}

                positions = {ref: get_fp_at(fp) for ref, fp in fps.items()}

                key_idx = 0 if axis == "x" else 1
                sorted_refs = sorted(fps.keys(), key=lambda r: positions[r][key_idx])

                first_pos = positions[sorted_refs[0]][key_idx]
                last_pos = positions[sorted_refs[-1]][key_idx]
                n = len(sorted_refs)
                spacing = (last_pos - first_pos) / (n - 1) if n > 1 else 0.0

                distributed = []
                proposals = []
                for i, ref in enumerate(sorted_refs):
                    ox, oy, rot = positions[ref]
                    target_coord = first_pos + i * spacing
                    nx = target_coord if axis == "x" else ox
                    ny = target_coord if axis == "y" else oy
                    proposals.append((ref, nx, ny, rot))
                    distributed.append(
                        {"reference": ref, "old_x": ox, "old_y": oy, "new_x": nx, "new_y": ny}
                    )

                collisions = find_collisions(data, proposals)
                if collisions:
                    details = [
                        {"ref": c["ref"], "overlapping_with": c["overlapping_with"]}
                        for c in collisions
                    ]
                    return {
                        "error": "Collision detected: one or more footprints would overlap after distribution.",
                        "collisions": details,
                    }

                proposed = {ref: (nx, ny) for ref, nx, ny, _rot in proposals}
                clearance = resolve_edge_clearance_mm(pcb_path, None)
                violations = measure_violations(
                    data,
                    proposed,
                    edge_clearance_mm=clearance,
                    movable=set(proposed),
                )
                blocking = hard_gate(violations, set(proposed))
                if blocking:
                    details = "; ".join(
                        f"{violation.reference} {violation.rule} {violation.value:.6g}"
                        for violation in blocking
                    )
                    return {
                        "error": f"Hard legality gate failed: {details}",
                        "violations": [violation.to_dict() for violation in blocking],
                    }

                for ref, nx, ny, rot in proposals:
                    set_fp_at(fps[ref], nx, ny, rot)

                try:
                    backup_path = save_pcb(pcb_path, data)
                except OSError as exc:
                    return {"error": f"Failed to write PCB file: {exc}"}

                return {
                    "distributed": distributed,
                    "axis": axis,
                    "spacing_mm": round(spacing, 4),
                    "not_found": not_found,
                    "backup_path": backup_path,
                    "pcb_path": pcb_path,
                }

        except _BoardBusyError as exc:
            return {"error": str(exc), "pcb_path": pcb_path}

    @mcp.tool()
    async def move_footprints_by_delta(
        pcb_path: str,
        references: list[str],
        dx: float,
        dy: float,
        ctx: Context | None,
    ) -> dict[str, Any]:
        """Move a group of footprints by the same (dx, dy) offset.

        Board access is serialized per file with the analytic-placement job:
        if a placement job or a routing operation holds the board, this tool waits up
        to ``BOARD_LOCK_TIMEOUT_S`` (3 s) and then returns a ``busy`` error
        naming the file.  No partial write or backup is left behind.
        """
        if dx == 0 and dy == 0:
            return {"error": "dx and dy are both zero — nothing to do."}
        if not references:
            return {"error": "references list must not be empty."}

        try:
            with _board_lock(pcb_path):
                data = load_pcb(pcb_path)

                fps = {}
                not_found = []
                for ref in references:
                    try:
                        fps[ref] = find_footprint(data, ref)
                    except KeyError:
                        not_found.append(ref)

                if not fps:
                    return {
                        "error": "None of the specified footprints were found.",
                        "not_found": not_found,
                    }

                moved = []
                proposals = []
                for ref, fp in fps.items():
                    ox, oy, rot = get_fp_at(fp)
                    nx, ny = ox + dx, oy + dy
                    proposals.append((ref, nx, ny, rot))
                    moved.append(
                        {"reference": ref, "old_x": ox, "old_y": oy, "new_x": nx, "new_y": ny}
                    )

                collisions = find_collisions(data, proposals, check_within_group=False)
                if collisions:
                    details = [
                        {"ref": c["ref"], "overlapping_with": c["overlapping_with"]}
                        for c in collisions
                    ]
                    return {
                        "error": "Collision detected: one or more footprints would overlap after the move.",
                        "collisions": details,
                    }

                for ref, nx, ny, rot in proposals:
                    set_fp_at(fps[ref], nx, ny, rot)

                try:
                    backup_path = save_pcb(pcb_path, data)
                except OSError as exc:
                    return {"error": f"Failed to write PCB file: {exc}"}

                return {
                    "moved": moved,
                    "dx": dx,
                    "dy": dy,
                    "not_found": not_found,
                    "backup_path": backup_path,
                    "pcb_path": pcb_path,
                }

        except _BoardBusyError as exc:
            return {"error": str(exc), "pcb_path": pcb_path}

    @mcp.tool()
    async def start_placement_job(
        pcb_path: str,
        weights: dict[str, float | None] | None = None,
        iterations: int = 100,
        locked_refs: list[str] | None = None,
        dry_run: bool = False,
        *,
        edge_clearance_mm: float | None = None,
        refine: bool = True,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Start a background analytic-placement job and return immediately.

        Dispatch validates the arguments, registers the job and returns its
        ``job_id`` in well under a second; the solve, legalization and write
        run on a worker thread.  Poll ``get_placement_job_status`` and stop a
        run with ``cancel_placement_job``.  Cancelling before the single
        atomic write leaves the board file byte-identical and creates no
        backup; ``dry_run`` never writes, so the board's mtime is unchanged.

        The job runs a global analytic placement (ePlace-family: log-sum-exp
        wirelength plus an electrostatic density potential solved on a grid)
        followed by a deterministic legalizer that places footprints on a
        1.27 mm lattice anchored at each snapped target (a board-edge clamp can
        leave a position off the global grid), removes same-side courtyard
        overlaps, keeps every placed courtyard inside the true Edge.Cuts
        outline (the AABB for rectangular or open outlines; for a panel, the
        router's max-area face) and out of keepout zones and internal
        openings.

        After legalization the job runs a deterministic discrete refinement
        (:mod:`kcaa.placement.refinement`, enabled by default; pass
        ``refine=False`` to skip it).  Each pass tries three neighborhoods in
        a fixed order: single-footprint moves along the 1.27 mm grid (step
        2.54 mm on the first pass, 1.27 mm on later passes), pairwise anchor
        swaps and 90-degree rotations (``+90`` then ``+270``).  A candidate
        is accepted only when the shared objective strictly improves with
        tolerance, ``J_new <= J_old - 1e-9``, and the shared hard legality
        gate reports no blocking violation for any movable reference.  The
        default limits are ``max_passes=4``, ``max_actions=120`` candidate
        evaluations and a 15 s wall-clock limit.  Tier-1 anchors (connectors,
        mounting holes, test points, antennas) and locked footprints never
        move or rotate.  The search is fully deterministic (sorted references,
        fixed move/swap/rotation order, no randomness).  Its report is under
        ``result["placement"]["refinement"]`` and carries
        ``objective_before``/``objective_after``, ``legality_before``/
        ``legality_after``, ``actions_attempted``/``actions_accepted``/
        ``actions_rejected``, ``accepted_moves``/``accepted_swaps``/
        ``accepted_rotations``, ``passes_completed``, ``stopped_reason`` and
        ``config``.  The before/after J and legality measures use the same
        caliber as ``score_placement`` and the job report above, so they are
        directly comparable.

        A hard legality gate runs again on the planned positions before the
        board tree is modified.  If it reports any blocking violation
        (courtyard overlap, outline, keepout or opening) for a movable
        footprint, the job ends ``failed`` with a structured ``violations``
        list: nothing is applied, nothing is written, no ``.bak`` is created,
        and there is no force/override switch.  The ``edge_clearance``
        finding is diagnostic only and never blocks.

        The score reported before and after is the shared placement objective
        from :mod:`kcaa.placement.objective` — the same implementation
        ``score_placement`` reports::

            J = w_hpwl * HPWL_weighted / HPWL_0
              + w_density * peak_density / peak_0
              + w_decap * decap_proximity / decap_0

        ``HPWL_weighted`` is the netclass-weighted wirelength (issue #434:
        power/ground 2.0, high-speed 3.0, differential 2.0, default 1.0, with
        confirmed pairs equalized to the lexicographically smaller net name).
        The baseline ``HPWL_0`` is captured with the same mapping, so a
        report's ``result["netclass_hpwl"]`` explains both.  On an all-default
        board the weighted and unweighted values are identical.

        ``peak_density`` and the reported ``mean_density`` are courtyard
        **area fractions** on the fixed 5 mm reporting grid (issue #433, not
        component counts); ``peak_component_count`` keeps the legacy count
        diagnostic.  ``metrics_before``/``metrics_after`` carry all metrics,
        including the unweighted ``hpwl_mm`` diagnostic and the weighted
        ``hpwl_weighted_mm`` used by ``J``.
        The reference values are captured from the board as it is *before* the
        job, so ``objective_before`` is the baseline (the sum of the
        contributing weights) and ``objective_after`` is measured against it.
        A term whose metric or baseline is unavailable is omitted and is
        reported as ``null``, never as ``0.0``.  If no term contributes at all,
        ``objective_before`` and ``objective_after`` are ``null`` and
        ``improved`` is false; the objective is undefined, not zero.

        The job fingerprints the board when it reads it and re-checks that
        fingerprint immediately before its single write (the routing job's
        board-identity rule).  If any other writer changed the file in the
        meantime — including the write sites that do not take the placement
        lock — the job does not write: it ends ``conflict`` with an error
        naming the file, leaves the board untouched and creates no backup.
        Re-dispatch the job against the current board.

        What moves:

        - Tier 3/4 footprints (passives, crystals) are optimized.  Relays
          (`RLY`/`K`) classify as tier 2 and stay pinned.
        - Tier 1/2 (connectors, mounting holes, ICs, transistors, regulators)
          are held fixed, matching ``suggest_placement_order``'s tiers.
        - Footprints carrying the KiCad ``locked`` flag or named in
          *locked_refs* never move (position and rotation are untouched).
        - Footprints without courtyard geometry are held fixed.

        The optimizer minimizes a smooth surrogate; the exact objective is what
        is reported and compared.  J is expected to decrease, but the job does
        not refuse a result that does not improve.

        Args:
            pcb_path: Absolute path to the .kicad_pcb file.
            weights: Optional objective weights keyed ``hpwl``/``density``/
                ``decap``, plus optional per-category per-net HPWL overrides
                ``netclass_power``/``netclass_high_speed``/
                ``netclass_differential``/``netclass_default``.  Term defaults
                are 1.0/0.3/0.2; omitted ``netclass_*`` keys keep the
                convention 2.0/3.0/2.0/1.0, and a null value for a
                ``netclass_*`` key means "no override" (same as omitting it).
                Null for a term key is rejected.  Negative or all-zero term
                weights are rejected.  ``density``, ``decap`` and the per-net
                weights shape the analytic surrogate.
            iterations: Nesterov iteration budget (1-500); 100 by default.
            locked_refs: References to pin in addition to the KiCad flag.  They
                still contribute to the objective but are not variables.  An
                unknown reference fails the job, matching the named-reference
                errors of the other placement tools.
            dry_run: Compute and report the plan without writing the board.
                Default False writes the new positions and creates a ``.bak``.
            edge_clearance_mm: Optional tier-1 anchor-to-board-edge diagnostic
                limit in mm.  Must be a non-negative finite number when given
                (``bool`` is rejected) and is returned as an ``error``
                otherwise.  ``None`` reads the board's project
                ``min_copper_edge_clearance`` (KiCad default 0.5 mm).  This
                value never blocks a placement.
            refine: Run the deterministic discrete refinement stage after
                legalization.  Default True; set False for the legalized-only
                plan.
            ctx: MCP context (unused).

        Returns:
            dict with ``job_id``, ``state``, ``phase``, ``iterations_total``,
            ``dry_run``, ``pcb_path``, ``locked_refs`` and ``weights``.  The
            done job's result (under ``result`` in
            ``get_placement_job_status``) carries ``objective_before``/
            ``objective_after``, both normalized term sets, metrics (including
            ``hpwl_weighted_mm`` and ``netclass_hpwl``),
            ``effective_weight_sum``, ``placement`` diagnostics and
            ``backup_path``.  A done job normally carries ``result``; if report
            construction failed after the board was committed it carries
            ``report_error`` instead (no ``result``).  A board changed behind
            the job's back ends in the ``conflict`` state with an ``error`` and
            no result.

        Raises:
            Nothing: invalid arguments are returned as ``{"error": ...}``;
            runtime failures become the job's ``failed`` state.
        """
        if not 1 <= iterations <= 500:
            return {"error": f"iterations must be between 1 and 500, got {iterations}"}

        if edge_clearance_mm is not None:
            try:
                resolve_edge_clearance_mm(pcb_path, edge_clearance_mm)
            except ValueError as exc:
                return {"error": str(exc)}

        try:
            weights_used = ObjectiveWeights.from_mapping(weights)
        except ValueError as exc:
            return {"error": str(exc)}

        if locked_refs is not None and (
            not isinstance(locked_refs, list)
            or not all(isinstance(ref, str) and ref for ref in locked_refs)
        ):
            return {"error": "locked_refs must be a list of non-empty references"}

        _prune_placement_jobs()
        job = _PlacementJob(
            job_id=uuid.uuid4().hex,
            pcb_path=pcb_path,
            weights=weights_used,
            iterations=iterations,
            dry_run=dry_run,
            locked_refs=tuple(sorted(set(locked_refs or ()))),
            edge_clearance_mm=edge_clearance_mm,
            refine=refine,
        )
        with _PLACEMENT_JOBS_LOCK:
            _PLACEMENT_JOBS[job.job_id] = job

        task = asyncio.create_task(_run_placement_job_async(job.job_id))
        _PLACEMENT_TASKS.add(task)
        task.add_done_callback(_PLACEMENT_TASKS.discard)
        return _placement_status_payload(job)

    @mcp.tool()
    async def get_placement_job_status(job_id: str, ctx: Context | None = None) -> dict[str, Any]:
        """Return the current snapshot of an analytic-placement job.

        ``state`` is ``queued``, ``running``, ``done``, ``cancelled``,
        ``failed`` or ``conflict``; ``phase`` is ``solve``, ``write`` or
        ``done``; ``iteration`` reports completed solver iterations.  A done
        job carries the full before/after report under ``result``; if building
        that report failed after the board was committed, the done job carries
        ``report_error`` instead (never ``failed`` for that case).  A failed
        job carries ``error``.  ``conflict`` means the board changed
        externally before the write: nothing was written, and the job must be
        re-dispatched against the current board.
        """
        with _PLACEMENT_JOBS_LOCK:
            job = _PLACEMENT_JOBS.get(job_id)
            if job is None:
                return {"error": f"unknown job_id {job_id!r}", "job_id": job_id}
            return _placement_status_payload(job)

    @mcp.tool()
    async def cancel_placement_job(job_id: str, ctx: Context | None = None) -> dict[str, Any]:
        """Request cancellation of an analytic-placement job.

        Sets the job's :class:`CancelToken` and returns immediately.  The
        solver observes the token at the next iteration boundary; if the job
        had not reached its single atomic write, the board file is left
        byte-identical and no backup is created.  The terminal state is
        ``cancelled``, not ``failed``.
        """
        with _PLACEMENT_JOBS_LOCK:
            job = _PLACEMENT_JOBS.get(job_id)
            if job is None:
                return {"error": f"unknown job_id {job_id!r}", "job_id": job_id}
            job.cancel_requested = True
            job.cancel.cancel()
            state = job.state
            phase = job.phase
        return {"job_id": job_id, "cancel_requested": True, "state": state, "phase": phase}
