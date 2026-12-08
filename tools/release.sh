#!/usr/bin/env bash
# 发布入口：门禁 → 打包。任一步失败即停止（用 && 串联，不用 ;）。
#
# 用法：bash tools/release.sh
#
# 为什么要有这个脚本：门禁脚本只有"人记得才跑"时等于不存在。
# 真实事故：连续三个版本部署了却没推送，远端仓库停在旧版本。
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

PYTHON="${PYTHON:-python3}"
VERSION="$(grep -m1 '^version:' metadata.yaml | sed 's/^version:[[:space:]]*//')"
OUT="${OUT:-/tmp/$(basename "$REPO_ROOT")-$VERSION.tgz}"

echo "== 1/5 单元测试 =="
"$PYTHON" -m pytest -q

echo "== 2/5 无 astrbot 环境 =="
PYTHON="$PYTHON" bash tools/run_without_astrbot.sh

echo "== 3/5 零耦合门禁 =="
"$PYTHON" tools/check_no_cross_plugin_imports.py .

echo "== 4/5 已推送检查（部署 ≠ 发布） =="
"$PYTHON" tools/check_pushed.py

echo "== 5/5 打包 $OUT =="
rm -f "$OUT"
tar czf "$OUT" \
  --exclude=.git --exclude=__pycache__ --exclude="*.pyc" \
  --exclude=.pytest_cache --exclude=tests --exclude=tools \
  --exclude=data --exclude=.github .
echo "OK：$OUT（版本 $VERSION）"
echo "下一步：上传并部署后，务必核对线上版本号与进程启动时间。"
