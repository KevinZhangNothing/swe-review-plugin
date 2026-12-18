"""Token budget: a first-class ceiling with explicit budget_exhausted outcomes."""

import asyncio
import json

import pytest

from _diff_fixtures import (
    APPROVE, BIG, BUDGET, SMALL, payload_json, review as _review,
)
from swe_review.subagents import reviewer_agent as ra
from swe_review.subagents.diff_sharding import plan_shards
from swe_review.subagents.reviewer_agent import (
    DECISION_APPROVING,
    ReviewerSubAgent,
)
from swe_review.subagents.loop_agent import LoopSubAgent


class _Adapter:
    def __init__(self, tokens=100):
        self.tokens = tokens
        self.prompts = []
        self.systems = []

    async def chat(self, system, user, max_tokens=4096, temperature=0.1):
        self.systems.append(system)
        self.prompts.append(user)
        return APPROVE, {"total_tokens": self.tokens}


def test_prompt_estimate_is_chars_over_four():
    assert ra._prompt_token_estimate("", "") == 1
    assert ra._prompt_token_estimate("a" * 4, "b" * 4) == 2
    assert ra._usage_total_tokens({"total_tokens": 9}) == 9
    assert ra._usage_total_tokens({"prompt_tokens": 3, "completion_tokens": 4}) == 7
    assert ra._usage_total_tokens(None) == 0


def test_negative_budget_is_rejected():
    with pytest.raises(ValueError):
        ReviewerSubAgent(tool_adapter=None, max_tokens_budget=-1)


def test_budget_unset_is_unlimited():
    adapter = _Adapter()
    rep = _review(adapter, SMALL)
    assert len(adapter.prompts) == 1
    assert rep.review_manifest["complete"] is True
    assert rep.decision == "approve"


def test_single_call_budget_exhausted_skips_model_and_marks_files(monkeypatch):
    monkeypatch.setattr(ra, "_prompt_token_estimate", lambda s, u: 100)
    adapter = _Adapter()
    rep = _review(adapter, SMALL, max_tokens_budget=50)
    assert adapter.prompts == []
    m = rep.review_manifest
    assert m["complete"] is False
    assert m["terminal_state"] == "failed"
    assert [(f["path"], f["class"]) for f in m["failed"]] == [
        ("a.py", "budget_exhausted")
    ]
    assert rep.decision not in DECISION_APPROVING
    assert rep.aggregation_mode == "deterministic"
    assert "budget_exhausted" in rep.summary
    assert "coverage_gate" in rep.summary


def test_single_call_budget_that_fits_runs_the_review(monkeypatch):
    monkeypatch.setattr(ra, "_prompt_token_estimate", lambda s, u: 100)
    adapter = _Adapter()
    rep = _review(adapter, SMALL, max_tokens_budget=100)
    assert len(adapter.prompts) == 1
    assert rep.review_manifest["complete"] is True
    assert rep.decision == "approve"


def test_sharded_budget_skips_remaining_shards_and_classifies_them(monkeypatch):
    monkeypatch.setattr(ra, "_prompt_token_estimate", lambda s, u: 100)
    shards = plan_shards(BIG, BUDGET)
    assert len(shards) == 4
    adapter = _Adapter(tokens=100)
    rep = _review(adapter, BIG, max_tokens_budget=250, shard_concurrency=1)
    m = rep.review_manifest
    assert m["complete"] is False
    assert m["terminal_state"] == "partial"
    expected_completed = set(shards[0].files) | set(shards[1].files)
    assert set(m["completed"]) == expected_completed
    budget_failed = [f for f in m["failed"] if f["class"] == "budget_exhausted"]
    assert {f["path"] for f in budget_failed} == (
        set(shards[2].files) | set(shards[3].files))
    # Only the two affordable shards were dispatched; synthesis was denied too.
    assert len(adapter.prompts) == 2
    assert all("## Shape of the whole change" not in p for p in adapter.prompts)
    be = rep.summary["budget_exhausted"]
    assert be["stage"] == "synthesis" and "synthesis skipped" in be["reason"]
    assert be["max_tokens_budget"] == 250
    assert rep.decision not in DECISION_APPROVING
    assert "coverage_gate" in rep.summary


