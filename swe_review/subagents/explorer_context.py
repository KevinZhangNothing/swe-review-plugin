"""Deterministic context helpers for the Explorer.

The goal is not to build a repository graph. It is the smaller evidence
contract the review loop actually needs: where the diff changed a file, which
line ranges of the file the reviewer was shown, and whether anything was
dropped by a budget.

All functions here are pure (no model calls, no repository writes).
"""

from dataclasses import dataclass, field
import re
from typing import Any, Dict, List, Optional, Tuple

from .diff_sharding import split_file_blocks
from .engineering_prompt import parse_diff_files

#: How many lines to add around a diff hunk when slicing a large file. Git
#: normally puts 3 context lines in the hunk already; this widens the excerpt a
#: little without turning a budgeted context back into a whole-file read.
CONTEXT_LINES = 3

#: Small files are kept whole. At or below this many lines, a hunk slice would
#: save little context but risks hiding the other functions the reviewer needs.
FULL_FILE_MAX_LINES = 300

_HUNK_RE = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@"
)


@dataclass
class Hunk:
    """One unified-diff hunk plus the old/new side text for alignment checks."""

    old_start: int
    old_lines: int
    new_start: int
    new_lines: int
    added: int = 0
    deleted: int = 0
    old_content: List[str] = field(default_factory=list)
    new_content: List[str] = field(default_factory=list)


@dataclass
class FileExcerpt:
    """The piece of a file to show the reviewer, with its true line ranges."""

    text: str
    ranges: List[Dict[str, Any]]
    truncated: bool
    side: str = "full"   # old | new | unknown | full
    snippet: bool = False


def _block_path(block: str, fallback: str) -> str:
    """The new-side path for one file block, decoded the same way as the diff."""
    # Prefer the explicit +++ header before the first hunk. parse_diff_files()
    # lists a rename's paths as [new, old] (diff --git gives the new side), so
    # blindly taking the last element would key renamed hunks under the old
    # path. Stop at the first @@: an added source line can itself begin "+++ ".
    for line in block.split("\n"):
        if line.startswith("@@"):
            break
        if line.startswith("+++ "):
            paths = parse_diff_files(line)
            if paths:
                return paths[0]
    paths = parse_diff_files(block)
    return paths[0] if paths else fallback


def _parse_block_hunks(block: str) -> List[Hunk]:
    hunks: List[Hunk] = []
    current: Optional[Hunk] = None
    for line in block.split("\n"):
        match = _HUNK_RE.match(line)
        if match:
            if current is not None:
                hunks.append(current)
            old_start = int(match.group(1))
            old_lines = int(match.group(2) or 1)
            new_start = int(match.group(3))
            new_lines = int(match.group(4) or 1)
            current = Hunk(
                old_start=old_start, old_lines=old_lines,
                new_start=new_start, new_lines=new_lines,
            )
            continue
        if current is None:
            continue
        # "\ No newline at end of file" is metadata, not a source line.
        if line.startswith("\\"):
            continue
        if line.startswith("+"):
            current.added += 1
            current.new_content.append(line[1:])
        elif line.startswith("-"):
            current.deleted += 1
            current.old_content.append(line[1:])
        elif line.startswith(" "):
            text = line[1:]
            current.old_content.append(text)
            current.new_content.append(text)
    if current is not None:
        hunks.append(current)
    return hunks


def parse_diff_hunks(pr_diff: str) -> Dict[str, List[Hunk]]:
    """Parse a unified diff into per-file hunks (old/new coordinates + sides).

    Files without any hunk (pure rename/mode change) do not appear. Paths are
    decoded with the same helper as `parse_diff_files` so non-ASCII / quoted
    paths still match paths in the worktree.
    """
    if not pr_diff:
        return {}
    _preamble, blocks = split_file_blocks(pr_diff)
    if not blocks:
        blocks = [("", pr_diff)]
    result: Dict[str, List[Hunk]] = {}
    for fallback_path, block in blocks:
        path = _block_path(block, fallback_path)
        if not path:
            continue
        hunks = _parse_block_hunks(block)
        if hunks:
            result.setdefault(path, []).extend(hunks)
    return result


