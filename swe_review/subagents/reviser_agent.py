"""
Reviser SubAgent — code revision guided by structured review feedback.

Revision feedback level (three modes selectable per call):
  - "full_feedback"   (default): review provided structured defects[]
  - "minimal_feedback":         review said rejected but no defect details
  - "baseline":                  no review at all — previous attempt known not to resolve

Hard constraint: oracle / golden_patch / hidden tests are rejected at the
context level to keep the reviser self-sufficient.
"""

import asyncio
import json
from typing import Dict, Any, Optional, List, Tuple
from dataclasses import dataclass, asdict, field

from .engineering_prompt import strip_fences
from .diff_validation import validate_unified_diff
from .diff_sharding import plan_shards
from ..tools.base import accum_usage


REVISION_FEEDBACK_LEVELS = ("full_feedback", "minimal_feedback", "baseline")

_JSON_REPAIR_SYSTEM = (
    "You repair malformed JSON from a code revision response. Output ONE valid JSON "
    "object matching this revision schema: title, body, diff, changes_summary, "
    "addressed_defect_indices. Preserve every field and value, including every line "
    "of code in diff. Fix only JSON syntax (quotes, escapes, commas and brackets); "
    "do not change code or invent missing code, fields, defects, or content. If code "
    "is absent, leave diff empty rather than inventing it. No fences or commentary."
)


def _json_repair_user(raw_response: str, error: str) -> str:
    return (
        f"Repair this revision response after the error: {error}\n\n"
        f"{raw_response}\n\nOutput ONLY the corrected JSON object."
    )


def _diagnostic(attempt, phase, response, result, usage):
    text = response if isinstance(response, str) else str(response or "")
    error = result.parse_error
    if result.status == "failed" and not error:
        error = "revise produced no usable diff"
    return {
        "attempt": attempt,
        "phase": phase,
        "error": str(error)[:500] if error else None,
        "response_chars": len(text),
        "response_tail": text[-300:],
        "usage": dict(usage),
    }


def _diff_file_pairs(pr_diff):
    """Return actual old/new paths; diff --git tokens cannot represent spaces."""
    pairs = []
    lines = pr_diff.split("\n")
    for index, line in enumerate(lines[:-1]):
        if not line.startswith("--- ") or not lines[index + 1].startswith("+++ "):
            continue
        old_path = line[4:].split("\t", 1)[0]
        new_path = lines[index + 1][4:].split("\t", 1)[0]
        if old_path.startswith("a/"):
            old_path = old_path[2:]
        if new_path.startswith("b/"):
            new_path = new_path[2:]
        pairs.append((old_path, new_path))
    return pairs


def _diff_file_paths(pr_diff):
    return {
        path
        for pair in _diff_file_pairs(pr_diff)
        for path in pair
        if path and path != "/dev/null"
    }


def _scope_error(actual_segments, allowed_files):
    allowed_files = set(allowed_files)
    actual_files = set()
    segment_counts = {}
    for pair in actual_segments:
        # A rename is ONE segment touching both paths; a plain file has old == new.
        segment_paths = {
            path for path in pair if path and path != "/dev/null"
        }
        actual_files.update(segment_paths)
        for path in segment_paths:
            segment_counts[path] = segment_counts.get(path, 0) + 1
    problems = []
    outside = sorted(actual_files - allowed_files)
    missing = sorted(allowed_files - actual_files)
    duplicates = sorted(path for path, count in segment_counts.items() if count > 1)
    if outside:
        problems.append(f"out_of_scope_files: {', '.join(outside)}")
    if missing:
        problems.append(f"missing_files: {', '.join(missing)}")
    if duplicates:
        problems.append(f"duplicate_files: {', '.join(duplicates)}")
    return "; ".join(problems)