def test_sharded_budget_exhausted_before_any_shard_has_no_parse_error(monkeypatch):
    monkeypatch.setattr(ra, "_prompt_token_estimate", lambda s, u: 100)
    adapter = _Adapter(tokens=100)
    rep = _review(adapter, BIG, max_tokens_budget=50, shard_concurrency=1)
    assert adapter.prompts == []
    assert rep.parse_error is None
    assert rep.review_manifest["terminal_state"] == "failed"
    assert {f["class"] for f in rep.review_manifest["failed"]} == {
        "budget_exhausted"}
    assert rep.decision not in DECISION_APPROVING
    assert rep.aggregation_mode == "deterministic"
    be = rep.summary["budget_exhausted"]
    assert be["stage"] == "review" and be["shards"] == 4
    assert be["max_tokens_budget"] == 50


def test_loop_stops_with_explicit_review_incomplete_when_budget_exhausted():
    class FakeReviewSkill:
        async def execute(self, **kwargs):
            return {"ok": True, "payload": {
                "decision": "request_changes", "confidence": 0.0,
                "defects": [],
                "findings": [{"severity": "P2", "title": "retained in iteration",
                              "location": "a.py:1"}],
                "review_manifest": {
                    "selected": ["a.py"], "completed": [],
                    "failed": [{"path": "a.py", "class": "budget_exhausted",
                                "reason": "token budget exhausted"}],
                    "excluded": [], "complete": False,
                    "terminal_state": "failed", "coverage_rate": 0.0,
                },
                "summary": {"coverage_gate": "coverage incomplete"},
            }}

    loop = LoopSubAgent(review_skill=FakeReviewSkill(), max_iterations=2)
    result = asyncio.run(loop.execute({
        "issue": "x", "initial_pr": {"diff": SMALL},
    }))
    assert result.success is False
    assert result.final_decision == "review_incomplete"
    assert result.total_iterations == 1
    assert "budget exhausted" in result.message
    assert "a.py" in result.message
    assert "partial review results retained" in result.message
    assert result.iterations[0].review_payload["findings"][0]["title"] == (
        "retained in iteration")


def test_verify_findings_skipped_when_budget_is_exhausted(monkeypatch):

    monkeypatch.setattr(ra, "_prompt_token_estimate", lambda s, u: 100)
    finding = {
        "severity": "P1", "title": "t", "location": "a.py:1",
        "observation": "o", "why_it_matters": "w", "evidence": "e",
        "recommendation": "r", "confidence": "high",
    }
    payload = json.loads(APPROVE)
    payload["decision"] = {"recommendation": "request_changes", "confidence": 0.9}
    payload["total_score"] = 60
    payload["findings"] = [finding]

    class VerifyingAdapter(_Adapter):
        async def chat(self, system, user, max_tokens=4096, temperature=0.1):
            self.prompts.append(user)
            return json.dumps(payload), {"total_tokens": 100}

    adapter = VerifyingAdapter()
    rep = _review(adapter, SMALL, max_tokens_budget=100, verify_findings=True)
    assert len(adapter.prompts) == 1  # the review call only; no verification call
    assert rep.finding_verification["unresolved"] == 1
    assert rep.findings[0].verification == "unresolved"


RETAINED_FINDING = {
    "severity": "P2", "title": "retained finding", "location": "a.py:1",
    "observation": "o", "why_it_matters": "w", "evidence": "e",
    "recommendation": "r", "confidence": "medium",
}
P1_FINDING = {
    "severity": "P1", "title": "p1 finding", "location": "a.py:1",
    "observation": "o", "why_it_matters": "w", "evidence": "e",
    "recommendation": "r", "confidence": "high",
}


def _payload_with(findings, decision="approve_with_suggestions", total_score=100):
    return payload_json(findings=findings, decision=decision, total_score=total_score)


class _PayloadAdapter(_Adapter):
    def __init__(self, payload, tokens=100):
        super().__init__(tokens)
        self.payload = payload

    async def chat(self, system, user, max_tokens=4096, temperature=0.1):
        self.prompts.append(user)
        return self.payload, {"total_tokens": self.tokens}


