"""Analytic placement for PCB footprints.

Module map:

* :mod:`kcaa.placement.objective` — the single implementation of (netclass
  weighted) HPWL, peak density, decap proximity, and the scalar objective
  ``J`` shared by the score tool, the analytic placer and the placement tool.
* :mod:`kcaa.placement.analytic` — global analytic placement (smooth
  wirelength plus an electrostatic density potential, Nesterov-accelerated).
* :mod:`kcaa.placement.legalizer` — deterministic overlap/outline legalization.
* :mod:`kcaa.placement.refinement` — deterministic discrete local search
  (single-footprint moves, pairwise swaps, 90-degree rotations) after
  legalization.
* :mod:`kcaa.placement.planner` — solve + legalize (+ optional refine) in one
  call.
"""