@dataclass
class RevisedPR:
    title: str
    body: str
    diff: str  # git-apply compatible unified diff
    changes_summary: str
    addressed_defect_indices: List[int]
    status: str  # "success" | "partial" | "failed"
    feedback_level: str = "full_feedback"  # which mode was used
    # Revision cost was invisible in `LoopResult.token_usage_total` for the same
    # reason as generation: only review usage was accumulated.
    token_usage: Optional[Dict[str, int]] = None
    # Adapter that actually produced this revision — carried on the RESULT, not
    # read back off the skill's constructor field, so the degradation judgement
    # has one source and cannot disagree with what really ran.
    tool_name: str = ""
    # One bounded entry per generate/repair call; response tails never exceed 300 chars.
    diagnostics: List[Dict[str, Any]] = field(default_factory=list)
    parse_error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ============================================================================
# Prompts
# ============================================================================

def _system_prompt_concise() -> str:
    return (
        "You are a code revision expert. You receive a candidate PR and a structured "
        "list of defects (severity / description / location / suggestion). Your job: "
        "produce a REVISED unified diff that addresses the defects with the MINIMUM "
        "necessary changes.\n\n"
        "## Hard Rules\n"
        "1. Output ONLY a JSON object — no markdown fences, no prose.\n"
        "2. `diff` MUST be a complete unified diff (with `diff --git` / `@@` hunks) that "
        "`git apply` accepts. Re-emit the WHOLE file hunks you touch; do NOT emit only "
        "fragments.\n"
        "3. Address ALL `high` severity defects; try to address `medium`; ignore `low` "
        "unless trivial.\n"
        "4. Do NOT introduce new files unless the suggestion explicitly requires it.\n"
        "5. Do NOT change function signatures unless the defect demands it.\n"
        "6. Prefer SUBTRACTION: when a defect is about over-engineering or redundancy, "
        "delete the redundant variable/branch/duplicate instead of adding another "
        "guard around it. Do not add a new flag to fix an existing flag.\n\n"
        "## Output Schema\n"
        "{\n"
        '  "title": "revised PR title",\n'
        '  "body": "what changed and why (1-3 sentences)",\n'
        '  "diff": "complete unified diff",\n'
        '  "changes_summary": "one-line summary",\n'
        '  "addressed_defect_indices": [0, 2]\n'
        "}"
    )


def _system_prompt_detailed() -> str:
    """Detailed revision prompt with explicit feedback-level framing."""
    return (
        "# Revision Task\n\n"
        "You are a code revision agent. You will be given a bug report and (optionally) "
        "a previous patch attempt and a code review. Use the review feedback to guide "
        "your revision. Address each defect identified in the review, focusing on HIGH "
        "severity issues first.\n\n"
        "## Output\n"
        "Output ONLY a JSON object (no markdown fences, no prose):\n"
        "{\n"
        '  "title": "short PR title",\n'
        '  "body": "what changed and why (1-3 sentences)",\n'
        '  "diff": "complete unified diff (git apply compatible)",\n'
        '  "changes_summary": "one-line summary",\n'
        '  "addressed_defect_indices": [list of 0-based defect indices you addressed]\n'
        "}\n\n"
        "## Constraints\n"
        "- `diff` MUST start with `diff --git` and contain `@@` hunks for every file touched.\n"
        "- Address every `high` severity defect; attempt every `medium`; ignore `low` "
        "unless trivial.\n"
        "- Do NOT change function signatures unless the defect requires it.\n"
        "- Keep the change MINIMAL — do not refactor unrelated code.\n\n"
        "## Anti-Bloat Rules (how to revise, not just what to fix)\n"
        "A revision that satisfies the review by ADDING more state, more flags or more "
        "branches has not fixed the problem — it has deepened it. Revising is the moment "
        "the complexity is cheapest to remove, so prefer subtraction:\n"
        "1. If a defect says the change is bloated / over-engineered, DELETE the offending "
        "variable, flag, branch or wrapper instead of adding a guard around it.\n"
        "2. If a defect mentions redundant or duplicated logic, reuse the existing helper "
        "or remove the duplicate — do not add a third copy.\n"
        "3. If a defect says old logic should have been replaced, delete the old path "
        "rather than keeping both behind a compatibility flag.\n"
        "4. Do not introduce a new boolean/state variable to make an existing one work; "
        "adjust the existing condition instead.\n"
        "5. A revision may DELETE more lines than it adds. Fewer lines with the same "
        "behaviour is a better revision than more lines explaining the old ones.\n"
        "- Do not sacrifice correctness, readability or type safety for a smaller diff."
    )


