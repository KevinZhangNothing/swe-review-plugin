"""Reviser JSON recovery and file-aligned long-diff sharding regressions."""

import asyncio
import json
from pathlib import Path

import pytest

from swe_review.skill import ReviseSkill
from swe_review.subagents.reviser_agent import RevisedPR, ReviserSubAgent
from swe_review.tools.host_adapter import HostTurnRequired


def _file_diff(path, old, new):
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        "@@ -1 +1 @@\n"
        f"-{old}\n"
        f"+{new}\n"
    )


def _rename_diff(old_path, new_path):
    return (
        f"diff --git a/{old_path} b/{new_path}\n"
        f"rename from {old_path}\n"
        f"rename to {new_path}\n"
        f"--- a/{old_path}\n"
        f"+++ b/{new_path}\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
    )


DIFF_A = _file_diff("a.py", "a = 1", "a = 2")
DIFF_B = _file_diff("b.py", "b = 1", "b = 2")
DEFECTS = [
    {"severity": "high", "description": "first defect"},
    {"severity": "medium", "description": "second defect"},
    {"severity": "low", "description": "third defect"},
]


def _response(diff, addressed=None, **overrides):
    payload = {
        "title": "revised",
        "body": "body",
        "diff": diff,
        "changes_summary": "summary",
        "addressed_defect_indices": [0] if addressed is None else addressed,
    }
    payload.update(overrides)
    return json.dumps(payload)


class _ScriptedAdapter:
    name = "scripted"

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def chat(self, system, user, max_tokens=4096, temperature=0.1):
        self.calls.append({
            "system": system,
            "user": user,
            "max_tokens": max_tokens,
            "temperature": temperature,
        })
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, tuple):
            return item
        return item, {"total_tokens": 1}


def _run(adapter, original_diff=DIFF_A, **kwargs):
    kwargs.setdefault("max_regen_attempts", 1)
    agent = ReviserSubAgent(
        tool_adapter=adapter,
        prompt_style="concise",
        regen_backoff_seconds=0,
        **kwargs,
    )
    return asyncio.run(agent.execute({
        "issue": "complete issue text",
        "original_pr_title": "original",
        "original_pr_body": "body",
        "original_pr_diff": original_diff,
        "review_report": {"decision": "request_changes", "defects": DEFECTS},
    }))


def test_revised_pr_diagnostics_are_backward_compatible():
    result = RevisedPR("t", "b", DIFF_A, "s", [0], "success")
    assert result.diagnostics == []
    assert result.parse_error is None


def test_small_diff_keeps_single_call_path():
    adapter = _ScriptedAdapter([_response(DIFF_A)])
    result = _run(adapter, shard_budget_chars=6000)
    assert result.status == "success"
    assert result.diff == DIFF_A
    assert len(adapter.calls) == 1
    assert "Shard Scope" not in adapter.calls[0]["user"]
    assert [d["phase"] for d in result.diagnostics] == ["generate"]


def test_two_files_over_budget_make_two_calls_and_merge_losslessly_in_order():
    original = DIFF_A + DIFF_B
    budget = max(len(DIFF_A), len(DIFF_B)) + 1
    revised_a = _file_diff("a.py", "a = 1", "a = 20")
    revised_b = _file_diff("b.py", "b = 1", "b = 20")
    adapter = _ScriptedAdapter([
        (_response(revised_a, [2, 0, 2]), {"total_tokens": 2}),
        (_response(revised_b, [1, 0]), {"total_tokens": 3}),
    ])

    result = _run(adapter, original, shard_budget_chars=budget)

    assert result.status == "success"
    assert result.diff == revised_a + revised_b
    assert result.addressed_defect_indices == [0, 1, 2]
    assert result.token_usage == {"total_tokens": 5}
    assert len(adapter.calls) == 2
    for index, path in enumerate(("a.py", "b.py")):
        prompt = adapter.calls[index]["user"]
        assert "complete issue text" in prompt
        assert all(defect["description"] in prompt for defect in DEFECTS)
        assert "Shard Scope" in prompt
        assert "ONLY" in prompt
        assert path in prompt
    assert [d["shard"] for d in result.diagnostics] == [1, 2]


