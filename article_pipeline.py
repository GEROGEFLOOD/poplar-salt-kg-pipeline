#!/usr/bin/env python3
"""Deterministic one-article-at-a-time controller for Hermes KG extraction."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
from pathlib import Path

import jsonschema
from compile_fact_ir import compile_ir

PROJECT_ID = "PSKG-2026-PN-SALT-WAVE01"
ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state" / "manifest.json"
SOURCE = ROOT / "inputs" / "articles"
OUTPUT = ROOT / "outputs" / "articles"
FACTS = ROOT / "facts"
REVIEWS = ROOT / "reviews"
RUNS = ROOT / "runs"
PATCHES = ROOT / "config" / "patches"
HERMES = Path("/home/ian/.hermes/bin/hermes")
MAX_ATTEMPTS = 3


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def doi_from_filename(path: Path) -> str:
    return path.stem.replace("_", "/", 1)


def slug(doi: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", doi.lower()).strip("-")


def classify(text: str) -> tuple[str, str]:
    first = text.splitlines()[0].lower() if text else ""
    source = first.partition("来源:")[2].strip() if "来源:" in first else "unknown"
    body = text.lower()
    sections = sum(bool(re.search(rf"(?m)^\s*{h}\s*$", body)) for h in
                   ("introduction", "materials and methods", "methods", "results", "discussion", "references"))
    if source == "pdf" or sections >= 2:
        return "FULL_TEXT", source
    # Collector records from bibliographic services may contain rich abstracts, but not full articles.
    return "ABSTRACT_OR_RECORD", source


def cmd_init(args) -> None:
    subprocess.run([sys.executable, str(ROOT / "preprocess_articles.py"), "--all"], check=True)
    doi_order = []
    if args.doi_list and Path(args.doi_list).exists():
        doi_order = [x.strip().lower() for x in Path(args.doi_list).read_text().splitlines() if x.strip()]
    order = {doi: i + 1 for i, doi in enumerate(doi_order)}
    items = []
    for path in sorted(SOURCE.glob("10.*.txt")):
        text = path.read_text(encoding="utf-8", errors="replace")
        doi = doi_from_filename(path)
        level, source = classify(text)
        seq = order.get(doi.lower(), 9000 + len(items))
        items.append({
            "project_id": PROJECT_ID,
            "task_id": f"{PROJECT_ID}-A{seq:03d}",
            "doi": doi,
            "source_file": str(path.relative_to(ROOT)),
            "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "content_level": level,
            "collector_source": source,
            "status": "pending",
            "attempts": 0,
            "last_error": None,
            "updated_at": now(),
        })
    items.sort(key=lambda x: x["task_id"])
    save_json(STATE, {"project_id": PROJECT_ID, "created_at": now(), "items": items})
    print(json.dumps(summary(load_json(STATE)), ensure_ascii=False))


def summary(manifest) -> dict:
    counts = {}
    levels = {}
    for item in manifest["items"]:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
        levels[item["content_level"]] = levels.get(item["content_level"], 0) + 1
    return {"project_id": manifest["project_id"], "total": len(manifest["items"]),
            "status": counts, "content_level": levels}


def extract_json(text: str, required_keys=()):
    text = text.strip()
    try:
        value = json.loads(text)
        if all(k in value for k in required_keys): return value
    except json.JSONDecodeError:
        starts = [m.start() for m in re.finditer(r"\{", text)]
        decoder = json.JSONDecoder()
        matches = []
        for pos in starts:
            try:
                value, _ = decoder.raw_decode(text[pos:])
                if isinstance(value, dict) and all(k in value for k in required_keys):
                    matches.append(value)
            except json.JSONDecodeError:
                pass
        if matches: return matches[-1]
    raise ValueError(f"Hermes output did not contain a JSON object with keys {required_keys}")


def hermes(prompt: str, log_path: Path, max_tokens: int, reasoning: str = "low") -> str:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    usage = log_path.with_suffix(".usage.json")
    invocation_env = os.environ.copy()
    # Invocation-scoped only: never alter the user's global Hermes configuration.
    invocation_env["HERMES_MAX_TOKENS"] = str(max_tokens)
    prompt_path = log_path.with_suffix(".prompt.txt")
    prompt_path.write_text(prompt, encoding="utf-8")
    # The model receives every required byte in the prompt.  no_mcp is a
    # task-scoped Hermes sentinel that exposes no file, shell, web, or MCP
    # tools, preventing a valid JSON answer from being diverted into a file.
    command = [str(HERMES), "chat", "-Q", "--in", str(ROOT), "-t", "no_mcp",
               "--ignore-rules", "--reasoning", reasoning, "--max-turns", "2", "--run-budget", "5400",
               "--source", "tool", "--query-file", str(prompt_path)]
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(command, text=True, stdout=log, stderr=subprocess.STDOUT,
                                env=invocation_env, start_new_session=True)
        try:
            returncode = proc.wait(timeout=5400)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            raise TimeoutError(f"Hermes timed out after 5400s; partial output preserved at {log_path}")
    if returncode:
        raise RuntimeError(f"Hermes exited {returncode}; see {log_path}")
    return log_path.read_text(encoding="utf-8")


def extraction_prompt(item: dict, feedback: dict | None) -> str:
    extra = ""
    if feedback:
        extra = "\nPrevious output was rejected. Correct every issue in reviews/%s.json.\n" % item["task_id"]
    if item.get("last_error"):
        extra += "\nPrevious pipeline attempt failed: " + str(item["last_error"]) + "\nCorrect that failure; do not repeat it.\n"
    stem = Path(item["source_file"]).stem
    excerpt = (ROOT / "prepared" / f"{stem}.excerpt.txt").read_text(encoding="utf-8")
    instructions = (ROOT / "config" / "hermes_fact_extraction_prompt.v1.1.txt").read_text(encoding="utf-8")
    grades = (ROOT / "config" / "poplar_salt_evidence_grades.v1.1.json").read_text(encoding="utf-8")
    ir_schema = (ROOT / "config" / "poplar_salt_fact_ir.schema.v1.1.json").read_text(encoding="utf-8")
    return f"""{instructions}
