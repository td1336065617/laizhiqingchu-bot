"""管理员分级 + 重复条目归一化（1.12.0）。"""

from __future__ import annotations

import asyncio
import json
import types
from pathlib import Path

from conftest import import_main


async def _collect(gen):
    return [item async for item in gen]


class _Event:
    def __init__(self, text="", sender="admin-1", platform="qq_official"):
        self.message_str = text
        self._sender = sender
        self._platform = platform
        self.message_obj = types.SimpleNamespace(message=[])
        self.unified_msg_origin = "g1"

    def get_sender_id(self):
        return self._sender

    def get_platform_id(self):
        return self._platform

    def plain_result(self, text):
        return "TEXT:" + str(text)


def _bot(tmp_path, admins, supers):
    main = import_main()
    bot = main.StickerPlugin.__new__(main.StickerPlugin)
    bot.data_dir = tmp_path / "stickers"
    bot.data_dir.mkdir(parents=True, exist_ok=True)
    bot.index_path = bot.data_dir / "index.json"
    bot.alias_path = bot.data_dir / "keyword_groups.json"
    bot.blocked_path = bot.data_dir / "blocked_keywords.json"
    bot.backup_root = tmp_path / "backups"
    bot.index = {}
    bot.alias_groups = {}
    bot.alias_map = {}
    bot.blocked_keywords = set()
    bot._store = None
    bot._md5_cache = {}
    saved = {}

    class Cfg(dict):
        def save_config(self):
            saved["admin_users"] = list(self.get("admin_users") or [])
            saved["super_admins"] = list(self.get("super_admins") or [])

    bot.config = Cfg(admin_users=list(admins), super_admins=list(supers))
    bot._saved = saved
    return main, bot


def test_grant_with_at_literal_writes_single_entry(tmp_path):
    """复现过的 bug：一条 <@ID> 消息曾写入 2 条（干净 ID + <@ID>）。"""
    main, bot = _bot(tmp_path, ["qq_official:admin-1"], ["qq_official:admin-1"])
    target = "901F2668FA5BFB3E6BC05D96B6D64EEA"

    out = asyncio.run(_collect(bot._handle_grant_admin(_Event(), f"授予管理员<@{target}>")))

    assert any("已授予 1 人" in m for m in out), out
    assert bot.config["admin_users"] == ["qq_official:admin-1", f"qq_official:{target}"]


def test_normalize_merges_legacy_duplicates(tmp_path):
    """加载时归一化：<@ID> 与 ID 形式合并成一条。"""
    main, bot = _bot(
        tmp_path,
        ["qq_official:AAAA1111", "qq_official:<@AAAA1111>", "BBBB2222"],
        [],
    )

    bot._migrate_admin_entries()

    assert bot.config["admin_users"] == ["qq_official:AAAA1111", "BBBB2222"]
    assert bot._saved["admin_users"] == ["qq_official:AAAA1111", "BBBB2222"]


def test_non_super_admin_cannot_grant(tmp_path):
    """分级：普通管理员不能授予（否则权限可无限复制）。"""
    main, bot = _bot(tmp_path, ["qq_official:admin-1"], ["qq_official:boss-9"])

    out = asyncio.run(_collect(bot._handle_grant_admin(_Event(), "授予管理员NEWUSER01")))

    assert any("只有超级管理员" in m for m in out), out
    assert bot.config["admin_users"] == ["qq_official:admin-1"]


def test_non_super_admin_cannot_revoke(tmp_path):
    main, bot = _bot(tmp_path, ["qq_official:admin-1", "qq_official:admin-2"], ["qq_official:boss-9"])

    out = asyncio.run(_collect(bot._handle_revoke_admin(_Event(), "撤销管理员admin-2")))

    assert any("只有超级管理员" in m for m in out), out
    assert "qq_official:admin-2" in bot.config["admin_users"]


def test_super_admin_can_grant_and_revoke(tmp_path):
    main, bot = _bot(tmp_path, ["qq_official:boss-9"], ["qq_official:boss-9"])
    boss = _Event(sender="boss-9")

    granted = asyncio.run(_collect(bot._handle_grant_admin(boss, "授予管理员newbie")))
    assert any("已授予" in m for m in granted), granted
    assert "qq_official:newbie" in bot.config["admin_users"]

    revoked = asyncio.run(_collect(bot._handle_revoke_admin(boss, "撤销管理员newbie")))
    assert any("已撤销" in m for m in revoked), revoked
    assert "qq_official:newbie" not in bot.config["admin_users"]