def test_shard_prompt_requires_every_original_file_even_when_unchanged():
    adapter = _ScriptedAdapter([_response(DIFF_A), _response(DIFF_B)])
    result = _run(
        adapter,
        DIFF_A + DIFF_B,
        shard_budget_chars=max(len(DIFF_A), len(DIFF_B)) + 1,
    )

    assert result.status == "success"
    for call in adapter.calls:
        assert "MUST contain one diff block for EVERY listed file" in call["user"]
        assert "even when that file's revised content is unchanged" in call["user"]


def test_sharded_response_touching_another_file_is_rejected():
    adapter = _ScriptedAdapter([_response(DIFF_B)])
    result = _run(
        adapter,
        DIFF_A + DIFF_B,
        shard_budget_chars=max(len(DIFF_A), len(DIFF_B)) + 1,
    )
    assert result.status == "failed"
    assert result.diff == ""
    assert "out_of_scope" in result.parse_error
    assert len(adapter.calls) == 1


def test_single_shard_with_two_files_rejects_missing_file():
    # A long format-patch preamble can leave one shard containing both files.
    original = "format-patch preamble\n" + DIFF_A + DIFF_B
    budget = len(DIFF_A + DIFF_B) + 10
    adapter = _ScriptedAdapter([_response(DIFF_A)])

    result = _run(adapter, original, shard_budget_chars=budget)

    assert result.status == "failed"
    assert result.diff == ""
    assert "missing" in result.parse_error
    assert "b.py" in result.parse_error
    assert len(adapter.calls) == 1


def test_single_shard_rejects_duplicate_file_segment():
    original = "format-patch preamble\n" + DIFF_A + DIFF_B
    budget = len(DIFF_A + DIFF_B) + 10
    duplicated = DIFF_A + DIFF_A + DIFF_B
    adapter = _ScriptedAdapter([_response(duplicated)])

    result = _run(adapter, original, shard_budget_chars=budget)

    assert result.status == "failed"
    assert result.diff == ""
    assert "duplicate_files" in result.parse_error
    assert "a.py" in result.parse_error
    assert len(adapter.calls) == 1


def test_cross_shard_rename_ownership_conflict_is_rejected():
    rename_onto_next_shard = _rename_diff("a.py", "b.py")
    adapter = _ScriptedAdapter([
        _response(rename_onto_next_shard),
        _response(DIFF_B),
    ])
    result = _run(
        adapter,
        rename_onto_next_shard + DIFF_B,
        shard_budget_chars=max(len(rename_onto_next_shard), len(DIFF_B)) + 1,
    )
    assert result.status == "failed"
    assert result.diff == ""
    assert "duplicate_files" in result.parse_error
    assert "b.py" in result.parse_error


def test_rename_old_and_new_paths_pass_scope_gate():
    renamed = _rename_diff("old.py", "new.py")
    adapter = _ScriptedAdapter([
        _response(renamed),
        _response(DIFF_B),
    ])
    result = _run(
        adapter,
        renamed + DIFF_B,
        shard_budget_chars=max(len(renamed), len(DIFF_B)) + 1,
    )
    assert result.status == "success"
    assert result.diff == renamed + DIFF_B
    assert len(adapter.calls) == 2


def test_space_in_path_passes_scope_gate():
    spaced = _file_diff("dir/a file.py", "old", "new")
    adapter = _ScriptedAdapter([
        _response(spaced),
        _response(DIFF_B),
    ])
    result = _run(
        adapter,
        spaced + DIFF_B,
        shard_budget_chars=max(len(spaced), len(DIFF_B)) + 1,
    )
    assert result.status == "success"
    assert result.diff == spaced + DIFF_B
    assert len(adapter.calls) == 2