# Mode-specific user-message templates
def _user_prompt_baseline(issue, original_diff):
    return (
        f"## Bug Report\n{issue}\n\n"
        "## Previous Attempt (did NOT fully resolve the issue)\n"
        f"```diff\n{original_diff}\n```\n\n"
        "You may treat this as a starting point (apply it first in your head, then revise), "
        "or you may rewrite from scratch if the approach is wrong."
    )


def _user_prompt_minimal_feedback(issue, original_diff):
    return (
        f"## Bug Report\n{issue}\n\n"
        "## Previous Attempt (REJECTED, no specific feedback provided)\n"
        f"```diff\n{original_diff}\n```\n\n"
        "You may apply the previous attempt as a starting point and revise, or rewrite "
        "from scratch. A code reviewer rejected the attempt but did not provide specific "
        "feedback — you must identify and address the issues yourself."
    )


def _user_prompt_full_feedback(issue, original_diff, review_report):
    defects_block = json.dumps(review_report.get("defects", []), indent=2, ensure_ascii=False)
    decision_summary = review_report.get("decision", "request_changes")
    return (
        f"## Bug Report\n{issue}\n\n"
        "## Previous Attempt\n"
        f"```diff\n{original_diff}\n```\n\n"
        "## Code Review Feedback\n"
        f"Reviewer decision: {decision_summary}\n"
        f"Defects (self-contained; address HIGH first):\n"
        f"```json\n{defects_block}\n```\n\n"
        "Apply the previous attempt as a starting point. Then address each defect "
        "in the review, focusing on HIGH-severity issues."
    )


def _build_user_prompt_detailed(issue, original_title, original_body,
                                original_diff, review_report, feedback_level):
    if feedback_level == "full_feedback":
        return _user_prompt_full_feedback(issue=issue, original_diff=original_diff,
                                          review_report=review_report)
    if feedback_level == "minimal_feedback":
        return _user_prompt_minimal_feedback(issue=issue, original_diff=original_diff)
    if feedback_level == "baseline":
        return _user_prompt_baseline(issue=issue, original_diff=original_diff)
    raise ValueError(f"unknown feedback_level {feedback_level!r}")


# ============================================================================
# SubAgent
# ============================================================================

