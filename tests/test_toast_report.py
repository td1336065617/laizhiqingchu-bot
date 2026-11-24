"""提示窗 / 报告区行为（1.11.1）：分流、关闭、复制兜底、悬停、报告不被短提示清掉。"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "pages" / "manage" / "index.html"
HARNESS = (Path(__file__).resolve().parent / "toast_harness.js")


def _run(tmp_path):
    if not shutil.which("node"):
        pytest.skip("node 不可用")
    result = subprocess.run(
        ["node", str(HARNESS), str(PAGE)], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr[:600]
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_toast_closes_and_report_closes(tmp_path):
    data = _run(tmp_path)
    assert data["toastClosed"] == "none", "点 ✕ 必须能关掉 toast"
    assert data["reportClosed"] is True, "点 ✕ 必须能关掉报告区"


def test_copy_uses_clipboard_then_falls_back(tmp_path):
    data = _run(tmp_path)
    assert data["clipUsed"] is True, "有 clipboard 时应优先用 clipboard"
    assert data["execCalled"] >= 1, "没有 clipboard 时必须走 execCommand 兜底"
    assert data["copyFallbackError"] is False, "兜底全失败也不得抛异常"
    assert "手动选中" in data["fallbackToast"], data["fallbackToast"]


def test_hover_pauses_and_short_toast_keeps_report(tmp_path):
    data = _run(tmp_path)
    assert data["pausedClearedTimer"] is True, "光标进入时必须清掉计时（否则读不完就被关）"
    assert data["resumedTimers"], "移出后应重启计时"
    assert data["reportAfterToast"] is False, "无关短提示不得清掉正在核对的报告"