"""Zero-model review preview: scope, shard plan, rules, token lower bound."""

import json

from _diff_fixtures import BIG, SMALL, make_diff
from swe_review.cli import main
from swe_review.preview import build_review_preview
from swe_review.subagents.diff_sharding import plan_shards
from swe_review.subagents.review_manifest import diff_paths_for_manifest


def test_preview_small_diff_matches_the_manifest_scope(tmp_path):
    (tmp_path / "AGENTS.md").write_text("# rules\nreview carefully\n")
    out = build_review_preview(SMALL, repo_path=str(tmp_path))
    assert out["files"]["selected"] == diff_paths_for_manifest(SMALL) == ["a.py"]
    assert out["files"]["excluded"] == []
    assert out["sharding"]["would_shard"] is False
    assert [u["files"] for u in out["sharding"]["units"]] == [["a.py"]]
    est = out["estimated_tokens"]
    assert est["review_call_lower_bound"] == est["per_unit"][0] > 0
    assert est["system_prompt"] > 0 and est["diff_total"] > 0
    assert "chars//4" in est["method"]
    assert [r["path"] for r in out["rules"]["applied"]] == ["AGENTS.md"]
    assert out["rules"]["skipped"] == []
    assert out["warnings"] == []


def test_preview_reports_the_same_shard_plan_as_review(tmp_path):
    out = build_review_preview(BIG, repo_path=str(tmp_path),
                               shard_budget_chars=1000)
    assert out["sharding"]["eligible"] is True
    assert out["sharding"]["would_shard"] is True
    units = out["sharding"]["units"]
    assert units == [s.to_dict() for s in plan_shards(BIG, 1000)]
    assert len(units) == len(out["estimated_tokens"]["per_unit"]) == 4
    assert all(t > 0 for t in out["estimated_tokens"]["per_unit"])
    assert out["estimated_tokens"]["review_call_lower_bound"] == max(
        out["estimated_tokens"]["per_unit"])


def test_preview_no_shard_is_one_unit(tmp_path):
    out = build_review_preview(BIG, repo_path=str(tmp_path),
                               shard_large_diffs=False, shard_budget_chars=1000)
    assert out["sharding"]["would_shard"] is False
    assert len(out["sharding"]["units"]) == 1
    assert len(out["sharding"]["units"][0]["files"]) == 8
    assert out["sharding"]["units"][0]["oversized"] is True


def test_preview_lists_modified_rule_files_as_skipped_with_reason(tmp_path):
    (tmp_path / "AGENTS.md").write_text("# rules\n")
    diff = make_diff(("AGENTS.md", 1))
    out = build_review_preview(diff, repo_path=str(tmp_path))
    assert out["rules"]["applied"] == []
    assert out["rules"]["skipped"] == [{
        "path": "AGENTS.md",
        "reason": "modified in this diff; untrusted as a review rule",
    }]


def test_preview_empty_diff_does_not_crash():
    out = build_review_preview("", repo_path=None)
    assert out["files"]["selected"] == []
    assert out["sharding"]["units"] == []
    assert out["estimated_tokens"]["review_call_lower_bound"] == 0
    assert out["warnings"]


def test_preview_cli_emits_json(tmp_path, capsys):
    diff_file = tmp_path / "change.diff"
    diff_file.write_text(SMALL)
    rc = main(["preview", "--pr-diff", str(diff_file),
               "--repo-path", str(tmp_path)])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["files"]["selected"] == ["a.py"]
    assert out["sharding"]["would_shard"] is False
    assert "estimated_tokens" in out


def test_preview_unparsed_diff_is_warned_about():
    out = build_review_preview("+just a line\n", repo_path=None)
    assert out["files"]["selected"] == []
    assert any("file-shaped" in w for w in out["warnings"])
    assert "chars//4" in out["estimated_tokens"]["method"]


def test_preview_cli_wires_the_shard_flags(tmp_path, capsys):
    diff_file = tmp_path / "big.diff"
    diff_file.write_text(BIG)
    rc = main(["preview", "--pr-diff", str(diff_file),
               "--repo-path", str(tmp_path), "--shard-budget", "1000"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["sharding"]["would_shard"] is True
    assert len(out["sharding"]["units"]) == 4

    rc = main(["preview", "--pr-diff", str(diff_file),
               "--repo-path", str(tmp_path), "--shard-budget", "1000",
               "--no-shard"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["sharding"]["eligible"] is False
    assert out["sharding"]["would_shard"] is False
    assert len(out["sharding"]["units"]) == 1
    assert out["sharding"]["units"][0]["oversized"] is True


def test_preview_cli_never_constructs_a_tool_adapter(monkeypatch, tmp_path, capsys):
    import swe_review.cli as cli_mod

    def _boom(*args, **kwargs):
        raise AssertionError("preview must not build an adapter")

    monkeypatch.setattr(cli_mod, "_adapter_from_args", _boom)
    diff_file = tmp_path / "change.diff"
    diff_file.write_text(SMALL)
    rc = main(["preview", "--pr-diff", str(diff_file), "--repo-path", str(tmp_path)])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["files"]["selected"] == ["a.py"]


def test_preview_shard_budget_uses_the_review_normalization(tmp_path):
    out = build_review_preview(BIG, repo_path=str(tmp_path), shard_budget_chars=1)
    assert out["sharding"]["budget_chars"] == 1000
    assert out["sharding"]["units"] == [s.to_dict() for s in plan_shards(BIG, 1000)]