def changed_regions_from_hunks(
    hunks: Dict[str, List[Hunk]],
) -> Dict[str, List[Dict[str, int]]]:
    """Public, JSON-safe diff coordinates (1-based start + line count)."""
    return {
        path: [
            {
                "old_start": h.old_start,
                "old_lines": h.old_lines,
                "new_start": h.new_start,
                "new_lines": h.new_lines,
                "added": h.added,
                "deleted": h.deleted,
            }
            for h in items
        ]
        for path, items in hunks.items()
        if items
    }


def _side_matches(lines: List[str], content: List[str], start: int) -> int:
    """Number of lines matching the side text at its declared 1-based start."""
    if not content or start < 1:
        return 0
    idx = start - 1
    if idx + len(content) > len(lines):
        return 0
    return sum(
        1 for expected, actual in zip(content, lines[idx:idx + len(content)])
        if expected.rstrip() == actual.rstrip()
    )


def align_hunks(text: str, hunks: List[Hunk]) -> str:
    """Say which side of the diff this worktree file matches: old/new/unknown.

    Review candidates are usually NOT applied to the worktree, so old is the
    default and tie-breaker. If the new side clearly matches better (e.g. the
    diff describes an already-checked-out branch), line windows use new-side
    coordinates. Both scores zero means we simply cannot tell: callers must
    surface that as unknown, not silently pretend the lines are exact.
    """
    lines = text.splitlines()
    old_score = sum(_side_matches(lines, h.old_content, h.old_start) for h in hunks)
    new_score = sum(_side_matches(lines, h.new_content, h.new_start) for h in hunks)
    if old_score == 0 and new_score == 0:
        return "unknown"
    if new_score > old_score:
        return "new"
    return "old"


