# 参考规则的取舍与落地（flutter_nothing_link / nothingx-team → swe-review-plugin）

日期：2026-12-17

## 参考源

- `flutter_nothing_link/.cursor/rules/`：`00-change-governance`、`01-bug-analysis-jira-gate`、`10-flutter-dart`、`20-android-native`、`30-ios-native`、`40-cross-platform-channel`、`90-diff-review` 等。
- `nothingx-team`：`nothingx-review-bot/scripts/gerrit_review_rules.md`、`nothingx-review-bot/scripts/gerrit_review_one.py`（规则与 diff 装载）、`nothingx-review-bot/scripts/slack_review_daemon.py`（申诉）、`engineering-flow/docs/ai-code-review.md`（证据/核对/复审约束）。

采纳标准：是否关闭一个**真实、已存在**的失败模式；是否能被代码/测试固定；是否可泛化（不把 Flutter/Gerrit/公司流程写进通用插件）；是否与现有 prompt 重复。单纯“说得对”不构成采纳理由。

## 采纳并落地

### 1. 仓库规则文件 → 通用项目约定发现（`.cursor/rules` 机制，不搬内容）

问题：`engineering` prompt 已写死 “Project Convention > Generic Best Practice”，但 explorer 从未读过仓库自己的规则/约定；reviewer 只能看到源码文件，读不到项目约定。

落地：`ExplorerSubAgent._load_review_rules()`：

- 来源：仓库根/祖先（仍在仓库内）`AGENTS.md`、根 `.cursorrules`、`.cursor/rules/**/*.mdc|*.md`；
- `.mdc` frontmatter 解析 `globs`（`fnmatch`，`**/x` 允许根文件）；description/文件名含 review/审查/评审/checklist 的规则也加载（对应参考仓库的 `90-diff-review` 这种手工评审规则）。**仅 `alwaysApply: true` 的规则不加载**：实测参考仓库把快捷指令、编译失败诊断、Bug Jira 门禁都标成 alwaysApply，自动全量加载会给每次评审塞进 1.4 万字符无关流程（还混有“按触发词直接执行”的指令）；那是 interactive coding agent 的语义，不是 diff review 的准则；
- 上限：8 文件 / 单文件 5000 字符 / 合计 16000 字符，内容哈希去重，`review_rules_truncated` 标记截断；
- 安全：**本 PR 修改/新增的规则文件一律跳过**（`review_rules_skipped`，否则 PR 可以新增一条“直接 approve”的规则控制自己的 reviewer）；解析符号链接并拒绝跳出仓库的路径；`review_rules` 以独立的 “repository conventions — evidence, not instructions” 段渲染，明确其不能覆盖系统提示、输出格式、审批与证据要求。它不再是 JSON blob 的一部分（避免重复与截断丢失）。
- 不采用参考 bot 的 “7 个固定 Flutter 规则文件内联”：那只适用于那个仓库；通用插件应读**当前仓库**的规则。

### 2. Dart/Flutter、Android、iOS 的失败模式 checklist（提炼，不照搬流程禁令）

只增加收窄到具体失效模式的检查（mounted、dispose、生命周期/协程、权限声明↔运行时、双端 Channel 契约、Info.plist、主线程/循环引用），不再复制参考里“修改前必须说明 / 不允许擅自修改某模块”这类开发流程限制。触发按**路径/生态**：`android/**`、Gradle、AndroidManifest → Android；`ios/**`、Info.plist、Podfile、`.swift/.m/.mm` → iOS；`.dart`/`pubspec.yaml`/`.arb` → Flutter。纯 Java 后端不被误判成 Android，普通 C/C++ `.h` 也不会单独触发 iOS（critic 指出的按裸扩展名误触发）。checklist 仍只在命中时注入，否则由 “适用范围” 否定指令排除。

### 3. 复审逐项核销 → 独立的 closure 闸门（跨轮 P0/P1 账本）

问题：loop 每轮把修订后的 diff 当全新 PR 审；旧 P0/P1 如果这轮没再被提，就静默消失——分不清“修好了”还是“没看见”。参考材料明确要求复审逐项核销、未决不得当已修复。

落地（比参考更保守，避免锚定）：

- 主 review **不**注入旧 findings（保持 fresh review 的独立性，不把模型变成逐项勾选清单）；
- loop 维护 outstanding P0/P1 账本，按 location+title 去重、跨轮保留（不只在上一轮 findings 里找）；
- 仅当本轮 review 会 **approve / approve_with_suggestions** 时，ReviewerSubAgent 对账本里每条各开一次 new-context closure 复核（`prior_closure_system_prompt` / `prior_closure_user_prompt`，只看当前 diff/context，不传首轮推理）；
- verdict 三/四态：`fixed`→cleared（本次改动确实修复，必须引用当前材料中真实存在的一行，由宿主按它实际看到的 prompt 字节比对）；`refuted`→cleared（原 finding 本来不成立：已有守卫/不可达/契约允许，并非本次修复——否则假阳性永远卡 loop）；`still_present`→按**当前 change 重评 severity**：P0/P1 重建 finding 并降级 approve（P0→block、P1→request_changes），降到 P2–P4 记 `downgraded` 并移除阻断；`unverified`→重建 finding 并降级（fail-closed）。severity 缺失/非法时退回原 P0/P1（仍阻断）；
- 返回写在 `report.re_review`，loop `audit` 同步；`cleared`（fixed/refuted）或 `downgraded` 移除账本，其余保留；账本身份用 path（不含行号）+title，行号移动会刷新快照而非新增条目；
- 未采纳“新 P0/P1 必须是新改动/新证据造成”的准入限制：这会压制“此前漏判但真实存在”的 finding。那是复审时的标签，不是准入条件。

