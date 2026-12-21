"""Placement evaluation ground-truth collection and threshold derivation.

This package implements the B2 pipeline described in
``docs/plans/placement-eval-b2-plan.md``.  It is independent of the placement
MCP server: collection reuses the in-repo placement, legality, DRC, routing
and length entry points, and derivation consumes the per-board records.
"""

from kcaa.eval.gate_calibration import (
    CALIBRATION_SCHEMA_VERSION,
    GateAdoptionError,
    independent_downstream_truth,
    require_calibration_passed,
    run_calibration,
)
from kcaa.eval.placement_gate import (
    CHECKLIST_IDS,
    CHECKLIST_SPECS,
    DETERMINISTIC_PRECHECK_NAMES,
    GATE_VERSION,
    RULE_SET_VERSION,
    VERDICT_SCHEMA_VERSION,
    ChecklistError,
    aggregate_verdict,
    build_deterministic_prechecks,
    build_verdict_record,
    persist_verdict,
    run_gate,
    validate_checklist,
)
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
    build_corpus_version,
    collect_board_record,
    collect_corpus,
    compare_records,
    corpus_version_from_records,
    is_reproducible,
    load_corpus_metadata,
    prepare_working_copy,
    verify_collection,
)

__all__ = [
    "CALIBRATION_SCHEMA_VERSION",
    "CHECKLIST_IDS",
    "CHECKLIST_SPECS",
    "DETERMINISTIC_PRECHECK_NAMES",
    "FORBIDDEN_FIXTURE_PATH",
    "GATE_VERSION",
    "PIPELINE_VERSION",
    "RULE_SET_VERSION",
    "SCHEMA_VERSION",
    "VERDICT_SCHEMA_VERSION",
    "ChecklistError",
    "ForbiddenCalibrationReferenceError",
    "GateAdoptionError",
    "NonReproducibleRecordError",
    "ThresholdAdoptionError",
    "aggregate_verdict",
    "build_corpus_version",
    "build_deterministic_prechecks",
    "build_verdict_record",
    "collect_board_record",
    "collect_corpus",
    "compare_records",
    "corpus_version_from_records",
    "derive_metric_threshold",
    "derive_thresholds",
    "evaluate_adoption",
    "independent_downstream_truth",
    "is_reproducible",
    "load_corpus_metadata",
    "persist_threshold_set",
    "persist_verdict",
    "prepare_working_copy",
    "require_calibration_passed",
    "run_calibration",
    "run_gate",
    "validate_checklist",
    "verify_collection",
]
