"""Explorer 证据层：diff hunk、上下文预算、置信与未知的回归测试。"""
import asyncio
from pathlib import Path

from swe_review.subagents import engineering_prompt
from swe_review.subagents.diff_sharding import DiffShard
from swe_review.subagents.explorer_agent import ExplorerSubAgent
from swe_review.subagents.explorer_context import (
    Hunk,
    align_hunks,
    build_file_excerpt,
    changed_regions_from_hunks,
    parse_diff_hunks,
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _touch_diff(rel: str, body: str = " def bar():\n     return 1\n+    # touched\n",
                header: str = "@@ -1,2 +1,3 @@") -> str:
    return (
        f"diff --git a/{rel} b/{rel}\n"
        f"--- a/{rel}\n"
        f"+++ b/{rel}\n"
        f"{header}\n"
        f"{body}"
    )


def _run(repo: Path, diff: str, issue: str = "x200 bug", **config):
    return asyncio.run(ExplorerSubAgent(str(repo), config=config or None).execute({
        "repo_path": str(repo),
        "issue": issue,
        "pr_diff": diff,
        "max_steps": 8,
    })).to_dict()


def _large_file(lines: int = 400) -> str:
    return "".join(f"x{i} = {i}\n" for i in range(1, lines + 1))


_HUNK_BODY = (
    " x198 = 198\n"
    " x199 = 199\n"
    "-x200 = 200\n"
    "+x200 = 200 + 1\n"
    "+x201_new = 1\n"
    " x201 = 201\n"
    " x202 = 202\n"
)
_LARGE_DIFF = _touch_diff(
    "pkg/mod.py", _HUNK_BODY, "@@ -198,5 +198,6 @@ def f():"
)


# ---------------------------------------------------------------------------
# Diff parsing
# ---------------------------------------------------------------------------

def test_parse_diff_hunks_records_old_new_coordinates_and_counts():
    diff = (
        "diff --git a/pkg/foo.py b/pkg/foo.py\n"
        "--- a/pkg/foo.py\n"
        "+++ b/pkg/foo.py\n"
        "@@ -10,4 +10,5 @@ def f():\n"
        " context_a\n"
        "-old_b\n"
        "+new_b\n"
        "+new_c\n"
        " context_c\n"
        " context_d\n"
        "@@ -40,2 +41,0 @@\n"
        "-old_40\n"
        "-old_41\n"
    )
    hunks = parse_diff_hunks(diff)
    assert list(hunks) == ["pkg/foo.py"]
    assert changed_regions_from_hunks(hunks) == {
        "pkg/foo.py": [
            {"old_start": 10, "old_lines": 4, "new_start": 10,
             "new_lines": 5, "added": 2, "deleted": 1},
            {"old_start": 40, "old_lines": 2, "new_start": 41,
             "new_lines": 0, "added": 0, "deleted": 2},
        ]
    }


def test_parse_diff_hunks_new_file_and_no_newline_marker():
    diff = (
        "diff --git a/pkg/new.py b/pkg/new.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/pkg/new.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+one\n"
        "+two\n"
        "\\ No newline at end of file\n"
    )
    regions = changed_regions_from_hunks(parse_diff_hunks(diff))
    assert regions == {
        "pkg/new.py": [
            {"old_start": 0, "old_lines": 0, "new_start": 1,
             "new_lines": 2, "added": 2, "deleted": 0}
        ]
    }


def test_rename_hunk_is_keyed_by_new_path():
    diff = (
        "diff --git a/old.py b/new.py\n"
        "similarity index 80%\n"
        "rename from old.py\n"
        "rename to new.py\n"
        "--- a/old.py\n"
        "+++ b/new.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-old = 1\n"
        "+new = 1\n"
        " same = 2\n"
    )
    assert list(parse_diff_hunks(diff)) == ["new.py"]
    assert changed_regions_from_hunks(parse_diff_hunks(diff)) == {
        "new.py": [{"old_start": 1, "old_lines": 2, "new_start": 1,
                    "new_lines": 2, "added": 1, "deleted": 1}]
    }


# ---------------------------------------------------------------------------
# Alignment and hunk-centred excerpts
# ---------------------------------------------------------------------------

def test_large_changed_file_is_sliced_to_matching_old_hunk(tmp_path):
    _write(tmp_path / "pkg" / "mod.py", _large_file())
    out = _run(tmp_path, _LARGE_DIFF)
    body = out["file_contents"]["pkg/mod.py"]
    assert "x200 = 200" in body
    assert "x1 = 1" not in body
    assert "x400 = 400" not in body
    assert out["changed_regions"]["pkg/mod.py"] == [{
        "old_start": 198, "old_lines": 5, "new_start": 198,
        "new_lines": 6, "added": 2, "deleted": 1,
    }]
    assert out["context_budget"]["snippet_files"] == ["pkg/mod.py"]
    assert out["context_budget"]["aligned_sides"]["pkg/mod.py"] == "old"
    assert out["file_context"]["pkg/mod.py"] == [{
        "start_line": 195, "end_line": 205, "kind": "changed",
    }]
    assert out["context_budget"]["used_chars"] == len(body)
    assert out["context_budget"]["used_chars"] <= out["context_budget"]["max_total_chars"]


def test_large_changed_file_prefers_new_side_when_worktree_has_patch(tmp_path):
    original = list(_large_file().splitlines())
    patched = original[:199] + [
        "x200 = 200 + 1", "x201_new = 1",
    ] + original[200:]
    _write(tmp_path / "pkg" / "mod.py", "\n".join(patched) + "\n")
    out = _run(tmp_path, _LARGE_DIFF)
    body = out["file_contents"]["pkg/mod.py"]
    assert "x200 = 200 + 1" in body
    assert "x201_new = 1" in body
    assert out["context_budget"]["aligned_sides"]["pkg/mod.py"] == "new"
    assert "x200 = 200" not in body.splitlines()  # the deleted line is gone
    assert out["file_context"]["pkg/mod.py"] == [{
        "start_line": 195, "end_line": 206, "kind": "changed",
    }]


def test_hunk_alignment_mismatch_is_explicit_unknown(tmp_path):
    # Same shape/size, but none of the hunk's context lines exist in this file.
    _write(tmp_path / "pkg" / "mod.py",
           "".join(f"other_{i} = {i}\n" for i in range(1, 401)))
    out = _run(tmp_path, _LARGE_DIFF)
    assert out["context_budget"]["aligned_sides"]["pkg/mod.py"] == "unknown"
    assert any("align" in c.lower() for c in out["evidence_caveats"])
    # Unknown alignment must fall back to old-side coordinates, not to an
    # arbitrary or empty slice.
    assert "other_200 = 200" in out["file_contents"]["pkg/mod.py"]
    assert out["file_context"]["pkg/mod.py"] == [{
        "start_line": 195, "end_line": 205, "kind": "changed",
    }]


def test_small_file_stays_complete_even_with_a_hunk(tmp_path):
    text = "".join(f"x{i} = {i}\n" for i in range(1, 21))
    _write(tmp_path / "pkg" / "small.py", text)
    diff = _touch_diff(
        "pkg/small.py",
        " x5 = 5\n-x6 = 6\n+x6 = 66\n x7 = 7\n",
        "@@ -5,3 +5,3 @@",
    )
    out = _run(tmp_path, diff)
    assert out["file_contents"]["pkg/small.py"] == text
    assert out["file_context"]["pkg/small.py"] == [{
        "start_line": 1, "end_line": 20, "kind": "full",
    }]
    assert out["context_budget"]["snippet_files"] == []
    assert "pkg/small.py" not in out["context_budget"]["aligned_sides"]


# ---------------------------------------------------------------------------
# Shared budgets
# ---------------------------------------------------------------------------

def test_shared_budget_marks_omitted_files_and_never_overruns(tmp_path):
    for name in ("a", "b", "c"):
        _write(tmp_path / "pkg" / f"{name}.py",
               "".join(f"{name}{i} = {i}\n" for i in range(1, 11)))
    out = asyncio.run(ExplorerSubAgent(
        str(tmp_path),
        config={"max_total_file_chars": 80, "max_file_bytes": 80, "max_files_read": 5},
    ).execute({
        "repo_path": str(tmp_path),
        "issue": "",
        "pr_diff": "",
        "focus_files": ["pkg/a.py", "pkg/b.py", "pkg/c.py"],
        "max_steps": 8,
    })).to_dict()
    budget = out["context_budget"]
    assert budget["used_chars"] == sum(len(v) for v in out["file_contents"].values())
    assert budget["used_chars"] <= 80
    assert budget["candidate_files"] == 3
    assert "pkg/c.py" in budget["omitted_files"]
    assert out["truncated"] is True
    assert set(out["file_contents"]) == {"pkg/a.py", "pkg/b.py"}


def test_changed_code_outranks_earlier_docs_under_budget(tmp_path):
    _write(tmp_path / "README.md", "x" * 200 + "\n")
    _write(tmp_path / "pkg" / "core.py", "def bar():\n    return 1\n")
    diff = _touch_diff("README.md") + _touch_diff("pkg/core.py")
    out = asyncio.run(ExplorerSubAgent(
        str(tmp_path),
        config={"max_total_file_chars": 100, "max_file_bytes": 100},
    ).execute({
        "repo_path": str(tmp_path), "issue": "", "pr_diff": diff, "max_steps": 8,
    })).to_dict()
    assert out["files_modified"] == ["README.md", "pkg/core.py"]  # diff order kept
    assert list(out["file_contents"]) == ["pkg/core.py"]
    assert "README.md" in out["context_budget"]["omitted_files"]
    assert out["context_budget"]["priority_order"][0] == "changed_source"


def test_per_file_limit_flags_the_file_as_truncated(tmp_path):
    _write(tmp_path / "pkg" / "a.py", "".join(f"a{i} = {i}\n" for i in range(1, 31)))
    out = asyncio.run(ExplorerSubAgent(
        str(tmp_path),
        config={"max_file_bytes": 40, "max_total_file_chars": 500},
    ).execute({
        "repo_path": str(tmp_path),
        "issue": "",
        "pr_diff": "",
        "focus_files": ["pkg/a.py"],
        "max_steps": 8,
    })).to_dict()
    assert out["context_budget"]["truncated_files"] == ["pkg/a.py"]
    assert out["truncated"] is True
    assert out["context_budget"]["used_chars"] <= 500
    assert out["file_context"]["pkg/a.py"][0]["start_line"] == 1
    assert out["file_context"]["pkg/a.py"][-1]["end_line"] < 30


# ---------------------------------------------------------------------------
# Confidence, caveats, risk signals
# ---------------------------------------------------------------------------

def _evidence_repo(tmp_path: Path) -> str:
    _write(tmp_path / "pkg" / "covered.py", "def bar():\n    return helper()\n")
    _write(tmp_path / "pkg" / "uncovered.py", "def bar():\n    return 1\n")
    _write(tmp_path / "web" / "widget.js", "export const x = 1;\n")
    _write(tmp_path / "tests" / "test_covered.py",
           "from pkg.covered import bar\ndef test_bar(): assert bar() == 1\n")
    _write(tmp_path / "tests" / "test_something.py", "def test_something(): assert True\n")
    return (
        _touch_diff("pkg/covered.py")
        + _touch_diff("pkg/uncovered.py")
        + _touch_diff("web/widget.js")
        + _touch_diff("tests/test_something.py", " def test_something():\n     assert True\n+    # touched\n",
                      "@@ -1,2 +1,3 @@")
    )


def test_confidence_basis_caveats_and_risk_signals(tmp_path):
    out = _run(tmp_path, _evidence_repo(tmp_path), issue="test coverage")
    assert out["test_coverage_map"]["pkg/covered.py"] == ["tests/test_covered.py"]
    assert out["test_coverage_map"]["pkg/uncovered.py"] == []
    assert out["test_coverage_basis"]["pkg/covered.py"] == "python_import_or_filename"
    assert out["test_coverage_basis"]["web/widget.js"] == "not_analyzed"
    assert any("not_analyzed" in c for c in out["evidence_caveats"])

    signals = {s["name"]: s for s in out["risk_signals"]}
    assert signals["unmapped_changed_files"]["files"] == ["pkg/uncovered.py"]
    assert signals["unmapped_changed_files"]["count"] == 1
    assert signals["unmapped_changed_files"]["confidence"] == "low"
    assert "tests/test_something.py" not in signals["unmapped_changed_files"]["files"]
    assert "web/widget.js" not in signals["unmapped_changed_files"]["files"]

    assert out["call_chain"]
    assert all(entry.get("confidence") in ("inferred", "unresolved")
               for entry in out["call_chain"])
    assert all(entry.get("basis") in ("same_file_name_match", "call_site_only")
               for entry in out["call_chain"])


def test_call_chain_marks_same_file_and_unresolved_confidence(tmp_path):
    _write(tmp_path / "pkg" / "chain.py",
           "def caller():\n    target()\n    external()\n\n\ndef target():\n    return 1\n")
    ex = ExplorerSubAgent(str(tmp_path))
    chain = ex._trace_call_chain(["pkg/chain.py"])
    by_name = {e["function"]: e for e in chain}
    assert "caller" not in by_name  # AST: a definition is not a call site
    assert by_name["target"]["defined_in"] == "pkg/chain.py"
    assert by_name["target"]["confidence"] == "inferred"
    assert by_name["external"]["defined_in"] == "?"
    assert by_name["external"]["confidence"] == "unresolved"
    assert by_name["external"]["basis"] == "call_site_only"


def test_call_chain_is_deduplicated_and_capped_with_a_flag(tmp_path):
    calls = ["    f0()"] * 3 + [f"    f{i}()" for i in range(1, 20)]
    _write(tmp_path / "pkg" / "wide.py",
           "def caller():\n" + "\n".join(calls) + "\n")
    out = _run(tmp_path, _touch_diff("pkg/wide.py"), issue="")
    names = [e["function"] for e in out["call_chain"]]
    assert len(names) == 8
    assert len(set(names)) == len(names)
    assert names[0] == "f0" and "caller" not in names
    assert out["call_chain_truncated"] is True
    assert any("truncated for this run" in c for c in out["evidence_caveats"])


def test_step_budget_marks_call_chain_unknown(tmp_path):
    _write(tmp_path / "pkg" / "a.py", "def bar():\n    return 1\n")
    out = asyncio.run(ExplorerSubAgent(str(tmp_path)).execute({
        "repo_path": str(tmp_path), "issue": "",
        "pr_diff": _touch_diff("pkg/a.py"), "max_steps": 4,
    })).to_dict()
    assert out["call_chain"] == []
    assert any("call_chain was not computed" in c for c in out["evidence_caveats"])


# ---------------------------------------------------------------------------
# Reviewer contract
# ---------------------------------------------------------------------------

def test_system_prompt_explains_explorer_evidence_fields():
    sp = engineering_prompt.system_prompt(["Python"])
    for term in ("file_context", "context_budget", "evidence_caveats",
                 "test_coverage_basis", "risk_signals"):
        assert term in sp, term
    assert "not_analyzed" in sp


def test_repo_context_prompt_drops_redundant_hunk_map_but_keeps_caveats():
    prompt = engineering_prompt.user_prompt(
        issue="i", pr_title="t", pr_body="", pr_diff="",
        repo_context={
            "file_contents": {"a.py": "x"},
            "file_context": {"a.py": [{"start_line": 1, "end_line": 2, "kind": "changed"}]},
            "changed_regions": {"a.py": [{"new_start": 1}]},
            "context_budget": {"used_chars": 1},
            "evidence_caveats": ["only python tests analyzed"],
        },
        analysis={},
    )
    assert '"changed_regions"' not in prompt
    assert '"file_context"' in prompt
    assert '"kind": "changed"' in prompt
    assert '"context_budget"' in prompt
    assert "only python tests analyzed" in prompt


def test_shard_narrowing_filters_file_context_and_changed_regions():
    from swe_review.subagents.reviewer_agent import _context_for_shard
    ctx = {
        "file_contents": {"a.py": "A", "b.py": "B"},
        "file_context": {
            "a.py": [{"start_line": 1, "end_line": 1, "kind": "full"}],
            "b.py": [{"start_line": 1, "end_line": 1, "kind": "full"}],
        },
        "changed_regions": {"a.py": [{"new_start": 1}], "b.py": [{"new_start": 2}]},
        "keywords": ["x"],
    }
    shard = DiffShard(index=1, total=2, files=["a.py"], diff="", chars=0)
    out = _context_for_shard(ctx, shard)
    assert set(out["file_contents"]) == {"a.py"}
    assert set(out["file_context"]) == {"a.py"}
    assert set(out["changed_regions"]) == {"a.py"}
    assert out["keywords"] == ["x"]
    assert set(ctx["file_context"]) == {"a.py", "b.py"}


def test_shard_narrowing_note_names_only_the_changed_maps():
    from swe_review.subagents.reviewer_agent import _context_for_shard
    ctx = {
        "file_contents": {"a.py": "A"},
        "file_context": {"a.py": [], "b.py": []},
        "changed_regions": {"a.py": [], "b.py": []},
        "note": "explorer note",
    }
    shard = DiffShard(index=1, total=2, files=["a.py"], diff="", chars=0)
    out = _context_for_shard(ctx, shard)
    assert "file_context 1/2" in out["note"]
    assert "changed_regions 1/2" in out["note"]
    assert "file_contents" not in out["note"]
    assert out["note"].startswith("explorer note")


def test_empty_candidate_file_is_included_not_budget_omitted(tmp_path):
    _write(tmp_path / "pkg" / "empty.py", "")
    exp = ExplorerSubAgent(str(tmp_path))
    contents, budget, file_context, truncated = exp._build_key_files(
        ["pkg/empty.py"], {})
    assert contents == {"pkg/empty.py": ""}
    assert budget["included_files"] == ["pkg/empty.py"]
    assert budget["omitted_files"] == []
    assert budget["truncated"] is False and truncated is False
    assert file_context["pkg/empty.py"] == []


def test_trailing_omission_marker_that_does_not_fit_sets_truncated():
    from swe_review.subagents.explorer_context import _render_windows
    rendered, _ranges, truncated = _render_windows(
        ["a" * 10, "b", "c"], [(1, 1)], max_chars=10)
    assert "a" * 10 in rendered
    assert truncated is True


def test_unreadable_changed_file_emits_evidence_caveat(tmp_path):
    out = _run(tmp_path, _touch_diff("pkg/missing.py"))
    assert out["context_budget"]["unreadable_files"] == ["pkg/missing.py"]
    assert any("unreadable" in c.lower() for c in out["evidence_caveats"])


def test_nonempty_risk_signals_emit_their_low_confidence_caveat(tmp_path):
    _write(tmp_path / "pkg" / "mod.py", _large_file())
    out = _run(tmp_path, _LARGE_DIFF)
    assert out["risk_signals"]
    assert any("risk_signals" in c for c in out["evidence_caveats"])


def test_parse_diff_hunks_handles_raw_two_file_unified_diff():
    raw = ("--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n"
           "--- a/y.py\n+++ b/y.py\n@@ -1 +1 @@\n-c\n+d\n")
    assert set(parse_diff_hunks(raw)) == {"x.py", "y.py"}


def test_call_chain_skips_docs_and_filters_builtins_before_cap(tmp_path):
    _write(tmp_path / "docs" / "guide.md", "docfn()\n" * 30)
    code = ("print(1)\n" * 20 + "target()\n"
            + "\n".join(f"f{i}()" for i in range(1, 12)) + "\n")
    _write(tmp_path / "pkg" / "mod.py", code)
    exp = ExplorerSubAgent(str(tmp_path))
    chain, truncated = exp._trace_call_chain_bounded(
        ["docs/guide.md", "pkg/mod.py"])
    assert chain and all(e["file"] == "pkg/mod.py" for e in chain)
    assert any(e["function"] == "target" for e in chain)
    assert all(e["function"] != "print" for e in chain)
    assert truncated is True  # 12 candidates, only 8 fit


def test_priority_order_is_full_and_behavioural():
    from swe_review.subagents.explorer_agent import ExplorationResult
    result = ExplorationResult(
        repo_path=None,
        files_modified=["docs/README.md", "tests/test_changed.py", "pkg/source.py"],
        test_files=["tests/test_discovered.py"],
        related_files=["pkg/related.py"],
    )
    order = ExplorerSubAgent._prioritize_context_files(result)
    assert order == [
        "pkg/source.py", "tests/test_changed.py",
        "tests/test_discovered.py", "docs/README.md", "pkg/related.py",
    ]


def test_zero_line_hunk_anchors_when_alignment_picks_new_side():
    text = _large_file()
    hunks = [
        Hunk(old_start=10, old_lines=1, new_start=9, new_lines=0,
             old_content=["x10 = 10"], new_content=[]),
        Hunk(old_start=49, old_lines=0, new_start=49, new_lines=3,
             old_content=[],
             new_content=["x49 = 49", "x50 = 50", "x51 = 51"]),
    ]
    assert align_hunks(text, hunks) == "new"
    excerpt = build_file_excerpt("pkg/mod.py", text, hunks, max_chars=4000)
    assert excerpt.snippet is True
    assert any(r["start_line"] <= 9 <= r["end_line"] for r in excerpt.ranges)
    assert any(r["start_line"] <= 49 <= r["end_line"] for r in excerpt.ranges)


def test_zero_line_hunk_anchors_when_alignment_picks_old_side():
    text = _large_file()
    hunks = [
        Hunk(old_start=10, old_lines=2, new_start=9, new_lines=0,
             old_content=["x10 = 10", "x11 = 11"], new_content=[]),
        Hunk(old_start=50, old_lines=0, new_start=49, new_lines=1,
             old_content=[], new_content=["x49 = 49"]),
    ]
    assert align_hunks(text, hunks) == "old"
    excerpt = build_file_excerpt("pkg/mod.py", text, hunks, max_chars=4000)
    assert excerpt.snippet is True
    assert any(r["start_line"] <= 50 <= r["end_line"] for r in excerpt.ranges)


def test_call_chain_python_ignores_docstrings_comments_and_builtins(tmp_path):
    code = (
        '"""all ( tokens ( JSON ("""\n'
        '# fake_comment()\n'
        'def real_target():\n    return 1\n\n'
        'def caller():\n    """fake_doc( )"""\n'
        '    return real_target()\n'
        'vals = list(enumerate([max(1, 2)]))\n'
    )
    _write(tmp_path / "pkg" / "mod.py", code)
    exp = ExplorerSubAgent(str(tmp_path))
    chain, _truncated = exp._trace_call_chain_bounded(["pkg/mod.py"])
    funcs = {e["function"] for e in chain}
    assert "real_target" in funcs
    for prose in ("all", "tokens", "JSON", "fake_comment", "fake_doc"):
        assert prose not in funcs
    assert "max" not in funcs and "enumerate" not in funcs and "list" not in funcs
