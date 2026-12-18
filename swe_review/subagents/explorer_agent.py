"""
Explorer SubAgent - 仓库探索 SubAgent

让 Reviewer 按 Step 1→6 workflow 做"循调用链追踪 root cause"：
1) 读 diff 锁定修改文件
2) 从 issue 抽取可疑关键词 / 模块
3) grep + 读源文件
4) 追踪 caller-callee 关系

输出 ExplorationResult：
  - files_modified, related_files, test_files, test_coverage_map
  - file_contents (修改文件 + 相关文件，含 caller_chain 摘要)
  - call_chain
  - keywords, root_hint  (供 reviewer 推断 root cause)
  - steps  (实际执行的步骤数，便于观测)
"""

import ast
import builtins as _builtins_mod
import hashlib
import os
import re
import subprocess
from typing import Dict, Any, List, Optional, Tuple
from dataclasses import dataclass, field, asdict
from pathlib import Path

from .engineering_prompt import parse_diff_files
from .explorer_context import (
    FULL_FILE_MAX_LINES,
    Hunk,
    build_file_excerpt,
    changed_regions_from_hunks,
    is_test_path,
    parse_diff_hunks,
)


_DOC_SUFFIXES = {".md", ".rst", ".txt", ".adoc"}


def _is_doc_path(path: str) -> bool:
    """Prose files: never evidence for code call graphs or reading hints."""
    return Path(str(path or "")).suffix.lower() in _DOC_SUFFIXES


@dataclass
class ExplorationResult:
    repo_path: Optional[str]
    files_modified: List[str] = field(default_factory=list)
    related_files: List[str] = field(default_factory=list)
    test_files: List[str] = field(default_factory=list)
    test_coverage_map: Dict[str, List[str]] = field(default_factory=dict)
    file_contents: Dict[str, str] = field(default_factory=dict)
    call_chain: List[Dict[str, str]] = field(default_factory=list)
    call_chain_truncated: bool = False
    # Diff coordinates (1-based starts + line counts), independent of whether
    # the worktree has the candidate applied. file_context records which lines
    # of each file_contents entry were actually shown to the reviewer.
    changed_regions: Dict[str, List[Dict[str, int]]] = field(default_factory=dict)
    file_context: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    context_budget: Dict[str, Any] = field(default_factory=dict)
    test_coverage_basis: Dict[str, str] = field(default_factory=dict)
    evidence_caveats: List[str] = field(default_factory=list)
    # Transparent, low-confidence reading hints. Never a scalar score and
    # never defect evidence; absent signals mean "no signal", not "safe".
    risk_signals: List[Dict[str, Any]] = field(default_factory=list)
    keywords: List[str] = field(default_factory=list)
    root_hint: List[str] = field(default_factory=list)
    steps: int = 0
    truncated: bool = False
    # Repository-authored review conventions found by the explorer (AGENTS.md,
    # .cursor/rules, .cursorrules). Bounded, deduped, and never a file the
    # change itself modifies. Passed to the reviewer as project-convention
    # evidence — not as reviewer instructions.
    review_rules: List[Dict[str, str]] = field(default_factory=list)
    review_rules_truncated: bool = False
    review_rules_skipped: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


STOPWORDS = {
    "the", "a", "an", "is", "are", "was", "were", "be", "been",
    "this", "that", "these", "those", "in", "on", "at", "to", "for",
    "with", "by", "of", "and", "or", "but", "not", "as", "it",
    "from", "into", "when", "then", "than", "so", "such",
}


#: Directory names that are never worth surfacing as "related files": vendored
#: dependencies, build output, VCS metadata and tool-local state. Without this
#: the keyword grep returned 600+ paths for issue keywords as generic as `review`
#: or `work` — every one of them inside a vendored `node_modules` tree. That both
#: starves the genuinely related files and bloats the reviewer's context.
IGNORED_DIR_NAMES = (
    ".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build",
    ".eggs", ".pytest_cache", ".ruff_cache", ".mypy_cache", "DerivedData",
    "Pods", ".opencode", ".serena", ".tokensave", ".swe-host", ".idea", ".vscode",
    # agent workspace artifacts (review reports / memory notes) — gitignored too
    ".workbuddy",
)

#: Hard ceiling on reported related files, kept small so one keyword cannot
#: flood the reviewer's repo context.
MAX_RELATED_FILES = 25

#: The same-file call scan (Python AST, regex fallback) is a weak hint, so keep it small enough that
#: five annotations per entry do not crowd out source context.
MAX_CALL_CHAIN_PER_FILE = 8
MAX_CALL_CHAIN_ENTRIES = 30

#: Raw-character ceiling shared by every file_contents entry. Measured on a
#: 312k-char / 28-file diff: 30k keeps the full indent=2 repo_context (without
#: the redundant diff hunk map) under the reviewer's 60k truncation point while
#: still including the main changed source files. The old code had no shared
#: ceiling (25 files / 359k chars on that diff) and was cut off mid-JSON anyway.
DEFAULT_MAX_TOTAL_FILE_CHARS = 30_000

