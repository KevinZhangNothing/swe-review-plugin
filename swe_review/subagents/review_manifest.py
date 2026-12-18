"""Per-file review coverage manifest — accounting that lives outside the model.

The reviewer cannot be trusted to say how much of the change it actually
covered: an adapter exception or an unparseable shard leaves files silently
outside the verdict. This module builds the ledger a caller can audit:

  - selected:   files the review is accountable for
  - completed:  files whose review produced a usable report
  - failed:     files with a terminal failure class (never dropped silently)
  - excluded:   files deliberately not selected, with the reason

`terminal_state` is derived from the ledger only — never from the model
verdict. A selected file with no recorded outcome becomes `not_reviewed`; an
accounting gap must stay visible instead of vanishing.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Sequence

from .diff_sharding import split_file_blocks
from .engineering_prompt import parse_diff_files

#: Closed vocabulary of failure classes for a manifest entry.
FAILURE_CLASSES = (
    "parse_error",        # the model response could not be parsed
    "shard_error",        # a shard review raised before producing a report
    "truncated_response", # the response was cut off; the tail is unverified
    "budget_exhausted",   # skipped because the token budget ran out
    "not_reviewed",       # selected but no terminal outcome was recorded
)


def _ordered_unique(items: Iterable[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for item in items:
        if not item or item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def build_review_manifest(
    selected: Sequence[str],
    *,
    completed: Sequence[str] = (),
    failed: Sequence[Dict[str, Any]] = (),
    excluded: Sequence[Dict[str, Any]] = (),
) -> Dict[str, Any]:
    """Build the coverage ledger. Pure; every output field is derived."""
    selected_paths = _ordered_unique(selected)

    failure_entries: List[Dict[str, Any]] = []
    seen_failures = set()
    failed_paths = set()
    for item in failed:
        if not isinstance(item, dict):
            raise TypeError("failed entries must be dicts with path/class")
        cls = item.get("class")
        if cls not in FAILURE_CLASSES:
            raise ValueError(
                f"unknown failure class {cls!r}; expected one of {FAILURE_CLASSES!r}"
            )
        raw_path = item.get("path")
        path = None if raw_path is None else str(raw_path)
        key = (path, cls)
        if key in seen_failures:
            continue
        seen_failures.add(key)
        reason = str(item.get("reason") or "").strip()
        if not reason:
            raise ValueError("failed entries need a non-empty reason")
        entry: Dict[str, Any] = {"path": path, "class": cls, "reason": reason}
        failure_entries.append(entry)
        if path is not None:
            failed_paths.add(path)

    completed_input = {str(p) for p in completed}
    completed_paths = [
        p for p in selected_paths
        if p in completed_input and p not in failed_paths
    ]

    # An accounting gap is a failure, not an omission.
    for path in selected_paths:
        if path in completed_paths or path in failed_paths:
            continue
        failure_entries.append({
            "path": path,
            "class": "not_reviewed",
            "reason": "selected but no terminal outcome was recorded",
        })

    if not failure_entries:
        terminal = "complete"
    elif completed_paths:
        terminal = "partial"
    else:
        terminal = "failed"

    if selected_paths:
        coverage_rate = round(len(completed_paths) / len(selected_paths), 4)
    else:
        coverage_rate = 1.0 if terminal == "complete" else 0.0

    excluded_entries: List[Dict[str, str]] = []
    for item in excluded:
        if not isinstance(item, dict):
            raise ValueError("excluded entries need a non-empty path and a reason")
        path = str(item.get("path") or "").strip()
        reason = str(item.get("reason") or "").strip()
        if not path or not reason:
            raise ValueError("excluded entries need a non-empty path and a reason")
        if path in set(selected_paths):
            raise ValueError("an excluded path must not also be selected for review")
        excluded_entries.append({"path": path, "reason": reason})

    return {
        "selected": selected_paths,
        "completed": completed_paths,
        "failed": failure_entries,
        "excluded": excluded_entries,
        "complete": terminal == "complete",
        "terminal_state": terminal,
        "coverage_rate": coverage_rate,
    }


def diff_paths_for_manifest(pr_diff: str) -> List[str]:
    """File paths a review of this diff is accountable for.

    Prefer the parsed file blocks — the same unit `plan_shards` dispatches —
    so shard file names compare equal. A diff without file headers (a bare
    hunk) falls back to `parse_diff_files`, which may legitimately give [].
    """
    _preamble, blocks = split_file_blocks(pr_diff or "")
    paths = _ordered_unique(path for path, _block in blocks if path)
    if not paths:
        paths = _ordered_unique(parse_diff_files(pr_diff or ""))
    return paths
