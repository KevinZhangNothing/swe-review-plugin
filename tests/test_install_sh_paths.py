"""install.sh 技能路径策略：支持 ~/.agents/skills 的工具只走共享目录；
只有 Claude Code（不读 ~/.agents/skills）保留 ~/.claude/skills。"""

import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _setup(tmp_path):
    """Copy install.sh into a throwaway repo with a stub python3 + temp HOME."""
    repo = tmp_path / "repo"
    skill = repo / ".claude" / "skills" / "swe-review-demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("demo")
    shutil.copy2(ROOT / "install.sh", repo / "install.sh")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    python = bin_dir / "python3"
    python.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = \"--version\" ]; then echo Python 3.12.0; fi\n"
        "exit 0\n"
    )
    python.chmod(0o755)

    home = tmp_path / "home"
    home.mkdir()
    env = {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}", "HOME": str(home)}

    def run(*args):
        result = subprocess.run(
            ["bash", str(repo / "install.sh"), *args],
            env=env, capture_output=True, text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result

    return repo, home, skill, run


def test_install_sh_uses_shared_agents_dir_and_only_claude_own_dir(tmp_path):
    repo, home, skill, run = _setup(tmp_path)
    run("install")
    run("install")  # idempotent: second pass must not nest links

    shared = home / ".agents" / "skills" / "swe-review-demo"
    claude = home / ".claude" / "skills" / "swe-review-demo"
    assert shared.is_symlink() and shared.resolve() == skill.resolve()
    assert claude.is_symlink() and claude.resolve() == skill.resolve()
    # Pi natively reads ~/.agents/skills: nothing is installed under ~/.pi.
    assert not (home / ".pi").exists()
    # .env.local points PiAdapter at the shared root too (written verbatim:
    # the heredoc is quoted, so $HOME is expanded when the file is sourced).
    env_local = (repo / ".env.local").read_text()
    assert "PI_SKILLS_DIR=$HOME/.agents/skills" in env_local


def test_install_sh_migrates_legacy_pi_dir_and_uninstall_cleans_all(tmp_path):
    repo, home, skill, run = _setup(tmp_path)
    legacy = home / ".pi" / "agent" / "skills" / "swe-review" / "swe-review-old"
    legacy.mkdir(parents=True)
    (legacy / "SKILL.md").write_text("old")

    run("install")
    assert not (home / ".pi" / "agent" / "skills" / "swe-review").exists()
    assert (home / ".agents" / "skills" / "swe-review-demo").is_symlink()

    run("uninstall")
    assert not (home / ".agents" / "skills" / "swe-review-demo").exists()
    assert not (home / ".claude" / "skills" / "swe-review-demo").exists()
    assert (skill / "SKILL.md").exists()
    assert not (repo / ".env.local").exists()