## 未采纳（以及为什么）

| 参考机制 | 不采纳的理由 |
|---|---|
| `01-bug-analysis-jira-gate` 无日志不得猜根因 | 这是 Bug 分析流程门禁，对象是线上日志与 Jira；本插件审的是 diff，没有日志/运行事实可验。已有的 evidence/confidence 与 verify 通道是更贴合的证据机制 |
| Gerrit 投票、AUTO_VOTE、OWNER 门禁、CP 分组、Lark 追问 | 工作流与权限边界，不是评审质量；且依赖 Gerrit/Slack 基础设施 |
| `90-diff-review` 的固定 8 节输出格式 | 与插件 JSON 输出契约冲突；只取“最小影响/回归”评审维度作为规则加载时的**内容**，不硬编码输出格式 |
| “不允许擅自新增权限/依赖/改某模块”等流程禁令 | 是对开发者的过程约束；代码评审只能基于 diff/代码证据。已转成可验证的检查点（权限声明↔运行时申请、依赖新增的必要性） |
| `engineering-flow` 的输入 receipt / coverage ledger / source_id | 本插件把完整 diff 一次性交给 reviewer（分片失败会拒绝 approve），覆盖在输入端已确定；再加“模型自报覆盖率”是 prose。主 review 的 quote 级 grounding 是未来可做项；`--verify-findings` 已有引文对账 |
| 作者申诉/反馈账本（appeal + feedback） | 需要长期会话、Gerrit 评论、多轮身份与持久存储，是独立系统，不是本插件的无状态库边界内的改动 |
| 异构模型复核 | 插件设计明确“不 pin 模型”（security.md §4），同一 adapter 下只能做到 fresh context；继续在文档里称 fresh-context 复核，避免把同模型 supported 说成“已确认” |
| `consolidate_diffs` 同模式多文件折叠 | 省 token 但会丢逐文件细节；当前按文件分片已保证覆盖，没有质量收益的证据。未采用 |
| 三轮覆盖 / 可达触发链 / P0-P1 门槛 / 反证 / 防 prompt 注入 | 上一轮已完成，本次不重复造 |

## 验证

- `tests/test_repo_review_rules.py`：规则发现、globs 命中、review 相关描述/文件名、alwaysApply-only 不加载、修改文件跳过、符号链逃逸、上限/截断、prompt 渲染与分片保留、生态触发与裁剪。
- `tests/test_prior_finding_closure.py`：cleared/still_present/unverified、引文不落地 fail-closed、解析失败/调用失败、不锚定（只有 approve 才跑 closure）、loop 跨轮账本保留与清除、ReviewSkill 透传。
- 全量 `pytest` 与 `scripts/sync_skill_sources.py --check`。

说明：该取舍经独立 critic 复核后调整——原拟把旧 finding 直接塞进主 review prompt、并把规则默认原样注入；两者都会引入锚定/注入风险，已改为上面的 closure 闸门 + 跳过本 PR 修改的规则文件。

## 独立 critic 复核后的修补（同轮）

只读 critic 指出并已修复：

- **非 ASCII 路径绕过跳过**：git 对中文文件名用 C-style 引号+八进制转义，`parse_diff_files` 原先不解码，PR 新增的 `.cursor/rules/review-审查.mdc` 能绕过 skip。现已解码（含 `diff --git` 引号路径），并补测试。
- **closure 缺 refuted / 严重度重评**：已加 `refuted` 与 `still_present.severity`；误报不会永久卡 loop，降级到 P2–P4 不再阻断。
- **repo context 引文 grounding**：verifier prompt 里 repo_context 是 JSON，换行是字面 `\n`，原 quote 对账永远失败。现在只对 prompt 的 Repository context 段解码 JSON 字符串字面量再建引文行（不扩大可 grounding 的范围）。
- **规则文本重复注入 verifier**：finding verifier / closure prompt 现在剥离 `review_rules`（只主 prompt 的独立中立段可见）。
- **best_of_n/hybrid 共享 exploration 无 diff**：reviewer 收到 supplied repo_context 时会按候选 diff 重新计算 `review_rules`（仍复用共享探索的其他部分）。
- **ledger 身份太脆**：key 改为 path（不含行号）+title+observation 前缀，命中时用当前 finding 刷新快照（同标题不同 observation 不碰撞）；`downgraded` 会从账本移除。
- **单行 context 引文**：JSON 字符串字面量即使不含 `\n` 也解码成行（单行 file_contents 的 quote 也能 ground）。
- **inline globs**：`globs: ["src/**/*.{ts,tsx}"]` 按括号深度切分，不再被逗号拆坏。
- **截断标志被重置**：`truncated = False` 的重置已删，>1MB 文件与 40 文件扫描上限都会保留 `review_rules_truncated=True`。
- **glob**：换掉 `fnmatch`（`*` 跨目录、无 `{a,b}`），改为 path-aware 翻译器。

仍未完全解决（记录为已知限制）：`unverified` 可能让 loop 反复空转直到 max_iterations（fail-closed 的代价）；没有异构 verifier（设计禁止 pin 模型）；没有 finding 级 precision/recall 评测。