TASK_ID: {item['task_id']}
DOI: {item['doi']}
CONTENT_LEVEL: {item['content_level']}
{extra}
<GRADE_TABLE>\n{grades}\n</GRADE_TABLE>
<IR_SCHEMA>\n{ir_schema}\n</IR_SCHEMA>
<EVIDENCE_EXCERPT>\n{excerpt}\n</EVIDENCE_EXCERPT>"""


def review_prompt(item: dict, ir: dict, packet: dict) -> str:
    instructions = (ROOT / "config" / "hermes_fact_review_prompt.v1.1.txt").read_text(encoding="utf-8")
    used = {sid for fact in ir["facts"] for sid in fact["evidence_sentence_ids"]}
    evidence = [x for x in packet["evidence_sentences"] if x["sentence_id"] in used]
    grades = load_json(ROOT / "config" / "poplar_salt_evidence_grades.v1.1.json")
    return instructions + "\nTASK_ID: " + item["task_id"] + "\n<GRADE_TABLE>\n" + json.dumps(grades, ensure_ascii=False) + \
        "\n</GRADE_TABLE>\n<CANDIDATE_IR>\n" + json.dumps(ir, ensure_ascii=False) + \
        "\n</CANDIDATE_IR>\n<EVIDENCE>\n" + json.dumps(evidence, ensure_ascii=False) + "\n</EVIDENCE>"


def normalize_and_lint_ir(ir: dict, packet: dict) -> list[str]:
    """Apply safe downgrades and return remaining actionable semantic issues."""
    source = {x["sentence_id"]: x["text"] for x in packet["evidence_sentences"]}
    issues = []
    kept = []
    for n, fact in enumerate(ir["facts"], 1):
        cited = " ".join(source.get(x, "") for x in fact["evidence_sentence_ids"])
        measurement = fact.get("measurement")
        measurement_name = (measurement or {}).get("variable", "").lower()
        if re.search(r"membership|composite|fuzzy", measurement_name + " " + cited.lower()):
            fact["evidence_grade"] = "L1"
            fact["predicate"] = "AFFECTS"
            fact["direction"] = "UNKNOWN"
            ir["warnings"].append(f"Fact {n} fixed at L1: fuzzy/composite salt score.")
        if re.search(r"\b(?:speculat(?:e|ed|ion)|hypothesi[sz](?:e|ed)|authors? (?:suggest|propose))\b", cited, re.I):
            fact["evidence_grade"] = "L1"
            fact["causal_status"] = "AUTHOR_INFERENCE"
            if fact["predicate"] in ("CONFERS_TOLERANCE", "REDUCES_TOLERANCE"):
                fact["predicate"] = "ASSOCIATED_WITH"
                fact["direction"] = "UNKNOWN"
            ir["warnings"].append(f"Fact {n} downgraded to L1 author inference from explicit speculative wording.")
        if fact["predicate"] == "RESPONDS_TO" and fact["object"].lower() == "salt stress" and measurement_name:
            fact["predicate"] = "AFFECTS"
            fact["object"] = measurement["variable"]
            fact["object_type"] = "METABOLITE" if re.search(r"betaine|mannitol|protein|mda|metabol", measurement_name) else "PHENOTYPE"
            ir["warnings"].append(f"Fact {n} normalized from generic salt response to measured outcome.")
        if measurement and re.search(r"decreas(?:e|ed) in some", str(measurement.get("value_text", "")), re.I):
            fact["direction"] = "UNKNOWN"
        if fact["evidence_grade"] == "L1" and fact["predicate"] in ("CONFERS_TOLERANCE", "REDUCES_TOLERANCE"):
            fact["predicate"] = "AFFECTS"
            fact["direction"] = "UNKNOWN"
            ir["warnings"].append(f"Fact {n} downgraded: L1 composite/trend evidence cannot assert tolerance causality.")
        if measurement:
            if measurement.get("value") is not None and str(measurement["value"]) not in cited:
                measurement["value"] = None
                ir["warnings"].append(f"Fact {n}: removed numeric value not literal in cited evidence.")
            pval = measurement.get("p_value")
            if pval and re.sub(r"\s+", "", str(pval)).lower() not in re.sub(r"\s+", "", cited).lower():
                measurement["p_value"] = None
                ir["warnings"].append(f"Fact {n}: removed P-value not literal in cited evidence.")
        generic = {"transgenic", "line", "lines", "no", "the", "plant", "plants"}
        subject_tokens = [x for x in re.findall(r"[A-Za-z0-9]+", fact["subject"].lower())
                          if (len(x) > 1 or x.isdigit()) and x not in generic]
        if subject_tokens and not any(x in cited.lower() for x in subject_tokens):
            ir["warnings"].append(f"Fact {n} removed: subject '{fact['subject']}' is not explicit in cited evidence.")
            continue
        kept.append(fact)
    ir["facts"] = kept
    ir["warnings"] = list(dict.fromkeys(ir["warnings"]))
    if not ir["facts"]:
        detail = ir["warnings"][-1] if ir["warnings"] else "no supported fact was returned"
        issues.append("empty facts array is not valid for this curated salt-paper task; " + detail)
    return issues


def review_existing(args) -> None:
    manifest = load_json(STATE)
    item = next(x for x in manifest["items"] if x["task_id"] == args.task_id)
    fact_path = FACTS / f"{item['task_id']}.json"
    candidate = load_json(fact_path)
    packet = load_json(ROOT / "prepared" / (Path(item["source_file"]).stem + ".prepared.json"))
    issues = normalize_and_lint_ir(candidate, packet)
    if issues: raise ValueError("IR semantic lint failed: " + "; ".join(issues))
    jsonschema.Draft202012Validator(load_json(ROOT / "config" / "poplar_salt_fact_ir.schema.v1.1.json")).validate(candidate)
    save_json(fact_path, candidate)
    item["status"] = "in_progress"; item["updated_at"] = now(); save_json(STATE, manifest)
    try:
        raw = hermes(review_prompt(item, candidate, packet), RUNS / item["task_id"] / "review-resume.log", 2500, "none")
        review = extract_json(raw, ("verdict", "issues", "checked_task_id", "reviewer_confidence"))
        save_json(REVIEWS / f"{item['task_id']}.json", review)
        if review["verdict"] != "ACCEPT" or review["checked_task_id"] != item["task_id"]:
            item["status"] = "retry"; item["last_error"] = "review rejected: " + "; ".join(review["issues"])
        else:
            compiled = compile_ir(candidate, packet, item)
            save_json(OUTPUT / f"{item['task_id']}.json", compiled)
            item["status"] = "accepted"; item["last_error"] = None
    except Exception as exc:
        item["status"] = "retry"; item["last_error"] = str(exc)
    item["updated_at"] = now(); save_json(STATE, manifest)
    print(json.dumps({"task_id": item["task_id"], "status": item["status"], "error": item["last_error"]}, ensure_ascii=False))


def repair_existing(args) -> None:
    manifest = load_json(STATE)
    item = next(x for x in manifest["items"] if x["task_id"] == args.task_id)
    candidate = load_json(FACTS / f"{item['task_id']}.json")
    review = load_json(REVIEWS / f"{item['task_id']}.json")
    packet = load_json(ROOT / "prepared" / (Path(item["source_file"]).stem + ".prepared.json"))
    index = {x["sentence_id"]: n for n, x in enumerate(packet["evidence_sentences"])}
    used = {sid for fact in candidate["facts"] for sid in fact["evidence_sentence_ids"]}
    neighbor_positions = set()
    for sid in used:
        if sid in index:
            n = index[sid]; neighbor_positions.update(range(max(0, n - 2), min(len(packet["evidence_sentences"]), n + 3)))
    evidence = [x for n, x in enumerate(packet["evidence_sentences"]) if n in neighbor_positions]
    if args.patch_id:
        patch_file = PATCHES / f"{args.patch_id}.txt"
        if not patch_file.exists():
            raise FileNotFoundError(f"unknown patch: {args.patch_id}")
        baseline = (ROOT / "config" / "hermes_fact_repair_prompt.v1.1.txt").read_text(encoding="utf-8")
        patch_delta = patch_file.read_text(encoding="utf-8")
        instructions = baseline + "\n\n--- TASK-SCOPED PATCH (append only; preserve baseline rules) ---\n" + patch_delta
    else:
        instructions = (ROOT / "config" / "hermes_fact_repair_prompt.v1.1.txt").read_text(encoding="utf-8")
    schema = load_json(ROOT / "config" / "poplar_salt_fact_ir.schema.v1.1.json")
    prompt = instructions + "\n<REVIEW>\n" + json.dumps(review, ensure_ascii=False) + \
        "\n</REVIEW>\n<CANDIDATE_IR>\n" + json.dumps(candidate, ensure_ascii=False) + \
        "\n</CANDIDATE_IR>\n<IR_SCHEMA>\n" + json.dumps(schema, ensure_ascii=False) + \
        "\n</IR_SCHEMA>\n<EVIDENCE_NEIGHBORHOOD>\n" + json.dumps(evidence, ensure_ascii=False) + "\n</EVIDENCE_NEIGHBORHOOD>"
    item["status"] = "in_progress"; item["updated_at"] = now(); save_json(STATE, manifest)
    try:
        raw = hermes(prompt, RUNS / item["task_id"] / "repair.log", 5000, "none")
        repaired = extract_json(raw, ("task_id", "article", "contexts", "facts", "warnings"))
        jsonschema.Draft202012Validator(schema).validate(repaired)
        lint = normalize_and_lint_ir(repaired, packet)
        if lint: raise ValueError("repaired IR lint failed: " + "; ".join(lint))
        # Stage every patch result outside the baseline artifacts.  Commit only
        # after the independent review accepts it; a rejected patch must never
        # overwrite the original candidate IR or final output.
        staged_path = RUNS / item["task_id"] / f"patch-{args.patch_id or 'baseline-repair'}.candidate.json"
        save_json(staged_path, repaired)
        raw_review = hermes(review_prompt(item, repaired, packet), RUNS / item["task_id"] / "review-repaired.log", 2500, "none")
        new_review = extract_json(raw_review, ("verdict", "issues", "checked_task_id", "reviewer_confidence"))
        save_json(REVIEWS / f"{item['task_id']}.json", new_review)
        if new_review["verdict"] != "ACCEPT":
            item["status"] = "escalated" if args.patch_id else "retry"
            item["last_error"] = "patch %s rejected: %s" % (args.patch_id or "baseline-repair", "; ".join(new_review["issues"]))
        else:
            save_json(FACTS / f"{item['task_id']}.json", repaired)
            save_json(OUTPUT / f"{item['task_id']}.json", compile_ir(repaired, packet, item))
            item["status"] = "accepted"; item["last_error"] = None
        if args.patch_id:
            history = item.setdefault("patch_history", [])
            history.append({"patch_id": args.patch_id, "verdict": new_review.get("verdict"), "issues": new_review.get("issues", [])})
    except Exception as exc:
        item["status"] = "retry"; item["last_error"] = str(exc)
    item["updated_at"] = now(); save_json(STATE, manifest)
    print(json.dumps({"task_id": item["task_id"], "status": item["status"], "error": item["last_error"]}, ensure_ascii=False))


def run_one(args) -> None:
    manifest = load_json(STATE)
    candidates = [x for x in manifest["items"] if x["status"] in ("pending", "retry")]
    if args.task_id:
        candidates = [x for x in manifest["items"] if x["task_id"] == args.task_id]
    if not candidates:
        print(json.dumps({"project_id": PROJECT_ID, "status": "idle"}))
        return
    item = candidates[0]
    item["status"] = "in_progress"; item["updated_at"] = now(); save_json(STATE, manifest)
    feedback = None
    try:
        for _ in range(item["attempts"], MAX_ATTEMPTS):
            item["attempts"] += 1; save_json(STATE, manifest)
            raw = hermes(extraction_prompt(item, feedback), RUNS / item["task_id"] / f"facts-{item['attempts']}.log", 6000, "none")
            candidate = extract_json(raw, ("task_id", "article", "contexts", "facts", "warnings"))
            jsonschema.Draft202012Validator(load_json(ROOT / "config" / "poplar_salt_fact_ir.schema.v1.1.json")).validate(candidate)
            fact_path = FACTS / f"{item['task_id']}.json"; save_json(fact_path, candidate)
            packet = load_json(ROOT / "prepared" / (Path(item["source_file"]).stem + ".prepared.json"))
            lint_issues = normalize_and_lint_ir(candidate, packet)
            save_json(fact_path, candidate)
            if lint_issues:
                raise ValueError("IR semantic lint failed: " + "; ".join(lint_issues))
            raw_review = hermes(review_prompt(item, candidate, packet), RUNS / item["task_id"] / f"review-{item['attempts']}.log", 2500, "none")
            review = extract_json(raw_review, ("verdict", "issues", "checked_task_id", "reviewer_confidence"))
            save_json(REVIEWS / f"{item['task_id']}.json", review)
            if review.get("verdict") == "ACCEPT" and review.get("checked_task_id") == item["task_id"]:
                compiled = compile_ir(candidate, packet, item)
                out = OUTPUT / f"{item['task_id']}.json"; save_json(out, compiled)
                item["status"] = "accepted"; item["last_error"] = None; item["updated_at"] = now(); save_json(STATE, manifest)
                print(json.dumps({"task_id": item["task_id"], "status": "accepted", "attempts": item["attempts"]}))
                return
            feedback = review
        item["status"] = "escalated"; item["last_error"] = "review rejected maximum attempts"
    except Exception as exc:
        item["status"] = "retry" if item["attempts"] < MAX_ATTEMPTS else "escalated"
        item["last_error"] = str(exc)
    item["updated_at"] = now(); save_json(STATE, manifest)
    print(json.dumps({"task_id": item["task_id"], "status": item["status"], "error": item["last_error"]}))


def cmd_status(_args) -> None:
    print(json.dumps(summary(load_json(STATE)), ensure_ascii=False, indent=2))


def reset_task(args) -> None:
    """Requeue one task after a pipeline/infrastructure defect, not an AI rejection."""
    manifest = load_json(STATE)
    item = next(x for x in manifest["items"] if x["task_id"] == args.task_id)
    item["status"] = "retry"
    item["attempts"] = 0
    item["last_error"] = args.reason
    item["updated_at"] = now()
    save_json(STATE, manifest)
    print(json.dumps({"task_id": item["task_id"], "status": item["status"],
                      "attempts": item["attempts"], "reason": item["last_error"]}, ensure_ascii=False))


def main() -> None:
    p = argparse.ArgumentParser(); sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("init"); i.add_argument("--doi-list")
    r = sub.add_parser("run-one"); r.add_argument("--task-id")
    q = sub.add_parser("review-existing"); q.add_argument("--task-id", required=True)
    x = sub.add_parser("repair-existing"); x.add_argument("--task-id", required=True); x.add_argument("--patch-id")
    z = sub.add_parser("reset-task"); z.add_argument("--task-id", required=True); z.add_argument("--reason", required=True)
    sub.add_parser("status")
    args = p.parse_args(); {"init": cmd_init, "run-one": run_one, "review-existing": review_existing,
                            "repair-existing": repair_existing,
                            "reset-task": reset_task,
                            "status": cmd_status}[args.cmd](args)


if __name__ == "__main__":
    main()
