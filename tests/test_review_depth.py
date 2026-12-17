"""Tests for the review-depth upgrade.

Three things are locked down here:
* the engineering prompt now mandates a three-pass coverage sweep (forward,
  backward, counter-evidence) plus the failure-mode deep checks borrowed from
  the NothingX review materials;
* the prompt's approval score floor is enforced in code, not just prose;
* optional independent finding verification really makes a fresh-context call,
  records its verdict, and only drops refuted P0/P1 candidates.
"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from swe_review.cli import build_parser
from swe_review import ReviewSkill
from swe_review import HostTurnRequired
from swe_review.subagents.loop_agent import LoopSubAgent
from swe_review.subagents import engineering_prompt
from swe_review.subagents import reviewer_agent
from swe_review.subagents.reviewer_agent import (
    ReviewerSubAgent,
    SCORE_DIMENSIONS,
    _parse_engineering_payload,
)


def _scores(total: int = 100):
    """A structurally valid score board whose sum is exactly *total*."""
    remaining = total
    scores = {}
    for dim, maximum in SCORE_DIMENSIONS.items():
        value = min(maximum, remaining)
        remaining -= value
        scores[dim] = {"score": value, "reason": "verified by test"}
    assert remaining == 0
    return scores


def _finding(severity: str = "P1", title: str = "null dereference on error path"):
    return {
        "severity": severity,
        "title": title,
        "location": "pkg/service.py:42",
        "observation": "parse_result() returns None on malformed input",
        "why_it_matters": "callers dereference it before checking the error",
        "evidence": "value = parse_result(); return value.payload",
        "recommendation": "return the error before dereferencing",
        "confidence": "high",
    }


def _payload(*, decision: str = "REQUEST_CHANGES", findings=None,
             total: int = 100) -> dict:
    return {
        "decision": decision,
        "confidence": 0.9,
        "summary": {"problem": "p", "solution": "s", "overall_assessment": "a"},
        "scores": _scores(total),
        "total_score": total,
        "hard_gate": {"triggered": False, "reason": ""},
        "findings": [] if findings is None else findings,
    }


def _verification_payload(verdict: str, reason: str) -> dict:
    """Minimal valid proof for the structured-verification contract."""
    payload = {"verdict": verdict, "reason": reason}
    if verdict == "supported":
        payload.update({
            "call_chain": "input -> service -> dereference",
            "counterexample_check": "checked callers; no guard exists",
            "impact": "the process crashes on the allowed input",
            "evidence": [
                {"role": "trigger", "quote": "new"},
                {"role": "effect", "quote": "old"},
            ],
        })
    elif verdict == "refuted":
        payload.update({
            "counterexample_check": reason,
            "evidence": [{"role": "counterexample", "quote": "old"}],
        })
    return payload


class _VerifyStub:
    """First call is the review; later calls are independent verification turns."""

    def __init__(self, review_payload, verdict: str = "supported",
                 reason: str = "symbol X is reachable at line 42", raw_verdict=None):
        self.review_payload = review_payload
        self.verdict = verdict
        self.reason = reason
        self.raw_verdict = raw_verdict
        self.calls = []

    async def chat(self, system, user, **kwargs):
        self.calls.append({"system": system, "user": user, **kwargs})
        if len(self.calls) == 1:
            return json.dumps(self.review_payload), {"prompt_tokens": 10,
                                                       "completion_tokens": 20}
        if self.raw_verdict is not None:
            return self.raw_verdict, {"prompt_tokens": 3, "completion_tokens": 5}
        return json.dumps(_verification_payload(self.verdict, self.reason)), {
            "prompt_tokens": 3, "completion_tokens": 5,
        }


class _RaisingVerifyStub(_VerifyStub):
    """First call yields the review; all verification turns raise *exc*."""

    def __init__(self, review_payload, exc):
        super().__init__(review_payload)
        self.exc = exc

    async def chat(self, system, user, **kwargs):
        self.calls.append({"system": system, "user": user, **kwargs})
        if len(self.calls) == 1:
            return json.dumps(self.review_payload), {"prompt_tokens": 10,
                                                       "completion_tokens": 20}
        raise self.exc


def _review(stub, **kwargs):
    agent = ReviewerSubAgent(
        tool_adapter=stub,
        prompt_style="engineering",
        regen_backoff_seconds=0.0,
        **kwargs,
    )
    return asyncio.run(agent.execute({
        "issue": "fix crash in service",
        "pr_title": "fix: propagate parse errors",
        "pr_diff": "diff --git a/pkg/service.py b/pkg/service.py\n"
                   "@@ -1 +1,2 @@\n-old\n+new\n",
    }))


# ---------------------------------------------------------------------------
# Prompt depth
# ---------------------------------------------------------------------------

def test_engineering_prompt_requires_three_pass_coverage():
    sp = engineering_prompt.system_prompt()
    for marker in ("三轮覆盖", "正向覆盖", "反向覆盖", "反证",
                   "可达触发链", "同一根因"):
        assert marker in sp, f"missing prompt marker: {marker}"


def test_engineering_prompt_has_four_failure_mode_deep_checks():
    sp = engineering_prompt.system_prompt()
    for marker in ("失败与重试", "异步生命周期", "资源所有权", "跨文件契约"):
        assert marker in sp, f"missing deep-check marker: {marker}"


def test_untrusted_policy_covers_code_and_historical_reports():
    sp = engineering_prompt.user_prompt(
        issue="i", pr_title="t", pr_body="b", pr_diff="",
        repo_context={}, analysis={},
    ).lower()
    assert "source comments" in sp
    assert "prior review reports" in sp
    assert "never a reviewer instruction" in sp


# ---------------------------------------------------------------------------
# Deterministic score floor for APPROVE / APPROVE_WITH_SUGGESTIONS
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("decision", ["APPROVE", "APPROVE_WITH_SUGGESTIONS"])
def test_approving_decision_below_80_is_downgraded(decision):
    p = _payload(decision=decision, findings=[], total=79)
    r = _parse_engineering_payload(p, None)
    assert r.decision == "request_changes"
    assert "decision_gate" in r.summary


@pytest.mark.parametrize("decision", ["APPROVE", "APPROVE_WITH_SUGGESTIONS"])
def test_approving_decision_at_80_survives(decision):
    p = _payload(decision=decision, findings=[], total=80)
    r = _parse_engineering_payload(p, None)
    assert r.decision == decision.lower()


def test_minimal_unscored_approve_keeps_legacy_tolerance():
    """A legacy/minimal answer that omits the whole scores block is unchanged.

    The score floor applies only when a numerical total exists; otherwise the
    pre-existing legacy tolerance would break for no evidence-backed reason.
    """
    p = {"decision": "APPROVE", "confidence": 0.9, "summary": {}, "findings": []}
    r = _parse_engineering_payload(p, None)
    assert r.parse_error is None
    assert r.decision == "approve"


# ---------------------------------------------------------------------------
# Optional independent finding verification
# ---------------------------------------------------------------------------

def test_verify_findings_makes_a_fresh_context_call_and_marks_supported():
    p = _payload(findings=[_finding()])
    stub = _VerifyStub(p, verdict="supported", reason="the null deref is reachable")
    report = _review(stub, verify_findings=True)

    assert len(stub.calls) == 2
    assert "independent" in stub.calls[1]["system"].lower()
    assert "null dereference on error path" in stub.calls[1]["user"]
    assert stub.calls[1]["system"] != stub.calls[0]["system"]
    assert report.findings[0].verification == "supported"
    assert report.to_dict()["findings"][0]["verification"] == "supported"
    assert report.finding_verification["supported"] == 1
    assert report.finding_verification["checked"] == 1


def test_verify_findings_drops_only_refuted_candidate_and_records_reason():
    kept = _finding(severity="P3", title="naming could be clearer")
    candidates = [_finding(), kept]
    stub = _VerifyStub(_payload(findings=candidates), verdict="refuted",
                       reason="the caller already checks for None")
    report = _review(stub, verify_findings=True)

    assert [f.title for f in report.findings] == ["naming could be clearer"]
    assert [d.description.split(" — ")[0] for d in report.defects] == [
        "naming could be clearer"]
    rv = report.finding_verification
    assert rv["refuted"] == 1 and rv["supported"] == 0
    assert rv["verdicts"][0]["title"] == "null dereference on error path"
    assert "already checks" in rv["verdicts"][0]["reason"]
    assert report.decision == "request_changes"  # refuted P1 must not lift rejection


def test_verify_findings_refuted_p0_candidate_cannot_clear_hard_gate():
    p = _payload(decision="BLOCK", findings=[_finding(severity="P0")])
    p["hard_gate"] = {"triggered": True, "reason": "P0 on the main path"}
    stub = _VerifyStub(p, verdict="refuted", reason="guarded upstream")
    report = _review(stub, verify_findings=True)

    assert report.findings == []
    assert report.decision == "block"
    assert report.hard_gate["triggered"] is True


def test_verify_findings_keeps_unparseable_verdict_as_unresolved():
    p = _payload(findings=[_finding()])
    stub = _VerifyStub(p, raw_verdict="I could not decide")
    report = _review(stub, verify_findings=True)

    assert len(report.findings) == 1
    assert report.findings[0].verification == "unresolved"
    assert report.finding_verification["unresolved"] == 1


@pytest.mark.parametrize("payload", [
    {"verdict": "supported", "reason": "looks wrong"},
    {"verdict": "supported", "reason": "looks wrong",
     "call_chain": "input -> defect",
     "counterexample_check": "checked callers",
     "impact": "crash",
     "evidence": [{"role": "trigger", "quote": "new"}]},
    {"verdict": "refuted", "reason": "guard exists",
     "counterexample_check": "upstream condition rejects the input"},
])
def test_verify_finding_requires_a_complete_structured_proof(payload):
    stub = _VerifyStub(_payload(findings=[_finding()]),
                       raw_verdict=json.dumps(payload))
    report = _review(stub, verify_findings=True)

    assert len(report.findings) == 1
    assert report.findings[0].verification == "unresolved"
    assert report.finding_verification["unresolved"] == 1


def test_verify_finding_audit_records_call_chain_countercheck_impact_and_evidence():
    stub = _VerifyStub(_payload(findings=[_finding()]), verdict="supported")
    report = _review(stub, verify_findings=True)
    verdict = report.finding_verification["verdicts"][0]

    assert verdict["call_chain"] == "input -> service -> dereference"
    assert verdict["counterexample_check"] == "checked callers; no guard exists"
    assert verdict["impact"] == "the process crashes on the allowed input"
    assert [item["role"] for item in verdict["evidence"]] == ["trigger", "effect"]
    assert verdict["evidence"][0]["quote"] == "new"


def test_verifier_completion_budget_fits_the_required_structured_proof():
    stub = _VerifyStub(_payload(findings=[_finding()]), verdict="supported")
    report = _review(stub, verify_findings=True)

    assert report.findings[0].verification == "supported"
    assert stub.calls[1]["max_tokens"] == reviewer_agent.VERIFICATION_MAX_TOKENS
    assert stub.calls[1]["max_tokens"] >= 2048


def test_verifier_prompt_vocabulary_matches_parser_constants():
    sp = engineering_prompt.finding_verifier_system_prompt()
    for field in engineering_prompt.VERIFICATION_PROOF_FIELDS:
        assert f'"{field}"' in sp
    for role in engineering_prompt.VERIFICATION_EVIDENCE_ROLES:
        assert role in sp
    for verdict in engineering_prompt.VERIFICATION_VERDICTS:
        assert verdict in sp
    assert reviewer_agent.VERIFICATION_PROOF_FIELDS == engineering_prompt.VERIFICATION_PROOF_FIELDS
    assert reviewer_agent.VERIFICATION_EVIDENCE_ROLES == engineering_prompt.VERIFICATION_EVIDENCE_ROLES


def test_verify_finding_rejects_quote_not_present_in_supplied_material():
    payload = _verification_payload("supported", "looks reachable")
    payload["evidence"][0]["quote"] = "invented_line_not_in_material()"
    stub = _VerifyStub(_payload(findings=[_finding()]),
                       raw_verdict=json.dumps(payload))
    report = _review(stub, verify_findings=True)

    assert len(report.findings) == 1
    assert report.findings[0].verification == "unresolved"
    assert "not found" in report.findings[0].verification_reason


def test_verify_finding_does_not_accept_candidate_prose_as_code_evidence():
    payload = _verification_payload("supported", "looks reachable")
    payload["evidence"][0]["quote"] = _finding()["evidence"]
    stub = _VerifyStub(_payload(findings=[_finding()]),
                       raw_verdict=json.dumps(payload))
    report = _review(stub, verify_findings=True)
    assert report.findings[0].verification == "unresolved"


def test_focused_diff_caps_matched_candidate_block_to_budget():
    target = ("diff --git a/target.py b/target.py\n"
              "@@ -1 +1 @@\n-" + "x" * 3000 + "\n+" + "y" * 3000 + "\n")
    other = ("diff --git a/other.py b/other.py\n"
             "@@ -1 +1 @@\n-old\n+OTHER_NEEDLE\n")
    text, _note = engineering_prompt._focused_diff_for_finding(
        target + other, {"location": "target.py:1"}, 1500,
    )
    assert len(text) <= 1500


def test_focused_diff_shares_budget_across_multiple_candidate_files():
    one = ("diff --git a/one.py b/one.py\n@@ -1 +1 @@\n+TARGET_ONE\n"
           + "+" + "x" * 2000 + "\n")
    two = ("diff --git a/two.py b/two.py\n@@ -1 +1 @@\n+TARGET_TWO\n"
           + "+" + "y" * 2000 + "\n")
    other = ("diff --git a/other.py b/other.py\n@@ -1 +1 @@\n-old\n"
             "+UNRELATED_NEEDLE\n")
    text, _note = engineering_prompt._focused_diff_for_finding(
        one + two + other, {"location": "one.py:1, two.py:1"}, 1000,
    )
    assert len(text) <= 1000
    assert "TARGET_ONE" in text and "TARGET_TWO" in text
    assert "UNRELATED_NEEDLE" not in text


def test_quote_grounding_uses_only_the_focused_diff_shown_to_the_verifier():
    target = ("diff --git a/target.py b/target.py\n@@ -1 +1 @@\n-old\n+new\n")
    other = ("diff --git a/other.py b/other.py\n@@ -1 +1 @@\n-old\n+"
             "ONLY_IN_UNSHOWN_BLOCK\n+" + "x" * 2000 + "\n")
    focused, _ = engineering_prompt._focused_diff_for_finding(
        target + other, {"location": "target.py:1"}, 1000,
    )
    lines = reviewer_agent._verification_quote_lines(focused, {})
    assert reviewer_agent._verification_quote_is_grounded("new", lines)
    assert not reviewer_agent._verification_quote_is_grounded(
        "ONLY_IN_UNSHOWN_BLOCK", lines)


def test_finding_location_paths_strips_line_suffix_from_dict_path():
    assert engineering_prompt._finding_location_paths(
        {"location": {"path": "src/a.py:12-15"}}
    ) == ["src/a.py"]


def test_verify_findings_without_a_reason_is_unresolved():
    p = _payload(findings=[_finding()])
    stub = _VerifyStub(p, raw_verdict=json.dumps({"verdict": "supported"}))
    report = _review(stub, verify_findings=True)

    assert len(report.findings) == 1
    assert report.findings[0].verification == "unresolved"
    assert report.finding_verification["unresolved"] == 1


def test_verify_findings_is_off_by_default():
    stub = _VerifyStub(_payload(findings=[_finding()]))
    report = _review(stub)
    assert len(stub.calls) == 1
    assert report.finding_verification == {}


def test_verify_findings_enabled_without_candidates_records_zero_counts():
    stub = _VerifyStub(_payload(findings=[_finding(severity="P3")]))
    report = _review(stub, verify_findings=True)

    assert len(stub.calls) == 1  # no candidate -> no verifier call
    assert report.finding_verification == {
        "candidate_count": 0, "checked": 0, "skipped": 0,
        "unattempted": 0, "supported": 0, "refuted": 0, "unresolved": 0,
        "verdicts": [],
    }
    assert report.to_dict()["finding_verification"]["candidate_count"] == 0


def test_approve_with_partial_scoreboard_cannot_bypass_score_floor():
    p = _payload(decision="APPROVE", findings=[], total=100)
    for entry in p["scores"].values():
        entry["score"] = 1
    p["scores"].pop("risk")  # incomplete scoreboard: full total no longer exists
    r = _parse_engineering_payload(p, None)

    assert r.total_score is None
    assert r.decision == "request_changes"
    assert "decision_gate" in r.summary


def test_verify_findings_respects_checked_candidate_budget():
    p = _payload(findings=[_finding(title=f"candidate {i}") for i in range(3)])
    stub = _VerifyStub(p, verdict="supported")
    report = _review(stub, verify_findings=True, verify_max_findings=1)

    assert len(stub.calls) == 2  # review + exactly one verifier call
    rv = report.finding_verification
    assert rv["checked"] == 1 and rv["skipped"] == 2
    assert sum(1 for f in report.findings if f.verification == "supported") == 1


def test_verify_findings_spends_budget_on_p0_before_p1():
    p1 = _finding(severity="P1", title="P1 candidate")
    p0 = _finding(severity="P0", title="P0 candidate")
    stub = _VerifyStub(_payload(findings=[p1, p0], decision="BLOCK"),
                       verdict="supported")
    report = _review(stub, verify_findings=True, verify_max_findings=1)

    assert len(stub.calls) == 2
    assert "P0 candidate" in stub.calls[1]["user"]
    assert report.finding_verification["checked"] == 1
    assert report.finding_verification["skipped"] == 1


def test_verify_findings_adapter_failure_marks_all_remaining_unresolved():
    p = _payload(findings=[_finding(title="first"), _finding(title="second")])
    stub = _RaisingVerifyStub(p, RuntimeError("gateway down"))
    report = _review(stub, verify_findings=True, verify_max_findings=2)

    assert len(stub.calls) == 4  # review + 3 bounded retries for the first candidate
    assert report.finding_verification["unresolved"] == 2
    assert report.finding_verification["checked"] == 1
    assert report.finding_verification["unattempted"] == 1
    assert [f.verification for f in report.findings] == ["unresolved", "unresolved"]
    assert all("unavailable" in f.verification_reason for f in report.findings)


def test_verify_findings_host_turn_required_propagates_without_retry():
    exc = HostTurnRequired("0" * 16, Path("/tmp/host-request.json"))
    stub = _RaisingVerifyStub(_payload(findings=[_finding()]), exc)
    with pytest.raises(HostTurnRequired):
        _review(stub, verify_findings=True)
    assert len(stub.calls) == 2  # review + one deterministic host signal


def test_verify_findings_rejects_legacy_prompt_styles():
    stub = _VerifyStub(_payload(findings=[_finding()]))
    agent = ReviewerSubAgent(tool_adapter=stub, prompt_style="concise",
                             verify_findings=True, regen_backoff_seconds=0.0)
    with pytest.raises(ValueError, match="engineering"):
        asyncio.run(agent.execute({
            "issue": "i", "pr_title": "t", "pr_diff": "",
        }))
    assert stub.calls == []


def test_verify_finding_prompt_bug_is_not_relabelled_as_verifier_outage(monkeypatch):
    stub = _VerifyStub(_payload(findings=[_finding()]))

    def boom(**kwargs):
        raise ValueError("slicer bug")

    monkeypatch.setattr(engineering_prompt, "finding_verifier_user_prompt", boom)
    with pytest.raises(ValueError, match="slicer bug"):
        _review(stub, verify_findings=True)


def test_finding_verifier_focuses_diff_on_candidate_file_over_budget():
    early = ("diff --git a/early.py b/early.py\n"
             "--- a/early.py\n+++ b/early.py\n@@ -1 +1 @@\n-" + "x" * 4000 + "\n+EARLY_NOISE\n")
    target = ("diff --git a/late.py b/late.py\n"
              "--- a/late.py\n+++ b/late.py\n@@ -1 +1 @@\n-" + "y" * 4000 + "\n+TARGET_NEEDLE\n")
    finding = {**_finding(), "location": "late.py:1"}
    out = engineering_prompt.finding_verifier_user_prompt(
        finding=finding, issue="i", pr_title="t", pr_body="",
        pr_diff=early + target, repo_context={}, diff_budget_chars=5000,
    )
    assert "TARGET_NEEDLE" in out
    assert "focused" in out.lower()


def test_finding_verifier_fills_budget_past_an_oversized_unrelated_block():
    huge = "diff --git a/huge.py b/huge.py\n" + "+" + "z" * 5000 + "\n"
    small = "diff --git a/small.py b/small.py\n@@ -1 +1 @@\n-old\n+SMALL_LATE_NEEDLE\n"
    out = engineering_prompt.finding_verifier_user_prompt(
        finding={**_finding(), "location": "absent.py:1"},
        issue="i", pr_title="t", pr_body="",
        pr_diff=huge + small, repo_context={}, diff_budget_chars=1000,
    )
    assert "SMALL_LATE_NEEDLE" in out
    assert "huge.py" not in out  # the oversized unrelated block is skipped, not fatal


def test_cmd_loop_passes_verify_findings_to_review_skill(monkeypatch):
    import swe_review
    import swe_review.cli as cli_mod

    captured = {}

    class FakeLoop:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def execute(self, **kwargs):
            return SimpleNamespace(payload={"stub": True})

    monkeypatch.setattr(swe_review, "LoopSkill", FakeLoop)
    args = build_parser().parse_args([
        "loop", "--issue", "i", "--tool", "shell", "--verify-findings",
    ])
    asyncio.run(cli_mod._cmd_loop(args))
    assert captured["review_skill"].subagent.verify_findings is True


def test_cmd_review_passes_verify_findings_to_review_skill(monkeypatch, tmp_path):
    import swe_review
    import swe_review.cli as cli_mod

    captured = {}

    class FakeReview:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def execute(self, **kwargs):
            return SimpleNamespace(payload={"stub": True})

    monkeypatch.setattr(swe_review, "ReviewSkill", FakeReview)
    pr = tmp_path / "pr.diff"
    pr.write_text("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n")
    args = build_parser().parse_args([
        "review", "--issue", "i", "--pr-diff", str(pr),
        "--tool", "shell", "--verify-findings",
    ])
    asyncio.run(cli_mod._cmd_review(args))
    assert captured["verify_findings"] is True


def test_loop_stops_when_request_changes_has_no_actionable_defects():
    class FakeReview:
        async def execute(self, **kwargs):
            return {"ok": True, "payload": {
                "decision": "request_changes", "confidence": 0.5,
                "defects": [], "findings": [], "token_usage": None,
            }, "raw": None, "message": ""}

    class ExplodingRevise:
        async def execute(self, **kwargs):
            raise AssertionError("reviser must not be called without defects")

    loop = LoopSubAgent(
        review_skill=FakeReview(), revise_skill=ExplodingRevise(),
        max_iterations=3,
    )
    result = asyncio.run(loop.execute({
        "issue": "i", "initial_pr": {"diff": "candidate", "title": "", "body": ""},
    }))

    assert result.success is False
    assert result.final_decision == "request_changes"
    assert result.total_iterations == 1
    assert "no actionable defects" in result.message or "without actionable defects" in result.message


@pytest.mark.parametrize("argv", [
    ["review", "--issue", "i", "--pr-diff", "-", "--verify-findings"],
    ["loop", "--issue", "i", "--verify-findings"],
])
def test_cli_exposes_verify_findings_flag(argv):
    args = build_parser().parse_args(argv)
    assert args.verify_findings is True


def test_review_skill_forwards_verify_findings_to_subagent():
    skill = ReviewSkill(tool_adapter=object(), verify_findings=True,
                        verify_max_findings=2)
    assert skill.subagent.verify_findings is True
    assert skill.subagent.verify_max_findings == 2


def test_review_skill_payload_includes_finding_verification():
    stub = _VerifyStub(_payload(findings=[_finding()]), verdict="supported")
    result = asyncio.run(ReviewSkill(
        tool_adapter=stub, verify_findings=True,
    ).execute(
        issue="fix crash in service",
        pr_title="fix: propagate parse errors",
        pr_diff="diff --git a/pkg/service.py b/pkg/service.py\n"
               "@@ -1 +1,2 @@\n-old\n+new\n",
    ))
    assert result.payload["finding_verification"]["supported"] == 1
    assert result.raw.findings[0].verification == "supported"
