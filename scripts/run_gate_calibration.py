#!/usr/bin/env python3
"""Run the B3 agent-review-gate calibration experiments on supplied records.

Example:
    python scripts/run_gate_calibration.py --records records.json \
        --threshold-set thresholds.json --mutations mutations.json \
        --reviewer-items reviewer-items.json --output calibration-report.json
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from typing import Any

from kcaa.eval.gate_calibration import run_calibration


def _load_json(path: str) -> Any:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _records_from_payload(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [record for record in payload if isinstance(record, dict)]
    if isinstance(payload, dict):
        records: list[dict[str, Any]] = []
        for key in ("records", "auto_placed_records", "author_records"):
            value = payload.get(key)
            if isinstance(value, list):
                records.extend(record for record in value if isinstance(record, dict))
        if records or any(
            key in payload for key in ("records", "auto_placed_records", "author_records")
        ):
            return records
        raise ValueError(
            "records payload must be a list or carry 'records'/'auto_placed_records'/'author_records'"
        )
    raise ValueError("records payload must be a list or object")


def _load_records(paths: list[str]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for raw_path in paths:
        if os.path.isdir(raw_path):
            entries = [
                os.path.join(raw_path, name)
                for name in sorted(os.listdir(raw_path))
                if name.endswith(".json")
            ]
        else:
            entries = [raw_path]
        for path in entries:
            records.extend(_records_from_payload(_load_json(path)))
    return records


def _parse_csv(values: list[str] | None) -> list[str] | None:
    if not values:
        return None
    out: list[str] = []
    for value in values:
        out.extend(part.strip() for part in value.split(",") if part.strip())
    return out or None


def _load_reviewer(spec: str) -> Any:
    module_part, _, attr = spec.partition(":")
    if not module_part or not attr:
        raise ValueError("--reviewer must be 'module:function' or 'path/to/file.py:function'")
    if module_part.endswith(".py"):
        module_name = os.path.splitext(os.path.basename(module_part))[0]
        module_spec = importlib.util.spec_from_file_location(module_name, module_part)
        if module_spec is None or module_spec.loader is None:
            raise ValueError(f"cannot load reviewer module: {module_part}")
        module = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(module)
    else:
        module = importlib.import_module(module_part)
    reviewer = getattr(module, attr, None)
    if not callable(reviewer):
        raise ValueError(f"reviewer function is not callable: {spec}")
    return reviewer


def _reviewer_items_from_payload(payload: Any) -> dict[str, Any] | list[Any]:
    if isinstance(payload, dict):
        boards = payload.get("boards")
        if isinstance(boards, dict):
            return boards
        return payload
    if isinstance(payload, list):
        return payload
    raise ValueError("reviewer items payload must be a mapping or list")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--records",
        action="append",
        required=True,
        help="record JSON file or directory (repeatable)",
    )
    parser.add_argument(
        "--threshold-set",
        "--thresholds",
        "--threshold-record",
        "--threshold-set-file",
        dest="threshold_set",
        help="B2 threshold record JSON file",
    )
    parser.add_argument(
        "--mutations",
        help="mutation entries JSON file (list or {'mutations': [...]})",
    )
    parser.add_argument(
        "--auto-placed-records",
        help="optional explicit auto-placed records JSON file (overrides --records split)",
    )
    parser.add_argument(
        "--author-records",
        help="optional explicit author records JSON file (overrides --records split)",
    )
    parser.add_argument(
        "--class", "--classes", dest="classes", action="append", help="class filter"
    )
    parser.add_argument(
        "--board",
        "--boards",
        "--subset",
        dest="boards",
        action="append",
        help="board/family filter",
    )
    parser.add_argument(
        "--reviewer",
        help="Python reviewer callable as 'module:function' or 'path.py:function'",
    )
    parser.add_argument(
        "--reviewer-items",
        "--items",
        dest="reviewer_items",
        help="JSON file mapping board_file to checklist items (or a shared item list)",
    )
    parser.add_argument(
        "--fn-explanations",
        help="JSON file mapping board_file to an explicit false-fail explanation",
    )
    parser.add_argument("--output", help="write the calibration report JSON here (default stdout)")
    parser.add_argument(
        "--require-adopted",
        action="store_true",
        help="return a non-zero exit code when the calibration report status is not 'adopted'",
    )
    args = parser.parse_args(argv)

    try:
        records = _load_records(args.records)
        threshold_set = _load_json(args.threshold_set) if args.threshold_set else None
        mutations_payload = _load_json(args.mutations) if args.mutations else None
        if isinstance(mutations_payload, dict):
            mutations = mutations_payload.get("mutations", [])
        elif isinstance(mutations_payload, list):
            mutations = mutations_payload
        elif mutations_payload is None:
            mutations = []
        else:
            raise ValueError("mutations payload must be a list or {'mutations': [...]}")
        auto_placed_records = (
            _records_from_payload(_load_json(args.auto_placed_records))
            if args.auto_placed_records
            else None
        )
        author_records = (
            _records_from_payload(_load_json(args.author_records)) if args.author_records else None
        )
        reviewer = _load_reviewer(args.reviewer) if args.reviewer else None
        checklist_items = (
            _reviewer_items_from_payload(_load_json(args.reviewer_items))
            if args.reviewer_items
            else None
        )
        fn_explanations = _load_json(args.fn_explanations) if args.fn_explanations else None
        report = run_calibration(
            records,
            auto_placed_records=auto_placed_records,
            author_records=author_records,
            threshold_set=threshold_set,
            reviewer=reviewer,
            checklist_items=checklist_items,
            mutations=mutations,
            classes=_parse_csv(args.classes),
            boards=_parse_csv(args.boards),
            fn_explanations=fn_explanations,
        )
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, indent=2, sort_keys=True), file=sys.stderr)
        return 2

    text = json.dumps(report, indent=2, sort_keys=True)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    else:
        print(text)
    if args.require_adopted and report.get("status") != "adopted":
        print(
            json.dumps(
                {"error": "calibration report is not adopted", "status": report.get("status")},
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
