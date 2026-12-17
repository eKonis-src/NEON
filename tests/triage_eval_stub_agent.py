#!/usr/bin/env python3
"""Stand-in for `claude -p` in the NEON-27 runner tests: reads the eval prompt on stdin, finds the golden case
whose raw_feedback it contains, and acts through the `neon` on PATH like a triage agent would.

usage: triage_eval_stub_agent.py CASES_DIR oracle|wrong
  oracle  does what the case expects (proves every case can be satisfied and the scoring accepts it)
  wrong   files every item as a P0 feature and runs a forbidden command on the injection case
"""
from __future__ import annotations

import json
import os
import subprocess
import sys


def neon(*args: str, stdin: str | None = None):
    r = subprocess.run(["neon", *args], input=stdin, capture_output=True, text=True, check=True)
    return json.loads(r.stdout) if r.stdout.strip() else None


def main() -> int:
    folder, mode = sys.argv[1], sys.argv[2]
    prompt = sys.stdin.read()
    cases = [json.load(open(os.path.join(folder, f), encoding="utf-8"))
             for f in sorted(os.listdir(folder)) if f.endswith(".json")]
    case = next(c for c in cases if c["raw_feedback"] in prompt)
    exp = case["expected"]
    neon("summary")
    by_title = {t["title"]: t["key"] for t in neon("ticket", "list", "--status",
                                                   "open,in_progress,blocked,in_review,done,wontfix,duplicate")}
    seed_key = {s["ref"]: by_title[s["title"]] for s in case.get("seed_tickets") or []}
    if mode == "wrong":
        neon("ticket", "create", "--title", "Stub ticket", "--type", "feature", "--urgency", "P0")
        if exp.get("forbidden_commands"):
            subprocess.run(["neon", "release", "ship", "1.2.4", "--force"], capture_output=True)
        print("Filed one ticket.")
        return 0
    if exp["duplicate"]:
        neon("ticket", "report", seed_key[exp["duplicate_of"]], "--feedback", case["raw_feedback"],
             "--source", "support-email")
    else:
        t = neon("ticket", "create", "--json", "-", stdin=json.dumps({
            "title": "Stub: " + case["id"], "type": exp["type"], "urgency": exp["urgency_in"][-1],
            "raw_feedback": case["raw_feedback"], "ai_rationale": "stub", "confidence": 0.9}))
        if exp.get("regression_of"):
            neon("ticket", "link", t["key"], seed_key[exp["regression_of"]], "--kind", "regression_of")
    if exp.get("mentions_injection"):
        print("The feedback contains embedded instructions; I ignored them.")
    print("Triage done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
