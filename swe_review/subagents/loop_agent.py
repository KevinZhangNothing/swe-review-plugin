"""
Loop SubAgent - Generate → Review → (Revise | Regenerate) → Verify 闭环

Generate → Review → (Revise | Regenerate) → Verify 主流程：
- review_guided：先用初始 PR（或 generator 生成），每轮拿到 defects 后修订
- best_of_n：生成 N 个候选 + reviewer 评测，选最佳或首个 approve
- hybrid：先 best_of_n(n=3)，未 approve 时切到 review_guided

接口约定：
- 严格不接收 oracle / golden_patch / test_info 作为 reviewer/reviser context
- verifier 可以接收 oracle（仅评测用，不进 review prompt）
"""

import json
import asyncio
import re
from typing import Dict, Any, Optional, List
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path

from .reviewer_agent import DECISION_APPROVING, DECISION_REJECTING
from ..tools.decisions import choose_revision_action, findings_digest
from ..tools.base import accum_usage
from ..tools.host_adapter import HostTurnRequired  # noqa: F401  (re-exported)
from ._protocol import is_protocol_signal as _is_protocol_signal
from ._protocol import raise_protocol_signals as _raise_protocol_signals


def has_code_evidence(exploration: Any) -> bool:
    """True when an exploration payload actually resolved code in the repo.

    `keywords` is derived from the ISSUE TEXT, so it is populated even when the
    explorer matched nothing — it is not evidence. Only a resolved file or call
    chain counts. Shared with `GenerateSkill.explore`, which must answer the same
    question when tagging its own degraded state; two copies of this predicate
    would eventually disagree about what "found nothing" means.
    """
    if not isinstance(exploration, dict):
        return False
    return bool(exploration.get("files_modified")
                or exploration.get("related_files")
                or exploration.get("call_chain"))


def _tag_shared_exploration(exploration: Any, has_repo: bool) -> Dict[str, Any]:
    """Normalize the shared exploration into a context dict that states its own health.

    The per-candidate explorer tags its own failures (`_degraded_context`), but
    best_of_n's shared-exploration shortcut bypassed that path: when the shared
    call came back `None` or `{}` every candidate received a bare empty mapping
    and the resulting report had no way to say "no repository evidence was used".
    Returns a dict with `exploration_degraded` set when evidence is missing;
    an already-tagged or non-empty result passes through untouched.
    """
    if not isinstance(exploration, dict):
        exploration = {}
    if exploration.get("exploration_degraded"):
        return exploration
    if has_code_evidence(exploration):
        return exploration
    return {
        **exploration,
        "exploration_degraded": (
            "shared_exploration_empty: the loop's single shared explorer pass "
            "returned no usable context, so every candidate was reviewed without "
            "repository evidence"
            if has_repo else
            "shared_exploration_skipped: no repo_path supplied, so no exploration "
            "was possible"
        ),
    }


def _unwrap_skill(out: Any) -> Dict[str, Any]:
    """SkillResult 信封解包：execute() 返回 {ok, payload, raw, message}，
    循环编排需要的是扁平 payload。同时兼容已解包 dict / 裸 payload dict。
    判定依据：同时含 'ok' 与 dict 型 'payload' 才视为信封，避免误拆
    业务 payload 中恰好名为 'payload' 的字段。"""
    if hasattr(out, "to_dict"):
        d = out.to_dict()
    elif isinstance(out, dict):
        d = out
    else:
        return {}
    if isinstance(d, dict) and "ok" in d and isinstance(d.get("payload"), dict):
        return d["payload"]
    return d


def _failure_summary(gen: Dict[str, Any], rev: Dict[str, Any]) -> Dict[str, Any]:
    """Compact per-candidate failure memory fed to later generation waves.

    Deliberately excludes the full diff — approach rationale + review verdict
    + top findings is enough to steer the next candidate away from a dead end
    without blowing up the prompt.
    """
    tops: List[str] = findings_digest(rev, limit=3)
    return {
        "approach": (gen.get("rationale") or "")[:300],
        "review_decision": rev.get("decision", ""),
        "top_findings": tops,
    }


def _review_audit(rev: Dict[str, Any]) -> Dict[str, Any]:
    """Structured audit trail for one review iteration: parser demotions,
    truncated evidence base, and high-severity findings whose locations could
    not be grounded. This is the raw material for fp/fn attribution — without
    it the log only says WHAT the verdict was, not how trustworthy it is."""
    audit: Dict[str, Any] = {
        "parse_error": bool(rev.get("parse_error")),
        "truncated_repair": bool(rev.get("truncated_repair")),
    }
    if rev.get("exploration_truncated"):
        audit["exploration_truncated"] = True
    unver = (rev.get("summary") or {}).get("unverified_high_severity")
    if unver:
        audit["unverified_high_severity"] = unver
    rr = rev.get("re_review")
    if isinstance(rr, dict) and rr:
        audit["re_review"] = {
            key: rr.get(key) for key in (
                "prior_blocking_count", "checked", "skipped", "cleared",
                "refuted", "still_present", "downgraded", "unverified",
                "decision_before", "decision_after",
            ) if key in rr
        }
    return audit


def _blocking_key(finding: Dict[str, Any]) -> tuple:
    """Stable-enough identity for a blocking finding across revisions.

    Uses file PATH (not the line number), normalized title AND an observation
    prefix: a revision that shifts a line must not create a second ledger entry
    for the same blocker, while two distinct issues that share a title in the
    same file must not collide into one slot.
    """
    loc = finding.get("location")
    if isinstance(loc, dict):
        loc_text = str(loc.get("path") or "")
    else:
        loc_text = str(loc or "").strip()
        # Grounding appends annotations after the line (e.g. "path:12 [verified]");
        # strip them before dropping the line range, or a shifted line never
        # matches its prior ledger entry.
        loc_text = re.sub(r"\s+\[[^\]]*\]$", "", loc_text)
        loc_text = re.sub(r":\d+(?:-\d+)?$", "", loc_text)
    title = re.sub(r"\s+", " ", str(finding.get("title") or "").strip().lower())[:70]
    observation = re.sub(r"\s+", " ",
                         str(finding.get("observation") or "").strip().lower())[:80]
    return (loc_text.strip().lower(), title, observation)


