"""Per-file review coverage manifest: model-external accounting.

The invariants:
  - every selected file ends in completed or failed — a missing outcome is
    recorded as `not_reviewed` rather than silently disappearing;
  - terminal_state is derived only from coverage, never from the model verdict;
  - a partial shard review never yields an approving decision;
  - the manifest is serialized with the report so callers can audit it.
"""

import json

import pytest

from _diff_fixtures import (
    BIG, BUDGET, SMALL, make_diff, payload_json as _payload, review as _review,
)
from swe_review.subagents.diff_sharding import plan_shards
from swe_review.subagents.review_manifest import (
    build_review_manifest,
    diff_paths_for_manifest,
)
from swe_review.subagents.reviewer_agent import DECISION_APPROVING


class _Adapter:
    """Shard-aware stub: `bad_shards` stay broken even through the repair round."""

    def __init__(self, bad_shards=(), synthesis=None, default="STILL GARBAGE"):
        self.bad_shards = set(bad_shards)
        self.synthesis = synthesis
        self.default = default
        self.prompts = []

    async def chat(self, system, user, max_tokens=4096, temperature=0.1):
        self.prompts.append(user)
        if "## Shape of the whole change" in user:
            return (self.synthesis if self.synthesis is not None
                    else _payload()), {"total_tokens": 5}
        if "## SHARD " not in user:
            return self.default, {"total_tokens": 2}
        idx = len([p for p in self.prompts if "## SHARD " in p])
        if idx in self.bad_shards:
            return "GARBAGE, not json", {"total_tokens": 3}
        return _payload(), {"total_tokens": 4}


# ---------------------------------------------------------------------------
# pure builder
# ---------------------------------------------------------------------------


def test_manifest_selected_file_without_outcome_is_not_silently_missing():
    m = build_review_manifest(["a.py", "b.py", "a.py"], completed=["a.py"])
    assert m["selected"] == ["a.py", "b.py"]
    assert m["completed"] == ["a.py"]
    assert m["complete"] is False
    assert m["terminal_state"] == "partial"
    assert m["coverage_rate"] == 0.5
    assert [(f["path"], f["class"]) for f in m["failed"]] == [
        ("b.py", "not_reviewed")
    ]


def test_manifest_is_complete_only_when_every_selected_file_completed():
    m = build_review_manifest(["a.py"], completed=["a.py"])
    assert m["complete"] is True
    assert m["terminal_state"] == "complete"
    assert m["coverage_rate"] == 1.0
    assert m["failed"] == []

    m = build_review_manifest(["a.py"])
    assert m["complete"] is False
    assert m["terminal_state"] == "failed"
    assert m["coverage_rate"] == 0.0


def test_manifest_failure_class_is_a_closed_vocabulary():
    with pytest.raises(ValueError):
        build_review_manifest(["a.py"], failed=[{
            "path": "a.py", "class": "wat", "reason": "x"}])


def test_manifest_excluded_files_are_outside_selected_coverage():
    m = build_review_manifest(
        ["a.py"], completed=["a.py"],
        excluded=[{"path": "logo.png", "reason": "binary"}],
    )
    assert m["complete"] is True
    assert m["excluded"] == [{"path": "logo.png", "reason": "binary"}]
    assert m["selected"] == ["a.py"]


def test_manifest_records_global_failure_without_a_file():
    m = build_review_manifest([], failed=[{"path": None, "class": "parse_error",
                                          "reason": "not JSON"}])
    assert m["complete"] is False
    assert m["terminal_state"] == "failed"
    assert m["coverage_rate"] == 0.0


def test_diff_paths_for_manifest_uses_file_block_paths():
    assert diff_paths_for_manifest(SMALL) == ["a.py"]
    assert diff_paths_for_manifest(make_diff(("x.py", 1), ("y.py", 1))) == ["x.py", "y.py"]


# ---------------------------------------------------------------------------
# integration: reviewer attaches the manifest
# ---------------------------------------------------------------------------


