"""Shared diff/review fixtures for the manifest, budget and preview tests."""

import asyncio
import json

from swe_review.subagents.reviewer_agent import ReviewerSubAgent, SCORE_DIMENSIONS

BUDGET = 1_000


def make_diff(*files):
    out = []
    for path, hunks in files:
        out.append(f"diff --git a/{path} b/{path}")
        out.append(f"--- a/{path}")
        out.append(f"+++ b/{path}")
        for h in range(hunks):
            out.append(f"@@ -{h + 1},1 +{h + 1},1 @@")
            out.append(f"-old_{path}_{h}")
            out.append(f"+new_{path}_{h}")
    return "\n".join(out) + "\n"


BIG = make_diff(*[(f"{c}.py", 10) for c in "abcdefgh"])
SMALL = make_diff(("a.py", 1))


def payload_json(findings=(), decision="approve", total_score=100):
    return json.dumps({
        "decision": {"recommendation": decision, "confidence": 0.9},
        "summary": {"overall_assessment": "ok"},
        "scores": {k: {"score": m, "max": m, "reason": "r"}
                   for k, m in SCORE_DIMENSIONS.items()},
        "total_score": total_score,
        "findings": list(findings),
        "hard_gate": {"triggered": False, "reason": ""},
    })


APPROVE = payload_json()


def review(adapter, diff, **kw):
    sub = ReviewerSubAgent(tool_adapter=adapter, prompt_style="engineering",
                           max_regen_attempts=1, shard_budget_chars=BUDGET, **kw)
    return asyncio.run(sub.execute({"issue": "i", "pr_title": "t", "pr_diff": diff}))
