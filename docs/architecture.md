# SWE-Review Plugin 架构

## 1. 分层

```
Skills (swe_review/skill.py)
  └─ orchestrates ─▶ SubAgents (swe_review/subagents/*.py)
                       └─ chat() ─▶ Adapters (swe_review/tools/*.py)
                                         └─ subprocess ─▶ external CLI: claude / agent / opencode / pi
```

## 2. 闭环数据流（论文 §3/§4.3）

```
Issue
   │
   ▼
Generator (GenerateSkill)
   │ unified diff
   ▼
Reviewer (ReviewSkill → ReviewerSubAgent + ExplorerSubAgent)
   │ {decision, defects[]}
   ▼ (request_changes)
Reviser (ReviseSkill → ReviserSubAgent)
   │ unified diff
   ▼
Verifier (VerifySkill → VerifierSubAgent)
   │ {passed, resolution_status}
   ▼
approve ? merge : next iteration (≤ max_iterations)
```

## 3. 强约束（论文 §3.1）

- Reviewer 不得接收 `golden_patch` 或 `test_info`。三者都显式 `raise ValueError`：
  - `ReviewerSubAgent.__init__`
  - `ReviserSubAgent.__init__`
  - `GeneratorSubAgent.__init__`
- Verifier 可以接收 oracle（评测用），但**绝不**进入 review/revise 上下文。
- Verifier 默认 sandbox（`tempfile.mkdtemp`）：无效仓库或沙箱准备失败即返回失败，不回退到原仓库；已创建的临时目录在 `finally` 中清理。显式 `sandbox=False` 仍原地应用补丁。工作目录副本不提供操作系统级隔离。

## 3.1 审查完整性

- 每次 `ReviewerSubAgent.execute` 都生成 `review_manifest`：`selected` / `completed` / `failed[{path,class,reason}]` / `excluded[{path,reason}]` / `complete` / `terminal_state` / `coverage_rate`。`complete=false` 时 `_enforce_coverage_gate` 把批准降级为 `request_changes`（写 `summary.coverage_gate`），不会以 approve 离开 reviewer。无终态的被选文件记 `not_reviewed`，不会从账本里消失。
- `--max-tokens-budget` 是软上限：每个审查单元（单次/分片 review、synthesis、逐 finding 的复核/closure）调用前按 chars/4 预留估算（`_TokenBudget.try_reserve`），返回后按适配器报告的 `total_tokens` 结算（同一单元内部的 repair/regen 重试计入该单元总量，不单独预留）；买不起的分片不派发并记 `budget_exhausted`，synthesis 预算不足时跳过并退回确定性聚合，复核请求买不起则记 unresolved。`loop` 遇到 `budget_exhausted` 直接以 `final_decision="review_incomplete"` 结束，保留部分 findings。
- `swe-review preview` 是只读预检（不调用模型）：复用 `diff_paths_for_manifest`，输出分片计划、规则（含被本次 diff 修改而跳过的规则及原因）与 chars/4 token 下界。
- `summary.budget_exhausted` 在单次/分片路径使用同一 shape：`{stage, reason, max_tokens_budget, used_tokens}`（review 阶段另带 `estimated_prompt_tokens`）。`summary.coverage_gate` 说明覆盖缺口。

## 4. 与四款 CLI 的对接

| Adapter | CLI binary | Discovery | 安装策略 |
|--------|-----------|-----------|---------|
| `ClaudeCodeAdapter` | `claude` | `~/.claude/skills/`（不支持 `~/.agents/`） | `install.sh` 软链 |
| `CursorAdapter` | `agent` | `~/.agents/skills/` | `install.sh` 软链 |
| `OpenCodeAdapter` | `opencode` | `~/.agents/skills/` | `install.sh` 软链 |
| `PiAdapter` | `pi` | `~/.agents/skills/<name>/SKILL.md` | `install.sh` 软链 + `install-skills` 子命令 |
| `HostAdapter` | (无) | — | `--tool host`：prompt 落盘，由当前 agent 自己回答（见 docs/adapters.md） |

## 5. 测试 & 验证

```bash
python -m pip install -e .
python -m pip install pytest pytest-asyncio
pytest -q
```

覆盖率目标：subagent（forbidden-context 守卫必测）+ adapter construction + skill flow + verifier sandbox。
