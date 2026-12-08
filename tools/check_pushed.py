#!/usr/bin/env python3
"""发布前检查：代码必须已经推到远端。

部署 ≠ 发布。只部署不推送，远端仓库会停在旧版本：回滚没有依据、
别人 clone 拿到旧代码、tag 也不在远端。
（真实事故：1.11.1 / 1.12.0 / 1.12.1 三个版本连续积压未推）

用法：
    python tools/check_pushed.py [--remote origin] [--branch master]

退出码：0 = 已推送；1 = 还有未推送提交（不许打包上线）；2 = 环境问题（无 git/无 remote）
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path


def _git(*args: str, cwd: Path) -> tuple:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def main() -> int:
    parser = argparse.ArgumentParser(description="检查本地提交是否都已推送到远端")
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--branch", default="")
    parser.add_argument("--path", default="")
    args = parser.parse_args()

    root = Path(args.path).resolve() if args.path else Path(__file__).resolve().parent.parent

    code, _, err = _git("rev-parse", "--is-inside-work-tree", cwd=root)
    if code != 0:
        print(f"[check_pushed] 不是 git 仓库：{root} {err}")
        return 2

    branch = args.branch
    if not branch:
        code, out, _ = _git("rev-parse", "--abbrev-ref", "HEAD", cwd=root)
        branch = out if code == 0 and out else "master"

    upstream = f"{args.remote}/{branch}"
    code, _, err = _git("rev-parse", "--verify", upstream, cwd=root)
    if code != 0:
        print(f"[check_pushed] 找不到远端分支 {upstream}（先 fetch，或确认 remote 名字）：{err}")
        return 2

    code, out, _ = _git("rev-list", "--count", f"{upstream}..HEAD", cwd=root)
    if code != 0:
        print("[check_pushed] 统计未推送提交失败")
        return 2
    ahead = int(out or "0")

    if ahead == 0:
        print(f"[check_pushed] OK：{branch} 与 {upstream} 一致，可以发布")
        return 0

    print(f"[check_pushed] 拒绝发布：还有 {ahead} 个提交没推到 {upstream}")
    _, log, _ = _git("log", "--oneline", f"{upstream}..HEAD", cwd=root)
    for line in log.splitlines()[:10]:
        print("  -", line)
    if ahead > 10:
        print(f"  …另有 {ahead - 10} 条")

    code, tags, _ = _git("tag", "--points-at", "HEAD", cwd=root)
    if code == 0 and tags:
        print("  当前 HEAD 上的 tag（推送时记得带 --tags）：", tags.replace(chr(10), " "))

    print("  修法：git push " + args.remote + " " + branch + " --tags")
    return 1


if __name__ == "__main__":
    sys.exit(main())
