"""Re-review closure gate: prior P0/P1 findings must be explicitly cleared."""

import asyncio
import json

import pytest

from swe_review import ReviewSkill
from swe_review.subagents.loop_agent import LoopSubAgent, _update_outstanding_blockers
from swe_review.subagents.reviewer_agent import (
    _parse_prior_closure_verification,
    ReviewerSubAgent,
    SCORE_DIMENSIONS,
)

CANDIDATE = ("diff --git a/pkg/service.py b/pkg/service.py\n"
             "@@ -1 +1,2 @@\n-old\n+new\n")


def _scores(total: int = 100):
    remaining, scores = total, {}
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


def _review_payload(decision: str = "APPROVE", findings=None):
    return {
        "decision": decision,
        "confidence": 0.9,
        "summary": {"problem": "p", "solution": "s", "overall_assessment": "a"},
        "scores": _scores(100),
        "total_score": 100,
        "hard_gate": {"triggered": False, "reason": ""},
        "findings": [] if findings is None else findings,
    }


def _closure_payload(verdict: str, quote: str = "new", severity: str = ""):
    if verdict == "unverified":
        return {"verdict": verdict, "reason": "the material is insufficient"}
    payload = {
        "verdict": verdict,
        "reason": ("the new guard handles the malformed input"
                   if verdict in ("fixed", "refuted")
                   else "the missing guard is still present"),
        "evidence": [{"quote": quote}],
    }
    if verdict == "still_present" and severity:
        payload["severity"] = severity
    return payload


class _ClosureStub:
    """First call = fresh review; later calls = prior-finding closure verdicts."""

    def __init__(self, review_payload, verdict: str = "fixed", quote: str = "new",
                 severity: str = "", raw_closure=None, raise_on_closure=None):
        self.review_payload = review_payload
        self.verdict = verdict
        self.quote = quote
        self.severity = severity
        self.raw_closure = raw_closure
        self.raise_on_closure = raise_on_closure
        self.calls = []

    async def chat(self, system, user, **kwargs):
        self.calls.append({"system": system, "user": user, **kwargs})
        if len(self.calls) == 1:
            return json.dumps(self.review_payload), {"prompt_tokens": 10,
                                                       "completion_tokens": 20}
        if self.raise_on_closure is not None:
            raise self.raise_on_closure
        if self.raw_closure is not None:
            return self.raw_closure, {"prompt_tokens": 3, "completion_tokens": 5}
        return json.dumps(_closure_payload(self.verdict, self.quote,
                                           self.severity)), {
            "prompt_tokens": 3, "completion_tokens": 5}


def _run(stub, prior_findings):
    agent = ReviewerSubAgent(
        tool_adapter=stub, prompt_style="engineering", regen_backoff_seconds=0.0,
    )
    return asyncio.run(agent.execute({
        "issue": "fix crash in service",
        "pr_title": "fix: propagate parse errors",
        "pr_diff": CANDIDATE,
        "prior_findings": prior_findings,
    }))


def test_no_prior_findings_means_no_closure_call():
    stub = _ClosureStub(_review_payload())
    report = _run(stub, [])
    assert len(stub.calls) == 1
    assert report.decision == "approve"
    assert report.re_review == {}
    assert "re_review" not in report.to_dict()


def test_closure_not_run_when_fresh_review_does_not_approve():
    """The fresh review is independent: no prior findings go into its prompt."""
    stub = _ClosureStub(_review_payload("REQUEST_CHANGES", [_finding()]))
    report = _run(stub, [_finding()])
    assert len(stub.calls) == 1
    assert report.decision == "request_changes"
    assert report.re_review == {}
    assert "prior finding" not in stub.calls[0]["user"].lower()


def test_closure_fixed_clears_prior_blocker_and_keeps_approval():
    stub = _ClosureStub(_review_payload())
    report = _run(stub, [dict(_finding(), id="F1")])
    assert len(stub.calls) == 2
    closure_prompt = stub.calls[1]["user"]
    assert "Prior review finding" in closure_prompt
    assert "null dereference on error path" in closure_prompt
    assert report.decision == "approve"
    assert report.findings == []
    assert report.re_review["cleared"] == 1
    assert report.re_review["still_present"] == 0
    assert report.re_review["unverified"] == 0
    record = report.re_review["verdicts"][0]
    assert record["id"] == "F1"
    assert record["status"] == "cleared"
    assert record["evidence"][0]["quote"] == "new"
    assert report.re_review["decision_before"] == "approve"
    assert report.re_review["decision_after"] == "approve"


@pytest.mark.parametrize("verdict,expected_status", [
    ("still_present", "still_present"),
    ("unverified", "unverified"),
])
def test_uncleared_prior_blocker_reopens_finding_and_withholds_approval(
        verdict, expected_status):
    stub = _ClosureStub(_review_payload(), verdict=verdict)
    report = _run(stub, [dict(_finding(), id="F1")])
    assert report.decision == "request_changes"
    assert len(report.findings) == 1
    reopened = report.findings[0]
    assert reopened.severity == "P1"
    assert reopened.title == "null dereference on error path"
    assert reopened.verification == ("supported" if verdict == "still_present"
                                    else "unresolved")
    assert report.defects[0].description.startswith("null dereference")
    assert report.re_review[expected_status] == 1
    assert report.re_review["decision_before"] == "approve"
    assert report.re_review["decision_after"] == "request_changes"
    assert "approval withheld" in report.summary["re_review_gate"]


