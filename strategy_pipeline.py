#!/usr/bin/env python3
"""Isolated fallback strategy chain for articles rejected by the frozen baseline."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import jsonschema

from article_pipeline import (
    FACTS, OUTPUT, REVIEWS, ROOT, RUNS, STATE, compile_ir, extract_json,
    hermes, load_json, normalize_and_lint_ir, now, review_prompt, save_json,
)

STRATEGY_RUNS = ROOT / "strategy_runs"
SCHEMA_PATH = ROOT / "config" / "poplar_salt_fact_ir.schema.v1.1.json"
GRADE_PATH = ROOT / "config" / "poplar_salt_evidence_grades.v1.1.json"
BASELINE_PROMPT = ROOT / "config" / "hermes_fact_extraction_prompt.v1.1.txt"

STRATEGIES = (
    ("S1_STRUCTURE", "s1_structure.txt"),
    ("S2_EVIDENCE_REBUILD", "s2_evidence_rebuild.txt"),
    ("S3_CONSERVATIVE", "s3_conservative.txt"),
    ("S4_NO_ELIGIBLE_FACTS", "s4_no_eligible_facts.txt"),
    ("S5_DIRECT_MEASUREMENTS", "s5_direct_measurements.txt"),
    ("S7_LITERAL_INTERVENTIONS", "s7_literal_interventions.txt"),
)


def item_for(manifest: dict, task_id: str) -> dict:
    return next(x for x in manifest["items"] if x["task_id"] == task_id)


def safe_shape(ir: dict) -> list[str]:
    """Deterministic schema-shape repairs only; never change scientific meaning."""
    actions = []
    for context in ir.get("contexts", []):
        ids = context.get("evidence_sentence_ids")
        if isinstance(ids, list) and len(ids) > 6:
            context["evidence_sentence_ids"] = ids[:6]
            actions.append("truncated context evidence_sentence_ids to schema maxItems=6")
    for fact in ir.get("facts", []):
        ids = fact.get("evidence_sentence_ids")
        if isinstance(ids, list) and len(ids) > 4:
            fact["evidence_sentence_ids"] = ids[:4]
            actions.append("truncated fact evidence_sentence_ids to schema maxItems=4")
        measurement = fact.get("measurement")
        if measurement == {}:
            fact["measurement"] = None
            actions.append("normalized empty measurement object to null")
        elif isinstance(measurement, dict):
            measurement.setdefault("variable", "unspecified measured variable")
            measurement.setdefault("value", None)
            measurement.setdefault("unit", None)
            measurement.setdefault("value_text", None)
            measurement.setdefault("p_value", None)
            actions.append("filled missing measurement shape keys with null")
    return list(dict.fromkeys(actions))


def failure_context(item: dict) -> str:
    parts = [str(item.get("last_error") or "baseline did not accept the article")]
    review_path = REVIEWS / f"{item['task_id']}.json"
    if review_path.exists():
        try:
            parts.append(json.dumps(load_json(review_path), ensure_ascii=False))
        except Exception:
            pass
    return "\n".join(parts)


def strategy_prompt(item: dict, strategy_file: str, packet: dict) -> str:
    baseline = BASELINE_PROMPT.read_text(encoding="utf-8")
    strategy = (ROOT / "config" / "strategies" / strategy_file).read_text(encoding="utf-8")
    schema = SCHEMA_PATH.read_text(encoding="utf-8")
    grades = GRADE_PATH.read_text(encoding="utf-8")
    stem = Path(item["source_file"]).stem
    excerpt = (ROOT / "prepared" / f"{stem}.excerpt.txt").read_text(encoding="utf-8")
    return f"""{baseline}

--- COMPLETE ISOLATED FALLBACK STRATEGY ---
{strategy}

