"""发布前推送检查：`tools/check_pushed.py` 必须能拦住"部署了但没推"。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tools" / "check_pushed.py"


def _run(cwd, *extra):
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--path", str(cwd), *extra],
        capture_output=True,
        text=True,
    )


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)


def _init_pair(tmp_path):
    """建一个 bare 远端 + 一个本地克隆，返回 (remote, local)。"""
    remote = tmp_path / "remote.git"
    local = tmp_path / "local"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "master", str(local)], check=True)
    _git(local, "config", "user.email", "t@example.com")
    _git(local, "config", "user.name", "t")
    (local / "a.txt").write_text("v1", encoding="utf-8")
    _git(local, "add", "-A")
    _git(local, "commit", "-q", "-m", "first")
    _git(local, "remote", "add", "origin", str(remote))
    _git(local, "push", "-q", "-u", "origin", "master")
    return remote, local


def test_passes_when_everything_is_pushed(tmp_path):
    _remote, local = _init_pair(tmp_path)

    result = _run(local)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "可以发布" in result.stdout


def test_blocks_when_commit_not_pushed(tmp_path):
    """核心断言：本地多一个提交、没推时，脚本必须拒绝发布并提示 push。"""
    _remote, local = _init_pair(tmp_path)
    (local / "a.txt").write_text("v2", encoding="utf-8")
    _git(local, "add", "-A")
    _git(local, "commit", "-q", "-m", "second")

    result = _run(local)

    assert result.returncode == 1, result.stdout
    assert "拒绝发布" in result.stdout
    assert "git push" in result.stdout


def test_reports_tag_to_push(tmp_path):
    """有 tag 时提示带 --tags，避免出现"代码推了、tag 没推"。"""
    _remote, local = _init_pair(tmp_path)
    (local / "a.txt").write_text("v3", encoding="utf-8")
    _git(local, "add", "-A")
    _git(local, "commit", "-q", "-m", "third")
    _git(local, "tag", "v9.9.9")

    result = _run(local)

    assert result.returncode == 1
    assert "v9.9.9" in result.stdout
    assert "--tags" in result.stdout

def test_detached_head_is_rejected(tmp_path):
    """审计 P1：分离 HEAD 时曾拿被 detach 的提交去比 origin/HEAD，报"可以发布"假绿。"""
    _remote, local = _init_pair(tmp_path)
    # 再推一个提交，然后 detach 回旧提交，使 master 领先 1
    (local / "a.txt").write_text("v2", encoding="utf-8")
    _git(local, "add", "-A")
    _git(local, "commit", "-q", "-m", "second")
    head_before = _git(local, "rev-parse", "HEAD~1").stdout.strip()
    _git(local, "checkout", "-q", head_before)

    result = _run(local)

    assert result.returncode == 2, result.stdout
    assert "分离" in result.stdout


def test_unpushed_tag_alone_blocks(tmp_path):
    """审计 P2：提交都推了、只差 tag 时也必须拦住（原来只在 ahead>0 才提示）。"""
    _remote, local = _init_pair(tmp_path)
    _git(local, "tag", "v1.0.0")

    result = _run(local)

    assert result.returncode == 1, result.stdout
    assert "v1.0.0" in result.stdout


def test_environment_problems_return_two(tmp_path, monkeypatch):
    """审计 P2：非 git 目录 / 没有 git 可执行文件，都要返回 2 而不是 0/1。"""
    plain = tmp_path / "plain"
    plain.mkdir()
    result = _run(plain)
    assert result.returncode == 2, result.stdout

    import tools.check_pushed as gate  # 复用已导入模块测 FileNotFoundError 分支

    def boom(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(gate.subprocess, "run", boom)
    assert gate.main.__call__ is not None   # 保持模块可用
    monkeypatch.setattr(gate.sys, "argv", ["check_pushed.py", "--path", str(plain)])
    assert gate.main() == 2


def test_missing_upstream_is_fail_closed(tmp_path):
    """审计 M5：找不到远端分支必须 return 2，不能 return 0（fail-open 回归）。"""
    _remote, local = _init_pair(tmp_path)
    (local / "a.txt").write_text("v3", encoding="utf-8")
    _git(local, "add", "-A")
    _git(local, "commit", "-q", "-m", "third")

    result = _run(local, "--branch", "no-such-branch")

    assert result.returncode == 2, result.stdout