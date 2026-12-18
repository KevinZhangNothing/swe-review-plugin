"""Zero-model review preview — what a review would be accountable for.

This is a read-only dry run of the deterministic parts of `ReviewerSubAgent`:
diff files, the shard plan, repository review rules and a chars/4 prompt-size
estimate. It never builds an adapter and never calls a model. Its file list is
the same `diff_paths_for_manifest` the coverage manifest uses, so preview and a
real run cannot disagree about what is in scope.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .subagents.diff_sharding import (
    DEFAULT_SHARD_BUDGET_CHARS,
    normalize_shard_budget,
    plan_shards,
    should_shard,
)
from .subagents.engineering_prompt import (
    detect_languages,
    system_prompt,
    user_prompt,
)
from .subagents.explorer_agent import ExplorerSubAgent
from .subagents.review_manifest import diff_paths_for_manifest


def _tokens(chars: int) -> int:
    """The same chars/4 convention the reviewers and adapters use."""
    return max(1, int(chars) // 4) if chars else 0


def build_review_preview(
    pr_diff: str,
    repo_path: Optional[str] = None,
    *,
    shard_large_diffs: bool = True,
    shard_budget_chars: int = DEFAULT_SHARD_BUDGET_CHARS,
) -> Dict[str, Any]:
    """Return the deterministic preflight for an engineering review.

    Never calls a model. `estimated_tokens` is a lower bound: it counts the
    system prompt, prompt framing and diff (chars/4) but not the explorer
    context or completion tokens.
    """
    pr_diff = pr_diff or ""
    budget = normalize_shard_budget(shard_budget_chars)
    selected = diff_paths_for_manifest(pr_diff)
    warnings: List[str] = []

    eligible = bool(shard_large_diffs)
    would_shard = eligible and should_shard(pr_diff, budget)
    if would_shard:
        raw_shards = plan_shards(pr_diff, budget)
        units = [shard.to_dict() for shard in raw_shards]
    elif pr_diff.strip():
        units = [{"index": 1, "total": 1, "files": list(selected),
                  "chars": len(pr_diff), "oversized": len(pr_diff) > budget}]
    else:
        units = []

    # --- prompt-size lower bound (no repo/explorer context included) --------
    languages = detect_languages(pr_diff)
    system_text = system_prompt(languages=languages)
    if would_shard:
        unit_diffs = [shard.diff for shard in raw_shards]
        unit_meta = [shard.to_dict() for shard in raw_shards]
    elif units:
        unit_diffs = [pr_diff]
        unit_meta = [units[0]]
    else:
        unit_diffs, unit_meta = [], []
    per_unit: List[int] = []
    for diff_text, meta in zip(unit_diffs, unit_meta):
        prompt = user_prompt(
            issue="", pr_title="", pr_body="", pr_diff=diff_text,
            repo_context={}, analysis={}, shard=meta if would_shard else None,
        )
        per_unit.append(_tokens(len(system_text) + len(prompt)))

    # --- repository-authored review rules (deterministic, bounded) ----------
    applied: List[Dict[str, Any]] = []
    skipped: List[Dict[str, str]] = []
    rules_truncated = False
    rule_chars = 0
    try:
        explorer = ExplorerSubAgent(repo_path=repo_path)
        rules, rules_truncated, skipped_paths = explorer.review_rules_for_diff(
            pr_diff, repo_path=repo_path)
        for rule in rules:
            content = rule.get("content") or ""
            rule_chars += len(content)
            applied.append({
                "path": rule.get("path", ""),
                "scope": rule.get("scope", ""),
                "chars": len(content),
                "sha256": rule.get("sha256", ""),
            })
        skipped = [
            {"path": path,
             "reason": "modified in this diff; untrusted as a review rule"}
            for path in skipped_paths
        ]
    except Exception as exc:  # preview must never fail on a repo-read edge
        warnings.append(
            f"review rules unavailable: {type(exc).__name__}: {str(exc)[:200]}")

    if pr_diff.strip() and not selected:
        warnings.append("diff has no file-shaped blocks; per-file coverage is empty")
    if not pr_diff.strip():
        warnings.append("empty diff — nothing to review")

    return {
        "prompt_style": "engineering",
        "diff_chars": len(pr_diff),
        "files": {"selected": selected, "excluded": []},
        "sharding": {
            "eligible": eligible,
            "would_shard": would_shard,
            "budget_chars": budget,
            "units": units,
        },
        "estimated_tokens": {
            "method": ("chars//4 — system prompt + prompt framing + diff only; "
                       "excludes explorer context, review rules and completion tokens"),
            "system_prompt": _tokens(len(system_text)),
            "diff_total": _tokens(len(pr_diff)),
            "rules": _tokens(rule_chars),
            "per_unit": per_unit,
            "review_call_lower_bound": max(per_unit) if per_unit else 0,
        },
        "rules": {
            "applied": applied,
            "skipped": skipped,
            "truncated": bool(rules_truncated),
        },
        "warnings": warnings,
    }
