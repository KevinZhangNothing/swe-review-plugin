# Reviser 长 diff 与审查误阻断修复设计

日期：2026-12-04

## 已证实问题

1. Reviser 每次原样重发完整 diff；畸形 JSON 只有重复生成，没有修复轮；多文件长 diff 没有输出长度隔离。
2. completion_tokens 会跨重试累计，且部分 adapter 只按字符估算，不能作为截断证据。需要逐次诊断，不能用累计值推断单次溢出。
3. Engineering prompt 虽要求“无法证明则不要报告”，却没有说明待运行验证的事项应进入 recommended_actions；分片审查还会丢弃该字段。
4. 直接使用的 LoopSubAgent 在 best_of_n 且无 verifier 时，会把已批准候选最终判为 reject，与 review_guided 的既有 no-verifier 策略不一致。

## 方案

### Reviser

- 复用 diff_sharding.plan_shards，按文件边界拆分多文件长 diff；小 diff 保持原有单请求路径。
- 默认分片预算 6000 字符，可通过 ReviserSubAgent / ReviseSkill 及 CLI --revise-shard-budget 调整；0 禁用。
- 新增可配置 max_tokens，CLI 为 --revise-max-tokens。它仍是 adapter 能力相关的请求参数，不虚称所有 CLI 都会强制执行。
- 每个分片采用“完整生成 → 一次 JSON 语法修复 → 有界全新重试”。语法修复只修 JSON，不允许编造丢失的代码。
- 每个分片都保留全部 defect 上下文，但硬限制只能输出本片文件；确定性检查越界文件，避免合并重复或无关补丁。
- 所有分片成功才合并；任一分片最终失败则整体 failed + 空 diff，不把缺文件的补丁交给下游。
- 合并顺序与原 diff 一致，再次运行 hunk 结构校验；token usage 跨原始调用、修复调用、重试和分片累计。
- RevisedPR 增加有界 diagnostics：分片、attempt、阶段、错误、响应长度、响应尾部和单次 usage；不记录无界完整响应。
- 单个文件超过预算时仍是独立 oversized shard，不拆 hunk；这是有意的正确性边界，避免独立修改同一文件 hunks 后产生错误的新行号。

### Reviewer

- 明确：只有静态代码证据已经证明的问题才能进入 findings/P0/P1。
- 需要运行测试、执行程序或行为对比才能确认，且当前没有代码实证的条目，写入 recommended_actions，不得作为 finding 阻断。
- 已有代码实证但需要补测试强化的真实问题仍可作为 finding，避免把门禁变成盲目放行。
- 不降低未知 severity→P1 的保守规则，不按关键词过滤 finding。
- 分片审查稳定去重合并 recommended_actions，避免待验证事项因分片被静默丢弃。

### best_of_n

- 无 verifier 时，可信 approved 候选按 review_guided 的现有策略成功返回，verification_status=not_run，message 明示未执行 verifier。
- 配置了 verifier 时保持严格 approved+verified；验证失败仍拒绝。

## 测试与验收

- TDD：每个行为先写失败测试并运行确认失败，再写实现。
- 覆盖：小 diff 单路径、多文件分片与无损合并、越界输出拒绝、单片失败整体失败、JSON 修复、重试与 token 累计、单 oversized 文件不拆、推荐事项保留、best_of_n 无/有 verifier。
- 运行聚焦测试、完整 pytest、ruff 和构建；审查最终 diff。
- 不用模拟测试声称真实后端截断已复现；真实模型端到端若未执行会单独列为限制。

## 非目标

- 不根据“5746 > 4096”修改 token 统计公式或伪造 finish_reason。
- 不让 reviewer 对所有“需验证”文本盲目 approve。
- 不拆分单文件 hunk，不引入新的模型/依赖，不主动 commit/push。
