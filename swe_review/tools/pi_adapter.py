"""
PiAdapter - 通过 pi CLI 走 `pi --mode text -p` headless（subprocess 即可）

注：pi >= 0.87 把输出模式与运行模式拆开 —— `--mode` 只接受 text/json/rpc，
非交互退出由 `-p/--print` 表达；旧的 `--mode print` 会被直接拒绝。

参考:
- /opt/homebrew/lib/node_modules/@earendil-works/pi-coding-agent/docs/skills.md
- Pi 原生支持 ~/.agents/skills/<name>/SKILL.md（共享 Agent Skills 根）
- 支持 ~/.agents/skills 的工具只走该目录；Pi 不再单独写 ~/.pi/agent/skills

Pi 比 Claude Code 友好：subprocess.run 直接可调，不需要 pty。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Dict, Any, Optional, Tuple

from .base import BaseAdapter, MODEL_INHERITED_NOTE

from ._pty_runner import (
    run_subprocess, strip_ansi, strip_fences, extract_tokens_from_text,
)


PI_DEFAULT_SKILLS_ROOT = Path("~/.agents/skills").expanduser()


def _find_cli() -> str:
    # CLI_BIN_* is the legacy name install.sh used to write; kept for existing env files.
    return (
        os.environ.get("PI_BIN")
        or os.environ.get("CLI_BIN_PI")
        or shutil.which("pi")
        or "pi"
    )


class PiAdapter(BaseAdapter):
    name = "pi"

    def __init__(
        self,
        cli_path: Optional[str] = None,
        skills_dir: Optional[str] = None,
        timeout: int = 600,
        auto_install_skills: bool = True,
        skills_source_dir: Optional[Path] = None,
    ):
        self.cli_path = cli_path or _find_cli()
        # 设计原则：swe 循环不指定具体模型 —— 模型由宿主 CLI/环境决定，
        # adapter 永远不传 --model，也不读 *_MODEL 环境变量。
        # skills_dir 优先级：显式参数 > PI_SKILLS_DIR 环境变量 > ~/.agents/skills。
        # Pi 原生读取 ~/.agents/skills；按约定不再写 Pi 专用目录。
        env_skills_dir = os.environ.get("PI_SKILLS_DIR")
        if skills_dir:
            self.skills_dir = Path(skills_dir).expanduser()
        elif env_skills_dir:
            self.skills_dir = Path(env_skills_dir).expanduser()
        else:
            self.skills_dir = PI_DEFAULT_SKILLS_ROOT
        self.timeout = timeout
        self.auto_install_skills = auto_install_skills
        # 默认 skills source: 工程内 .claude/skills
        if skills_source_dir:
            self.skills_source_dir = Path(skills_source_dir)
        else:
            # from package resource: swe_review/.claude_skills/
            pkg_root = Path(__file__).resolve().parent.parent
            candidate = pkg_root / ".claude_skills"
            self.skills_source_dir = candidate if candidate.exists() else (pkg_root.parent / ".claude" / "skills")

    async def install_skills(self) -> Dict[str, str]:
        # 扁平写入 <skills_root>/swe-review-*：与 install.sh 的 ~/.agents/skills 布局一致。
        target = self.skills_dir
        target.mkdir(parents=True, exist_ok=True)
        installed: Dict[str, str] = {}

        if not self.skills_source_dir.exists():
            return installed

        for skill_path in self.skills_source_dir.iterdir():
            if not skill_path.is_dir():
                continue
            if not (skill_path / "SKILL.md").exists():
                continue
            dest = target / skill_path.name
            if dest.is_symlink():
                # Symlink layout (repo as source of truth): NEVER copy into a
                # live link — that writes through it into the repo and nests.
                # Only repoint stale links. A link to a valid same-named skill
                # is live even if it was made by install.sh (which links the
                # repo copy, not this package mirror).
                try:
                    resolved = dest.resolve()
                    live = (
                        resolved.name == skill_path.name
                        and (resolved / "SKILL.md").is_file()
                    )
                except OSError:
                    live = False
                if not live:
                    dest.unlink()
                    dest.symlink_to(skill_path)
                installed[skill_path.name] = str(dest)
                continue
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(skill_path, dest)
            installed[skill_path.name] = str(dest)
        return installed

    async def chat(
        self,
        system: str,
        user: str,
        max_tokens: int = 4096,
        temperature: float = 0.1,
    ) -> Tuple[str, Dict[str, int]]:
        if self.auto_install_skills:
            await self.install_skills()

        # --system-prompt 替换 pi 默认的 coding-assistant 系统提示（那个提示会介绍
        # read/bash/edit/write 工具——即使 --no-tools 禁用了工具，模型看到工具说明
        # 仍会输出 <tool_call> 文本块；实测 deepseek 后端反复如此）。
        # 不加 --model：模型选择交给 pi 自身配置（设计原则）。
        # --no-tools：subagent 是纯文本生成（探索由本地 ExplorerSubAgent 完成）。
        # 若放开 write/edit/bash，review 子进程会真的改动目标仓库 —— 实测曾把
        # baseline worktree 改成 PR 应用后的状态，污染后续 verify 的 patch apply。
        # --no-extensions/-skills/-context-files/-prompt-templates/-themes：
        # pi 默认注入的 Magic Context/tokensave 工具文档会让 deepseek 后端在
        # 大 prompt 下稳定输出 <tool_call>（如 ctx_reduce）而非回答正文，
        # 导致 review 输出空响应。全部关掉后模型不再看到任何工具定义。
        argv = [
            self.cli_path, "--mode", "text", "--no-tools",
            "--no-extensions", "--no-skills", "--no-context-files",
            "--no-prompt-templates", "--no-themes",
            "--system-prompt", system,
            "-p",
            user + "\n\nIMPORTANT: Output ONLY valid JSON. No prose, no markdown "
                   "fences. Tools are DISABLED in this session: do NOT emit "
                   "<tool_call> blocks, todo lists, or any function calls — "
                   "answer directly with the JSON object as your entire response.",
        ]

        env = {"PI_NO_TUI": "1"}
        # to_thread, NOT a direct call: `run_subprocess` is synchronous, so calling
        # it straight from this coroutine blocks the event loop for the subprocess's
        # whole lifetime. That silently serialised every `asyncio.gather` in the
        # project — best_of_n's candidate wave, the shard fan-out and the health
        # probes all ran one-after-another while looking concurrent. Keep the await.
        out, err, rc = await asyncio.to_thread(
            run_subprocess, argv, timeout=self.timeout, extra_env=env,
        )
        text_clean = strip_ansi(out)
        if rc != 0:
            err_tail = (err or text_clean)[-500:]
            raise RuntimeError(
                f"pi --mode text failed (rc={rc}). stderr_tail={err_tail!r}"
            )
        text = strip_fences(text_clean)
        tok = extract_tokens_from_text(text, f"{system}\n{user}")
        return text, tok

    def get_status(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "cli": self.cli_path,
            "configured": bool(shutil.which(self.cli_path)),
            "skills_dir": str(self.skills_dir),
            "model": MODEL_INHERITED_NOTE,
        }

    def diagnose(self) -> Dict[str, Any]:
        import shutil
        return {
            "tool": self.name,
            "cli_present": bool(shutil.which(self.cli_path)),
            "skills_dir": str(self.skills_dir),
            "command_template": f"{self.cli_path} --mode text -p <prompt>",
            "hint": (
                "Pi reads API keys from `~/.pi/agent/auth.json`. The installed "
                f"swe-review skills are auto-copied to `{self.skills_dir}/` "
                "and discovered on `pi` startup."
            ),
        }
