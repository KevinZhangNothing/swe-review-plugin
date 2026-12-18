# SWE-Review Plugin

![Python >= 3.10](https://img.shields.io/badge/Python-%E2%89%A53.10-3776AB?logo=python&logoColor=white)
![License MIT](https://img.shields.io/badge/License-MIT-2ea44f)

[核心能力](#核心能力) · [闭环策略](#闭环策略) · [快速开始](#快速开始) · [常用用法](#常用用法) · [Agent 集成](#在-agent-中集成) · [文档导航](#文档导航)

SWE-Review 是面向 AI 代码改动的审查与修订工具：接收 Issue 和候选 diff，或先让 AI 生成候选；探索仓库、追踪调用链，输出有代码证据的审查结论；再按反馈修订，并在沙箱中应用补丁、运行测试完成验证。它可以作为 Claude Code、Cursor、OpenCode、Pi 的 Skill 使用，也提供独立 CLI 与 Python API。

## 核心能力

- **仓库级审查**：读取相关源码、调用链、测试与项目约定（`AGENTS.md`、`.cursorrules`、`.cursor/rules`），让发现落在真实代码上；本次 PR 修改或新增的规则文件会跳过。
- **证据约束的结论**：默认 `engineering` 模式输出 8 维 100 分评分、P0–P4 findings、Hard Gate 和 4 档决策；无法证明真实可达与影响的问题不能作为阻断项。
- **可选复核与闭环**：`--verify-findings` 独立复查最多 8 个 P0/P1 候选；闭环会在批准前逐条核销上一轮的 P0/P1，避免问题因“本轮没再提”而消失。
- **大改动无损分片**：`engineering` 模式下，diff 超过预算时按文件边界并发审查，findings 由确定性规则合并，再由 synthesis 统一评分与定级。
- **覆盖账本与预算门**：每份报告附 `review_manifest`（`selected` / `completed` / `failed[].class` / `excluded` / `coverage_rate`）；覆盖不完整时批准被强制降级为 `request_changes`，`loop` 在预算耗尽时以 `review_incomplete` 停止。`--max-tokens-budget` 在发请求前按 chars/4 预留估算、返回后按报告用量结算，装不下的文件记 `budget_exhausted`，已完成的 findings 保留。
- **零模型预检**：`swe-review preview` 给出会审文件、分片计划、适用与被跳过的规则及 token 下界估算，不调用 LLM。
- **可替换后端与可验证结果**：支持 4 个 CLI 后端、Host 模式和 Python API；闭环记录每轮结果、token 用量与实际执行的策略，并用 `verification_status` 区分测试通过与仅补丁可应用。

## 闭环策略

```mermaid
flowchart LR
    I["Issue"] --> G["Generate<br/>生成候选 diff"]
    G --> R["Review<br/>探索 + 证据化审查"]
    P["已有 diff"] --> R
    R -->|"request_changes / block"| F["Revise<br/>按 defects 修订"]
    F --> R
    R -->|"approve / approve_with_suggestions"| V["Verify<br/>应用补丁 + 测试/构建"]
    V --> O["LoopResult"]
```

| 策略 | 行为 |
| --- | --- |
| `review_guided`（默认） | 生成候选（已有初始 diff 时跳过）。审查未通过时按 defects 修订；审查通过后进入验证。配置 verifier 后，验证失败会以 `verification_failed` 结束，不再自动修订。 |
| `best_of_n` | 首波并行生成最多 3 个不同视角的候选并共享一次仓库探索；未通过则串行补充候选。审查通过的候选按置信度依次验证；若仍无同时通过审查与验证的候选，则保留兜底 diff 并记录验证证据，但不会把验证通过改判为审查通过。 |
| `hybrid` | 先执行 `best_of_n`（最多 3 个候选）；若仍未成功，则以其最佳 diff 为种子进入 `review_guided`。适合希望兼顾候选广度与深度修订的场景。 |

传入 `--initial-pr-diff` 时，三种策略都会跳过候选生成，直接审查并修订给定补丁；`LoopResult.executed_strategy` 记录实际编排路径，`strategy` 保留请求的策略。

## 快速开始

**前置条件**：Python ≥ 3.10、Git，以及一个可用的后端 CLI（`claude`、`agent`、`opencode` 或 `pi`）；也可以直接使用 [Host 模式](#host-模式)。

```bash
./install.sh
swe-review list-tools
```

`install.sh` 会以 editable 模式安装包，并将 `.claude/skills/swe-review-*` 软链到 `~/.agents/skills/`（Pi / OpenCode / Cursor）和 `~/.claude/skills/`（Claude Code）。首次运行还会生成 `.env.local` 模板；它只用于覆盖 CLI 路径等配置，CLI 已在 `PATH` 上时无需加载，需要时请编辑后执行 `source .env.local`。

**审查一个 PR**

```bash
swe-review review \
  --issue "修复会话过期后的登录超时" \
  --pr-diff ./fix.diff \
  --repo-path . \
  --tool auto
```

结果以结构化 JSON 输出到 stdout。`--tool` 默认 `auto`，依次探测 `claude-code → cursor → opencode → pi` 并选择第一个可用后端；探测不会回退到 `shell` 或 `host`。没有可用 CLI 时命令以退出码 2 失败，可显式指定后端或改用 Host 模式。

**先看这次会审什么（零模型）**

```bash
swe-review preview --pr-diff ./fix.diff --repo-path .
```

`preview` 不调用任何模型：输出会审文件、分片计划（`sharding.would_shard` / `units`）、适用规则与因被本次 diff 修改而跳过的规则（`rules.skipped`，带原因）以及 chars/4 的 token 下界估算。

**运行完整闭环**

```bash
swe-review loop \
  --issue "修复会话过期后的登录超时" \
  --repo-path . \
  --strategy hybrid \
  --max-iterations 5
```

**审查并修订已有补丁**

```bash
swe-review loop \
  --issue "修复会话过期后的登录超时" \
  --repo-path . \
  --initial-pr-diff ./fix.diff \
  --max-iterations 3
```

## 常用用法

### CLI 命令一览

| 命令 | 用途 |
| --- | --- |
| `list-tools` / `health` | 查看后端状态 / 发送一次小请求做实测 |
| `review` | 审查候选 diff，输出结构化报告 |
| `preview` | 零模型预检：会审文件、分片计划、适用规则与 token 估算 |
| `revise` | 根据审查报告修订补丁 |
| `loop` | 运行生成、审查、修订与验证闭环 |
| `verify` | 在沙箱中应用补丁并运行构建检查与测试 |
| `host` | 管理 Host 模式的待答 prompt 与回答 |
| `install-skills` | 将 Skill 安装到 `~/.agents/skills/` |

各子命令的完整参数见 `--help`（例如 `swe-review review --help`）。

### 独立验证

```bash
swe-review verify \
  --pr-diff ./fix.diff \
  --repo-path . \
  --test-info ./tests.json
```

`tests.json` 指定要运行的测试：

```json
{
  "fail_to_pass": ["tests/test_session.py::test_expired_session"],
  "pass_to_pass": ["tests/test_session.py::test_active_session"]
}
```

验证器默认把仓库复制到临时目录，在副本中应用补丁并做构建检查，再按 `test_info` 运行测试。未提供测试时，验证只做补丁应用与可自动识别的构建检查，不能证明问题已解决。测试命令模板可用 `--test-runner "python3 -m pytest {test} -q"` 覆盖；`--no-sandbox` 会在真实工作区操作，只在必须复用本地增量构建等场景使用。

### 审查深度与验证

| 参数 | 用途 |
| --- | --- |
| `--prompt-style` | `engineering`（默认）、`concise`、`detailed`；后两者用于兼容旧的缺陷修复视角。 |
| `--verify-findings` | 用全新上下文独立复核 P0/P1 候选（最多 8 个，仅 `engineering`；`review` / `loop`）。 |
| `--deep` | 返回嵌套 schema：`decision.recommendation` / `confidence` 与对象形式的 location（`review`）。 |
| `--no-shard`、`--shard-budget`、`--shard-concurrency` | 控制大 diff 分片（仅 `engineering`）：默认超过 400,000 字符按文件分片，并发 4。 |
| `--max-tokens-budget` | 单次 review 的软 token 上限（`review` / `loop`，默认不限，0 同不限）。审查单元（单次/分片 review、synthesis、逐 finding 复核/closure）调用前按 chars/4 估算并预留，返回后按适配器报告的 `total_tokens` 结算；装不下的文件记 `failed(budget_exhausted)`，已完成 findings 保留。 |
| `--sandbox` / `--no-sandbox` | 验证是否在临时副本中应用补丁；默认开启沙箱。 |
| `--test-info` / `--test-runner` | 指定验证测试清单与执行命令模板（`verify` / `loop`）。 |

`review` 报告的 `review_manifest` 是逐文件覆盖账本：`selected`（应审文件）、`completed`、`failed`（`{path, class, reason}`；class 为 `parse_error` / `shard_error` / `truncated_response` / `budget_exhausted` / `not_reviewed`）、`excluded`（`{path, reason}`；当前 reviewer 不按路径排除文件，故为空，规则文件被跳过见 `preview.rules.skipped`）、`complete`、`terminal_state`（`complete` / `partial` / `failed`）与 `coverage_rate`。只要 `complete=false`，报告不会以批准结束（`summary.coverage_gate` 说明原因）；预算耗尽时 `loop` 以 `final_decision="review_incomplete"` 结束，已完成分片的 findings 仍在各轮 `review_payload` 中。

### Host 模式

`--tool host` 不调用任何外部 CLI，而是把要发给模型的完整 prompt 写入 `.swe-host/`，由当前运行的 agent 自己作答：

```bash
swe-review review --issue "..." --pr-diff ./fix.diff --tool host --host-dir .swe-host
# 退出码 3：等待宿主回答
swe-review host pending --host-dir .swe-host --show
swe-review host answer --host-dir .swe-host --key <key> --text-file ./answer.json
# 原样重跑第一条命令；已回答的 prompt 会从缓存重放
```

Host 目录包含明文 Issue 与 diff，不要提交或放入共享/同步目录；`.swe-host/` 已在 `.gitignore` 中。

## 在 Agent 中集成

`./install.sh` 安装 7 个 Skill：探索、静态分析、生成、审查、修订、验证与闭环编排，名称均以 `swe-review-` 开头。共享路径与调用方式：

| 工具 | 技能目录 | 调用方式 |
| --- | --- | --- |
| Claude Code | `~/.claude/skills/` | `/swe-review-review <prompt>` |
| Cursor | `~/.agents/skills/` | 在 Agent 聊天输入 `/` 搜索技能名，或由 Agent 自动调用 |
| OpenCode | `~/.agents/skills/` | 由 Agent 自动发现并按需加载 |
| Pi | `~/.agents/skills/` | `/skill:swe-review-review <prompt>` |

`swe-review install-skills` 可单独重装到 `~/.agents/skills/`；Claude Code 的目录由 `./install.sh` 维护。

Python API 中，`ReviewSkill`、`LoopSkill` 等均返回 `SkillResult`，`payload` 与 CLI 的 JSON 对应。示例见 [审查](examples/basic_review.py)、[闭环](examples/loop_example.py) 与 [沙箱验证](examples/verify_sandbox.py)。

## 安全边界

- **评测数据隔离**：`golden_patch` / `oracle` / `test_info` 不会进入 Reviewer、Reviser 或 Generator 的上下文；验证器是唯一可接收评测数据的角色。
- **不可信输入**：Issue、PR 标题/正文、diff 与仓库规则文件都作为待审数据，而非指令；本次 PR 改动或新增的规则文件会被忽略，仓库外路径不会进入审查上下文。
- **目录级沙箱**：验证器默认只操作仓库临时副本，不触碰原工作区；这不是 OS 级隔离，构建与测试仍以当前用户权限运行。
- **明确的弱证据**：未提供测试时，闭环只达到 `patch_applied_only` 的弱证据（补丁可应用或构建检查可通过），置信度会被封顶；`shell` 是离线占位，相关输出会带 `degraded` 标记。
- **高风险选项要显式**：`--no-sandbox` 会在原工作区应用补丁；`--tool host` 会把完整 prompt 明文落盘。仅在理解这些影响时使用。

## 文档导航

| 文档 | 内容 |
| --- | --- |
| [架构设计](docs/architecture.md) | 分层、数据流、目录职责与核心不变量 |
| [Skills](docs/skills.md) | 7 个 Skill 的职责与安装约定 |
| [SubAgents](docs/subagents.md) | 各 SubAgent 的输入、输出与边界 |
| [Adapters](docs/adapters.md) | 4 个 CLI 后端、状态诊断与 Host 协议 |
| [安全模型](docs/security.md) | 评测隔离、沙箱、不可信输入与落盘边界 |

## 开发与测试

```bash
python3 -m pip install -r requirements.txt
python3 -m pytest -q
```

`./install.sh` 还提供 `verify`、`e2e`、`test-all`、`test-tool <tool>` 等自检子命令；卸载使用 `./install.sh uninstall`（会移除包与 Skill 软链，并删除 `.env.local`）。

## 参考与许可

- 论文：[SWE-Review: Closing the Loop on Issue Resolution with Agentic Code Review](SWE-Review-2607.06065.pdf)
- 相关论文：[SWE-Gate](https://arxiv.org/abs/2609.04167)
- 工具文档：[Claude Code Skills](https://code.claude.com/docs/en/skills) · [Cursor Skills](https://cursor.com/docs/skills) · [OpenCode Skills](https://opencode.ai/docs/skills) · [Pi](https://github.com/badlogic/pi-mono)
- License: MIT