def test_prior_p0_reopens_as_block():
    stub = _ClosureStub(_review_payload(), verdict="still_present")
    report = _run(stub, [dict(_finding("P0"), id="F1")])
    assert report.decision == "block"


def test_closure_quote_must_exist_in_the_supplied_current_material():
    stub = _ClosureStub(_review_payload(), verdict="fixed",
                        quote="a line the verifier never saw")
    report = _run(stub, [dict(_finding(), id="F1")])
    assert report.decision == "request_changes"
    assert report.re_review["unverified"] == 1
    assert report.re_review["cleared"] == 0


@pytest.mark.parametrize("raw", ["not json", "{}",
                                 '{"verdict":"fixed","reason":"r","evidence":[]}'] )
def test_malformed_closure_verdict_fails_closed(raw):
    stub = _ClosureStub(_review_payload(), raw_closure=raw)
    report = _run(stub, [dict(_finding(), id="F1")])
    assert report.re_review["unverified"] == 1
    assert report.decision == "request_changes"


def test_closure_verifier_failure_is_unverified_not_cleared():
    stub = _ClosureStub(_review_payload(), raise_on_closure=RuntimeError("boom"))
    report = _run(stub, [dict(_finding(), id="F1")])
    assert report.decision == "request_changes"
    assert report.re_review["unverified"] == 1
    assert report.re_review["skipped"] == 0


def test_closure_only_checks_blocking_prior_findings():
    stub = _ClosureStub(_review_payload())
    report = _run(stub, [dict(_finding("P2"), id="F1")])
    assert len(stub.calls) == 1  # a P2 creates no approval gate
    assert report.re_review == {}


def test_review_skill_forwards_prior_findings_and_payload_has_re_review():
    stub = _ClosureStub(_review_payload())
    skill = ReviewSkill(tool_adapter=stub)
    result = asyncio.run(skill.execute(
        issue="i", pr_title="t", pr_diff=CANDIDATE,
        prior_findings=[dict(_finding(), id="F1")],
    ))
    assert result.payload["re_review"]["cleared"] == 1
    assert "Prior review finding" in stub.calls[1]["user"]


# ---------------------------------------------------------------------------
# Loop ledger: blockers persist across revisions and only a cleared verdict drops
# ---------------------------------------------------------------------------

class _RecordingReview:
    def __init__(self, responses):
        self.responses = list(responses)
        self.kwargs = []

    async def execute(self, **kw):
        self.kwargs.append(kw)
        return self.responses[len(self.kwargs) - 1]


class _OkRevise:
    def __init__(self):
        self.calls = 0

    async def execute(self, **kw):
        self.calls += 1
        return {"status": "success", "diff": CANDIDATE, "title": "t",
                "body": "", "changes_summary": "ok"}


class _PassingVerifier:
    async def execute(self, **kw):
        return {"passed": True, "patch_applied": True, "confidence": 0.9,
                "details": "fake", "resolution_status": "resolved",
                "test_results": [], "evidence_level": "tests_passed"}


def _reject(findings):
    return {
        "decision": "request_changes", "confidence": 0.8,
        "defects": [{"severity": "high", "description": f["title"],
                     "location": f["location"], "suggestion": "fix"}
                    for f in findings],
        "findings": findings, "token_usage": None,
    }


def _approve():
    return {"decision": "approve", "confidence": 0.9, "defects": [],
            "findings": [], "token_usage": None}


def test_loop_passes_previous_blockers_to_next_review_and_only_then_is_cleared():
    review = _RecordingReview([_reject([_finding()]), _approve()])
    revise = _OkRevise()
    loop = LoopSubAgent(review_skill=review, revise_skill=revise,
                        verifier_skill=_PassingVerifier(), max_iterations=3)
    result = asyncio.run(loop.execute({
        "issue": "i", "initial_pr": {"diff": CANDIDATE, "title": "", "body": ""},
    }))
    assert result.success is True
    assert revise.calls == 1
    assert "prior_findings" not in review.kwargs[0]
    prior = review.kwargs[1]["prior_findings"]
    assert [p["title"] for p in prior] == ["null dereference on error path"]
    assert prior[0]["id"] == "F1"
    assert result.iterations[0].audit["outstanding_blockers"][0]["severity"] == "P1"


def test_loop_ledger_keeps_older_blocker_when_a_later_review_omits_it():
    a = _finding(title="old blocker A")
    b = _finding(severity="P0", title="new blocker B")
    review = _RecordingReview([_reject([a]), _reject([b]), _approve()])
    loop = LoopSubAgent(review_skill=review, revise_skill=_OkRevise(),
                        verifier_skill=_PassingVerifier(), max_iterations=4)
    result = asyncio.run(loop.execute({
        "issue": "i", "initial_pr": {"diff": CANDIDATE, "title": "", "body": ""},
    }))
    assert result.success is True
    third_prior = review.kwargs[2]["prior_findings"]
    assert {p["title"] for p in third_prior} == {"old blocker A", "new blocker B"}
    assert {p["id"] for p in third_prior} == {"F1", "F2"}