def test_scope_violation_uses_fresh_regen_without_repair():
    adapter = _ScriptedAdapter([
        _response(DIFF_B),
        _response(DIFF_A),
        _response(DIFF_B),
    ])
    result = _run(
        adapter,
        DIFF_A + DIFF_B,
        shard_budget_chars=max(len(DIFF_A), len(DIFF_B)) + 1,
        max_regen_attempts=2,
    )
    assert result.status == "success"
    assert result.diff == DIFF_A + DIFF_B
    assert len(adapter.calls) == 3
    assert [d["phase"] for d in result.diagnostics] == [
        "generate", "generate", "generate",
    ]
    assert [d["shard"] for d in result.diagnostics] == [1, 1, 2]


def test_one_failed_shard_fails_whole_revision_with_empty_diff():
    adapter = _ScriptedAdapter([
        _response(DIFF_A),
        "not JSON",
        "still not JSON",
    ])
    result = _run(
        adapter,
        DIFF_A + DIFF_B,
        shard_budget_chars=max(len(DIFF_A), len(DIFF_B)) + 1,
    )
    assert result.status == "failed"
    assert result.diff == ""
    assert len(adapter.calls) == 3
    assert result.token_usage == {"total_tokens": 3}


def test_single_oversized_file_is_not_split():
    oversized = _file_diff("huge.py", "old", "x" * 200)
    adapter = _ScriptedAdapter([_response(oversized)])
    result = _run(adapter, oversized, shard_budget_chars=50)
    assert result.status == "success"
    assert result.diff == oversized
    assert len(adapter.calls) == 1
    assert "Shard Scope" not in adapter.calls[0]["user"]


def test_zero_shard_budget_disables_sharding():
    adapter = _ScriptedAdapter([_response(DIFF_A + DIFF_B)])
    result = _run(adapter, DIFF_A + DIFF_B, shard_budget_chars=0)
    assert result.status == "success"
    assert result.diff == DIFF_A + DIFF_B
    assert len(adapter.calls) == 1
    assert "Shard Scope" not in adapter.calls[0]["user"]


def test_max_tokens_reaches_adapter_and_revise_skill_forwards_limits():
    adapter = _ScriptedAdapter([_response(DIFF_A)])
    skill = ReviseSkill(
        tool_adapter=adapter,
        prompt_style="concise",
        max_tokens=123,
        shard_budget_chars=0,
    )
    result = asyncio.run(skill.execute(
        issue="i",
        original_pr_title="t",
        original_pr_diff=DIFF_A,
        review_report={"defects": DEFECTS},
    ))
    assert result.ok is True
    assert adapter.calls[0]["max_tokens"] == 123
    assert skill.subagent.max_tokens == 123
    assert skill.subagent.shard_budget_chars == 0


def test_malformed_generate_response_gets_one_syntax_only_repair():
    malformed = '{"title": "broken", "diff": "unterminated}'
    adapter = _ScriptedAdapter([
        (malformed, {"prompt_tokens": 2, "total_tokens": 4}),
        (_response(DIFF_A), {"prompt_tokens": 3, "total_tokens": 5}),
    ])
    result = _run(adapter)

    assert result.status == "success"
    assert result.diff == DIFF_A
    assert result.parse_error is None
    assert len(adapter.calls) == 2
    repair = adapter.calls[1]
    assert malformed in repair["user"]
    assert "addressed_defect_indices" in repair["system"]
    assert "only JSON syntax" in repair["system"]
    assert "invent" in repair["system"].lower()
    assert [(d["attempt"], d["phase"]) for d in result.diagnostics] == [
        (1, "generate"), (1, "repair"),
    ]
    assert result.diagnostics[0]["error"]
    assert result.diagnostics[1]["error"] is None
    assert result.token_usage == {"prompt_tokens": 5, "total_tokens": 9}
    assert [d["usage"]["total_tokens"] for d in result.diagnostics] == [4, 5]


