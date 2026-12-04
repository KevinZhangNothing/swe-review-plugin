# 闭环两堵墙修复实现计划

> REQUIRED SUB-SKILL: 按任务执行并遵守 test-driven-development。

**目标：** 让多文件长 diff 的 revise 具备有界输出与可恢复解析，消除待验证事项的 prompt 误导和 best_of_n 无 verifier 的误拒绝。

**架构：** 复用现有文件级 diff 分片；reviser 顺序执行、全成功才合并。Reviewer 保持 P0/P1 安全门禁，仅澄清验证事项出口并保留分片 recommended_actions。Loop 仅统一无 verifier 的既有策略。

**技术栈：** Python 3、asyncio、dataclasses、pytest、现有 adapter/CLI。

---

### 任务 1：Reviser 诊断与 JSON 修复

文件：swe_review/subagents/reviser_agent.py、tests/test_loop_robustness.py

1. 先写失败测试：首次响应畸形 JSON、修复响应为合法修订，断言成功且调用两次；连续失败时 diagnostics 包含原始/修复阶段、JSON 错误和响应尾；usage 为各次之和。
2. 运行 rtk pytest tests/test_loop_robustness.py -k repair_or_diagnostics -q，确认因功能缺失失败。
3. 给 RevisedPR 增加有界 diagnostics/parse_error；在现有 regen 内插入一次修复调用，保持 HostTurnRequired 等控制异常向外传播。
4. 重跑测试至通过，再运行整个文件确认旧的重试行为未变。

### 任务 2：多文件 reviser 分片与参数贯通

文件：swe_review/subagents/reviser_agent.py、swe_review/skill.py、swe_review/cli.py、tests/test_reviser_sharding.py、tests/test_cli_regressions.py、README.md

1. 先写失败测试：两个文件在较小预算下各调用一次并按原顺序合并；所有原 diff 文件恰好出现一次；越界文件失败；单片最终失败则整体空 diff；小 diff 仍只调用一次；单 oversized 文件保持单 shard；max_tokens 原样到达 adapter。
2. 运行新测试确认失败。
3. 使用 plan_shards 实现顺序全成功合并；每片复用任务 1 的恢复逻辑；允许文件集合做确定性 scope gate；合并后再次 validate_unified_diff。
4. ReviserSubAgent/ReviseSkill 增加 max_tokens=4096、shard_budget_chars=6000（0 禁用）；CLI revise/loop 增加对应 --revise-* 参数并传递。
5. 重跑新增测试、CLI 测试及 reviser 全部相关测试。

### 任务 3：待验证事项与 best_of_n

文件：swe_review/subagents/engineering_prompt.py、swe_review/subagents/reviewer_agent.py、swe_review/subagents/loop_agent.py、tests/test_diff_sharding.py、tests/test_subagents.py

1. 先写失败测试：prompt 明确无实证待验证项进入 recommended_actions；两个 shard 的 recommended_actions 稳定去重保留；无 verifier 的 best_of_n approved 候选 success=True/not_run；有 verifier 失败仍 verification_failed。
2. 运行这些测试确认失败。
3. 修改 prompt 和分片 action 合并；在 approved 候选循环只针对 rr is None 增加显式 no-verifier 成功分支，其余不动。
4. 重跑目标测试和整个相关文件。

### 任务 4：集成验证

1. 读回所有变更并运行 rtk git diff --check。
2. 运行 rtk pytest -q、rtk ruff check swe_review tests。
3. 运行构建命令并检查生成物差异；生成物不手改。
4. 审查公开参数、失败路径、token 聚合、HostTurnRequired 传播和全有或全无尽合并。
5. rtk git status --short 列出最终变更；不 commit/push。
