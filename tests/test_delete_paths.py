"""删图三条路径 + 全库定位（1.12.1 回归：空关键词曾被当未命中）。"""

from __future__ import annotations

import asyncio
import types
from pathlib import Path

from conftest import import_main


async def _collect(gen):
    return [item async for item in gen]


class _Event:
    def __init__(self, text):
        self.message_str = text
        self.message_obj = types.SimpleNamespace(message=[])

    def get_sender_id(self):
        return "admin-1"

    def get_platform_id(self):
        return "qq_official"

    def plain_result(self, text):
        return "TEXT:" + str(text)


class _Img:
    def __init__(self, path):
        self._path = path

    async def convert_to_file_path(self):
        return str(self._path)


def _bot(tmp_path, files):
    main = import_main()
    bot = main.StickerPlugin.__new__(main.StickerPlugin)
    bot.data_dir = tmp_path / "stickers"
    bot.data_dir.mkdir(parents=True, exist_ok=True)
    bot.index_path = bot.data_dir / "index.json"
    bot.alias_path = bot.data_dir / "keyword_groups.json"
    bot.blocked_path = bot.data_dir / "blocked_keywords.json"
    bot.backup_root = tmp_path / "backups"
    bot.config = {"admin_users": ["qq_official:admin-1"], "max_storage_mb": 4096}
    bot.blocked_keywords = set()
    bot.alias_groups = {}
    bot.alias_map = {}
    bot._store = None
    bot._md5_cache = {}
    bot.index = {}
    for keyword, names in files.items():
        folder = bot.data_dir / keyword
        folder.mkdir(parents=True, exist_ok=True)
        for name, data in names:
            (folder / name).write_bytes(data)
        bot.index[keyword] = [n for n, _ in names]
    return main, bot


def test_delete_without_keyword_scans_whole_library(tmp_path):
    """删图（不带关键词）必须全库按 MD5 定位——1.12.0 曾回「关键词 不存在」。"""
    main, bot = _bot(tmp_path, {
        "克劳德": [("a.jpg", b"same-bytes")],
        "猫": [("b.jpg", b"same-bytes")],
    })
    ref = bot.data_dir / "克劳德" / "a.jpg"

    out = asyncio.run(_collect(bot._delete_by_md5(_Event("删图"), "删图", [_Img(ref)])))
    text = "\n".join(out)

    assert "不存在" not in text, text
    assert "已按 MD5 删除" in text, text
    assert not (bot.data_dir / "克劳德" / "a.jpg").exists()
    assert not (bot.data_dir / "猫" / "b.jpg").exists(), "同内容两张都应删掉"


def test_delete_with_keyword_only_touches_that_keyword(tmp_path):
    main, bot = _bot(tmp_path, {
        "克劳德": [("a.jpg", b"same")],
        "猫": [("b.jpg", b"same")],
    })
    ref = bot.data_dir / "克劳德" / "a.jpg"

    out = asyncio.run(_collect(bot._delete_by_md5(_Event("删图克劳德"), "删图克劳德", [_Img(ref)])))

    assert not (bot.data_dir / "克劳德" / "a.jpg").exists()
    assert (bot.data_dir / "猫" / "b.jpg").exists(), "限定关键词时不得动别的词"


def test_delete_unknown_keyword_still_reports(tmp_path):
    main, bot = _bot(tmp_path, {"克劳德": [("a.jpg", b"x")]})
    ref = bot.data_dir / "克劳德" / "a.jpg"

    out = asyncio.run(_collect(bot._delete_by_md5(_Event("删图不存在"), "删图不存在", [_Img(ref)])))

    assert any("不存在" in m for m in out), out