TASK_ID: {item['task_id']}
DOI: {item['doi']}
CONTENT_LEVEL: {item['content_level']}
<PRIOR_FAILURES>
{failure_context(item)}
</PRIOR_FAILURES>
<GRADE_TABLE>
{grades}
</GRADE_TABLE>
<IR_SCHEMA>
{schema}
</IR_SCHEMA>
<EVIDENCE_EXCERPT>
{excerpt}
</EVIDENCE_EXCERPT>"""


def empty_review_prompt(item: dict, candidate: dict, packet: dict) -> str:
    instructions = (ROOT / "config" / "strategies" / "s4_empty_review.txt").read_text(encoding="utf-8")
    return instructions + "\nTASK_ID: " + item["task_id"] + \
        "\n<CANDIDATE_IR>\n" + json.dumps(candidate, ensure_ascii=False) + \
        "\n</CANDIDATE_IR>\n<EVIDENCE_EXCERPT>\n" + \
        json.dumps(packet["ai_excerpt_sentences"], ensure_ascii=False) + "\n</EVIDENCE_EXCERPT>"


def record_history(item: dict, strategy_id: str, verdict: str, detail) -> None:
    item.setdefault("strategy_history", []).append({
        "strategy_id": strategy_id,
        "verdict": verdict,
        "detail": detail,
        "timestamp": now(),
    })


def run_strategy(item: dict, strategy_id: str, strategy_file: str) -> tuple[bool, str]:
    task_dir = STRATEGY_RUNS / item["task_id"] / strategy_id
    packet = load_json(ROOT / "prepared" / (Path(item["source_file"]).stem + ".prepared.json"))
    schema = load_json(SCHEMA_PATH)
    prompt = strategy_prompt(item, strategy_file, packet)
    try:
        raw = hermes(prompt, task_dir / "extract.log", 6000, "none")
        candidate = extract_json(raw, ("task_id", "article", "contexts", "facts", "warnings"))
        shape_actions = safe_shape(candidate)
        jsonschema.Draft202012Validator(schema).validate(candidate)
        if strategy_id == "S4_NO_ELIGIBLE_FACTS":
            # S4 is a classification candidate, not a fact-repair attempt.
            # Clear model-proposed facts deterministically, then let an
            # independent full-excerpt reviewer decide whether empty is valid.
            candidate["facts"] = []
            candidate.setdefault("warnings", []).append("NO_ELIGIBLE_FACTS: no direct salt experiment fact in supplied evidence")
        else:
            lint = normalize_and_lint_ir(candidate, packet)
            if lint:
                raise ValueError("semantic lint failed: " + "; ".join(lint))
        save_json(task_dir / "candidate.json", candidate)
        audit_prompt = (empty_review_prompt(item, candidate, packet)
                        if strategy_id == "S4_NO_ELIGIBLE_FACTS"
                        else review_prompt(item, candidate, packet))
        review_raw = hermes(audit_prompt, task_dir / "review.log", 2500, "none")
        review = extract_json(review_raw, ("verdict", "issues", "checked_task_id", "reviewer_confidence"))
        save_json(task_dir / "review.json", review)
        if review.get("verdict") != "ACCEPT" or review.get("checked_task_id") != item["task_id"]:
            return False, "; ".join(review.get("issues", [])) or "review rejected"
        final = compile_ir(candidate, packet, item)
        save_json(task_dir / "final.json", final)
        # Transaction commit: only accepted strategy artifacts become canonical.
        save_json(FACTS / f"{item['task_id']}.json", candidate)
        save_json(REVIEWS / f"{item['task_id']}.json", review)
        save_json(OUTPUT / f"{item['task_id']}.json", final)
        save_json(task_dir / "commit.json", {"committed_at": now(), "shape_actions": shape_actions})
        return True, "accepted"
    except Exception as exc:
        save_json(task_dir / "failure.json", {"failed_at": now(), "error": str(exc)})
        return False, str(exc)


def run_task(args) -> None:
    manifest = load_json(STATE)
    item = item_for(manifest, args.task_id)
    item["status"] = "strategy_in_progress"
    item["updated_at"] = now()
    save_json(STATE, manifest)
    selected = [x for x in STRATEGIES if not args.strategy or x[0] == args.strategy]
    if args.strategy and not selected:
        raise ValueError(f"unknown strategy: {args.strategy}")
    for strategy_id, strategy_file in selected:
        if not args.strategy and any(x.get("strategy_id") == strategy_id for x in item.get("strategy_history", [])):
            continue
        ok, detail = run_strategy(item, strategy_id, strategy_file)
        record_history(item, strategy_id, "ACCEPT" if ok else "REJECT", detail)
        if ok:
            item["status"] = "accepted"
            item["accepted_strategy"] = strategy_id
            item["last_error"] = None
            item["updated_at"] = now()
            save_json(STATE, manifest)
            print(json.dumps({"task_id": item["task_id"], "status": "accepted", "strategy": strategy_id}, ensure_ascii=False))
            return
        item["last_error"] = f"{strategy_id}: {detail}"
        item["updated_at"] = now()
        save_json(STATE, manifest)
    item["status"] = "manual_required"
    item["updated_at"] = now()
    save_json(STATE, manifest)
    print(json.dumps({"task_id": item["task_id"], "status": "manual_required", "error": item["last_error"]}, ensure_ascii=False))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--strategy", choices=[x[0] for x in STRATEGIES])
    run_task(parser.parse_args())


if __name__ == "__main__":
    main()
