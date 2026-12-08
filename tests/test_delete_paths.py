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

def test_delete_with_keyword_covers_pool_members(tmp_path):
    """审计 audit-delete 一般 1：限定关键词删图必须覆盖图池成员目录（原来零覆盖）。"""
    main, bot = _bot(tmp_path, {
        "A": [("a1.jpg", b"same-bytes")],
        "B": [("b1.jpg", b"same-bytes"), ("b2.jpg", b"other")],
    })
    asyncio.run(_collect(bot._handle_bind(_Event("绑定B到A"), "绑定B到A")))
    assert sorted(bot._group_members("A")) == ["A", "B"]

    ref = bot.data_dir / "A" / "a1.jpg"
    out = asyncio.run(_collect(bot._delete_by_md5(_Event("删图A"), "删图A", [_Img(ref)])))

    assert "已按 MD5 删除 2 张" in "\n".join(out), out
    assert not (bot.data_dir / "A" / "a1.jpg").exists()
    assert not (bot.data_dir / "B" / "b1.jpg").exists(), "池成员目录里的同内容图必须一起删"
    assert (bot.data_dir / "B" / "b2.jpg").exists(), "不同内容的不能删"


def test_delete_rejects_path_traversal_index_key(tmp_path):
    """审计 audit-delete 一般 2：索引键带 ../ 时不得删到 data_dir 之外。"""
    main, bot = _bot(tmp_path, {"克劳德": [("a.jpg", b"inside")]})
    victim_dir = tmp_path / "outside"
    victim_dir.mkdir()
    victim = victim_dir / "evil.jpg"
    victim.write_bytes(b"inside")          # 与库内图同 MD5
    # 篡改索引，塞进一个越界键（模拟 index.json 被手改/损坏）
    bot.index["../outside"] = ["evil.jpg"]

    ref = bot.data_dir / "克劳德" / "a.jpg"
    out = asyncio.run(_collect(bot._delete_by_md5(_Event("删图"), "删图", [_Img(ref)])))

    assert victim.exists(), "绝不能删到数据目录之外：" + "\n".join(out)