def test_structural_diff_failure_uses_fresh_regen_not_json_repair():
    malformed_diff = DIFF_A.replace("@@ -1 +1 @@", "@@ -1,2 +1 @@")
    adapter = _ScriptedAdapter([
        _response(malformed_diff),
        _response(DIFF_A),
    ])
    result = _run(adapter, max_regen_attempts=2)
    assert result.status == "success"
    assert len(adapter.calls) == 2
    assert [d["phase"] for d in result.diagnostics] == ["generate", "generate"]


def test_fresh_regen_changes_prompt_and_carries_latest_validation_error():
    malformed_diff = DIFF_A.replace("@@ -1 +1 @@", "@@ -1,2 +1 @@")
    adapter = _ScriptedAdapter([
        _response(malformed_diff),
        _response(DIFF_A),
    ])

    result = _run(adapter, max_regen_attempts=2)

    assert result.status == "success"
    assert len(adapter.calls) == 2
    assert adapter.calls[0]["user"] != adapter.calls[1]["user"]
    assert "fresh regeneration attempt 2" in adapter.calls[1]["user"].lower()
    assert "declares" in adapter.calls[1]["user"]
    assert "hunk" in adapter.calls[1]["user"]


def test_failed_repair_replaces_stale_generate_error_and_keeps_evidence():
    malformed_diff = DIFF_A.replace("@@ -1 +1 @@", "@@ -1,2 +1 @@")
    adapter = _ScriptedAdapter([
        ("not JSON", {"prompt_tokens": 1, "total_tokens": 2}),
        (_response(malformed_diff), {"prompt_tokens": 3, "total_tokens": 4}),
    ])

    result = _run(adapter)

    assert result.status == "failed"
    assert result.diff == ""
    assert "hunk at line" in result.parse_error
    assert "invalid JSON" not in result.parse_error
    assert result.token_usage == {"prompt_tokens": 4, "total_tokens": 6}
    assert [d["phase"] for d in result.diagnostics] == ["generate", "repair"]
    assert result.diagnostics[0]["error"].startswith("invalid JSON:")
    assert result.diagnostics[1]["error"] == result.parse_error
    assert [d["usage"]["total_tokens"] for d in result.diagnostics] == [2, 4]


def test_continuous_failures_record_bounded_diagnostics_and_all_usage():
    responses = [
        (text, {"prompt_tokens": index, "total_tokens": index * 10})
        for index, text in enumerate((
            "x" * 350,
            "bad repair one",
            "bad generate two",
            "bad repair two",
        ), start=1)
    ]
    adapter = _ScriptedAdapter(responses)
    result = _run(adapter, max_regen_attempts=2)

    assert result.status == "failed"
    assert result.diff == ""
    assert result.parse_error
    assert len(adapter.calls) == 4
    assert len(result.diagnostics) == 4
    assert [(d["attempt"], d["phase"]) for d in result.diagnostics] == [
        (1, "generate"), (1, "repair"), (2, "generate"), (2, "repair"),
    ]
    assert [d["response_chars"] for d in result.diagnostics] == [
        350, 14, 16, 14,
    ]
    assert result.diagnostics[0]["response_tail"] == "x" * 300
    assert all(len(d["response_tail"]) <= 300 for d in result.diagnostics)
    assert all(d["error"] for d in result.diagnostics)
    assert [d["usage"] for d in result.diagnostics] == [
        response[1] for response in responses
    ]
    assert result.token_usage == {"prompt_tokens": 10, "total_tokens": 100}


def test_host_control_exception_during_repair_propagates():
    control = HostTurnRequired("0" * 16, Path("/tmp/reviser-request.json"))
    adapter = _ScriptedAdapter(["not JSON", control])
    with pytest.raises(HostTurnRequired) as caught:
        _run(adapter)
    assert caught.value is control
    assert len(adapter.calls) == 2
