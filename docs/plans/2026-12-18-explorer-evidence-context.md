# Explorer 证据层第一阶段：变更区间、预算、置信与未知

日期：2026-12-18（已实现并验证）

## 目标

吸收 code-review-graph 的证据组织方式，不引入图数据库或新依赖：

1. 把 diff 的 hunk 行号变成可读的 `changed_regions`，并在 worktree 能对齐时把 `file_contents` 缩到变更附近；
2. 给文件内容加共享字符预算和显式 included / omitted / truncated 元数据；
3. 让调用链与测试映射的置信度、未知项进入 reviewer 可见的契约；
4. 输出只用于阅读顺序的透明风险计数，不给综合风险分、不把信号当 Finding 证据。

## 不做

- 不引入 tree-sitter、SQLite 图、MCP、embedding 或跨文件调用图；这些留给评测后的可选 provider。
- 不改 Reviewer 的 findings / decision schema 与评分。
- 不把文件 hunk 复制成另一套 diff；excerpt 的 omission marker 只用于定位缺失区间。

## 数据契约

`ExplorationResult` 新增以下默认字段（向后兼容）：

- `changed_regions: dict[path, list[{old_start, old_lines, new_start, new_lines, added, deleted}]]`：纯 diff 解析结果，行号是 1-based，`*_lines` 是 count；纯删除的 `new_lines` 可为 0。保留在结果 API 里，但 reviewer/verifier prompt 不序列化它——完整 diff 已有 `@@` 头，在 28 文件实测 diff 上它占 12k 字符，是重复信息。
- `file_context: dict[path, list[{start_line, end_line, kind}]]`：`file_contents[path]` 实际送了哪些区间。`kind` 为 `changed` 或 `full`。
- `context_budget`: `max_files` / `max_file_chars` / `max_total_chars`、`candidate_files`、`priority_order`、`included_files`、`omitted_files`、`unreadable_files`、`truncated_files`、`snippet_files`、`used_chars`、`aligned_sides`。
  - `omitted_files` = 因文件数/总预算未读取；`unreadable_files` = 不存在/>1MB/读失败；`truncated_files` = 读了但选定区间被字符预算截断。
  - 普通 hunk 窗口之外的内容不算 truncated（这是设计上的 excerpt），但会进 `snippet_files` 并由 `file_context` 明确范围。只有真正没收全时才置 `truncated=true`。
- `test_coverage_basis: dict[path, str]`：`python_import_or_filename` 或 `not_analyzed`。
- `evidence_caveats: list[str]`：本次探索必须一起读的缺口说明（预算跳过、非 Python 未分析、hunk 对齐未知、call chain 未计算/截断等）。
- `risk_signals: list[{name, count, files?, basis, confidence}]`：只给启发式阅读顺序提示；第一版只发 `unmapped_changed_files`（排除明显的测试文件与未分析语言）与 `unresolved_call_sites`。没有综合分，缺信号不代表安全。
- `call_chain_truncated: bool`：调用链触发每文件/全局上限。

调用链每条新增 `confidence`（`inferred` / `unresolved`）与 `basis`（`same_file_name_match` / `call_site_only`），保留原来的 file / function / defined_in 字段。

## 区间选择与对齐

- 从 unified diff 的 `diff --git` / `@@` 解析 hunk，复用 `split_file_blocks` 与 `parse_diff_files` 的路径解码。
- candidate diff 通常未应用到 worktree：默认按 old 侧行号取上下文；但若新增行在 worktree 已有，按 hunk 的 old/new 行内容得分选 new 侧。两边都零分记为 unknown 并回退 old 侧，同时在 caveats 说明可能错位。
- 小文件（<=300 行且未超单文件预算）保留全文；大文件取每个 hunk 的 selected side 行号 ±3 行、合并重叠窗口、保留 omission marker。
- 读文件优先级：`changed_source` → `changed_tests` → `discovered_tests` → `changed_docs` → `related`；`files_modified` 等结果列表仍保持 diff 顺序。实测修复前，排在前面的 README/skill Markdown 会耗光预算，把 Python 源码挤成 omitted。
- 总预算默认 30000 raw chars，单文件 30000，文件数 30；全部可通过 config 覆盖。这个默认值来自下方真实 diff 对照：保证完整 indent=2 repo_context 仍低于 reviewer 的 60k 截断点。
- 调用链去重并按每文件 8 条、总计 30 条封顶；超出时 `call_chain_truncated=true` 并写入 caveat。

## 测试（TDD）

- 新增 `tests/test_explorer_evidence_context.py`（阶段一快照：17 个测试；严格自审后已扩到 22 个）：多 hunk / 纯删除 / 新增文件 / 重命名路径、old/new 对齐、大文件 excerpt 与预算、代码优先于文档、非 Python 未分析与 caveat、测试文件不计入 unmapped、调用链置信/去重/上限/步数降级、提示词契约与分片 narrowing。
- 现有测试回归：`tests/test_subagents.py`、`test_review_depth.py`、`test_trust_boundary_and_evidence.py`、`test_diff_sharding.py`、`test_repo_review_rules.py`、`test_anti_bloat.py` 等全部通过。

## 验证结果

1. 新增测试先因模块不存在失败（TDD），实现后全部通过。
2. `python -m pytest -q`：**593 passed（阶段一快照；严格自审后的全量结果见最新测试运行）**；`python scripts/sync_skill_sources.py --check`：**ok: 7 skill sources in sync**。
3. 真实 diff 对照：本仓库 `HEAD~1..HEAD`（a18f51c，28 个文件、312,448-byte diff），以 `HEAD~1` 为 worktree、同 issue/max_steps 分别运行改动前 与改动后 Explorer。
   - 改动前：`file_contents` 25 个文件 / **358,985 chars**；indent=2 的 repo_context **414,903 chars**，在 prompt 60k 限制下被截到 **59,155 chars** 且截断位置不可控。
   - 改动后：`file_contents` 8 个文件 / **29,995 chars**（-91.6%）；indent=2 repo_context **51,447 chars**，完整进入 prompt、未触发截断（-87.6%）；8 个为首要变更文件（cli/skill/engineering_prompt/explorer_agent/loop_agent/reviewer_agent + install.sh/manifest）；其余 26 个候选因预算/文件数上限 omitted，5 个 unreadable 显式列出，2 个已收录文件被字符上限截断并标记。
   - 拆分：`file_contents` 是代码文本体积；prompt 对照按 reviewer 实际 `json.dumps(indent=2)` 口径，排除单独渲染的 `review_rules` 与已从 prompt 剔除的 `changed_regions`。
4. 未做的质量评测：还没有标注好的历史 PR 集，这轮只验证结构、对齐、预算、回归与体积；**不宣称 review recall/precision 提升**。下一步才用同一组标注 PR 决定是否接 code-review-graph / 轻量索引。

## 后续可做（不在本轮）

- 建立标注集：相关文件 recall/precision、finding 命中、token、延迟、陈旧率；
- 用同一口径对照可选 CRG provider；
- 若要关系证据，先补跨文件 caller/test 图，再进入 reviewer prompt。