class ReviserSubAgent:
    """Revise a candidate PR given varying feedback levels."""

    def __init__(
        self,
        tool_adapter: Any = None,
        config: Optional[Dict[str, Any]] = None,
        prompt_style: str = "concise",
        feedback_level: str = "full_feedback",
        max_regen_attempts: int = 2,
        regen_backoff_seconds: float = 2.0,
        max_tokens: int = 4096,
        shard_budget_chars: int = 6000,
    ):
        # The reviser has no engineering-specific prompt; engineering-style
        # review feedback (P0-P4 findings mapped to defects) is evidence-rich,
        # so route it to the detailed revision prompt.
        if prompt_style == "engineering":
            prompt_style = "detailed"
        if prompt_style not in ("concise", "detailed"):
            raise ValueError(
                f"prompt_style must be concise or detailed, got {prompt_style!r}"
            )
        if feedback_level not in REVISION_FEEDBACK_LEVELS:
            raise ValueError(
                f"feedback_level must be one of {REVISION_FEEDBACK_LEVELS!r}, "
                f"got {feedback_level!r}"
            )
        self.tool_adapter = tool_adapter
        self.config = config or {}
        self.prompt_style = prompt_style
        self.feedback_level = feedback_level
        # Long-form answers flake intermittently on hosted gateways — the same
        # reason ReviewerSubAgent carries a bounded regen budget. Without it here,
        # ONE malformed reviser response ends the whole loop: the empty diff makes
        # LoopSubAgent break after the first review and discard the remaining
        # iteration budget (observed live: a 3-iteration run stopped at 1).
        self.max_regen_attempts = max(1, int(max_regen_attempts))
        self.regen_backoff_seconds = max(0.0, float(regen_backoff_seconds))
        self.max_tokens = max(1, int(max_tokens))
        # Zero deliberately disables revision sharding; a single oversized file stays whole.
        self.shard_budget_chars = max(0, int(shard_budget_chars))
        self.name = "reviser"
        self.capabilities = [
            "parse_feedback",
            "generate_fix",
            "validate_diff",
            "variable_feedback_levels",
        ]

    async def execute(self, context: Dict[str, Any]) -> RevisedPR:
        # Hard guards: oracle / golden_patch must never reach the reviser
        for forbidden in ("golden_patch", "gold_patch", "oracle", "test_info"):
            if forbidden in context:
                raise ValueError(
                    f"'{forbidden}' is not allowed in revision context."
                )

        issue = context.get("issue", "")
        original_title = context.get("original_pr_title", "")
        original_body = context.get("original_pr_body", "")
        original_diff = context.get("original_pr_diff", "")
        review_report = context.get("review_report") or {}
        prompt_style = context.get("prompt_style") or self.prompt_style
        if prompt_style == "engineering":
            prompt_style = "detailed"
        feedback_level = context.get("feedback_level") or self.feedback_level

        shards = []
        if self.shard_budget_chars and len(original_diff) > self.shard_budget_chars:
            shards = plan_shards(original_diff, self.shard_budget_chars)
        if len(shards) > 1 or (
            shards and len(_diff_file_pairs(shards[0].diff)) > 1
        ):
            result = await self._revise_sharded(
                issue, original_title, original_body, review_report,
                feedback_level, prompt_style, shards,
            )
        else:
            system_prompt, user_prompt = self._build_prompts(
                issue, original_title, original_body, original_diff,
                review_report, feedback_level, prompt_style,
            )
            result = await self._revise_once(
                system_prompt, user_prompt, original_title, original_body,
                feedback_level,
            )
        result.tool_name = str(getattr(self.tool_adapter, "name", "") or "")
        return result

    def _build_prompts(self, issue, original_title, original_body, original_diff,
                       review_report, feedback_level, prompt_style):
        if prompt_style == "detailed":
            return (
                _system_prompt_detailed(),
                _build_user_prompt_detailed(
                    issue=issue,
                    original_title=original_title,
                    original_body=original_body,
                    original_diff=original_diff,
                    review_report=review_report,
                    feedback_level=feedback_level,
                ),
            )
        return (
            _system_prompt_concise(),
            self._build_user_prompt_concise(
                issue=issue,
                original_title=original_title,
                original_body=original_body,
                original_diff=original_diff,
                review_report=review_report,
            ),
        )

    async def _revise_once(self, system_prompt, user_prompt, original_title,
                           original_body, feedback_level, allowed_files=None):
        """One revision request with bounded regen and one repair per attempt."""
        result: Optional[RevisedPR] = None
        usage_total: Dict[str, int] = {}
        diagnostics: List[Dict[str, Any]] = []
        previous_failure = ""
        for attempt in range(1, self.max_regen_attempts + 1):
            attempt_prompt = user_prompt
            if attempt > 1:
                # Pi and other adapters may cache identical prompts. A byte-identical
                # retry can replay the same malformed diff forever, so make the fresh
                # attempt explicit and carry the latest producer-side validation error.
                attempt_prompt += (
                    f"\n\n## Fresh regeneration attempt {attempt}\n"
                    f"The previous attempt failed producer validation: {previous_failure}\n"
                    "Generate a NEW response and correct that error; do not replay the "
                    "previous malformed JSON or diff."
                )
            response, usage = await self._call_ai(system_prompt, attempt_prompt)
            call_usage: Dict[str, int] = {}
            accum_usage(call_usage, usage)
            accum_usage(usage_total, call_usage)
            result = self._parse_response(
                response, original_title, original_body, feedback_level,
                allowed_files=allowed_files,
            )
            diagnostics.append(_diagnostic(
                attempt, "generate", response, result, call_usage,
            ))

            # Repair only JSON syntax. Well-formed JSON with a malformed or
            # out-of-scope diff needs a fresh generation, not a syntax-only rewrite.
            should_repair = (
                result.status == "failed"
                and bool(result.parse_error)
                and bool(self.tool_adapter)
                and result.parse_error.startswith("invalid JSON:")
            )
            if should_repair:
                repaired, repair_usage = await self._call_ai(
                    _JSON_REPAIR_SYSTEM,
                    _json_repair_user(response, result.parse_error),
                )
                single_repair_usage: Dict[str, int] = {}
                accum_usage(single_repair_usage, repair_usage)
                accum_usage(usage_total, single_repair_usage)
                repaired_result = self._parse_response(
                    repaired, original_title, original_body, feedback_level,
                    allowed_files=allowed_files,
                )
                diagnostics.append(_diagnostic(
                    attempt, "repair", repaired, repaired_result,
                    single_repair_usage,
                ))
                # The latest response owns the latest error, even when repair failed.
                result = repaired_result

            if result.status != "failed":
                break
            previous_failure = result.parse_error or result.changes_summary
            if attempt < self.max_regen_attempts:
                await asyncio.sleep(self.regen_backoff_seconds * attempt)

        assert result is not None
        result.token_usage = usage_total or None
        result.diagnostics = diagnostics
        return result

    async def _revise_sharded(self, issue, original_title, original_body,
                              review_report, feedback_level, prompt_style, shards):
        usage_total: Dict[str, int] = {}
        diagnostics: List[Dict[str, Any]] = []
        results: List[RevisedPR] = []
        for shard in shards:
            system_prompt, user_prompt = self._build_prompts(
                issue, original_title, original_body, shard.diff,
                review_report, feedback_level, prompt_style,
            )
            allowed_files = _diff_file_paths(shard.diff)
            files = ", ".join(f"`{path}`" for path in sorted(allowed_files))
            user_prompt += (
                f"\n\n## Shard Scope\nThis is revision shard {shard.index}/{shard.total}. "
                f"The full issue and ALL defects above are context, but you may modify "
                f"ONLY these files: {files}. Do not emit diff content for any other file. "
                "Your response MUST contain one diff block for EVERY listed file, exactly "
                "once, even when that file's revised content is unchanged. Omitting a file "
                "would silently delete its changes from the original candidate."
            )
            result = await self._revise_once(
                system_prompt, user_prompt, original_title, original_body,
                feedback_level, allowed_files=allowed_files,
            )
            accum_usage(usage_total, result.token_usage)
            for entry in result.diagnostics:
                diagnostics.append({**entry, "shard": shard.index})
            if result.status == "failed":
                return RevisedPR(
                    title=result.title,
                    body=result.body,
                    diff="",
                    changes_summary=(
                        f"revision shard {shard.index}/{shard.total} failed: "
                        f"{result.changes_summary}"
                    ),
                    addressed_defect_indices=[],
                    status="failed",
                    feedback_level=feedback_level,
                    token_usage=usage_total or None,
                    diagnostics=diagnostics,
                    parse_error=result.parse_error or "revision shard failed",
                )
            results.append(result)

        expected_files = {
            path for shard in shards for path in _diff_file_paths(shard.diff)
        }
        produced_segments = [
            segment
            for result in results
            for segment in _diff_file_pairs(result.diff)
        ]
        merge_problem = _scope_error(produced_segments, expected_files)
        merged_diff = ""
        if not merge_problem:
            for result in results:
                if merged_diff and not merged_diff.endswith("\n"):
                    merged_diff += "\n"
                merged_diff += result.diff
            merge_problem = validate_unified_diff(merged_diff)
        addressed = sorted({
            index
            for result in results
            for index in result.addressed_defect_indices
        })
        if merge_problem:
            return RevisedPR(
                title=results[0].title,
                body=results[0].body,
                diff="",
                changes_summary=f"merged revision failed validation: {merge_problem}",
                addressed_defect_indices=[],
                status="failed",
                feedback_level=feedback_level,
                token_usage=usage_total or None,
                diagnostics=diagnostics,
                parse_error=f"merged diff: {merge_problem}",
            )
        return RevisedPR(
            title=results[0].title,
            body=results[0].body,
            diff=merged_diff,
            changes_summary="; ".join(r.changes_summary for r in results),
            addressed_defect_indices=addressed,
            status="success" if all(r.status == "success" for r in results) else "partial",
            feedback_level=feedback_level,
            token_usage=usage_total or None,
            diagnostics=diagnostics,
        )

    def _build_user_prompt_concise(self, issue, original_title, original_body,
                                    original_diff, review_report):
        diff = original_diff
        if len(diff) > 50_000:
            diff = diff[:50_000] + "\n... (diff truncated)"
        defects_block = json.dumps(review_report.get("defects", []),
                                   indent=2, ensure_ascii=False)
        return (
            f"## Issue\n{issue}\n\n"
            f"## Original PR\n- Title: {original_title}\n- Description: {original_body or 'N/A'}\n\n"
            f"## Original Diff\n```diff\n{diff}\n```\n\n"
            f"## Review Defects to Address\n```json\n{defects_block}\n```\n\n"
            "## Your Task\n"
            "1. Solve every high severity defect.\n"
            "2. Solve as many medium severity defects as possible.\n"
            "3. Keep changes minimal.\n"
            "4. Do not introduce new bugs.\n\n"
            "Output ONLY the JSON."
        )

    async def _call_ai(self, system: str, user: str) -> Tuple[str, Dict[str, int]]:
        if self.tool_adapter:
            return await self.tool_adapter.chat(
                system=system, user=user, max_tokens=self.max_tokens, temperature=0.1,
            )
        return "{}", {}

    def _parse_response(self, response, original_title, original_body, feedback_level,
                        allowed_files=None):
        def failed(summary, error, data=None, addressed=None):
            data = data if isinstance(data, dict) else {}
            return RevisedPR(
                title=data.get("title") or f"Revised: {original_title or 'patch'}",
                body=data.get("body") or original_body or "",
                diff="",
                changes_summary=summary,
                addressed_defect_indices=[
                    i for i in (addressed or []) if isinstance(i, int)],
                status="failed",
                feedback_level=feedback_level,
                parse_error=str(error)[:500],
            )

        try:
            data = json.loads(strip_fences(response if isinstance(response, str) else ""))
        except (json.JSONDecodeError, TypeError) as exc:
            return failed("revise parse failed", f"invalid JSON: {exc}")
        if not isinstance(data, dict):
            return failed("revise parse failed", "revision response is not a JSON object")

        diff = data.get("diff", "") or ""
        if not isinstance(diff, str):
            return failed("revise parse failed", "revision diff is not a string", data)
        addressed = data.get("addressed_defect_indices") or []
        if not isinstance(addressed, list):
            addressed = []
        ok = diff.startswith(("diff ", "diff --git", "--- ")) and "@@" in diff

        # Reject corrupt hunk arithmetic at the producer; repository applicability
        # remains the verifier's responsibility.
        shape_problem = validate_unified_diff(diff) if diff.strip() else ""
        if shape_problem:
            return failed(
                f"revise rejected a malformed diff: {shape_problem}",
                shape_problem, data, addressed,
            )
        if allowed_files is not None and diff:
            scope_error = _scope_error(_diff_file_pairs(diff), allowed_files)
            if scope_error:
                return failed(
                    f"revise rejected shard scope: {scope_error}",
                    scope_error, data, addressed,
                )

        return RevisedPR(
            title=data.get("title") or f"Revised: {original_title or 'patch'}",
            body=data.get("body") or original_body or "",
            diff=diff,
            changes_summary=data.get("changes_summary") or "revised per review",
            addressed_defect_indices=[i for i in addressed if isinstance(i, int)],
            status=("success" if ok and addressed else ("partial" if diff else "failed")),
            feedback_level=feedback_level,
        )

    def get_capabilities(self):
        return self.capabilities

    def get_status(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "type": "reviser",
            "prompt_style": self.prompt_style,
            "feedback_level": self.feedback_level,
            "capabilities": self.capabilities,
        }
