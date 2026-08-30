#!/usr/bin/env python3
"""Read-only structural audit for a completed article-KG manifest."""
import json
from pathlib import Path

import jsonschema


def main() -> None:
    manifest = json.load(open("state/manifest.json", encoding="utf-8"))
    ir_schema = json.load(open("config/poplar_salt_fact_ir.schema.v1.1.json", encoding="utf-8"))
    final_schema = json.load(open("config/poplar_salt_article_event.schema.v1.1.json", encoding="utf-8"))
    errors = []
    summary = {
        "tasks": len(manifest["items"]), "accepted": 0, "ir_valid": 0,
        "final_valid": 0, "review_accept": 0, "task_id_match": 0,
        "facts_total": 0, "zero_fact_tasks": [],
    }
    for item in manifest["items"]:
        task_id = item["task_id"]
        summary["accepted"] += item.get("status") == "accepted"
        try:
            ir = json.load(open(Path("facts") / f"{task_id}.json", encoding="utf-8"))
            jsonschema.Draft202012Validator(ir_schema).validate(ir)
            summary["ir_valid"] += 1
            summary["facts_total"] += len(ir.get("facts", []))
            if not ir.get("facts"):
                summary["zero_fact_tasks"].append(task_id)
        except Exception as exc:
            errors.append([task_id, "ir", str(exc)])
        try:
            review = json.load(open(Path("reviews") / f"{task_id}.json", encoding="utf-8"))
            if review.get("verdict") == "ACCEPT" and review.get("checked_task_id") == task_id:
                summary["review_accept"] += 1
            else:
                errors.append([task_id, "review", "not ACCEPT or task mismatch"])
        except Exception as exc:
            errors.append([task_id, "review", str(exc)])
        try:
            final = json.load(open(Path("outputs/articles") / f"{task_id}.json", encoding="utf-8"))
            jsonschema.Draft202012Validator(final_schema).validate(final)
            summary["final_valid"] += 1
            if final.get("article", {}).get("paper_id") == task_id:
                summary["task_id_match"] += 1
            else:
                errors.append([task_id, "final", "task_id mismatch"])
        except Exception as exc:
            errors.append([task_id, "final", str(exc)])
    print(json.dumps({"summary": summary, "error_count": len(errors), "errors": errors}, ensure_ascii=False, indent=2))
    raise SystemExit(bool(errors))


if __name__ == "__main__":
    main()
