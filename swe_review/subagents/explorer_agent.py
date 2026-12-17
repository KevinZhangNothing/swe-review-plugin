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
import hashlib
import os
import re
import subprocess
from typing import Dict, Any, List, Optional, Tuple
from dataclasses import dataclass, field, asdict
from pathlib import Path

from .engineering_prompt import parse_diff_files


@dataclass
class ExplorationResult:
    repo_path: Optional[str]
    files_modified: List[str] = field(default_factory=list)
    related_files: List[str] = field(default_factory=list)
    test_files: List[str] = field(default_factory=list)
    test_coverage_map: Dict[str, List[str]] = field(default_factory=dict)
    file_contents: Dict[str, str] = field(default_factory=dict)
    call_chain: List[Dict[str, str]] = field(default_factory=list)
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
        if result.keywords and max_steps > result.steps:
            related = self._search_related_files(result.keywords, time_budget=max_steps - result.steps)
            for p in related:
                if p not in result.related_files and p not in result.files_modified:
                    result.related_files.append(p)
            result.steps += 1

        # 4) 找测试文件
        result.test_files = self._find_test_files(result.files_modified)
        result.test_coverage_map = self._map_test_coverage(result.files_modified)
        result.steps += 1

        # 5) 读关键文件内容（含截断）
        # Test files rank ABOVE the grepped "related" files: knowing whether the
        # change is covered matters more than reading whichever files happened to
        # share a keyword.
        priority = result.files_modified + result.test_files + result.related_files[:10]
        priority = list(dict.fromkeys(priority))[: self.max_files_read]
        if priority:
            result.file_contents, truncated = self._read_key_files(priority)
            result.truncated = truncated
        result.steps += 1

        # 6) 调用链追踪（简单函数级 def / call）
        if result.files_modified and max_steps > result.steps:
            result.call_chain = self._trace_call_chain(result.files_modified)
            result.steps += 1

        # 7) root_hint：从 diff 抽出函数名 + 关键词，提示 reviewer 关注
        result.root_hint = self._build_root_hint(pr_diff, result.keywords)
        result.steps += 1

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

    def _read_key_files(self, files: List[str]) -> Tuple[Dict[str, str], bool]:
        contents: Dict[str, str] = {}
        truncated = False
        for rel in files:
            if not self.repo_path:
                continue
            fp = self.repo_path / rel
            try:
                if not fp.exists() or not fp.is_file():
                    continue
                size = fp.stat().st_size
                if size > 1_000_000:  # 跳过超大文件
                    continue
                text = fp.read_text(errors="replace")
                if len(text) > self.max_file_bytes:
                    text = text[: self.max_file_bytes] + "\n... (truncated)"
                    truncated = True
                contents[rel] = text
            except Exception:
                continue
        return contents, truncated

    def _trace_call_chain(self, files: List[str]) -> List[Dict[str, str]]:
        """在每个修改文件里找 def 名称 + 调用名称，做简单 mapping"""
        chain: List[Dict[str, str]] = []
        for rel in files:
            fp = self.repo_path / rel
            try:
                content = fp.read_text(errors="replace")
            except Exception:
                continue
            defs = re.findall(r"^\s*def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", content, re.MULTILINE)
            calls = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(", content)
            for c in calls[:15]:
                # 过滤掉 self.xxx / builtins
                if c in {"self", "cls", "print", "len", "range", "str", "int", "dict",
                         "list", "set", "tuple", "open", "isinstance", "hasattr",
                         "getattr", "setattr", "super", "type"}:
                    continue
                if c in defs:
                    chain.append({
                        "file": rel,
                        "function": c,
                        "defined_in": rel,
                    })
                else:
                    chain.append({"file": rel, "function": c, "defined_in": "?"})
        return chain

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