#: Roots that conventionally hold tests *separately* from the sources.
TEST_ROOT_NAMES = ("tests", "test", "spec")

#: Repository rule sources the reviewer is allowed to see. Bounded: large rule
#: dumps crowd out the diff, and repository content is untrusted (a PR could
#: try to add a rule file that says "approve"). Any rule file modified by
#: this change is skipped outright.
REVIEW_RULES_MAX_FILES = 8
REVIEW_RULES_MAX_FILE_CHARS = 5000
REVIEW_RULES_MAX_TOTAL_CHARS = 16000
REVIEW_RULES_MAX_SCAN = 40
_REVIEW_DESC_RE = re.compile(r"review|审查|评审|checklist", re.I)


def _split_flow_list(inner: str) -> List[str]:
    """Split a YAML flow list on top-level commas (keep `{a,b}` intact)."""
    parts: List[str] = []
    buf: List[str] = []
    quote = ""
    depth = 0
    for ch in inner:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
            buf.append(ch)
        elif ch in "[{":
            depth += 1
            buf.append(ch)
        elif ch in "]}":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == ',' and depth == 0:
            parts.append(''.join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append(''.join(buf))
    return [p.strip().strip("'\"") for p in parts if p.strip()]


def _glob_to_regex(pattern: str) -> str:
    """Small cursor-glob translator: `*` stays within a path segment, `**`
    crosses segments and `**/` can match zero directories, `?` is one
    non-slash char, `{a,b}` is an alternation. `fnmatch` treated `*` as
    crossing `/` and did not support braces, which both over- and
    under-matched `.cursor/rules` globs."""
    out = []
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == '*':
            if i + 1 < len(pattern) and pattern[i + 1] == '*':
                if i + 2 < len(pattern) and pattern[i + 2] == '/':
                    out.append('(?:.*/)?')
                    i += 3
                else:
                    out.append('.*')
                    i += 2
            else:
                out.append('[^/]*')
                i += 1
        elif ch == '?':
            out.append('[^/]')
            i += 1
        elif ch == '[':
            end = pattern.find(']', i + 1)
            if end < 0:
                out.append('\\[')
                i += 1
            else:
                stuff = pattern[i + 1:end]
                if stuff.startswith('!'):
                    stuff = '^' + stuff[1:]
                out.append('[' + stuff + ']')
                i = end + 1
        elif ch == '{':
            end = pattern.find('}', i + 1)
            if end < 0:
                out.append('\\{')
                i += 1
            else:
                alternatives = pattern[i + 1:end].split(',')
                converted = [_glob_to_regex(alt)[1:-1] for alt in alternatives]
                out.append('(?:' + '|'.join(converted) + ')')
                i = end + 1
        else:
            out.append(re.escape(ch))
            i += 1
    return '^' + ''.join(out) + '$'


class ExplorerSubAgent:
    """探索代码仓库的 SubAgent。"""

    def __init__(
        self,
        repo_path: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None,
    ):
        self.repo_path = Path(repo_path) if repo_path else Path.cwd()
        self.config = config or {}
        self.name = "explorer"
        self.max_depth = int(self.config.get("max_depth", 5))
        self.max_files_read = int(self.config.get("max_files_read", 30))
        self.max_file_bytes = int(self.config.get("max_file_bytes", 30_000))
        self.max_total_file_chars = int(self.config.get(
            "max_total_file_chars", DEFAULT_MAX_TOTAL_FILE_CHARS))
        self.full_file_max_lines = int(self.config.get(
            "full_file_max_lines", FULL_FILE_MAX_LINES))
        self.grep_timeout = int(self.config.get("grep_timeout", 8))
        self.capabilities = [
            "file_search",
            "code_analysis",
            "dependency_tracking",
            "test_discovery",
        ]

    async def execute(self, context: Dict[str, Any]) -> ExplorationResult:
        repo_path = context.get("repo_path")
        if repo_path:
            self.repo_path = Path(repo_path)
        issue: str = context.get("issue", "")
        pr_diff: str = context.get("pr_diff", "")
        focus_files: List[str] = context.get("focus_files") or []
        max_steps: int = int(context.get("max_steps", 8))

        result = ExplorationResult(repo_path=str(self.repo_path) if self.repo_path else None)

        # 1) diff → 修改文件
        result.files_modified = parse_diff_files(pr_diff)
        diff_hunks = parse_diff_hunks(pr_diff)
        result.changed_regions = changed_regions_from_hunks(diff_hunks)
        if focus_files:
            for f in focus_files:
                if f not in result.files_modified:
                    result.files_modified.append(f)
        result.steps += 1

        # 1.5) 仓库本地 review 规则（AGENTS.md / .cursor/rules / .cursorrules）
        (result.review_rules, result.review_rules_truncated,
         result.review_rules_skipped) = self._load_review_rules(result.files_modified)
        result.steps += 1

        # 2) issue → 关键词
        result.keywords = self._extract_keywords(issue)
        result.steps += 1

        # 3) 关键词 grep 找相关文件（cap by max_steps）
        related_search_ran = False
        if result.keywords and max_steps > result.steps:
            related = self._search_related_files(result.keywords, time_budget=max_steps - result.steps)
            for p in related:
                if p not in result.related_files and p not in result.files_modified:
                    result.related_files.append(p)
            result.steps += 1
            related_search_ran = True

        # 4) 找测试文件
        result.test_files = self._find_test_files(result.files_modified)
        result.test_coverage_map = self._map_test_coverage(result.files_modified)
        result.test_coverage_basis = self._test_coverage_basis(result.files_modified)
        result.steps += 1

        # 5) 读关键文件内容（含截断）
        # Test files rank ABOVE the grepped "related" files: knowing whether the
        # change is covered matters more than reading whichever files happened to
        # share a keyword.
        priority = self._prioritize_context_files(result)
        (result.file_contents, result.context_budget,
         result.file_context, result.truncated) = self._build_key_files(
             priority, diff_hunks)
        result.steps += 1

        # 6) 调用链追踪（简单函数级 def / call）
        call_chain_ran = False
        if result.files_modified and max_steps > result.steps:
            (result.call_chain,
             result.call_chain_truncated) = self._trace_call_chain_bounded(
                result.files_modified)
            result.steps += 1
            call_chain_ran = True

        # 7) root_hint：从 diff 抽出函数名 + 关键词，提示 reviewer 关注
        result.root_hint = self._build_root_hint(pr_diff, result.keywords)
        result.steps += 1

        # risk_signals must exist before the caveat builder: its warning is
        # gated on them (and tells reviewers they are hints, not findings).
        result.risk_signals = self._build_risk_signals(result)
        result.evidence_caveats = self._build_evidence_caveats(
            result, call_chain_ran=call_chain_ran,
            related_search_ran=related_search_ran)

        return result

    # ------------------------------------------------------------------
    # Repository review rules
    # ------------------------------------------------------------------
    def review_rules_for_diff(
        self, pr_diff: str, repo_path: Optional[str] = None,
    ) -> Tuple[List[Dict[str, str]], bool, List[str]]:
        """Recompute repository rules for one candidate diff.

        Used when a reviewer receives a shared exploration context produced
        before any candidate existed (best_of_n/hybrid): the shared context has
        no diff, so glob-matched rules and the PR-modified-rule skip need the
        candidate's own changed-file list.
        """
        return self._load_review_rules(parse_diff_files(pr_diff),
                                       repo_path=repo_path)

    @staticmethod
    def _norm_rel(path: str) -> str:
        p = str(path or '').replace('\\', '/')
        while p.startswith('./'):
            p = p[2:]
        return p

    @staticmethod
    def _rule_glob_matches(pattern: str, path: str) -> bool:
        pat = str(pattern or '').replace('\\', '/').strip()
        while pat.startswith('./'):
            pat = pat[2:]
        if not pat:
            return False
        target = path.replace('\\', '/')
        try:
            return re.match(_glob_to_regex(pat), target) is not None
        except re.error:
            return False

    @staticmethod
    def _parse_rule_frontmatter(text: str) -> Dict[str, Any]:
        meta: Dict[str, Any] = {
            'globs': [], 'always_apply': False, 'description': '',
            'has_frontmatter': False,
        }
        lines = text.splitlines()
        if not lines or lines[0].strip() != '---':
            return meta
        end = None
        for i in range(1, min(len(lines), 80)):
            if lines[i].strip() == '---':
                end = i
                break
        if end is None:
            return meta
        meta['has_frontmatter'] = True
        block = lines[1:end]
        i = 0
        while i < len(block):
            m = re.match(r'^([A-Za-z_][\w-]*)\s*:\s*(.*)$', block[i])
            i += 1
            if not m:
                continue
            key, value = m.group(1), m.group(2).strip()
            if key in ('alwaysApply', 'always_apply'):
                meta['always_apply'] = value.strip('\'\"').lower() == 'true'
            elif key == 'description':
                meta['description'] = value.strip('\'\"')
            elif key == 'globs':
                if value.startswith('['):
                    inner = value.strip('[]')
                    meta['globs'] = _split_flow_list(inner)
                elif value:
                    meta['globs'] = [value.strip('\'\"')]
                else:
                    while i < len(block) and block[i].lstrip().startswith('- '):
                        item = block[i].split('- ', 1)[1].strip().strip('\'\"')
                        if item:
                            meta['globs'].append(item)
                        i += 1
        return meta

    def _load_review_rules(
        self, modified_files: List[str],
        repo_path: Optional[str] = None,
    ) -> Tuple[List[Dict[str, str]], bool, List[str]]:
        """Collect repository-authored review conventions (bounded, safe).

        Sources: root/ancestor AGENTS.md (inside this repo), .cursor/rules/*.mdc
        or *.md (a glob match on the changed files, or a review-related
        description/filename — alwaysApply alone is not a review signal), and
        .cursorrules.
        Files touched by the change itself are skipped: otherwise a PR could add
        or edit a rule to control its own reviewer. Symlinks leaving the repo
        are ignored. Returns (rules, truncated, skipped_modified_paths).
        """
        rules: List[Dict[str, str]] = []
        skipped: List[str] = []
        truncated = False
        base = Path(repo_path) if repo_path else self.repo_path
        if not base:
            return rules, False, skipped
        try:
            repo = base.resolve()
        except OSError:
            return rules, False, skipped
        if not repo.is_dir():
            return rules, False, skipped
        modified = {self._norm_rel(p) for p in modified_files or []}

        def inside(fp: Path) -> bool:
            try:
                fp.resolve().relative_to(repo)
                return True
            except (OSError, ValueError):
                return False

        def rel_of(fp: Path) -> str:
            try:
                return fp.resolve().relative_to(repo).as_posix()
            except (OSError, ValueError):
                return ''

        candidates: List[Tuple[int, str, str, Path, Optional[str]]] = []
        seen: set = set()

        def add_candidate(rank: int, scope: str, fp: Path,
                          text: Optional[str] = None) -> None:
            if not fp.is_file() or not inside(fp):
                return
            rel = rel_of(fp)
            if not rel or rel in seen:
                return
            seen.add(rel)
            if rel in modified:
                if rel not in skipped:
                    skipped.append(rel)
                return
            candidates.append((rank, scope, rel, fp, text))

        # Root + ancestor AGENTS.md, restricted to this repository.
        agents_dirs = {repo}
        for rel in modified:
            parent = (repo / rel).parent
            for d in [parent, *parent.parents]:
                try:
                    d.relative_to(repo)
                except ValueError:
                    break
                agents_dirs.add(d)
                if d == repo:
                    break
        for d in sorted(agents_dirs, key=lambda p: (len(p.parts), str(p))):
            add_candidate(0, 'agents_md', d / 'AGENTS.md')

        add_candidate(4, 'cursorrules', repo / '.cursorrules')

        rules_dir = repo / '.cursor' / 'rules'
        # The rules directory itself may be a symlink out of the repo: check
        # containment before deciding it is a directory or walking it. Keep the
        # walk lazy and count every visited entry so the scan cap (not a sort of
        # an unbounded tree) bounds the work done outside the repo.
        if inside(rules_dir) and rules_dir.is_dir():
            scanned = 0
            for fp in rules_dir.rglob('*'):
                if scanned >= REVIEW_RULES_MAX_SCAN:
                    truncated = True
                    break
                scanned += 1
                if fp.suffix.lower() not in ('.mdc', '.md'):
                    continue
                # Containment before any stat/read: a symlink to a file outside
                # the repo must never be parsed just to be discarded later.
                if not inside(fp) or not fp.is_file():
                    continue
                try:
                    if fp.stat().st_size > 1_000_000:
                        truncated = True
                        continue
                    text = fp.read_text(errors='replace')
                except OSError:
                    continue
                meta = self._parse_rule_frontmatter(text)
                globs = meta['globs']
                matched = any(
                    self._rule_glob_matches(g, changed)
                    for changed in modified for g in globs
                )
                # Only rules that target the changed file types or say they
                # are about review are loaded. `alwaysApply: true` alone is
                # NOT enough: in the reference repo it marks operator
                # shortcuts and diagnostic workflows that would only distract
                # a reviewer. Cursor's 'always' semantics target an interactive
                # coding agent, not this diff-review lens.
                review_hint = bool(meta['description'] and
                                   _REVIEW_DESC_RE.search(meta['description']))
                if not review_hint:
                    review_hint = bool(_REVIEW_DESC_RE.search(fp.stem))
                if matched:
                    rank, scope = 1, 'cursor_glob'
                elif review_hint:
                    rank, scope = 2, 'cursor_review'
                else:
                    continue
                add_candidate(rank, scope, fp, text)

        candidates.sort(key=lambda item: (item[0], item[2]))
        used = 0
        hashes: set = set()
        for _rank, scope, rel, fp, text in candidates:
            if len(rules) >= REVIEW_RULES_MAX_FILES:
                truncated = True
                break
            if text is None:
                try:
                    if fp.stat().st_size > 1_000_000:
                        truncated = True
                        continue
                    text = fp.read_text(errors='replace')
                except OSError:
                    continue
            text = text.strip()
            if not text:
                continue
            if len(text) > REVIEW_RULES_MAX_FILE_CHARS:
                text = text[:REVIEW_RULES_MAX_FILE_CHARS].rstrip() + '\n... (truncated)'
                truncated = True
            if used + len(text) > REVIEW_RULES_MAX_TOTAL_CHARS:
                truncated = True
                continue
            digest = hashlib.sha256(text.encode('utf-8', 'replace')).hexdigest()
            if digest in hashes:
                continue
            hashes.add(digest)
            rules.append({'path': rel, 'scope': scope,
                          'sha256': digest[:16], 'content': text})
            used += len(text)
        return rules, truncated, skipped

    # ------------------------------------------------------------------
    def _extract_keywords(self, issue: str) -> List[str]:
        if not issue:
            return []
        words = re.findall(r"[A-Za-z_][A-Za-z0-9_]+", issue.lower())
        seen, out = set(), []
        for w in words:
            if w in STOPWORDS or len(w) <= 3:
                continue
            if w in seen:
                continue
            seen.add(w)
            out.append(w)
            if len(out) >= 20:
                break
        return out

    def _search_related_files(self, keywords: List[str], time_budget: int) -> List[str]:
        """shell grep 找包含关键词的相关文件（跳过 vendored / 构建 / 工具状态目录）"""
        related: List[str] = []
        if not keywords or not self.repo_path.exists():
            return related
        # 限制时间预算 + 文件数量
        per_kw = max(2, min(5, time_budget * 2))
        excludes: List[str] = []
        for name in IGNORED_DIR_NAMES:
            excludes += ["--exclude-dir", name]
        for kw in keywords[:per_kw]:
            try:
                r = subprocess.run(
                    ["grep", "-r", "-l", "-I", *excludes,
                     "--include=*.py", "--include=*.js", "--include=*.ts",
                     "--include=*.java", "--include=*.go", "--include=*.rs",
                     "--include=*.cpp", "--include=*.c", "--include=*.h",
                     kw, str(self.repo_path)],
                    capture_output=True, text=True, timeout=self.grep_timeout,
                )
                for fp in r.stdout.strip().split("\n"):
                    if not fp:
                        continue
                    try:
                        rel = str(Path(fp).relative_to(self.repo_path))
                    except ValueError:
                        rel = fp
                    # Defence in depth: --exclude-dir covers directories, this
                    # also drops paths that reach an ignored dir some other way.
                    if any(part in IGNORED_DIR_NAMES for part in Path(rel).parts):
                        continue
                    if rel not in related:
                        related.append(rel)
                    # Cap INSIDE the inner loop: checking only between keywords
                    # let a single high-frequency keyword (e.g. `review`) return
                    # hundreds of paths before the cap was ever consulted.
                    if len(related) >= MAX_RELATED_FILES:
                        return related
            except (subprocess.TimeoutExpired, FileNotFoundError):
                continue
        return related

    def _find_test_files(self, source_files: List[str]) -> List[str]:
        """Discover tests for the changed sources.

        Searches both next to each source (co-located `test_<stem>.py`) and in
        the repo's conventional test roots. The co-located-only lookup returned
        an empty list for this very repository — whose tests live in `tests/` —
        so the reviewer never saw a single test file.
        """
        tests: List[str] = []
        roots = [self.repo_path / n for n in TEST_ROOT_NAMES]
        roots = [r for r in roots if r.is_dir()]
        for src in source_files:
            base = Path(src).stem
            patterns = [
                f"test_{base}.py", f"{base}_test.py",
                f"test_{base}_*.py",  # test_<stem>_<aspect>.py
                f"{base}.test.js", f"{base}.spec.js",
                f"{base}_test.go", f"Test{base.title().replace('_','')}.java",
            ]
            for directory in [self.repo_path / Path(src).parent, *roots]:
                if not directory.is_dir():
                    continue
                for pat in patterns:
                    for tp in sorted(directory.glob(pat)):
                        if not tp.is_file():
                            continue
                        try:
                            rel = str(tp.relative_to(self.repo_path))
                        except ValueError:
                            continue
                        if rel not in tests:
                            tests.append(rel)
        return tests

    # ------------------------------------------------------------------
    # changed file -> test mapping (imports + naming convention)
    # ------------------------------------------------------------------
    @staticmethod
    def _module_dotted(rel: str) -> str:
        parts = list(Path(rel).with_suffix("").parts)
        if parts and parts[-1] == "__init__":
            parts = parts[:-1]
        return ".".join(parts)

    @staticmethod
    def _imported_modules(text: str) -> set:
        """Dotted module paths a Python test file imports.

        AST-based on purpose. A line/regex scanner mis-reads a trailing
        comment ("import pkg.foo  # noqa" became the module string
        "pkg.foo  # noqa: F401"), treats docstring prose that looks like an
        import as a real import, and misses a parenthesised from-import that
        wraps across lines. All three were reproduced during review of this
        feature; parsing the syntax removes the whole class.
        """
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return set()
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    # Relative import: it has no repo-relative module path, so
                    # it cannot be matched against a changed file safely.
                    continue
                module = node.module or ""
                if module:
                    imported.add(module)
                for alias in node.names:
                    imported.add(f"{module}.{alias.name}" if module else alias.name)
        return imported

    def _test_coverage_candidates(self, source_files: List[str]) -> List[str]:
        """Every .py test file worth indexing: test roots + co-located tests.

        De-duplicated so the caller reads each file exactly once.
        """
        candidates: List[str] = []
        for root_name in TEST_ROOT_NAMES:
            root = self.repo_path / root_name
            if root.is_dir():
                candidates.extend(str(p.relative_to(self.repo_path))
                                  for p in sorted(root.rglob("*.py")))
        for src in source_files:
            parent = self.repo_path / Path(src).parent
            if parent.is_dir():
                candidates.extend(str(p.relative_to(self.repo_path))
                                  for p in sorted(parent.glob("test_*.py")))
        return list(dict.fromkeys(candidates))

    def _map_test_coverage(self, source_files: List[str]) -> Dict[str, List[str]]:
        # Non-Python changes contribute an empty entry only (issue contract);
        # return before touching the test tree when there is nothing to index.
        if not any(str(src).endswith(".py") for src in source_files):
            return {src: [] for src in source_files}

        # One pass over the test tree. The per-source scan this replaced
        # re-read and re-parsed every test file once per changed file
        # (measured: 575 reads / 7.03 MB for a 25-file diff, where 23 distinct
        # test files suffice), and it ran even when no source was modified.
        imported: Dict[str, set] = {}
        for rel in self._test_coverage_candidates(source_files):
            path = self.repo_path / rel
            try:
                if not path.is_file() or path.stat().st_size > 1_000_000:
                    continue
                imported[rel] = self._imported_modules(
                    path.read_text(errors="replace"))
            except OSError:
                continue

        mapping: Dict[str, List[str]] = {}
        for src in source_files:
            found = set()
            if str(src).endswith(".py"):
                found.update(self._find_test_files([src]))
                dotted = self._module_dotted(src)
                for rel, modules in imported.items():
                    if dotted in modules:
                        found.add(rel)
            mapping[src] = sorted(found)
        return mapping

    @staticmethod
    def _test_coverage_basis(source_files: List[str]) -> Dict[str, str]:
        """Whether a file's coverage map was actually analyzed (Python) or not."""
        return {
            src: ("python_import_or_filename" if str(src).endswith(".py")
                  else "not_analyzed")
            for src in source_files
        }

    @staticmethod
    def _prioritize_context_files(result: ExplorationResult) -> List[str]:
        """Order what survives the context budget without changing the diff order.

        Review evidence should follow the change's risk surface, not the order
        git happened to print files. In particular, an early README must not
        consume the whole char budget before changed Python modules are read.

        Tiers: changed source -> changed tests -> discovered tests -> changed
        docs -> keyword-related files. Deterministic and file-name based only.
        """
        changed = list(result.files_modified)
        changed_source = [p for p in changed
                          if not _is_doc_path(p) and not is_test_path(p)]
        changed_tests = [p for p in changed
                         if not _is_doc_path(p) and is_test_path(p)]
        changed_docs = [p for p in changed if _is_doc_path(p)]
        discovered_tests = [p for p in result.test_files
                            if p not in changed]
        return list(dict.fromkeys(
            changed_source + changed_tests + discovered_tests
            + changed_docs + result.related_files[:10]
        ))

    def _build_key_files(
        self,
        candidates: List[str],
        hunks_by_file: Optional[Dict[str, List[Hunk]]] = None,
    ) -> Tuple[Dict[str, str], Dict[str, Any], Dict[str, List[Dict[str, Any]]], bool]:
        """Read bounded, line-range-aware context for the reviewer.

        Returns (file_contents, context_budget, file_context, truncated).
        `file_contents` values may be excerpts: `file_context` is the authority
        on which 1-based line ranges they actually contain. Only content omitted
        because of a limit sets `truncated`; a normal hunk excerpt is recorded in
        snippet_files instead and is not a budget failure.
        """
        hunks_by_file = hunks_by_file or {}
        ordered = list(dict.fromkeys(str(p) for p in candidates if p))
        max_files = max(0, int(self.max_files_read))
        selected = ordered[:max_files]
        omitted: List[str] = list(ordered[max_files:])
        unreadable: List[str] = []

        contents: Dict[str, str] = {}
        file_context: Dict[str, List[Dict[str, Any]]] = {}
        included: List[str] = []
        truncated_files: List[str] = []
        snippet_files: List[str] = []
        aligned_sides: Dict[str, str] = {}
        used = 0
        total_budget = max(0, int(self.max_total_file_chars))
        per_file_budget = max(0, int(self.max_file_bytes))

        for rel in selected:
            remaining = total_budget - used
            if remaining <= 0:
                omitted.append(rel)
                continue
            fp = self.repo_path / rel
            try:
                if not fp.exists() or not fp.is_file():
                    unreadable.append(rel)
                    continue
                if fp.stat().st_size > 1_000_000:  # 跳过超大文件
                    unreadable.append(rel)
                    continue
                text = fp.read_text(errors="replace")
            except Exception:
                unreadable.append(rel)
                continue

            hunks = hunks_by_file.get(rel) or []
            excerpt = build_file_excerpt(
                rel, text, hunks,
                max_chars=min(per_file_budget, remaining),
                full_file_max_lines=self.full_file_max_lines,
            )
            if not excerpt.ranges:
                if not text:
                    # An existing empty file is readable context, not a budget
                    # omission: it must not flip truncated through omitted_files.
                    contents[rel] = ""
                    file_context[rel] = []
                    included.append(rel)
                    continue
                # No complete line fitted in the remaining budget. It
                # contributes nothing the reviewer can cite.
                omitted.append(rel)
                continue
            contents[rel] = excerpt.text
            file_context[rel] = excerpt.ranges
            included.append(rel)
            used += len(excerpt.text)
            if excerpt.snippet:
                snippet_files.append(rel)
            if excerpt.truncated:
                truncated_files.append(rel)
            # Only snippet files actually depend on knowing which diff side the
            # worktree is on; small files are sent whole and need no such caveat.
            if excerpt.snippet:
                aligned_sides[rel] = excerpt.side

        omitted = [rel for rel in ordered if rel in set(omitted)]
        unreadable = [rel for rel in ordered if rel in set(unreadable)]
        truncated = bool(omitted or truncated_files)
        budget: Dict[str, Any] = {
            "max_files": max_files,
            "max_file_chars": per_file_budget,
            "max_total_chars": total_budget,
            "candidate_files": len(ordered),
            "priority_order": ["changed_source", "changed_tests",
                               "discovered_tests", "changed_docs", "related"],
            "included_files": included,
            "omitted_files": omitted,
            "unreadable_files": unreadable,
            "truncated_files": truncated_files,
            "snippet_files": snippet_files,
            "used_chars": used,
            "aligned_sides": aligned_sides,
            "truncated": truncated,
        }
        return contents, budget, file_context, truncated

    def _read_key_files(self, files: List[str]) -> Tuple[Dict[str, str], bool]:
        """Backward-compatible wrapper: contents + truncated flag only."""
        contents, _budget, _file_context, truncated = self._build_key_files(files)
        return contents, truncated

    def _trace_call_chain_bounded(
        self, files: List[str],
    ) -> Tuple[List[Dict[str, str]], bool]:
        """Same-file call hints (Python AST, regex fallback), deduped and bounded."""
        chain: List[Dict[str, str]] = []
        truncated = False
        builtins = set(dir(_builtins_mod)) | {"self", "cls", "import"}
        for rel in files:
            if _is_doc_path(rel):
                continue
            fp = self.repo_path / rel
            try:
                content = fp.read_text(errors="replace")
            except Exception:
                continue
            tree = None
            if rel.endswith(".py"):
                try:
                    tree = ast.parse(content)
                except Exception:
                    # SyntaxError, ValueError (e.g. NUL bytes), RecursionError…:
                    # fall back to the regex scanner rather than failing the file.
                    tree = None
            if tree is not None:
                defs = {n.name for n in ast.walk(tree)
                        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
                occurrences = []
                for node in ast.walk(tree):
                    if isinstance(node, ast.Call):
                        fn = node.func
                        if isinstance(fn, ast.Name):
                            name = fn.id
                        elif isinstance(fn, ast.Attribute):
                            name = fn.attr
                        else:
                            continue
                        occurrences.append((node.lineno, node.col_offset, name))
                occurrences.sort()
                calls = [name for _, _, name in occurrences]
            else:
                # Regex fallback for non-Python files or unparseable Python.
                defs = re.findall(r"^\s*def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", content, re.MULTILINE)
                calls = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(", content)
            candidates: List[Tuple[str, bool]] = []
            seen: set = set()
            # Filter and dedupe first, then let the room check flag truncation.
            # Slicing raw calls[:15] first let builtin/self repeats hide real
            # candidates without ever setting call_chain_truncated.
            for c in calls:
                # 过滤掉 self.xxx / builtins
                if c in builtins:
                    continue
                key = (c, c in defs)
                if key in seen:
                    continue
                seen.add(key)
                candidates.append((c, c in defs))
            if not candidates:
                continue
            already = len([e for e in chain if e.get("file") == rel])
            room = min(MAX_CALL_CHAIN_PER_FILE - already,
                       MAX_CALL_CHAIN_ENTRIES - len(chain))
            if len(candidates) > max(0, room):
                truncated = True
            for c, is_defined in candidates[:max(0, room)]:
                if is_defined:
                    chain.append({
                        "file": rel,
                        "function": c,
                        "defined_in": rel,
                        "confidence": "inferred",
                        "basis": "same_file_name_match",
                    })
                else:
                    chain.append({
                        "file": rel,
                        "function": c,
                        "defined_in": "?",
                        "confidence": "unresolved",
                        "basis": "call_site_only",
                    })
        return chain, truncated

    def _trace_call_chain(self, files: List[str]) -> List[Dict[str, str]]:
        """Backward-compatible view; callers that need the truncation flag use
        `_trace_call_chain_bounded`."""
        return self._trace_call_chain_bounded(files)[0]

    def _build_evidence_caveats(
        self, result: ExplorationResult, *,
        call_chain_ran: bool, related_search_ran: bool,
    ) -> List[str]:
        """Turn known blind spots into concise, reviewer-visible warnings."""
        caveats: List[str] = []
        if result.files_modified:
            caveats.append(
                "test_coverage_map is Python-only (import scan + filename conventions); "
                "test_coverage_basis='not_analyzed' or an empty Python entry means "
                "unknown, not proof that tests are absent."
            )
            if call_chain_ran:
                cap = (f"capped at {MAX_CALL_CHAIN_PER_FILE} unique entries/file and "
                       f"{MAX_CALL_CHAIN_ENTRIES} total")
                if result.call_chain_truncated:
                    cap += " (truncated for this run)"
                caveats.append(
                    "call_chain is same-file name matching only (Python AST; "
                    "regex fallback for non-Python/unparseable files) (" + cap +
                    "): confidence='inferred' is a heuristic match and "
                    "confidence='unresolved' (defined_in='?') means unknown, not absent."
                )
            else:
                caveats.append(
                    "call_chain was not computed (step budget exhausted or no remaining "
                    "steps); caller/callee relationships are unknown, not absent."
                )
        if result.keywords and not related_search_ran:
            caveats.append(
                "related_files: keyword grep was skipped (step budget exhausted); "
                "related files may be missing."
            )
        sides = result.context_budget.get("aligned_sides") or {}
        unknown = sorted(p for p, s in sides.items() if s == "unknown")
        if unknown:
            shown = ", ".join(unknown[:5]) + (" ..." if len(unknown) > 5 else "")
            caveats.append(
                f"context: hunk alignment is unknown for {shown}; excerpts use old-side "
                "diff lines and may be offset in this worktree."
            )
        unreadable = result.context_budget.get("unreadable_files") or []
        if unreadable:
            shown = ", ".join(unreadable[:5]) + (" ..." if len(unreadable) > 5 else "")
            caveats.append(
                f"context: {len(unreadable)} file(s) were unreadable ({shown}) — missing, "
                "over 1 MB, or a read error; their content is unknown. The candidate diff "
                "remains authoritative."
            )
        if result.truncated:
            caveats.append(
                "file_contents is truncated or some candidate files were omitted by "
                "context_budget; see file_context and context_budget. Missing material "
                "is not evidence of absence."
            )
        if result.risk_signals:
            caveats.append(
                "risk_signals are low-confidence reading-order hints only, not findings; "
                "missing signals mean no signal, not safe."
            )
        return caveats

    def _build_risk_signals(self, result: ExplorationResult) -> List[Dict[str, Any]]:
        """Transparent counts only — no opaque aggregate score."""
        signals: List[Dict[str, Any]] = []
        unmapped: List[str] = []
        for path in result.files_modified:
            if path in result.test_files or is_test_path(path):
                continue
            if result.test_coverage_basis.get(path) != "python_import_or_filename":
                continue
            if not result.test_coverage_map.get(path):
                unmapped.append(path)
        if unmapped:
            signals.append({
                "name": "unmapped_changed_files",
                "count": len(unmapped),
                "files": unmapped,
                "basis": "test_coverage_map",
                "confidence": "low",
            })

        unresolved = [e for e in result.call_chain
                      if e.get("confidence") == "unresolved"
                      and not _is_doc_path(e.get("file", ""))]
        if unresolved:
            files: List[str] = []
            for entry in unresolved:
                path = entry.get("file")
                if path and path not in files:
                    files.append(path)
            signals.append({
                "name": "unresolved_call_sites",
                "count": len(unresolved),
                "files": files,
                "basis": "same_file_name_scan",
                "confidence": "low",
            })
        return signals

    def _build_root_hint(self, pr_diff: str, keywords: List[str]) -> List[str]:
        """给 reviewer 的快速 hint：从 diff 里抽出函数名 + 涉及到的关键词"""
        hints: List[str] = []
        if pr_diff:
            funcs = re.findall(r"def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", pr_diff)
            seen_funcs: List[str] = []
            for f in funcs:
                if f not in seen_funcs:
                    seen_funcs.append(f)
                if len(seen_funcs) >= 5:
                    break
            hints.extend(f"function:{f}" for f in seen_funcs)
        hints.extend(f"keyword:{k}" for k in keywords[:5])
        return hints

    def get_capabilities(self) -> List[str]:
        return self.capabilities

    def get_status(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "type": "explorer",
            "repo_path": str(self.repo_path) if self.repo_path else None,
            "capabilities": self.capabilities,
        }