def test_single_call_report_serializes_a_complete_manifest():
    rep = _review(_Adapter(default=_payload()), SMALL)
    payload = rep.to_dict()
    m = payload["review_manifest"]
    assert m["selected"] == ["a.py"]
    assert m["completed"] == ["a.py"]
    assert m["complete"] is True
    assert m["terminal_state"] == "complete"


def test_single_call_parse_error_marks_every_selected_file_failed():
    rep = _review(_Adapter(default="definitely not json"), SMALL)
    m = rep.review_manifest
    assert all(f.get("reason") for f in m["failed"])
    assert m["complete"] is False
    assert m["completed"] == []
    assert [(f["path"], f["class"]) for f in m["failed"]] == [
        ("a.py", "parse_error")
    ]
    assert rep.decision not in DECISION_APPROVING
    payload = rep.to_dict()
    assert payload["review_manifest"]["terminal_state"] == "failed"
    assert payload["review_manifest"]["failed"][0]["class"] == "parse_error"


def test_sharded_partial_failure_marks_its_files_and_withholds_approval():
    shards = plan_shards(BIG, BUDGET)
    assert len(shards) >= 2
    adapter = _Adapter(bad_shards={2}, synthesis=_payload())
    rep = _review(adapter, BIG)
    m = rep.review_manifest
    assert all(f.get("reason") for f in m["failed"])
    assert m["complete"] is False
    assert m["terminal_state"] == "partial"
    expected_completed = {f for i, s in enumerate(shards) if i != 1
                          for f in s.files}
    assert set(m["completed"]) == expected_completed
    failed = {f["path"]: f["class"] for f in m["failed"]}
    assert all(failed[p] == "parse_error" for p in shards[1].files)
    assert rep.decision not in DECISION_APPROVING
    assert "coverage_gate" in rep.summary


def test_all_shards_failed_manifest_reports_failed_terminal_state():
    shards = plan_shards(BIG, BUDGET)
    adapter = _Adapter(bad_shards=set(range(1, len(shards) + 1)))
    rep = _review(adapter, BIG)
    m = rep.review_manifest
    assert all(f.get("reason") for f in m["failed"])
    assert m["complete"] is False
    assert m["terminal_state"] == "failed"
    assert m["completed"] == []
    assert len(m["failed"]) == sum(len(s.files) for s in shards)
    assert {f["class"] for f in m["failed"]} == {"parse_error"}


def test_approving_report_with_incomplete_coverage_is_downgraded():
    # A model-approved review whose manifest says coverage is incomplete must
    # not carry an approving decision out of the reviewer.
    from swe_review.subagents.review_manifest import build_review_manifest as build
    from swe_review.subagents.reviewer_agent import ReviewReport

    rep = ReviewReport(decision="approve", confidence=0.9,
                       review_manifest=build(["a.py", "b.py"], completed=["a.py"]))
    from swe_review.subagents import reviewer_agent as ra
    ra._enforce_coverage_gate(rep)
    assert rep.decision == "request_changes"
    assert "coverage_gate" in rep.summary


def test_complete_manifest_never_changes_an_approval():
    from swe_review.subagents.reviewer_agent import ReviewReport
    from swe_review.subagents.review_manifest import build_review_manifest as build
    from swe_review.subagents import reviewer_agent as ra

    rep = ReviewReport(decision="approve", confidence=0.9,
                       review_manifest=build(["a.py"], completed=["a.py"]))
    ra._enforce_coverage_gate(rep)
    assert rep.decision == "approve"
    assert "coverage_gate" not in rep.summary


class _TruncatedAdapter:
    """First response is cut off; the one-shot repair returns a marked payload."""

    def __init__(self):
        self.calls = 0
        data = json.loads(_payload())
        data["summary"]["overall_assessment"] = "repaired payload marker"
        self.full = json.dumps(data)

    async def chat(self, system, user, max_tokens=4096, temperature=0.1):
        self.calls += 1
        if self.calls == 1:
            return self.full[:-200], {"total_tokens": 5}
        return self.full, {"total_tokens": 5}


