"""Placement evaluation ground-truth collection and threshold derivation.

This package implements the B2 pipeline described in
``docs/plans/placement-eval-b2-plan.md``.  It is independent of the placement
MCP server: collection reuses the in-repo placement, legality, DRC, routing
and length entry points, and derivation consumes the per-board records.
"""

from kcaa.eval.placement_thresholds import (
    FORBIDDEN_FIXTURE_PATH,
    ForbiddenCalibrationReferenceError,
    NonReproducibleRecordError,
    ThresholdAdoptionError,
    derive_metric_threshold,
    derive_thresholds,
    evaluate_adoption,
    persist_threshold_set,
)
from kcaa.eval.placement_truth import (
    PIPELINE_VERSION,
    SCHEMA_VERSION,
    collect_board_record,
    collect_corpus,
    compare_records,
    is_reproducible,
    load_corpus_metadata,
    prepare_working_copy,
)

__all__ = [
    "FORBIDDEN_FIXTURE_PATH",
    "PIPELINE_VERSION",
    "SCHEMA_VERSION",
    "ForbiddenCalibrationReferenceError",
    "NonReproducibleRecordError",
    "ThresholdAdoptionError",
    "collect_board_record",
    "collect_corpus",
    "compare_records",
    "derive_metric_threshold",
    "derive_thresholds",
    "evaluate_adoption",
    "is_reproducible",
    "load_corpus_metadata",
    "persist_threshold_set",
    "prepare_working_copy",
]
