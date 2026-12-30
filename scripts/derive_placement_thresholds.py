#!/usr/bin/env python3
"""Derive per-class placement thresholds from collected records (B2).

Example:
    python scripts/derive_placement_thresholds.py --records records.json \
        --margin-fraction 0.10 --margin-floor 0.5 --output thresholds.json

Persist through the existing project-version archive (``.versions/project/``):
    python scripts/derive_placement_thresholds.py --records records.json \
        --margin-fraction 0.10 --margin-floor 0.5 \
        --persist --project-file path/to/project.kicad_pro
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from kcaa.eval.placement_thresholds import (
    ForbiddenCalibrationReferenceError,
    NonReproducibleRecordError,
    ThresholdAdoptionError,
    derive_thresholds,
    persist_threshold_set,
)


def _load_json(path: str) -> Any:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _records_from_payload(payload: Any) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    if isinstance(payload, dict):
        records = payload.get("records", [])
        corpus_version = payload.get("corpus_version")
        if not isinstance(records, list):
            raise ValueError("records payload must contain a 'records' list")
        return records, corpus_version if isinstance(corpus_version, dict) else None
    if isinstance(payload, list):
        return payload, None
    raise ValueError("records file must contain a list or an object with 'records'")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--records", required=True, help="collection JSON file")
    parser.add_argument("--output", help="write the derivation payload here (default stdout)")
    parser.add_argument("--margin-fraction", type=float, required=True)
    parser.add_argument("--margin-floor", type=float, required=True)
    parser.add_argument(
        "--calibration-verdicts",
        help="JSON file with the three B3 calibration verdicts (absent => draft)",
    )
    parser.add_argument(
        "--determinism-report",
        help="compare_records / verify-mode JSON file; a non-identical result blocks adoption",
    )
    parser.add_argument(
        "--require-adopted",
        action="store_true",
        help="refuse (non-zero exit) unless all three calibration verdicts passed",
    )
    parser.add_argument(
        "--strict-reproducibility",
        action="store_true",
        help="raise instead of excluding a stopped_reason=time_limit reference record",
    )
    parser.add_argument(
        "--persist", action="store_true", help="persist via project version archive"
    )
    parser.add_argument("--project-file", help=".kicad_pro project file for --persist")
    parser.add_argument("--keep", type=int, default=None, help="project archive retention count")
    args = parser.parse_args(argv)

    try:
        records_payload = _load_json(args.records)
        records, corpus_version = _records_from_payload(records_payload)
        verdicts = _load_json(args.calibration_verdicts) if args.calibration_verdicts else None
        determinism = _load_json(args.determinism_report) if args.determinism_report else None
        payload = derive_thresholds(
            records,
            margin_fraction=args.margin_fraction,
            margin_floor=args.margin_floor,
            calibration_verdicts=verdicts,
            determinism=determinism,
            corpus_version=corpus_version,
            adopt_requested=args.require_adopted,
            strict_reproducibility=args.strict_reproducibility,
        )
        if args.persist:
            if not args.project_file:
                raise ValueError("--persist requires --project-file")
            persisted = persist_threshold_set(
                args.project_file,
                payload["threshold_record"],
                payload["derivation_report"],
                keep=args.keep,
            )
            payload["project_version_id"] = persisted["project_version_id"]
            payload["persistence"] = {
                "project_version_id": persisted["project_version_id"],
                "archive_name": persisted["archive_name"],
                "files": persisted["files"],
            }
            payload["threshold_record"] = persisted["threshold_record"]
            payload["derivation_report"] = persisted["derivation_report"]
    except (
        ThresholdAdoptionError,
        ForbiddenCalibrationReferenceError,
        NonReproducibleRecordError,
        ValueError,
        OSError,
    ) as exc:
        error = {"error": str(exc)}
        if isinstance(exc, ThresholdAdoptionError):
            error["adoption"] = exc.adoption
        print(json.dumps(error, indent=2, sort_keys=True), file=sys.stderr)
        return 2

    text = json.dumps(payload, indent=2, sort_keys=True)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