class _ShardErrorAdapter(_Adapter):
    async def chat(self, system, user, max_tokens=4096, temperature=0.1):
        if "## SHARD " in user and "c.py" in user:
            raise RuntimeError("gateway down")
        return await super().chat(system, user, max_tokens, temperature)


def test_truncated_response_marks_files_failed_and_withholds_approval():
    adapter = _TruncatedAdapter()
    rep = _review(adapter, SMALL)
    assert adapter.calls == 2  # review + one repair round
    assert rep.truncated_repair is True
    m = rep.review_manifest
    assert all(f.get("reason") for f in m["failed"])
    assert m["complete"] is False
    assert m["completed"] == []
    assert [(f["path"], f["class"]) for f in m["failed"]] == [
        ("a.py", "truncated_response")
    ]
    assert rep.summary["overall_assessment"] == "repaired payload marker"
    assert rep.decision not in DECISION_APPROVING
    assert "coverage_gate" in rep.summary


def test_shard_exception_marks_its_files_shard_error():
    shards = plan_shards(BIG, BUDGET)
    adapter = _ShardErrorAdapter()
    rep = _review(adapter, BIG, regen_backoff_seconds=0.0)
    m = rep.review_manifest
    assert all(f.get("reason") for f in m["failed"])
    assert m["complete"] is False
    assert m["terminal_state"] == "partial"
    failed = {f["path"]: f["class"] for f in m["failed"]}
    assert all(failed[p] == "shard_error" for p in shards[1].files)
    assert set(m["completed"]) == {f for i, s in enumerate(shards)
                                   if i != 1 for f in s.files}
    assert rep.decision not in DECISION_APPROVING
    assert "coverage_gate" in rep.summary


class _TruncatedSynthesisAdapter(_Adapter):
    """Shard reviews succeed; every synthesis answer is cut off."""

    async def chat(self, system, user, max_tokens=4096, temperature=0.1):
        if "## Shape of the whole change" in user:
            self.prompts.append(user)
            return _payload()[:-200], {"total_tokens": 5}
        return await super().chat(system, user, max_tokens, temperature)


def test_truncated_synthesis_falls_back_to_deterministic_aggregation():
    adapter = _TruncatedSynthesisAdapter()
    rep = _review(adapter, BIG)
    assert rep.aggregation_mode == "deterministic"
    assert "synthesis unavailable" in rep.summary["sharded_review"]
    assert rep.truncated_repair is False
    assert rep.review_manifest["complete"] is True
    assert rep.decision == "approve"
    assert "coverage_gate" not in rep.summary


def test_manifest_failure_reason_survives_the_builder():
    m = build_review_manifest(["a.py"], failed=[{
        "path": "a.py", "class": "parse_error", "reason": "boom"}])
    assert m["failed"][0]["reason"] == "boom"
    m = build_review_manifest(["a.py"])
    assert m["failed"][0]["reason"]


def test_manifest_rejects_blank_excluded_reason_and_selected_overlap():
    with pytest.raises(ValueError):
        build_review_manifest(["a.py"], completed=["a.py"],
                              excluded=[{"path": "a.py", "reason": ""}])
    with pytest.raises(ValueError):
        build_review_manifest(["a.py"], completed=["a.py"],
                              excluded=[{"path": "b.png", "reason": "  "}])
    with pytest.raises(ValueError):
        build_review_manifest(["a.py"], completed=["a.py"],
                              excluded=[{"path": "a.py", "reason": "binary"}])


def test_manifest_requires_reason_for_supplied_failure_entries():
    with pytest.raises(ValueError):
        build_review_manifest(["a.py"], failed=[{
            "path": "a.py", "class": "parse_error"}])
    with pytest.raises(ValueError):
        build_review_manifest(["a.py"], failed=[{
            "path": "a.py", "class": "parse_error", "reason": "  "}])