def test_zero_budget_is_unlimited(monkeypatch):
    monkeypatch.setattr(ra, "_prompt_token_estimate", lambda s, u: 10 ** 9)
    adapter = _Adapter()
    rep = _review(adapter, SMALL, max_tokens_budget=0)
    assert len(adapter.prompts) == 1
    assert rep.review_manifest["complete"] is True


def test_review_skill_forwards_and_rejects_negative_budget():
    from swe_review.skill import ReviewSkill
    skill = ReviewSkill(tool_adapter=object(), max_tokens_budget=321)
    assert skill.subagent.max_tokens_budget == 321
    with pytest.raises(ValueError):
        ReviewSkill(tool_adapter=object(), max_tokens_budget=-1)


@pytest.mark.parametrize("argv", [
    ["review", "--issue", "i", "--pr-diff", "-", "--max-tokens-budget", "-1"],
    ["loop", "--issue", "i", "--max-tokens-budget", "-1"],
])
def test_cli_rejects_negative_budget(argv):
    from swe_review.cli import build_parser
    with pytest.raises(SystemExit):
        build_parser().parse_args(argv)


def test_cmd_review_passes_max_tokens_budget(monkeypatch, tmp_path):
    import swe_review
    import swe_review.cli as cli_mod
    from types import SimpleNamespace
    from swe_review.cli import build_parser

    captured = {}

    class FakeReview:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def execute(self, **kwargs):
            return SimpleNamespace(payload={"stub": True})

    monkeypatch.setattr(swe_review, "ReviewSkill", FakeReview)
    pr = tmp_path / "pr.diff"
    pr.write_text(SMALL)
    args = build_parser().parse_args([
        "review", "--issue", "i", "--pr-diff", str(pr),
        "--tool", "shell", "--max-tokens-budget", "1234",
    ])
    asyncio.run(cli_mod._cmd_review(args))
    assert captured["max_tokens_budget"] == 1234


def test_cmd_loop_passes_max_tokens_budget_to_review_skill(monkeypatch):
    import swe_review
    import swe_review.cli as cli_mod
    from types import SimpleNamespace
    from swe_review.cli import build_parser

    captured = {}

    class FakeLoop:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def execute(self, **kwargs):
            return SimpleNamespace(payload={"stub": True})

    monkeypatch.setattr(swe_review, "LoopSkill", FakeLoop)
    args = build_parser().parse_args([
        "loop", "--issue", "i", "--tool", "shell",
        "--max-tokens-budget", "1234",
    ])
    asyncio.run(cli_mod._cmd_loop(args))
    assert captured["review_skill"].subagent.max_tokens_budget == 1234


def test_sharded_budget_keeps_findings_from_completed_shards(monkeypatch):
    monkeypatch.setattr(ra, "_prompt_token_estimate", lambda s, u: 100)
    adapter = _PayloadAdapter(_payload_with([RETAINED_FINDING]))
    rep = _review(adapter, BIG, max_tokens_budget=250, shard_concurrency=1)
    assert len(adapter.prompts) == 2
    assert any(f.title == RETAINED_FINDING["title"] for f in rep.findings)
    assert rep.review_manifest["terminal_state"] == "partial"


def test_verify_findings_unresolved_when_budget_denies_verifier(monkeypatch):
    monkeypatch.setattr(ra, "_prompt_token_estimate", lambda s, u: 100)
    adapter = _PayloadAdapter(_payload_with(
        [P1_FINDING], decision="request_changes", total_score=60))
    rep = _review(adapter, SMALL, max_tokens_budget=150, verify_findings=True)
    assert len(adapter.prompts) == 1
    assert rep.findings[0].verification == "unresolved"
    assert rep.finding_verification["unresolved"] == 1
    assert rep.finding_verification["supported"] == 0