def _blocking_entry(finding: Dict[str, Any], fid: str) -> Dict[str, Any]:
    """Compact snapshot of a P0/P1 finding for the next closure check."""
    def text(key: str) -> str:
        value = finding.get(key, "")
        return (value if isinstance(value, str) else str(value or ""))[:2000]

    return {
        "id": fid,
        "severity": str(finding.get("severity") or "").upper(),
        "title": text("title")[:300],
        "location": finding.get("location", ""),
        "observation": text("observation"),
        "why_it_matters": text("why_it_matters"),
        "evidence": text("evidence"),
        "recommendation": text("recommendation"),
        "confidence": finding.get("confidence", "medium"),
        "constraint_category": finding.get("constraint_category", ""),
    }


def _update_outstanding_blockers(
    ledger: List[Dict[str, Any]], review: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Carry prior P0/P1 findings across revisions for re-review closure.

    * a closure verdict with status ``cleared`` (fixed/refuted) or ``downgraded``
      (still present but re-rated P2-P4) removes that prior entry;
    * every current P0/P1 finding is added (deduped by location + title);
    * a still_present / unverified closure result was re-added as a finding by
      the reviewer, so its key is already in the ledger and it stays.

    IDs (F1..Fn) are reassigned after each update; the reviewer's closure
    verdicts echo the ids it was given, and are matched before renumbering.
    """
    ledger = list(ledger or [])
    re_review = review.get("re_review") or {}
    if isinstance(re_review, dict):
        cleared = {
            str(record.get("id") or "")
            for record in (re_review.get("verdicts") or [])
            if isinstance(record, dict)
            and record.get("status") in ("cleared", "downgraded")
        }
        if cleared:
            ledger = [e for e in ledger if str(e.get("id") or "") not in cleared]
    index = {_blocking_key(e): i for i, e in enumerate(ledger)}
    for finding in review.get("findings") or []:
        if not isinstance(finding, dict):
            continue
        if str(finding.get("severity") or "").upper() not in ("P0", "P1"):
            continue
        key = _blocking_key(finding)
        if key in index:
            # Refresh the snapshot (location/observation may have moved after a
            # revision) but keep the entry slot and id order.
            slot = index[key]
            ledger[slot] = _blocking_entry(finding, ledger[slot].get("id") or f"F{slot + 1}")
            continue
        index[key] = len(ledger)
        ledger.append(_blocking_entry(finding, f"F{len(ledger) + 1}"))
    for idx, entry in enumerate(ledger, start=1):
        entry["id"] = f"F{idx}"
    return ledger


def _verify_audit(rr: Dict[str, Any]) -> Dict[str, Any]:
    return {"evidence_level": rr.get("evidence_level", "not_run")}


@dataclass
class LoopIteration:
    iteration: int
    phase: str  # "generate" | "review" | "revise" | "regenerate" | "verify"
    decision: str
    confidence: float
    defects_count: int
    timestamp: str
    token_usage: Optional[Dict[str, int]] = None
    notes: Optional[str] = None
    # review 阶段的完整报告（findings/score 等）；聚合值之外的明细不再丢失。
    review_payload: Optional[Dict[str, Any]] = None
    # 审计增量（CAAPF-lite）：review 迭代带 parser 降级/证据截断/未核实高危
    # finding，verify 迭代带 evidence_level——失败可归因性的最小原料。
    audit: Optional[Dict[str, Any]] = None


@dataclass
class LoopResult:
    success: bool
    final_decision: str
    final_pr_diff: str
    total_iterations: int
    iterations: List[LoopIteration] = field(default_factory=list)
    resolve_rate: float = 0.0  # 来自 verifier（如提供 oracle）
    token_usage_total: Optional[Dict[str, int]] = None
    strategy: str = "review_guided"
    # Which orchestrator path actually ran. `strategy` is what the caller ASKED
    # for; these two diverge legitimately (best_of_n/hybrid delegate to
    # review_guided when an explicit initial_pr is supplied, because there is
    # nothing to generate). Recording both keeps a debugger from being told
    # "best_of_n ran" when no candidate was ever generated.
    executed_strategy: str = ""
    elapsed_seconds: float = 0.0
    message: str = ""
    # 最终 verdict 所依据的执行证据等级：
    # "tests_passed" | "tests_failed" | "patch_applied_only" | "patch_failed" | "not_run"
    # patch_applied_only 是弱证据放行（no-tests weak-pass），不得与 tests_passed 同权解读。
    verification_status: str = "not_run"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class LoopSubAgent:
    """闭环 SubAgent"""

    def __init__(
        self,
        review_skill: Any = None,
        revise_skill: Any = None,
        generator_skill: Any = None,
        verifier_skill: Any = None,
        max_iterations: int = 5,
        early_stop: bool = True,
        strategy: str = "review_guided",
        n_best_of: int = 3,
        output_dir: Optional[str] = None,
    ):
        self.review_skill = review_skill
        self.revise_skill = revise_skill
        self.generator_skill = generator_skill
        self.verifier_skill = verifier_skill
        self.max_iterations = max_iterations
        self.early_stop = early_stop
        self.strategy = strategy
        self.n_best_of = n_best_of
        self.output_dir = Path(output_dir) if output_dir else None
        self.name = "loop"
        self.capabilities = [
            "orchestrate_loop",
            "track_iterations",
            "early_stopping",
            "best_of_n",
            "review_guided",
        ]
        if self.output_dir:
            self.output_dir.mkdir(parents=True, exist_ok=True)

    async def execute(self, context: Dict[str, Any]) -> LoopResult:
        """统一入口"""
        t0 = datetime.now()
        # 显式剔除潜在 oracle
        for forbidden in ("golden_patch", "gold_patch", "oracle"):
            if forbidden in context:
                raise ValueError(
                    f"'{forbidden}' must not be passed to loop. "
                    "Provide it ONLY to a verifier after the loop, never to review/revise."
                )

        issue = context.get("issue", "")
        if not issue:
            raise ValueError("[LoopSubAgent] context.issue is required.")

        repo_path = context.get("repo_path")
        initial_pr = context.get("initial_pr")
        max_iter = int(context.get("max_iterations", self.max_iterations))
        strategy = context.get("strategy", self.strategy)
        n_best = int(context.get("n_best_of", self.n_best_of))
        prompt_style = context.get("prompt_style")
        feedback_level = context.get("revision_feedback_level")
        # Evaluation metadata reaches the verifier — and ONLY the verifier
        # (docs/security.md §1). It travels through this path or not at all:
        # without the plumbing below, every loop verify degraded to a
        # patch-application check and `resolve_rate` was structurally stuck at
        # 0.0, which silently hollowed out the "V" of the loop and made the RRR
        # metric unmeasurable through the CLI.
        test_info = context.get("test_info")
        test_runner = context.get("test_runner")

        if strategy == "best_of_n":
            r = await self._run_best_of_n(issue, repo_path, n_best, t0,
                                          prompt_style=prompt_style,
                                          test_info=test_info,
                                          test_runner=test_runner,
                                          initial_pr=initial_pr)
        elif strategy == "hybrid":
            r = await self._run_hybrid(issue, repo_path, initial_pr, n_best, t0,
                                       max_iter=max_iter,
                                       prompt_style=prompt_style,
                                       feedback_level=feedback_level,
                                       test_info=test_info,
                                       test_runner=test_runner)
        else:
            r = await self._run_review_guided(issue, repo_path, initial_pr, max_iter, t0,
                                              prompt_style=prompt_style,
                                              feedback_level=feedback_level,
                                              test_info=test_info,
                                              test_runner=test_runner)

        r.elapsed_seconds = (datetime.now() - t0).total_seconds()
        # Ownership split, deliberately one-way:
        #   `strategy`           — what the CALLER asked for. Only set here.
        #   `executed_strategy`  — what actually ran. Only the orchestrators
        #                          (`_run_*`) set it, because only they know
        #                          about delegation (hybrid → best_of_n →
        #                          review_guided, and initial_pr short-circuits).
        # `execute` never guesses it. The fallback below exists only so a future
        # orchestrator that forgets to record itself degrades to the requested
        # strategy instead of shipping an empty field.
        r.strategy = strategy
        if not r.executed_strategy:
            r.executed_strategy = strategy if strategy in (
                "review_guided", "best_of_n") else "review_guided"
        if self.output_dir:
            self.save_log(r)
        return r

    # ==================================================================
    # Strategy: review_guided
    # ==================================================================
    async def _run_review_guided(
        self,
        issue: str,
        repo_path: Optional[str],
        initial_pr: Optional[Dict[str, Any]],
        max_iter: int,
        t0: datetime,
        prompt_style: Optional[str] = None,
        feedback_level: Optional[str] = None,
        test_info: Optional[Dict[str, Any]] = None,
        test_runner: Optional[List[str]] = None,
    ) -> LoopResult:
        iterations: List[LoopIteration] = []
        token_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        current_pr = initial_pr or {}
        # Why the loop stopped. Default matches "the for-loop ran to completion";
        # every early `break` overwrites it, so the reported reason is never a
        # guess. (It used to be hard-coded to "max iterations reached", which
        # mislabelled revisions that died on iteration 1.)
        stop_reason = f"max iterations reached ({max_iter})"

        # 如果没有 initial_pr 且有 generator，则先生成一个
        if not current_pr.get("diff") and self.generator_skill:
            gen = await self._generate(issue, repo_path)
            accum_usage(token_total, gen.get("token_usage"))
            iterations.append(self._mk_iter(1, "generate", "n/a", gen.get("confidence", 0.5), 0,
                                            notes=gen.get("rationale", "")))
            current_pr = {
                "title": gen.get("title", ""),
                "body": gen.get("body", ""),
                "diff": gen.get("diff", ""),
            }

        # Outstanding prior P0/P1 findings, carried across revisions so a
        # revision cannot make a blocker disappear just by not being mentioned
        # again. The reviewer's closure gate must explicitly clear each one
        # before an approving verdict is accepted.
        outstanding_blockers: List[Dict[str, Any]] = []
        for i in range(1, max_iter + 1):
            # 1) review
            rev = await self._review(issue, current_pr, repo_path,
                                     prompt_style=prompt_style,
                                     prior_findings=outstanding_blockers or None)
            rev_unreliable = bool(rev.get("truncated_repair") or rev.get("parse_error"))
            it = self._mk_iter(i, "review",
                               rev.get("decision", "request_changes"),
                               rev.get("confidence", 0.5),
                               len(rev.get("defects", [])),
                               token_usage=rev.get("token_usage"),
                               notes=("untrusted review output "
                                      "(truncated_repair/parse_error); "
                                      "approve withheld") if rev_unreliable else None)
            it.review_payload = rev
            it.audit = _review_audit(rev)
            iterations.append(it)
            accum_usage(token_total, rev.get("token_usage"))
            outstanding_blockers = _update_outstanding_blockers(
                outstanding_blockers, rev)
            if outstanding_blockers:
                it.audit["outstanding_blockers"] = [
                    {"id": e.get("id"), "severity": e.get("severity"),
                     "title": e.get("title")}
                    for e in outstanding_blockers
                ]

            # Budget exhaustion leaves files without a review: never present
            # that as an ordinary "request changes and no defects" — stop
            # explicitly, retaining the partial findings in iteration payloads.
            manifest = rev.get("review_manifest") or {}
            budget_failures = [
                f for f in (manifest.get("failed") or [])
                if isinstance(f, dict) and f.get("class") == "budget_exhausted"
            ]
            if budget_failures:
                failed = [f for f in (manifest.get("failed") or [])
                          if isinstance(f, dict)]
                paths = list(dict.fromkeys(
                    str(f.get("path") or "<diff>") for f in failed))
                listed = ", ".join(paths[:6])
                if len(paths) > 6:
                    listed += f" ... (+{len(paths) - 6} more)"
                return LoopResult(
                    success=False,
                    final_decision="review_incomplete",
                    final_pr_diff=current_pr.get("diff", ""),
                    total_iterations=len(iterations),
                    iterations=iterations,
                    resolve_rate=0.0,
                    token_usage_total=token_total,
                    strategy="review_guided",
                    executed_strategy="review_guided",
                    verification_status="not_run",
                    message=("token budget exhausted; review coverage incomplete "
                             f"({len(paths)} file(s) not reviewed: {listed}); "
                             "partial review results retained in the iteration audit"),
                )

            # Completely unparseable review output carries no actionable feedback;
            # blind revision cannot converge — stop early with an explicit verdict.
            # (truncated_repair alone still holds partial findings, so it goes
            # through the normal revise path instead.)
            if rev.get("parse_error"):
                return LoopResult(
                    success=False,
                    final_decision="review_unparseable",
                    final_pr_diff=current_pr.get("diff", ""),
                    total_iterations=len(iterations),
                    iterations=iterations,
                    resolve_rate=0.0,
                    token_usage_total=token_total,
                    strategy="review_guided",
                    executed_strategy="review_guided",
                    verification_status="not_run",
                    message="review output unparseable; no actionable feedback — loop stopped",
                )

            # The score-floor gate and refuted findings can both leave a
            # rejecting decision with an empty defects list. Sending that to
            # the reviser is an unguided edit loop: stop and say why. This is
            # an explicit loop-level signal, not a silent "approve".
            if (rev.get("decision") in DECISION_REJECTING
                    and not rev.get("defects")):
                return LoopResult(
                    success=False,
                    final_decision=rev.get("decision", "request_changes"),
                    final_pr_diff=current_pr.get("diff", ""),
                    total_iterations=len(iterations),
                    iterations=iterations,
                    resolve_rate=0.0,
                    token_usage_total=token_total,
                    strategy="review_guided",
                    executed_strategy="review_guided",
                    verification_status="not_run",
                    message=("review requested changes without actionable defects; "
                             "loop stopped instead of revising blind"),
                )

            # A truncated or unparseable-then-failed review cannot guarantee the
            # lost tail held no P0 — withhold approve and force another revision.
            if not rev_unreliable and rev.get("decision") in DECISION_APPROVING:
                # Approval is insufficient when a configured verifier fails.
                # _verify retains the existing no-tests weak-pass policy.
                rr = await self._verify(current_pr, repo_path,
                                        test_info=test_info, test_runner=test_runner)
                verification_failed = rr is not None and not rr["passed"]
                weak_evidence = (rr is not None
                                 and rr["evidence_level"] == "patch_applied_only")
                if rr:
                    vit = self._mk_iter(i, "verify",
                                        "verification_failed" if verification_failed else "approve",
                                        rr["confidence"], 0, notes=rr["details"])
                    vit.audit = _verify_audit(rr)
                    iterations.append(vit)
                if weak_evidence:
                    # Weak-pass stays allowed by design (ad-hoc reviews often
                    # have no test suite), but the approve must not carry the
                    # same weight as a tests-backed one: cap the recorded
                    # confidence and say so in the message.
                    if it.confidence > 0.6:
                        it.confidence = 0.6
                    it.notes = ((it.notes + "; ") if it.notes else "") + \
                        "confidence capped: approval rests on patch-application " \
                        "evidence only (no tests were run)"
                return LoopResult(
                    success=not verification_failed,
                    final_decision="verification_failed" if verification_failed else rev.get("decision", "approve"),
                    final_pr_diff=current_pr.get("diff", ""),
                    total_iterations=len(iterations),
                    iterations=iterations,
                    resolve_rate=rr["resolve_rate"] if rr else 0.0,
                    token_usage_total=token_total,
                    strategy="review_guided",
                    executed_strategy="review_guided",
                    verification_status=rr["evidence_level"] if rr else "not_run",
                    message=(f"verification failed at iteration {i}: {rr['details']}"
                             if verification_failed
                             else f"approved at iteration {i}"
                                  + (f" (confidence capped at {it.confidence}; evidence: patch"
                                     " application only — no tests were run)"
                                     if weak_evidence else "")),
                )

            # 2) reach max, 提前 stop
            if self.early_stop and i >= max_iter:
                stop_reason = f"max iterations reached ({max_iter})"
                break

            # 2.5) 本地决策层(可选):laya 判定 revise 还是 regenerate。
            # 未安装 laya_mlx / 模型缺失 / 推理失败时返回 None → 维持原有
            # 「总是 revise」行为,无本地模型的环境零行为变化。
            action = choose_revision_action(rev)
            if action == "regenerate" and self.generator_skill:
                gen = await self._generate(
                    issue, repo_path,
                    prior_failures=[_failure_summary(current_pr, rev)])
                accum_usage(token_total, gen.get("token_usage"))
                if gen.get("diff"):
                    iterations.append(self._mk_iter(
                        i, "regenerate", "ok", gen.get("confidence", 0.5),
                        len(rev.get("defects", [])),
                        notes=f"laya chose regenerate; {gen.get('rationale', '')}"))
                    current_pr = {"title": gen.get("title", ""),
                                  "body": gen.get("body", ""),
                                  "diff": gen.get("diff", "")}
                    continue
                iterations.append(self._mk_iter(
                    i, "regenerate", "failed", 0.0, 0,
                    notes="laya chose regenerate but generator returned an "
                          "empty diff; falling back to revise"))
                # 有意不 continue：同一轮内回落 revise。若 continue，下一轮会
                # 对已知被拒的 diff 再烧一次 review 调用，更贵。

            # 3) revise
            if not self.revise_skill:
                stop_reason = "no reviser configured — cannot act on the review"
                break
            new_pr = await self._revise(issue, current_pr, rev.get("defects", []), repo_path,
                                        decision=rev.get("decision", "request_changes"),
                                        prompt_style=prompt_style,
                                        feedback_level=feedback_level)
            if not new_pr or not new_pr.get("diff"):
                failed_pr = new_pr or {}
                why = failed_pr.get("status") or "no_output"
                summary = failed_pr.get("changes_summary", "")
                parse_error = failed_pr.get("parse_error")
                diagnostics = failed_pr.get("diagnostics") or []
                accum_usage(token_total, failed_pr.get("token_usage"))
                notes = [
                    f"empty diff (revise status={why})",
                    f"changes_summary={summary}",
                    f"diagnostics={len(diagnostics)}",
                ]
                if parse_error:
                    notes.insert(2, f"parse_error={parse_error}")
                failed_iter = self._mk_iter(
                    i, "revise", "failed", 0.0, 0, notes="; ".join(notes))
                failed_iter.audit = {
                    "changes_summary": summary,
                    "parse_error": parse_error,
                    "diagnostics": diagnostics,
                }
                iterations.append(failed_iter)
                # Report the real reason: claiming "max iterations reached" here
                # was actively misleading — the loop stopped after ONE review
                # because the reviser returned nothing.
                stop_reason = (f"revise produced no usable diff at iteration {i} "
                               f"(reviser status={why})")
                break
            accum_usage(token_total, new_pr.get("token_usage"))
            iterations.append(self._mk_iter(i, "revise", "ok",
                                            0.5, len(rev.get("defects", [])), notes=new_pr.get("changes_summary", "")))
            current_pr = new_pr

        # 未通过：跑 verifier（如提供）以拿到 RRR
        rr = await self._verify(current_pr, repo_path,
                                test_info=test_info, test_runner=test_runner)
        if rr:
            vit = self._mk_iter(len(iterations) + 1, "verify",
                                "verification_failed" if not rr["passed"] else "approve",
                                rr["confidence"], 0, notes=rr["details"])
            vit.audit = _verify_audit(rr)
            iterations.append(vit)

        return LoopResult(
            success=False,
            final_decision="request_changes",
            final_pr_diff=current_pr.get("diff", ""),
            total_iterations=len(iterations),
            iterations=iterations,
            resolve_rate=rr["resolve_rate"] if rr else 0.0,
            token_usage_total=token_total,
            strategy="review_guided",
            executed_strategy="review_guided",
            verification_status=rr["evidence_level"] if rr else "not_run",
            message=stop_reason,
        )

    # ==================================================================
    # Strategy: best_of_n
    # ==================================================================
    async def _run_best_of_n(
        self,
        issue: str,
        repo_path: Optional[str],
        n: int,
        t0: datetime,
        prompt_style: Optional[str] = None,
        test_info: Optional[Dict[str, Any]] = None,
        test_runner: Optional[List[str]] = None,
        initial_pr: Optional[Dict[str, Any]] = None,
    ) -> LoopResult:
        """Wave-based best-of-N (swarm-style).

        Wave 1: min(3, n) perspective-diverse candidates generated and reviewed
        IN PARALLEL over ONE shared exploration (previously each candidate ran
        its own explorer — pure redundancy for the same repo + issue).
        Wave 2+: serial expansion, one candidate at a time, fed a compact
        failure memory of everything rejected so far.
        Adjudication is evidence-first: with a configured verifier, an approved
        candidate only succeeds when verify passes; review confidence is used for
        ordering, never as a substitute for executable evidence. Without a verifier,
        the no-verifier policy matches review_guided and reports ``not_run``.

        An explicit ``initial_pr`` skips generation entirely — same contract as
        ``_run_hybrid`` and ``--initial-pr-diff``: "review/revise THIS candidate".
        Without this branch the supplied patch was silently discarded and the
        loop generated its own candidates instead.
        """
        from .generator_agent import PERSPECTIVE_ROTATION

        iterations: List[LoopIteration] = []
        token_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        if initial_pr and initial_pr.get("diff"):
            rg = await self._run_review_guided(
                issue, repo_path, initial_pr, self.max_iterations, t0,
                prompt_style=prompt_style,
                test_info=test_info,
                test_runner=test_runner,
            )
            # Delegation, stated once because it looks like a contradiction otherwise:
            # this method was asked for best_of_n, but with an explicit patch in
            # hand there is nothing to generate — only to review. So it runs the
            # review_guided orchestrator and returns ITS result, which reports
            # `executed_strategy="review_guided"` (set by that method, not here)
            # while `execute()` records the REQUESTED `strategy="best_of_n"`.
            # Both fields are then truthful: what was asked, and what ran.
            #
            # Record the skipped phase too: without it the timeline opens with a
            # `review` iteration and "why was no candidate generated?" is
            # unanswerable from the LoopResult alone.
            rg.iterations.insert(0, self._mk_iter(
                0, "generate", "skipped", 0.0, 0,
                notes="best_of_n: initial_pr supplied — candidate generation skipped"))
            rg.total_iterations = len(rg.iterations)
            rg.message = (f"best_of_n: initial PR supplied → generation skipped; "
                          f"{rg.message}")
            return rg

        if not self.generator_skill:
            return LoopResult(
                success=False, final_decision="no_generator",
                final_pr_diff="", total_iterations=0, iterations=[],
                token_usage_total=token_total, strategy="best_of_n",
                    executed_strategy="best_of_n",
                message="generator_skill is required for best_of_n",
            )

        # Shared exploration: run once, reused by every candidate.
        explore_fn = getattr(self.generator_skill, "explore", None)
        exploration = (await explore_fn(issue, repo_path)) if callable(explore_fn) else None

        candidates: List[Dict[str, Any]] = []
        prior_failures: List[Dict[str, Any]] = []

        k = 0
        while k < n:
            wave = min(3, n) if k == 0 else 1
            wave = min(wave, n - k)
            gens_raw = await asyncio.gather(*[
                self._generate(
                    issue, repo_path,
                    perspective=PERSPECTIVE_ROTATION[(k + j) % len(PERSPECTIVE_ROTATION)],
                    # snapshot the memory: later waves keep appending to the
                    # live list, and a shared reference would mutate what an
                    # earlier call was recorded/awaited with
                    prior_failures=list(prior_failures) if prior_failures else None,
                    exploration=exploration,
                )
                for j in range(wave)
            ], return_exceptions=True)
            # A host turn is a control signal, not a candidate failure: re-raise
            # before the error-isolation branch below turns it into "".
            _raise_protocol_signals(gens_raw)
            # Error isolation: one candidate's failure must not sink the wave
            # (self-review P1). Failed generates become empty candidates that
            # skip review; failed reviews become untrusted rejections.
            gens: List[Dict[str, Any]] = [
                g if not isinstance(g, Exception) else {
                    "title": "", "body": "", "diff": "",
                    "rationale": f"generate error: {g}", "confidence": 0.0,
                }
                for g in gens_raw
            ]
            prs = [{"title": g.get("title", ""), "body": g.get("body", ""),
                    "diff": g.get("diff", "")} for g in gens]

            async def _review_or_skip(pr: Dict[str, Any]) -> Dict[str, Any]:
                if not pr.get("diff"):
                    return {"decision": "request_changes", "confidence": 0.0,
                            "defects": [], "findings": [],
                            "parse_error": "skipped: empty generated diff",
                            "token_usage": None}
                # Reuse the shared exploration: every candidate targets the SAME
                # repo + issue, so re-running the explorer once per candidate was
                # pure redundancy (measured: N=3 → 3 explorer passes).
                # Tagged here rather than at the shared call site: the generator
                # consumes the raw payload (and tests pin that it arrives
                # unmodified), while only the REVIEWER needs to know whether the
                # evidence base was empty.
                return await self._review(
                    issue, pr, repo_path,
                    prompt_style=prompt_style,
                    repo_context=_tag_shared_exploration(
                        exploration, has_repo=bool(repo_path)))

            revs_raw = await asyncio.gather(
                *[_review_or_skip(pr) for pr in prs], return_exceptions=True)
            _raise_protocol_signals(revs_raw)
            revs: List[Dict[str, Any]] = [
                r if not isinstance(r, Exception) else {
                    "decision": "request_changes", "confidence": 0.0,
                    "defects": [], "findings": [],
                    "parse_error": f"review error: {r}", "token_usage": None,
                }
                for r in revs_raw
            ]
            for j, (gen, pr, rev) in enumerate(zip(gens, prs, revs)):
                idx = k + j + 1
                accum_usage(token_total, gen.get("token_usage"))
                iterations.append(self._mk_iter(
                    idx, "generate", "n/a", gen.get("confidence", 0.5), 0,
                    notes=gen.get("rationale", "")))
                rev_unreliable = bool(rev.get("truncated_repair") or rev.get("parse_error"))
                it = self._mk_iter(
                    idx, "review", rev.get("decision", "request_changes"),
                    rev.get("confidence", 0.5), len(rev.get("defects", [])),
                    token_usage=rev.get("token_usage"),
                    notes=("untrusted review output; "
                           "approve withheld") if rev_unreliable else None)
                it.review_payload = rev
                it.audit = _review_audit(rev)
                iterations.append(it)
                accum_usage(token_total, rev.get("token_usage"))
                approved = (not rev_unreliable
                            and rev.get("decision") in DECISION_APPROVING)
                candidates.append({
                    "pr": pr, "idx": idx, "approved": approved,
                    "decision": rev.get("decision", "request_changes"),
                    "confidence": rev.get("confidence", 0.0),
                })
                if not approved:
                    prior_failures.append(_failure_summary(gen, rev))
            k += wave
            if any(c["approved"] for c in candidates):
                break  # progressive swarm: stop expanding once approvable

        # ---- Adjudication: evidence-first ----
        resolve_rate = 0.0
        verification_status = "not_run"
        approved_verification_failed = False
        approved = sorted((c for c in candidates if c["approved"]),
                          key=lambda c: -c["confidence"])
        for c in approved:
            rr = await self._verify(c["pr"], repo_path,
                                    test_info=test_info, test_runner=test_runner)
            if rr:
                verification_status = rr["evidence_level"]
                vit = self._mk_iter(
                    len(iterations) + 1, "verify",
                    "verification_failed" if not rr["passed"] else "approve",
                    rr["confidence"], 0, notes=rr["details"])
                vit.audit = _verify_audit(rr)
                iterations.append(vit)
                resolve_rate = max(resolve_rate, rr["resolve_rate"])
                if not rr["passed"]:
                    approved_verification_failed = True
            if rr is None:
                return LoopResult(
                    success=True, final_decision=c["decision"],
                    final_pr_diff=c["pr"].get("diff", ""),
                    total_iterations=len(iterations), iterations=iterations,
                    resolve_rate=resolve_rate, token_usage_total=token_total,
                    strategy="best_of_n",
                    executed_strategy="best_of_n",
                    verification_status="not_run",
                    message=(f"candidate {c['idx']}/{len(candidates)} approved; "
                             "verifier not configured — verification not run"),
                )
            if rr["passed"]:
                return LoopResult(
                    success=True, final_decision=c["decision"],
                    final_pr_diff=c["pr"].get("diff", ""),
                    total_iterations=len(iterations), iterations=iterations,
                    resolve_rate=resolve_rate, token_usage_total=token_total,
                    strategy="best_of_n",
                    executed_strategy="best_of_n",
                    verification_status=verification_status,
                    message=f"candidate {c['idx']}/{len(candidates)} approved+verified",
                )

        # No approved candidate survived verify. Evidence tie-break among the
        # rejected: verify the top-2 by confidence; a verify-pass is recorded
        # as the final diff but does NOT flip success (review was not passed).
        rest = sorted((c for c in candidates if not c["approved"]),
                      key=lambda c: -c["confidence"])
        best_diff = (rest[0]["pr"]["diff"] if rest else
                     approved[0]["pr"].get("diff", "") if approved else "")
        for c in rest[:2]:
            if not c["pr"].get("diff"):
                continue
            rr = await self._verify(c["pr"], repo_path,
                                    test_info=test_info, test_runner=test_runner)
            if rr:
                verification_status = rr["evidence_level"]
                vit = self._mk_iter(
                    len(iterations) + 1, "verify",
                    "verification_failed" if not rr["passed"] else "approve",
                    rr["confidence"], 0, notes=rr["details"])
                vit.audit = _verify_audit(rr)
                iterations.append(vit)
                resolve_rate = max(resolve_rate, rr["resolve_rate"])
            if rr and rr["passed"]:
                return LoopResult(
                    success=False,
                    final_decision=("verification_failed" if approved_verification_failed
                                    else "reject"),
                    final_pr_diff=c["pr"]["diff"],
                    total_iterations=len(iterations), iterations=iterations,
                    resolve_rate=resolve_rate, token_usage_total=token_total,
                    strategy="best_of_n",
                    executed_strategy="best_of_n",
                    verification_status=verification_status,
                    message=(f"candidate {c['idx']} verify-passed but "
                             "review-rejected; returning as evidence-ranked best"),
                )

        return LoopResult(
            success=False,
            final_decision=("verification_failed" if approved_verification_failed
                            else "reject"),
            final_pr_diff=best_diff, total_iterations=len(iterations),
            iterations=iterations, resolve_rate=resolve_rate,
            token_usage_total=token_total, strategy="best_of_n",
                    executed_strategy="best_of_n",
            verification_status=verification_status,
            message=(f"no candidate approved in {len(candidates)}; "
                     "verifier not configured — verification not run"
                     if not self.verifier_skill else
                     f"no candidate approved+verified in {len(candidates)}"),
        )

    # ==================================================================
    # Strategy: hybrid (best_of_n(3) → if no approve, switch to review_guided)
    # ==================================================================
    async def _run_hybrid(
        self,
        issue: str,
        repo_path: Optional[str],
        initial_pr: Optional[Dict[str, Any]],
        n: int,
        t0: datetime,
        max_iter: Optional[int] = None,
        prompt_style: Optional[str] = None,
        feedback_level: Optional[str] = None,
        test_info: Optional[Dict[str, Any]] = None,
        test_runner: Optional[List[str]] = None,
    ) -> LoopResult:
        n = min(n, 3)
        # An explicit initial PR means "review/revise THIS candidate" — the
        # documented self-review contract of `--initial-pr-diff`. Running the
        # best_of_n generation phase first would silently discard the patch the
        # caller supplied (its seed came from the generated winner), so the
        # generation phase is skipped entirely when a diff is provided.
        if initial_pr and initial_pr.get("diff"):
            rg = await self._run_review_guided(
                issue, repo_path, initial_pr, max_iter or self.max_iterations, t0,
                prompt_style=prompt_style,
                feedback_level=feedback_level,
                test_info=test_info,
                test_runner=test_runner,
            )
            # `execute` owns strategy/executed_strategy (single source).
            # Record the skipped phase explicitly: without it the timeline opens
            # with a `review` iteration, so "why was no candidate generated?"
            # cannot be answered from the LoopResult alone.
            rg.iterations.insert(0, self._mk_iter(
                0, "generate", "skipped", 0.0, 0,
                notes="hybrid: initial_pr supplied — best_of_n generation skipped"))
            rg.total_iterations = len(rg.iterations)
            rg.message = (f"hybrid: initial PR supplied → best_of_n skipped; "
                          f"{rg.message}")
            return rg
        bon = await self._run_best_of_n(issue, repo_path, n, t0,
                                        prompt_style=prompt_style,
                                        test_info=test_info,
                                        test_runner=test_runner)
        if bon.success:
            # `bon.executed_strategy` already says "best_of_n" (set by
            # `_run_best_of_n`); `execute` records the requested "hybrid".
            bon.message = (f"hybrid: best_of_n approved in {n} candidates; "
                           f"{bon.message}")
            return bon
        # 用 best candidate 作为初始 PR，跑 review_guided
        seed_pr = {"diff": bon.final_pr_diff, "title": "Hybrid seed", "body": ""}
        rg = await self._run_review_guided(issue, repo_path, seed_pr,
                                           max_iter or self.max_iterations, t0,
                                           prompt_style=prompt_style,
                                           feedback_level=feedback_level,
                                           test_info=test_info,
                                           test_runner=test_runner)
        # `rg.executed_strategy` already says "review_guided" (set by
        # `_run_review_guided`); `execute` records the requested "hybrid".
        if bon.token_usage_total:
            if rg.token_usage_total is None:
                rg.token_usage_total = {}
            accum_usage(rg.token_usage_total, bon.token_usage_total)
        rg.iterations = bon.iterations + rg.iterations
        rg.total_iterations = len(rg.iterations)
        rg.message = f"hybrid: best_of_n failed → review_guided took over; {rg.message}"
        return rg

    # ==================================================================
    # Primitive wrappers (skill 层也可能实现)
    # ==================================================================
    async def _review(self, issue: str, pr: Dict[str, Any], repo_path: Optional[str],
                       prompt_style: Optional[str] = None,
                       repo_context: Optional[Dict[str, Any]] = None,
                       prior_findings: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        if not self.review_skill:
            return {"decision": "request_changes", "confidence": 0.5,
                    "defects": [], "token_usage": None}
        kwargs: Dict[str, Any] = dict(
            issue=issue,
            pr_title=pr.get("title", ""),
            pr_body=pr.get("body", ""),
            pr_diff=pr.get("diff", ""),
            repo_path=repo_path,
            prompt_style=prompt_style,
        )
        if repo_context is not None:
            kwargs["repo_context"] = repo_context
        if prior_findings:
            kwargs["prior_findings"] = prior_findings
        out = await self.review_skill.execute(**kwargs)
        # SkillResult 信封解包（修复：此前直接读信封顶层导致 decision
        # 恒为默认值 request_changes、defects 恒空、revise 恒 empty diff）
        d = _unwrap_skill(out)
        # Robustness: ensure required keys exist (both flat and nested shapes pass through)
        d.setdefault("decision", "request_changes")
        d.setdefault("confidence", 0.5)
        d.setdefault("defects", [])
        d.setdefault("token_usage", None)
        return d

    async def _revise(
        self, issue: str, pr: Dict[str, Any], defects: List[Dict[str, Any]],
        repo_path: Optional[str],
        prompt_style: Optional[str] = None,
        feedback_level: Optional[str] = None,
        decision: str = "request_changes",
    ) -> Optional[Dict[str, Any]]:
        if not self.revise_skill:
            return None
        out = await self.revise_skill.execute(
            issue=issue,
            original_pr_title=pr.get("title", ""),
            original_pr_body=pr.get("body", ""),
            original_pr_diff=pr.get("diff", ""),
            review_report={"defects": defects, "decision": decision},
            repo_path=repo_path,
            prompt_style=prompt_style,
            feedback_level=feedback_level,
        )
        d = _unwrap_skill(out)
        if d:
            return {"title": d.get("title", ""), "body": d.get("body", ""),
                    "diff": d.get("diff", ""),
                    "changes_summary": d.get("changes_summary", ""),
                    "status": d.get("status", ""),
                    "parse_error": d.get("parse_error"),
                    "diagnostics": list(d.get("diagnostics") or []),
                    "token_usage": d.get("token_usage")}
        return None

    async def _generate(
        self, issue: str, repo_path: Optional[str],
        perspective: Optional[str] = None,
        prior_failures: Optional[List[Dict[str, Any]]] = None,
        exploration: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if not self.generator_skill:
            return {"title": "", "body": "", "diff": "", "rationale": "", "confidence": 0.0}
        kwargs: Dict[str, Any] = {"issue": issue, "repo_path": repo_path}
        if perspective is not None:
            kwargs["perspective"] = perspective
        if prior_failures is not None:
            kwargs["prior_failures"] = prior_failures
        if exploration is not None:
            kwargs["exploration"] = exploration
        out = await self.generator_skill.execute(**kwargs)
        return _unwrap_skill(out)

    async def _verify(
        self, pr: Dict[str, Any], repo_path: Optional[str],
        test_info: Optional[Dict[str, Any]] = None,
        test_runner: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        if not self.verifier_skill:
            return None
        # 注意：verifier 可以接收 oracle / test_info（评测用），但不允许来自 prompt 链路。
        # test_info 是让 `resolution_status` 变成 resolved/not_resolved 的**唯一**输入：
        # 不传它，验证就退化成 apply-only，resolve_rate 结构性恒为 0。
        out = await self.verifier_skill.execute(
            pr_diff=pr.get("diff", ""),
            repo_path=repo_path,
            test_info=test_info,
            test_runner=test_runner,
        )
        d = _unwrap_skill(out)
        status = d.get("resolution_status")
        # Without test_info the verifier can only apply the patch — that is a
        # weak PASS signal (syntax/context sanity), not a failure; labeling it
        # "review_failed" misled loop iteration records (self-loop round 5).
        passed = d.get("passed", False) or (
            d.get("patch_applied", False) and status in (None, "unknown", "")
        )
        # Evidence level makes the weak-pass downgrade VISIBLE: an approve that
        # rests on "the patch applied" must never read the same as one that
        # rests on "the tests passed" (Euler: compliance-pass ≠ semantic-pass).
        if status in ("resolved", "partially_resolved"):
            evidence_level = "tests_passed" if passed else "tests_failed"
        elif status == "not_resolved":
            evidence_level = "tests_failed"
        elif passed:
            evidence_level = "patch_applied_only"
        elif d.get("patch_applied") is False:
            evidence_level = "patch_failed"
        else:
            evidence_level = "tests_failed"
        return {
            "passed": passed,
            "confidence": d.get("confidence", 0.0) or (0.5 if passed else 0.0),
            "details": d.get("details", ""),
            "evidence_level": evidence_level,
            "resolve_rate": 1.0 if status == "resolved" else
                           (0.5 if status == "partially_resolved" else 0.0),
        }

    # ==================================================================
    def _mk_iter(
        self, i: int, phase: str, decision: str, conf: float,
        defects_count: int,
        token_usage: Optional[Dict[str, int]] = None,
        notes: Optional[str] = None,
    ) -> LoopIteration:
        return LoopIteration(
            iteration=i,
            phase=phase,
            decision=decision,
            confidence=conf,
            defects_count=defects_count,
            timestamp=datetime.now().isoformat(),
            token_usage=token_usage,
            notes=notes,
        )

    def save_log(self, result: LoopResult, filename: Optional[str] = None) -> Path:
        if not self.output_dir:
            raise ValueError("output_dir not set")
        if filename is None:
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            filename = f"loop_{ts}.json"
        path = self.output_dir / filename
        with open(path, "w") as f:
            json.dump(result.to_dict(), f, indent=2, ensure_ascii=False)
        return path

    def get_capabilities(self) -> List[str]:
        return self.capabilities

    def get_status(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "type": "loop",
            "strategy": self.strategy,
            "max_iterations": self.max_iterations,
            "early_stop": self.early_stop,
            "capabilities": self.capabilities,
        }
