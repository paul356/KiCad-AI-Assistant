#!/usr/bin/env python3
"""Collect placement ground-truth records for the evaluation corpus (B2).

Examples:
    python scripts/collect_placement_truth.py --corpus ../kicad-eval-corpus \
        --class A --state author --output records.json

Verify a re-run against an existing collection:
    python scripts/collect_placement_truth.py --corpus ../kicad-eval-corpus \
        --class A --state author --verify-existing records.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from kcaa.eval.placement_truth import collect_corpus, compare_records


def _parse_csv(values: list[str] | None) -> list[str] | None:
    if not values:
        return None
    out: list[str] = []
    for value in values:
        out.extend(part.strip() for part in value.split(",") if part.strip())
    return out or None


def _record_key(record: dict[str, Any]) -> tuple[str, str]:
    identity = record.get("corpus_identity") or {}
    run = record.get("run_identity") or {}
    return (
        str(identity.get("board_file") or ""),
        str(run.get("board_state") or ""),
    )


def _verify(existing_payload: Any, fresh_payload: dict[str, Any]) -> dict[str, Any]:
    existing_records = (
        existing_payload.get("records", [])
        if isinstance(existing_payload, dict)
        else existing_payload
    )
    if not isinstance(existing_records, list):
        existing_records = []
    existing = {
        _record_key(record): record for record in existing_records if isinstance(record, dict)
    }
    fresh = {_record_key(record): record for record in fresh_payload.get("records", [])}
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--corpus", required=True, help="corpus root directory (read-only)")
    parser.add_argument("--output", help="write the collection JSON here (default stdout)")
    parser.add_argument(
        "--class", dest="classes", action="append", help="class filter (repeatable)"
    )
    parser.add_argument("--board", dest="boards", action="append", help="board/family filter")
    parser.add_argument(
        "--state",
        choices=("author", "auto-placed", "both"),
        default="both",
        help="record state(s) to collect",
    )
    parser.add_argument("--include-qa", action="store_true", help="include qa fixtures")
    parser.add_argument(
        "--project-commit", help="override the project commit recorded in run_identity"
    )
    parser.add_argument(
        "--verify-existing",
        metavar="PATH",
        help="re-run the same selection and compare against an existing collection JSON",
    )
    args = parser.parse_args(argv)

    states = ("author", "auto-placed") if args.state == "both" else (args.state,)
    payload = asyncio.run(
        collect_corpus(
            args.corpus,
            classes=_parse_csv(args.classes),
            boards=_parse_csv(args.boards),
            states=states,
            include_qa=args.include_qa,
            project_commit=args.project_commit,
        )
    )

    if args.verify_existing:
        with open(args.verify_existing, encoding="utf-8") as fh:
            existing = json.load(fh)
        verification = _verify(existing, payload)
        verification["corpus_version"] = payload["corpus_version"]
        text = json.dumps(verification, indent=2, sort_keys=True)
        if args.output:
            with open(args.output, "w", encoding="utf-8") as fh:
                fh.write(text + "\n")
        else:
            print(text)
        return 0 if verification["identical"] else 1

    text = json.dumps(payload, indent=2, sort_keys=True)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