def test_closure_unresolved_when_budget_denies_closure(monkeypatch):
    monkeypatch.setattr(ra, "_prompt_token_estimate", lambda s, u: 100)
    adapter = _PayloadAdapter(APPROVE)
    sub = ReviewerSubAgent(tool_adapter=adapter, prompt_style="engineering",
                           max_regen_attempts=1, shard_budget_chars=BUDGET,
                           max_tokens_budget=150)
    rep = asyncio.run(sub.execute({
        "issue": "i", "pr_title": "t", "pr_diff": SMALL,
        "prior_findings": [dict(P1_FINDING, id="F1")],
    }))
    assert len(adapter.prompts) == 1
    assert rep.re_review["unverified"] == 1
    assert rep.decision not in DECISION_APPROVING
    assert "re_review_gate" in rep.summary


def test_affordable_synthesis_is_dispatched_and_billed(monkeypatch):
    monkeypatch.setattr(ra, "_prompt_token_estimate", lambda s, u: 100)
    adapter = _Adapter()
    rep = _review(adapter, BIG, max_tokens_budget=1000, shard_concurrency=1)
    assert len(adapter.prompts) == 5  # 4 shards + synthesis
    assert rep.aggregation_mode == "synthesis"
    assert "budget_exhausted" not in rep.summary
    assert rep.review_manifest["complete"] is True


class _ConcurrencyAdapter(_Adapter):
    """Only two shard calls may overlap when the reservation budget allows two."""

    def __init__(self, tokens=100):
        super().__init__(tokens)
        self.in_flight = 0
        self.max_in_flight = 0
        self.release = asyncio.Event()

    async def chat(self, system, user, max_tokens=4096, temperature=0.1):
        if "## SHARD " in user:
            self.prompts.append(user)
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            if self.in_flight >= 2:
                self.release.set()
            try:
                await asyncio.wait_for(self.release.wait(), timeout=5.0)
            finally:
                self.in_flight -= 1
            return APPROVE, {"total_tokens": self.tokens}
        return await super().chat(system, user, max_tokens, temperature)


class _NoUsageAdapter(_Adapter):
    async def chat(self, system, user, max_tokens=4096, temperature=0.1):
        self.prompts.append(user)
        return APPROVE, {}


def test_concurrent_shard_dispatch_respects_reservation(monkeypatch):
    monkeypatch.setattr(ra, "_prompt_token_estimate", lambda s, u: 100)
    shards = plan_shards(BIG, BUDGET)
    adapter = _ConcurrencyAdapter(tokens=100)
    rep = _review(adapter, BIG, max_tokens_budget=250, shard_concurrency=4)
    assert adapter.max_in_flight == 2
    assert len([p for p in adapter.prompts if "## SHARD " in p]) == 2
    assert set(rep.review_manifest["completed"]) == (
        set(shards[0].files) | set(shards[1].files))
    assert {f["class"] for f in rep.review_manifest["failed"]} == {
        "budget_exhausted"}


def test_missing_usage_falls_back_to_the_prompt_estimate(monkeypatch):
    monkeypatch.setattr(ra, "_prompt_token_estimate", lambda s, u: 100)
    shards = plan_shards(BIG, BUDGET)
    adapter = _NoUsageAdapter()
    rep = _review(adapter, BIG, max_tokens_budget=200, shard_concurrency=1)
    assert len(adapter.prompts) == 2
    assert set(rep.review_manifest["completed"]) == (
        set(shards[0].files) | set(shards[1].files))
    assert {f["class"] for f in rep.review_manifest["failed"]} == {
        "budget_exhausted"}


def test_synthesis_usage_settles_and_blocks_the_following_verify_pass(monkeypatch):
    monkeypatch.setattr(ra, "_prompt_token_estimate", lambda s, u: 100)
    adapter = _PayloadAdapter(_payload_with(
        [P1_FINDING], decision="request_changes", total_score=60))
    rep = _review(adapter, BIG, max_tokens_budget=500,
                  shard_concurrency=1, verify_findings=True)
    assert len(adapter.prompts) == 5  # 4 shards + synthesis, no verify call
    assert rep.aggregation_mode == "synthesis"
    assert rep.finding_verification["unresolved"] == 1
    assert rep.findings[0].verification == "unresolved"