def test_super_admin_counts_as_admin(tmp_path):
    """超级管理员即使不在 admin_users 里也应被视为管理员。"""
    main, bot = _bot(tmp_path, [], ["qq_official:boss-9"])

    assert bot._is_admin(_Event(sender="boss-9")) is True


def test_admin_list_marks_tiers(tmp_path):
    main, bot = _bot(tmp_path, ["qq_official:admin-1", "qq_official:boss-9"], ["qq_official:boss-9"])

    out = asyncio.run(_collect(bot._handle_admin_list(_Event())))
    text = "\n".join(out)

    assert "🦸" in text and "👤" in text, text


def test_config_get_and_patch_super_admins(tmp_path):
    main, bot = _bot(tmp_path, ["qq_official:admin-1"], [])

    async def run():
        got = await bot._web_config_get()
        body = got if isinstance(got, dict) else json.loads(getattr(got, "body", b"{}"))
        assert body["data"]["super_admins"] == []

        bot._apply_config_payload({"super_admins": ["qq_official:boss-9", "qq_official:<@boss-9>"]})

    asyncio.run(run())

    assert bot.config["super_admins"] == ["qq_official:boss-9"], "写入也要去重归一化"

def test_short_id_and_cq_forms_are_normalized(tmp_path):
    """审计 G1：归一化不能依赖 ID 长度。"""
    main, bot = _bot(tmp_path, [], ["qq_official:boss-9"])
    cases = [
        ("qq_official:<@abc>", "qq_official:abc"),
        ("qq_official:<@!abc>", "qq_official:abc"),
        ("[CQ:at,qq=123456,name=Zhang]", "123456"),
    ]
    for raw, expect in cases:
        assert bot._normalize_admin_entry(raw) == expect, raw


def test_revoke_accepts_wrapped_target(tmp_path):
    """审计 G3：撤销与授予对称，带 <@ID> 的目标也要能撤掉。"""
    main, bot = _bot(tmp_path, ["qq_official:admin-1", "qq_official:12345"], ["qq_official:admin-1"])

    out = asyncio.run(_collect(bot._handle_revoke_admin(_Event(sender="admin-1"), "撤销管理员<@12345>")))

    assert any("已撤销" in m for m in out), out
    assert bot.config["admin_users"] == ["qq_official:admin-1"]


def test_grant_does_not_persist_super_as_plain_admin(tmp_path):
    """审计 S1：合并表不能写回 admin_users。"""
    # 超管只在 super_admins 里，普通表为空：授予后普通表只应新增被授者
    main, bot = _bot(tmp_path, [], ["qq_official:boss-9"])

    asyncio.run(_collect(bot._handle_grant_admin(_Event(sender="boss-9"), "授予管理员newbie")))

    assert bot.config["admin_users"] == ["qq_official:newbie"], bot.config["admin_users"]


def test_get_admins_excludes_supers(tmp_path):
    main, bot = _bot(tmp_path, ["qq_official:admin-1"], ["qq_official:boss-9"])

    async def run():
        got = await bot._web_config_get()
        return got if isinstance(got, dict) else json.loads(getattr(got, "body", b"{}"))

    data = asyncio.run(run())["data"]
    assert data["admin_users"] == ["qq_official:admin-1"]
    assert data["super_admins"] == ["qq_official:boss-9"]


def test_normalize_list_rejects_string_input(tmp_path):
    """审计 Y1：误传字符串不能被逐字符拆开。"""
    main, bot = _bot(tmp_path, [], [])
    assert bot._normalize_admin_list("qq_official:abc") == ["qq_official:abc"]
    assert bot._normalize_admin_list(None) == []
    assert bot._normalize_admin_list(5) == []

def test_revoke_super_warns_still_super(tmp_path):
    """撤销超管的普通条目后，文案必须说明他仍是超级管理员（否则文案与实效不符）。"""
    main, bot = _bot(tmp_path, ["qq_official:boss-9", "qq_official:admin-1"], ["qq_official:boss-9"])

    out = asyncio.run(_collect(bot._handle_revoke_admin(_Event(sender="boss-9"), "撤销管理员admin-1")))
    plain = "\n".join(out)
    assert "已撤销" in plain and "仍是超级管理员" not in plain, plain

    # 撤销自己（超管）的普通条目：仍保有超管身份，文案必须提示
    out2 = asyncio.run(_collect(bot._handle_revoke_admin(
        _Event(sender="boss-9"), "撤销管理员boss-9")))
    text2 = "\n".join(out2)
    assert ("不能撤销最后一个管理员" in text2) or ("仍是超级管理员" in text2), text2