#!/usr/bin/env python3
"""Dispatch exactly one article through frozen baseline or isolated strategies."""
from __future__ import annotations

import json
import subprocess
import sys

from article_pipeline import ROOT, STATE, load_json, now, save_json
from strategy_pipeline import STRATEGIES


def main() -> None:
    manifest = load_json(STATE)
    strategy_ids = {x[0] for x in STRATEGIES}

    # Holding state/worker.lock means no legitimate worker is alive. Recover
    # only stale states left by an interrupted prior process.
    for item in manifest["items"]:
        if item["status"] == "in_progress":
            item["status"] = "retry"
            item["last_error"] = "recovered stale baseline in_progress state"
            item["updated_at"] = now()
        elif item["status"] == "strategy_in_progress":
            item["status"] = "escalated"
            item["last_error"] = "recovered stale strategy_in_progress state"
            item["updated_at"] = now()
    save_json(STATE, manifest)

    baseline = [x for x in manifest["items"] if x["status"] in ("pending", "retry")]
    if baseline:
        task = baseline[0]
        command = [sys.executable, str(ROOT / "article_pipeline.py"), "run-one", "--task-id", task["task_id"]]
        print(json.dumps({"dispatch": "S0_BASELINE", "task_id": task["task_id"]}))
        raise SystemExit(subprocess.run(command).returncode)

    fallback = []
    for item in manifest["items"]:
        if item["status"] not in ("escalated", "manual_required"):
            continue
        attempted = {x.get("strategy_id") for x in item.get("strategy_history", [])}
        if strategy_ids - attempted:
            fallback.append(item)
    if fallback:
        task = fallback[0]
        command = [sys.executable, str(ROOT / "strategy_pipeline.py"), "--task-id", task["task_id"]]
        print(json.dumps({"dispatch": "ISOLATED_STRATEGY_CHAIN", "task_id": task["task_id"]}))
        raise SystemExit(subprocess.run(command).returncode)

    counts = {}
    for item in manifest["items"]:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    print(json.dumps({"dispatch": "idle", "status": counts}))


if __name__ == "__main__":
    main()