def test_reported_usage_below_estimate_frees_budget(monkeypatch):
    monkeypatch.setattr(ra, "_prompt_token_estimate", lambda s, u: 100)
    adapter = _Adapter(tokens=50)
    rep = _review(adapter, BIG, max_tokens_budget=250, shard_concurrency=1)
    assert len(adapter.prompts) == 4  # all four shards fit; synthesis is denied
    assert rep.review_manifest["complete"] is True
    assert rep.aggregation_mode == "deterministic"
    assert rep.summary["budget_exhausted"]["stage"] == "synthesis"


def test_reported_usage_above_estimate_blocks_the_next_shard(monkeypatch):
    monkeypatch.setattr(ra, "_prompt_token_estimate", lambda s, u: 100)
    shards = plan_shards(BIG, BUDGET)
    adapter = _Adapter(tokens=200)
    rep = _review(adapter, BIG, max_tokens_budget=250, shard_concurrency=1)
    assert len(adapter.prompts) == 1
    assert set(rep.review_manifest["completed"]) == set(shards[0].files)
    assert {f["class"] for f in rep.review_manifest["failed"]} == {
        "budget_exhausted"}


def test_mixed_parse_error_and_budget_exhausted_returns_review_incomplete():
    class MixedFakeReviewSkill:
        async def execute(self, **kwargs):
            return {"ok": True, "payload": {
                "decision": "request_changes", "confidence": 0.0,
                "defects": [], "findings": [],
                "parse_error": "sharded_review_all_shards_failed",
                "review_manifest": {
                    "selected": ["a.py", "b.py"], "completed": [],
                    "failed": [
                        {"path": "a.py", "class": "parse_error",
                         "reason": "bad json"},
                        {"path": "b.py", "class": "budget_exhausted",
                         "reason": "token budget exhausted"},
                    ],
                    "excluded": [], "complete": False,
                    "terminal_state": "failed", "coverage_rate": 0.0,
                },
                "summary": {"coverage_gate": "coverage incomplete"},
            }}

    loop = LoopSubAgent(review_skill=MixedFakeReviewSkill(), max_iterations=2)
    result = asyncio.run(loop.execute({
        "issue": "x", "initial_pr": {"diff": SMALL},
    }))
    assert result.final_decision == "review_incomplete"
    assert "a.py" in result.message and "b.py" in result.message


def test_real_prompt_estimate_controls_the_dispatch_threshold():
    probe = _Adapter()
    _review(probe, SMALL)
    estimate = ra._prompt_token_estimate(probe.systems[0], probe.prompts[0])
    assert estimate > 100

    fits = _Adapter()
    rep = _review(fits, SMALL, max_tokens_budget=estimate)
    assert len(fits.prompts) == 1
    assert rep.review_manifest["complete"] is True

    denied = _Adapter()
    rep = _review(denied, SMALL, max_tokens_budget=estimate - 1)
    assert denied.prompts == []
    assert rep.review_manifest["failed"][0]["class"] == "budget_exhausted"


def test_loop_budget_message_dedupes_paths_and_marks_clipping():
    class ManyFailedFakeReviewSkill:
        async def execute(self, **kwargs):
            failed = [
                {"path": f"f{i}.py", "class": "budget_exhausted",
                 "reason": "token budget exhausted"} for i in range(8)
            ]
            failed.append({"path": "f0.py", "class": "parse_error",
                           "reason": "bad json"})
            return {"ok": True, "payload": {
                "decision": "request_changes", "confidence": 0.0,
                "defects": [], "findings": [],
                "review_manifest": {
                    "selected": [f"f{i}.py" for i in range(8)],
                    "completed": [], "failed": failed, "excluded": [],
                    "complete": False, "terminal_state": "failed",
                    "coverage_rate": 0.0,
                },
                "summary": {"coverage_gate": "coverage incomplete"},
            }}

    loop = LoopSubAgent(review_skill=ManyFailedFakeReviewSkill(), max_iterations=2)
    result = asyncio.run(loop.execute({
        "issue": "x", "initial_pr": {"diff": SMALL},
    }))
    assert "8 file(s) not reviewed" in result.message
    assert "(+2 more)" in result.message
    assert result.message.count("f0.py") == 1