def test_update_outstanding_blockers_drops_cleared_ids_and_renumbers():
    a = dict(_finding(title="A"), id="F1")
    b = dict(_finding(title="B"), id="F2")
    out = _update_outstanding_blockers([a, b], {
        "findings": [],
        "re_review": {"verdicts": [{"id": "F1", "status": "cleared"}]},
    })
    assert [e["title"] for e in out] == ["B"]
    assert out[0]["id"] == "F1"


def test_parse_prior_closure_accepts_only_grounded_verdict_shapes():
    assert _parse_prior_closure_verification(
        json.dumps(_closure_payload("fixed"))) == {
        "verdict": "fixed", "reason": "the new guard handles the malformed input",
        "severity": "", "evidence": [{"quote": "new"}],
    }
    parsed = _parse_prior_closure_verification(
        json.dumps(_closure_payload("still_present", severity="P2")))
    assert parsed["verdict"] == "still_present"
    assert parsed["severity"] == "P2"
    bad = _parse_prior_closure_verification(json.dumps({
        "verdict": "still_present", "reason": "r",
        "severity": "urgent", "evidence": [{"quote": "new"}]}))
    assert bad["severity"] == ""
    assert _parse_prior_closure_verification("nope")["verdict"] == "unverified"
    assert _parse_prior_closure_verification(
        json.dumps({"verdict": "maybe", "reason": "r"}))["verdict"] == "unverified"
    assert _parse_prior_closure_verification(
        json.dumps({"verdict": "fixed", "reason": "r", "evidence": []})
    )["verdict"] == "unverified"


def test_closure_refuted_clears_prior_blocker_and_keeps_approval():
    stub = _ClosureStub(_review_payload(), verdict="refuted")
    report = _run(stub, [dict(_finding(), id="F1")])
    assert report.decision == "approve"
    assert report.findings == []
    assert report.re_review["cleared"] == 1
    assert report.re_review["refuted"] == 1
    assert report.re_review["verdicts"][0]["status"] == "cleared"


def test_closure_severity_downgrade_does_not_block_approval():
    stub = _ClosureStub(_review_payload(), verdict="still_present", severity="P2")
    report = _run(stub, [dict(_finding(), id="F1")])
    assert report.decision == "approve"
    assert report.re_review["downgraded"] == 1
    assert report.re_review["still_present"] == 0
    assert [f.severity for f in report.findings] == ["P2"]
    assert report.re_review["verdicts"][0]["prior_severity"] == "P1"
    assert report.re_review["verdicts"][0]["severity"] == "P2"


def test_closure_severity_escalation_blocks_approval():
    stub = _ClosureStub(_review_payload(), verdict="still_present", severity="P0")
    report = _run(stub, [dict(_finding(), id="F1")])
    assert report.decision == "block"
    assert report.findings[0].severity == "P0"


def test_closure_missing_severity_falls_back_to_prior_blocking_severity():
    stub = _ClosureStub(_review_payload(), verdict="still_present")
    report = _run(stub, [dict(_finding(), id="F1")])
    assert report.decision == "request_changes"
    assert report.re_review["verdicts"][0]["severity"] == "P1"


def test_update_outstanding_blockers_drops_downgraded_entries():
    a = dict(_finding(title="A"), id="F1")
    out = _update_outstanding_blockers([a], {
        "findings": [],
        "re_review": {"verdicts": [{"id": "F1", "status": "downgraded"}]},
    })
    assert out == []


def test_update_outstanding_blockers_survives_line_shift_and_refreshes_location():
    ledger = [dict(_finding(title="A"), id="F1", location="pkg/service.py:10")]
    out = _update_outstanding_blockers(ledger, {
        "findings": [dict(_finding(title="A"), location="pkg/service.py:99")],
        "re_review": {},
    })
    assert len(out) == 1
    assert out[0]["location"] == "pkg/service.py:99"
    assert out[0]["id"] == "F1"

def test_update_outstanding_blockers_survives_line_shift_with_grounded_location():
    ledger = [dict(_finding(title="A"), id="F1",
                  location="pkg/service.py:10 [verified]")]
    out = _update_outstanding_blockers(ledger, {
        "findings": [dict(_finding(title="A"),
                          location="pkg/service.py:99 [verified]")],
        "re_review": {},
    })
    assert len(out) == 1
    assert out[0]["id"] == "F1"
    assert out[0]["location"] == "pkg/service.py:99 [verified]"


def test_update_outstanding_blockers_keeps_distinct_same_title_issues():
    a = dict(_finding(title="A"), id="F1")
    b = dict(_finding(title="A"), observation="a different defect entirely")
    out = _update_outstanding_blockers([a], {
        "findings": [b],
        "re_review": {},
    })
    assert len(out) == 2
    assert out[0]["id"] == "F1"
    assert out[1]["id"] == "F2"