def _merge_windows(windows: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    merged: List[Tuple[int, int]] = []
    for start, end in sorted(windows):
        if start > end:
            continue
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _full_file(text: str, max_chars: int) -> FileExcerpt:
    line_count = len(text.splitlines())
    if len(text) <= max_chars:
        ranges = ([{"start_line": 1, "end_line": line_count, "kind": "full"}]
                  if line_count else [])
        return FileExcerpt(text=text, ranges=ranges, truncated=False, side="full")
    # Keep complete lines only. A mid-line fragment like "def " is worse than
    # no context: it cannot be quoted or located, and looks like source code.
    # If not even one line fits, return nothing; the caller records the file as
    # omitted rather than pretending it read it.
    cut = text.rfind("\n", 0, max_chars + 1)
    clipped = text[:cut] if cut > 0 else ""
    included = len(clipped.splitlines())
    marker = "\n... (truncated)"
    if clipped and len(clipped) + len(marker) <= max_chars:
        clipped += marker
    ranges = ([{"start_line": 1, "end_line": included, "kind": "full"}]
              if included else [])
    return FileExcerpt(text=clipped, ranges=ranges, truncated=True, side="full")


def _render_windows(
    lines: List[str], windows: List[Tuple[int, int]], max_chars: int,
) -> Tuple[str, List[Dict[str, Any]], bool]:
    """Render merged windows with explicit omission markers under a char cap."""
    pieces: List[str] = []
    ranges: List[Dict[str, Any]] = []
    truncated = False
    pos = 1
    total = len(lines)
    stopped = False

    def fits(piece: str) -> bool:
        return len("\n".join(pieces + [piece])) <= max_chars

    for start, end in windows:
        if stopped:
            break
        if start > pos:
            marker = f"... [lines {pos}-{start - 1} omitted] ..."
            if not fits(marker):
                truncated = True
                break
            pieces.append(marker)
            pos = start
        actual_start: Optional[int] = None
        actual_end = 0
        for lineno in range(start, end + 1):
            line = lines[lineno - 1]
            if not fits(line):
                truncated = True
                stopped = True
                break
            pieces.append(line)
            actual_start = lineno if actual_start is None else actual_start
            actual_end = lineno
        if actual_start is not None:
            ranges.append({"start_line": actual_start, "end_line": actual_end,
                           "kind": "changed"})
        if stopped:
            break
        pos = end + 1
    if not stopped and pos <= total:
        marker = f"... [lines {pos}-{total} omitted] ..."
        if fits(marker):
            pieces.append(marker)
        else:
            # The tail was dropped without a marker: the caller must still know
            # the excerpt is incomplete.
            truncated = True
    return "\n".join(pieces), ranges, truncated


def build_file_excerpt(
    path: str,
    text: str,
    hunks: Optional[List[Hunk]] = None,
    *,
    max_chars: int,
    context_lines: int = CONTEXT_LINES,
    full_file_max_lines: int = FULL_FILE_MAX_LINES,
) -> FileExcerpt:
    """Return a bounded excerpt: full small file, or selected diff-hunk windows.

    `path` is retained as the stable call contract (callers pass the repo-relative
    path) but excerpt selection is path-independent.
    """
    max_chars = max(0, int(max_chars))
    lines = text.splitlines()
    hunks = hunks or []
    if not hunks:
        return _full_file(text, max_chars)

    side = align_hunks(text, hunks)
    aligned_side = side if side in ("old", "new") else "old"
    if len(lines) <= full_file_max_lines and len(text) <= max_chars:
        return FileExcerpt(
            text=text,
            ranges=([{"start_line": 1, "end_line": len(lines), "kind": "full"}]
                    if lines else []),
            truncated=False, side=side, snippet=False,
        )

    def windows_for(which: str) -> List[Tuple[int, int]]:
        raw: List[Tuple[int, int]] = []
        for h in hunks:
            start = h.old_start if which == "old" else h.new_start
            count = h.old_lines if which == "old" else h.new_lines
            if start < 1 or start > len(lines):
                continue
            if count <= 0:
                # Zero-context diffs include pure-insertion hunks (0 old
                # lines on the aligned side). They still deserve a window
                # anchored at their start instead of silently disappearing.
                first = max(1, start - context_lines)
                last = min(len(lines), start + context_lines)
            else:
                first = max(1, start - context_lines)
                last = min(len(lines), start + count - 1 + context_lines)
            if first <= last:
                raw.append((first, last))
        return _merge_windows(raw)

    windows = windows_for(aligned_side)
    if not windows:
        # If the aligned side yields no usable hunk window (e.g. a deletion-only
        # hunk has new_lines == 0), retry the other side before giving up on
        # slicing. Unknown alignment still tries old first.
        windows = windows_for("new" if aligned_side == "old" else "old")
    if not windows:
        fallback = _full_file(text, max_chars)
        # Preserve the alignment verdict for the caller; the content was not
        # sliced but the caller still needs to know it cannot align hunks.
        return FileExcerpt(
            text=fallback.text, ranges=fallback.ranges,
            truncated=fallback.truncated, side=side, snippet=False,
        )

    rendered, ranges, truncated = _render_windows(lines, windows, max_chars)
    return FileExcerpt(
        text=rendered, ranges=ranges, truncated=truncated,
        side=side, snippet=True,
    )


def is_test_path(path: str) -> bool:
    """Cheap path-only test-file heuristic (used to avoid bogus risk counts)."""
    p = str(path).replace("\\", "/").lower()
    parts = p.split("/")
    if any(part in {"test", "tests", "spec", "specs", "__tests__"} for part in parts[:-1]):
        return True
    name = parts[-1] if parts else p
    if name.startswith("test_") or name == "conftest.py":
        return True
    return name.endswith((
        "_test.py", "_test.go", ".test.js", ".spec.js",
        ".test.ts", ".spec.ts", ".test.tsx", ".spec.tsx",
    ))
