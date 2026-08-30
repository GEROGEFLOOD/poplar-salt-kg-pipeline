#!/usr/bin/env python3
"""Validate, independently review, and transactionally commit an external IR candidate."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import jsonschema

from article_pipeline import (
    FACTS, OUTPUT, REVIEWS, ROOT, STATE, compile_ir, extract_json, hermes,
    load_json, normalize_and_lint_ir, now, review_prompt, save_json,
)
from strategy_pipeline import STRATEGY_RUNS, item_for, record_history, safe_shape


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--strategy-id", required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--exclude-object", action="append", default=[],
                        help="S6-style review-guided subtraction; exact object label")
    parser.add_argument("--exclude-object-direction", action="append", default=[],
                        help="S6/S7 subtraction selector formatted as OBJECT=DIRECTION")
    args = parser.parse_args()

    manifest = load_json(STATE)
    item = item_for(manifest, args.task_id)
    task_dir = STRATEGY_RUNS / args.task_id / args.strategy_id
    packet = load_json(ROOT / "prepared" / (Path(item["source_file"]).stem + ".prepared.json"))
    candidate = load_json(args.candidate)
    if args.exclude_object:
        excluded = set(args.exclude_object)
        candidate["facts"] = [f for f in candidate.get("facts", []) if f.get("object") not in excluded]
        candidate.setdefault("warnings", []).append(
            "S6_REVIEW_FILTER removed independently rejected facts: " + ", ".join(sorted(excluded))
        )
    if args.exclude_object_direction:
        selectors = {tuple(value.rsplit("=", 1)) for value in args.exclude_object_direction}
        candidate["facts"] = [
            fact for fact in candidate.get("facts", [])
            if (fact.get("object"), fact.get("direction")) not in selectors
        ]
        candidate.setdefault("warnings", []).append(
            "review-guided subtraction removed object/direction pairs: "
            + ", ".join(sorted(args.exclude_object_direction))
        )
    try:
        if candidate.get("task_id") != args.task_id:
            raise ValueError("candidate task_id mismatch")
        shape_actions = safe_shape(candidate)
        schema = load_json(ROOT / "config" / "poplar_salt_fact_ir.schema.v1.1.json")
        jsonschema.Draft202012Validator(schema).validate(candidate)
        lint = normalize_and_lint_ir(candidate, packet)
        if lint:
            raise ValueError("semantic lint failed: " + "; ".join(lint))
        save_json(task_dir / "candidate.json", candidate)
        raw = hermes(review_prompt(item, candidate, packet), task_dir / "review.log", 2500, "none")
        review = extract_json(raw, ("verdict", "issues", "checked_task_id", "reviewer_confidence"))
        save_json(task_dir / "review.json", review)
        if review.get("verdict") != "ACCEPT" or review.get("checked_task_id") != args.task_id:
            raise ValueError("review rejected: " + ("; ".join(review.get("issues", [])) or "unspecified"))
        final = compile_ir(candidate, packet, item)
        save_json(task_dir / "final.json", final)
        save_json(FACTS / f"{args.task_id}.json", candidate)
        save_json(REVIEWS / f"{args.task_id}.json", review)
        save_json(OUTPUT / f"{args.task_id}.json", final)
        save_json(task_dir / "commit.json", {"committed_at": now(), "shape_actions": shape_actions})
        record_history(item, args.strategy_id, "ACCEPT", "external candidate accepted")
        item.update(status="accepted", accepted_strategy=args.strategy_id, last_error=None, updated_at=now())
        save_json(STATE, manifest)
        print(json.dumps({"task_id": args.task_id, "status": "accepted", "strategy": args.strategy_id}))
    except Exception as exc:
        save_json(task_dir / "failure.json", {"failed_at": now(), "error": str(exc)})
        record_history(item, args.strategy_id, "REJECT", str(exc))
        item.update(status="manual_required", last_error=f"{args.strategy_id}: {exc}", updated_at=now())
        save_json(STATE, manifest)
        print(json.dumps({"task_id": args.task_id, "status": "manual_required", "error": str(exc)}))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
