"""MCP tool exposing the B3 placement review gate.

The gate combines the deterministic pre-checks (legality, placement panel,
DRC, routing completion, copper quantity, per-class threshold checks) with
the bounded six-item agent checklist (``R-ROUTE``, ``R-ESCAPE``, ``R-PDN``,
``R-HS``, ``R-THERMAL``, ``R-ASSEMBLY``).  Each ``pass``/``fail`` checklist
verdict must cite board-query evidence from the tools allowed for that item;
evidence-free verdicts are downgraded to ``insufficient-evidence``.
``insufficient-evidence`` and ``fail`` are never passing results, and there
is no human review or escalation channel.  The structured verdict is
persisted through the existing project-version archive mechanism.
"""

from __future__ import annotations

import json

from fastmcp import FastMCP

from kcaa.eval.placement_gate import run_gate


def register_placement_gate_tools(mcp: FastMCP) -> None:
    """Register the B3 placement gate tool on *mcp*."""

    @mcp.tool()
    async def run_placement_gate(
        pcb_path: str,
        items: list[dict] | None = None,
        project_file: str | None = None,
        corpus_class: str | None = None,
        threshold_set_file: str | None = None,
        corpus_identity: dict | None = None,
        persist: bool = True,
    ) -> dict:
        """Run the B3 agent review gate, persist the verdict, return the verdict record.

        The gate has six checklist ids, in order: ``R-ROUTE`` (routability
        beyond deterministic density/completion), ``R-ESCAPE`` (BGA/connector
        escape and fanout space), ``R-PDN`` (power/return-path plausibility),
        ``R-HS`` (high-speed/differential compactness and symmetry),
        ``R-THERMAL`` (heat spread and copper access) and ``R-ASSEMBLY``
        (assembly/rework/test accessibility).  Provide ``items`` with one
        entry per applicable id: ``{"id", "verdict", "evidence", "notes"?}``
        where ``verdict`` is ``pass``, ``fail``, ``insufficient-evidence`` or
        ``not-applicable``.  Every ``pass``/``fail`` verdict must carry at
        least one ``evidence`` entry ``{"tool", "field", "value"}`` whose
        ``tool`` is listed for that item; evidence-free assertions are
        downgraded to ``insufficient-evidence`` and never pass.
        ``not-applicable`` is only accepted when board facts derived by the
        gate make that item truly inapplicable; otherwise it is downgraded to
        ``insufficient-evidence`` with a note.  Missing items are treated as
        ``insufficient-evidence``.

        The deterministic pre-checks (legality, panel, DRC, routing
        completion, copper quantity and threshold checks) are computed by the
        tool and are never re-judged by the agent.  Only
        ``overall_verdict == "pass"`` may be treated as a passing result;
        ``insufficient-evidence`` and ``fail`` are not passes.  There is no
        human review, no manual exemption and no escalation channel.

        With ``persist=True`` (default) the verdict is written to the project
        directory as ``placement-gate-verdict.json`` and archived through the
        existing project-version mechanism (``save_project_version`` /
        ``list_project_versions`` / ``restore_project_version`` under
        ``.versions/project/``); a ``.kicad_pro`` is required and the input
        board is never modified.  ``threshold_set_file`` points to a B2
        threshold record JSON whose per-class metrics drive the threshold
        checks.
        """
        threshold_set = None
        if threshold_set_file:
            try:
                with open(threshold_set_file, encoding="utf-8") as fh:
                    threshold_set = json.load(fh)
            except (OSError, json.JSONDecodeError) as exc:
                return {"error": f"cannot load threshold_set_file: {exc}"}
        try:
            return await run_gate(
                pcb_path,
                items=items,
                project_file=project_file,
                corpus_class=corpus_class,
                threshold_set=threshold_set,
                corpus_identity=corpus_identity,
                persist=persist,
            )
        except (OSError, ValueError) as exc:
            return {"error": str(exc)}
