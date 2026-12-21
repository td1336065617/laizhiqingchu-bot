"""AstrBot QQ 群表情包管理插件（StickerPlugin）。

指令（精确前缀触发，不匹配的消息完全忽略）：
- 批量添加合并转发{关键词}  先发送命令，90 秒内本人发送的合并转发自动批量入库（QQ 官方推送为摘要文本，自动解析其中的图片）
- 来只{关键词}        随机发送一张该关键词下的图片
- 列表{关键词}{页码}   仅管理员，分页查看（每页 10 张）
- 删图                仅管理员，回复图片按 MD5 自动定位删除；或 删图{关键词}{序号} 按序号删除
- 删除{关键词}        仅管理员，二次确认（60 秒）后删除整个关键词目录
- 统计              仅管理员，查看关键词数、图片总数、Top 3
- 表情包管理菜单      所有人，查看指令与权限说明
- 屏蔽{关键词}       仅管理员，屏蔽关键词（禁止添加）
- 屏蔽列表          仅管理员，查看屏蔽关键词列表
- 解除屏蔽{关键词}    仅管理员，解除关键词屏蔽

WebUI 后台：在 AstrBot 插件页面的“表情包管理”页中统一管理管理员、存储上限与备份恢复。

数据存储（AstrBot 插件数据目录 data/plugin_data/sticker_plugin/，宿主备份会一并收走）：
- plugin_data/sticker_plugin/stickers/index.json        关键词 -> 文件名列表索引
- plugin_data/sticker_plugin/stickers/{关键词}/{文件名}  图片文件
- plugin_data/sticker_plugin/sticker_backups/           WebUI 备份压缩包
- plugin_data/sticker_plugin/sticker_menu_cache/       菜单图片缓存
- plugin_data/sticker_plugin/config/sticker_plugin_config.json  插件自管理配置
"""

import asyncio
import errno
import hashlib
import json
import os
from urllib.parse import quote
import random
import re
import shutil
import threading
import time
import zipfile
from pathlib import Path
from typing import List, Optional, Tuple

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Image, Reply
from astrbot.api.star import Context, Star
from astrbot.api.web import (
    error_response,
    json_response,
    request,
    stream_response,
)

try:  # 同目录模块：包内导入时用相对导入，脚本/测试直跑时回落到绝对导入
    from . import sticker_store as _store_mod
except ImportError:  # pragma: no cover
    import sticker_store as _store_mod

from . import platform_compat
from .menu_renderer import StickerMenuRenderer

try:                      # AI 公共件（纯逻辑，四仓库各一份）
    from . import ai_common, ai_impl
except ImportError:       # 测试里以顶层模块导入
    import ai_common
    import ai_impl

# 与 metadata.yaml 的 name 保持一致；注册的 Web API 路由必须带插件名前缀
PLUGIN_NAME = "sticker_plugin"

# 与指令名重名的关键词一律不合法
RESERVED_KEYWORDS = {
    "添加",
    "批量添加合并转发",
    "来只",
    "列表",
    "删图",
    "删除",
    "统计",
    "表情包管理菜单",
    "屏蔽",
    "屏蔽列表",
    "解除屏蔽",
    "绑定",
    "解绑",
    "别名",
    "授予管理员",
    "撤销管理员",
    "管理员列表",
    "权重",
    "权重列表",
    "权重重置",
}
# 二次删除确认的有效期（秒）
# 平台占位 ID：官方适配器在取不到真实 id 时会塞这些值（不可当管理员）
ADMIN_ID_PLACEHOLDERS = {"", "all", "qq_official", "unknown_selfid"}
# 正文里的 @ 记号（官方通道 @他人不产生 At 组件，只留字面量）
AT_ID_RE = re.compile(r"<@!?([A-Za-z0-9_-]{6,})>")
CONFIRM_TTL = 60
# “先发添加指令、再发合并转发”模式的等待有效期（秒）
FORWARD_ADD_TTL = 90
# QQ 官方机器人“聊天记录（合并转发）”消息类型
QQ_FORWARD_MESSAGE_TYPE = 102
# 102 摘要文本中的附件行：URL 提取正则
FORWARD_URL_RE = re.compile(r"URL:\s*(https?://\S+)")
# 102 摘要文本中的附件行标记（[附件1] / [图片]）
FORWARD_SUMMARY_MARKERS = ("[附件", "[图片]")
# 合并转发元素中需要递归展开的嵌套键
FORWARD_NESTED_KEYS = ("msg_elements", "elements", "messages", "nodes", "records", "record")
# 列表分页大小
PAGE_SIZE = 10
# 默认存储上限（MB），可通过 _conf_schema.json 的 max_storage_mb 覆盖
DEFAULT_MAX_STORAGE_MB = 200
# 默认备份保留：份数上限与总量上限（MB）。pre-restore_* 永不参与自动清理
# 单图上限（MB）：线上 93% 的图 <1MB，10MB 只影响 3 个文件（0.13%）
DEFAULT_MAX_IMAGE_MB = 10
DEFAULT_BACKUP_KEEP = 2
DEFAULT_BACKUP_TOTAL_MB = 1024
# 允许保留的图片扩展名（convert_to_file_path 可能返回无后缀的临时文件）
ALLOWED_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}

#: AI 能力默认值（插件自管配置，读写都在 WebUI 页面）
AI_CONFIG_DEFAULTS: dict = {
    "sticker_ai_tools_enabled": True,
    "sticker_ai_read_enabled": True,      # 统计 / 列表
    "sticker_ai_send_enabled": True,      # 随机发表情包（会改变聊天风格，可关）
    "sticker_ai_throttle_limit": 3,       # 发送类节流：窗口内最多几次
    "sticker_ai_throttle_window": 60,
    "sticker_ai_send_dedup_window": 10,   # 同会话同关键词多少秒内不重复发图
}
AI_BOOL_KEYS = (
    "sticker_ai_tools_enabled",
    "sticker_ai_read_enabled",
    "sticker_ai_send_enabled",
)
AI_INT_BOUNDS: dict = {
    "sticker_ai_throttle_limit": (1, 60),
    "sticker_ai_throttle_window": (5, 3600),
    "sticker_ai_send_dedup_window": (0, 600),
}

MENU_TEXT = "\n".join(
    (
        "🎴 表情包管理菜单",
        "━━━━━━━━━━━━",
        "👥 所有人可用",
        "• 添加{关键词} ─ 回复图片批量入库",
        "• 批量添加合并转发{关键词} ─ 先发命令，90秒内本人发合并转发自动批量入库",
        "• 来只{关键词} ─ 随机发送一张该关键词的图片",
        "• 表情包管理菜单 ─ 显示本菜单",
        "━━━━━━━━━━━━",
        "🔑 仅管理员",
        "• 屏蔽{关键词} ─ 屏蔽关键词（禁止添加/发送/查看）",
        "• 屏蔽列表 ─ 查看屏蔽关键词",
        "• 解除屏蔽{关键词} ─ 解除屏蔽",
        "• 列表{关键词}{页码} ─ 分页查看（每页10张）",
        "• 删图 ─ 回复图片，按 MD5 自动定位并删除",
        "• 删图{关键词} ─ 仅在该关键词下按 MD5 删除",
        "• 删图{关键词}{序号} ─ 按序号删除单张",
        "• 删除{关键词} ─ 二次确认后删除整个关键词",
        "• 统计 ─ 关键词数 / 图片总数 / Top3",
        "• 绑定{关键词A}到{关键词B} ─ 两个关键词共用一个图池（图片并集，磁盘不动）",
        "• 解绑{关键词} ─ 从图池里摘掉它，其它成员照旧",
        "• 别名{关键词} ─ 查看图池成员（不填参数则看全部）",
        "• 授予管理员 ─ 仅超级管理员可用；@某人 后发本条，或 授予管理员{ID}",
        "• 撤销管理员 ─ 仅超级管理员可用；@某人 后发本条，或 撤销管理员{ID}",
        "• 管理员列表 ─ 查看管理员（🦸 超级 / 👤 普通，ID 已脱敏）",
        "• 权重{0~99} ─ 回复一张图，设置它出现的权重（0 = 永不发送）",
        "• 权重列表{关键词} ─ 查看非默认权重的图片",
        "• 权重重置{关键词} ─ 全部恢复默认权重 1",
        "━━━━━━━━━━━━",
        "⚙️ 备份/恢复/管理员设置：WebUI 表情包管理页",
        "🔗 开源：https://github.com/td1336065617/laizhiqingchu-bot",
    )
)


def _plugin_data_base() -> Path:
    """AstrBot 数据目录（get_astrbot_data_path），拿不到时回退 data。"""
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        return Path(get_astrbot_data_path())
    except Exception:
        return Path("data")


def _plugin_data_root() -> Path:
    """宿主约定的插件数据根：<数据目录>/plugin_data/<插件名>。

    与宿主 StarTools.get_data_dir() 同一口径（插件名取 metadata.name，即 PLUGIN_NAME）。
    宿主的数据备份/迁移按 plugin_data 整个目录收走，散在 data/ 根下的目录不受管。
    """
    return _plugin_data_base() / "plugin_data" / PLUGIN_NAME


def _resolve_data_dir() -> Path:
    """数据目录：<数据目录>/plugin_data/<插件名>/stickers（内部结构沿用原设计）。"""
    return _plugin_data_root() / "stickers"


def _resolve_config_path() -> Path:
    """插件自管理配置：<数据目录>/plugin_data/<插件名>/config/sticker_plugin_config.json。"""
    return _plugin_data_root() / "config" / "sticker_plugin_config.json"


def _legacy_storage_paths() -> list:
    """旧版（<= 1.12.x）散在 <数据目录>/ 根下的四处位置 → 新位置。"""
    base = _plugin_data_base()
    root = _plugin_data_root()
    return [
        (base / "stickers", root / "stickers"),
        (base / "sticker_backups", root / "sticker_backups"),
        (base / "sticker_menu_cache", root / "sticker_menu_cache"),
        (
            base / "config" / "sticker_plugin_config.json",
            root / "config" / "sticker_plugin_config.json",
        ),
    ]


def _move_path(src: Path, dst: Path) -> None:
    """把 src 挪到 dst；失败时不留下半个 dst，源保持原样（下次启动可重试）。

    同盘直接 os.rename（原子、瞬时）；跨盘先复制到目标目录下的临时名，
    复制完整后 os.replace 落位，最后删源。任一步失败都会清掉临时名、
    dst 不会出现——否则下次启动看到 dst.exists() 会走「已存在、跳过」分支，
    半满的目标将永久缺文件（审计 audit-datadir 一般 1）。
    """
    try:
        os.rename(src, dst)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    tmp = dst.with_name(f".{dst.name}.migrating.{os.getpid()}-{time.time_ns()}")
    try:
        if src.is_dir():
            shutil.copytree(src, tmp)
        else:
            tmp.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    except BaseException:
        if tmp.is_dir():
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            tmp.unlink(missing_ok=True)
        raise
    if src.is_dir():
        shutil.rmtree(src)
    else:
        src.unlink()


def _migrate_legacy_storage() -> None:
    """把旧位置的数据搬进 plugin_data/<插件名>/（幂等）。

    只搬「源在、目标不在」的项；目标已存在则不动源，只记 warning。
    搬迁走 _move_path：同盘 rename，跨盘「临时名 + os.replace」，
    中途失败不会留下目标目录（下次启动仍会重试）。
    """
    for src, dst in _legacy_storage_paths():
        try:
            if not src.exists():
                continue
            if dst.exists():
                logger.warning(
                    "旧数据仍在 %s，但新位置 %s 已存在：跳过迁移（旧数据未动）",
                    src,
                    dst,
                )
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            _move_path(src, dst)
            logger.info("数据已迁移：%s -> %s", src, dst)
        except Exception as exc:
            logger.error("迁移旧数据失败：%s -> %s：%s", src, dst, exc)


def _atomic_write_json(path: Path, payload) -> None:
    """原子写 JSON：同目录 tmp + fsync + os.replace。

    为什么不用 write_text：直接截断覆盖时，崩溃/磁盘满/并发写会把文件留成半截，
    索引也就跟着坏了。os.replace 在同一文件系统上是原子操作，读到的永远是
    完整的旧版本或完整的新版本。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    # tmp 名必须唯一：固定名会让两个写者共用一个临时文件，
    # 一个截断另一个的中间结果，rename 后就可能落地半截内容。
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{time.time_ns()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        # 失败时保留 tmp 供诊断，但绝不覆盖目标文件
        raise


class _PluginConfig(dict):
    """无 _conf_schema.json 时插件自管理的配置对象，读写 plugin_data/<插件名>/config 下的配置文件。"""

    def __init__(self, config_path: Path):
        super().__init__()
        self.config_path = config_path
        try:
            if config_path.is_file():
                with open(config_path, encoding="utf-8-sig") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    self.update(data)
        except Exception as exc:
            logger.error("加载插件配置失败: %s", exc)

    def save_config(self) -> None:
        try:
            _atomic_write_json(self.config_path, dict(self))
        except Exception as exc:
            logger.error("保存插件配置失败: %s", exc)
            raise


class StickerPlugin(Star):
    def __init__(self, context: Context, config: Optional[AstrBotConfig] = None):
        super().__init__(context)
        # 旧版数据在 data/ 根下（data/stickers 等）；先搬到 plugin_data/sticker_plugin/
        # 再解析路径，否则新位置读不到旧数据（幂等，搬过就跳过）。
        _migrate_legacy_storage()
        # 插件不再提供 _conf_schema.json（与内置插件一致，后台集中在 WebUI 页面）；
        # AstrBot 此时不会传入 config，插件自行读写配置文件。
        self.config = config if isinstance(config, dict) else _PluginConfig(
            _resolve_config_path()
        )
        self.data_dir = _resolve_data_dir()
        self.index_path = self.data_dir / "index.json"
        self.backup_root = self.data_dir.parent / "sticker_backups"
        self.blocked_path = self.data_dir / "blocked_keywords.json"
        self.menu_renderer = StickerMenuRenderer(
            cache_dir=self.data_dir.parent / "sticker_menu_cache"
        )
        # 索引结构：{"关键词": ["文件名1.png", ...]}
        self.index: dict = {}
        # 批量删除二次确认：{user_id: {"keyword": str, "time": float}}
        self.pending_delete: dict = {}
        # 屏蔽关键词集合
        self.blocked_keywords: set = set()
        # 等待合并转发的添加状态：{key: {"keyword": str, "time": float}}
        self.pending_forward_add: dict = {}
        # AI 工具：节流器 + 发送幂等记录（同会话同关键词窗口内不重复发图）
        self._ai_throttle = None
        self._ai_send_log: dict = {}
        self._store = None
        # 顺序要紧：先读 JSON（迁移源），再决定用 SQLite 还是继续纯 JSON
        self._load_index()
        self._migrate_admin_entries()
        # 别名组：{主词: [别名...]}（旁挂文件，不进 index.json）
        self.alias_path = self.data_dir / "keyword_groups.json"
        self.alias_groups: dict = {}
        self.alias_map: dict = {}
        self._load_groups()
        self._init_storage()
        self._load_blocked()
        self._check_storage()
        logger.info(
            "StickerPlugin 管理员列表: %s",
            [str(a) for a in (self.config.get("admin_users", []) or [])],
        )
        try:
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/backup",
                self._web_backup,
                ["GET"],
                "表情包数据备份（生成压缩包）",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/maintenance/backfill-md5",
                self._web_maintenance_backfill_md5,
                ["POST"],
                "把图片 MD5 回填进 SQLite（迁移后一次性）",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/maintenance/scan",
                self._web_maintenance_scan,
                ["GET"],
                "孤儿对账：磁盘与索引双向差异（只读）",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/maintenance/orphans",
                self._web_maintenance_orphans,
                ["POST"],
                "孤儿回收 / 还原 / 清空（action=scan/list/apply/restore/prune）",
            ),
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/maintenance/dedupe",
                self._web_maintenance_dedupe,
                ["POST"],
                "按内容去重（默认干跑，apply=true 才执行硬链接归并）",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/backup/progress",
                self._web_backup_progress,
                ["GET"],
                "备份进度（供页面轮询）",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/backup/export",
                self._web_export,
                ["GET"],
                "按关键词导出备份（小卷，便于下载）",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/backups",
                self._web_backups,
                ["GET"],
                "表情包备份列表",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/backup/download",
                self._web_download,
                ["GET"],
                "下载表情包备份压缩包",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/backup/download/progress",
                self._web_download_progress,
                ["GET"],
                "下载进度（服务器已发送字节，供页面轮询）",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/backup/delete",
                self._web_backup_delete,
                ["POST"],
                "删除表情包备份压缩包",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/restore",
                self._web_restore,
                ["POST"],
                "上传表情包备份压缩包并恢复",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/config",
                self._web_config_get,
                ["GET"],
                "获取插件后台配置（管理员列表/存储上限）",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/config",
                self._web_config_set,
                ["POST"],
                "保存插件后台配置（管理员列表/存储上限）",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/clear",
                self._web_clear,
                ["POST"],
                "清空全部表情包数据",
            )
        except Exception as exc:
            logger.error("StickerPlugin 注册 Web API 失败: %s", exc)

    # ------------------------------------------------------------------
    # 统一入口：精确前缀分发，未匹配的指令完全无视、不回复
    # ------------------------------------------------------------------
    @filter.platform_adapter_type(
        filter.PlatformAdapterType.QQOFFICIAL
        | filter.PlatformAdapterType.QQOFFICIAL_WEBHOOK
        | filter.PlatformAdapterType.AIOCQHTTP
    )
    @filter.event_message_type(
        filter.EventMessageType.GROUP_MESSAGE
        | filter.EventMessageType.PRIVATE_MESSAGE
    )
    async def on_message(self, event: AstrMessageEvent):
        message_str = (event.message_str or "").strip()
        # QQ 官方指令面板可能自动补上“/”；统一去掉一个前缀后再匹配。
        if message_str.startswith("/"):
            message_str = message_str[1:].lstrip()
        logger.info(
            "StickerPlugin 事件: platform=%s type=%s sender=%s group=%s self=%s msg=%r",
            event.get_platform_name(),
            event.get_message_type(),
            event.get_sender_id(),
            event.get_group_id(),
            event.get_self_id(),
            message_str,
        )
        chain_types = [
            type(c).__name__
            for c in (getattr(event.message_obj, "message", None) or [])
        ]
        logger.info("StickerPlugin 消息链: %s", chain_types)
        for comp in (getattr(event.message_obj, "message", None) or []):
            if isinstance(comp, Reply):
                reply_chain = getattr(comp, "chain", None) or []
                logger.info(
                    "StickerPlugin Reply: id=%s sender=%s chain=%s",
                    getattr(comp, "id", None),
                    getattr(comp, "sender_id", None),
                    [
                        f"{type(x).__name__}(file={getattr(x, 'file', None)},url={getattr(x, 'url', None)})"
                        for x in reply_chain
                    ],
                )
        raw = getattr(event.message_obj, "raw_message", None)
        if raw is not None:
            logger.info(
                "StickerPlugin 原始消息: type=%s ref=%s elements=%r",
                getattr(raw, "message_type", None),
                getattr(raw, "message_reference", None),
                getattr(raw, "msg_elements", None),
            )
        # 合并转发（message_type=102）到达时，若该群处于“等待合并转发”状态则批量添加
        if self._is_forward_event(event):
            async for result in self._process_forward_add(event):
                yield result
            return
        if not message_str:
            return

        # 平台会往正文注入 @ 记号（<@id> / [CQ:at,qq=]）。不剥掉的话，
        # 「<@!ID> 授予管理员」永远不命中前缀（P2 审计 7）。
        message_str = re.sub(
            r"^(?:<@!?[A-Za-z0-9_-]{6,}>\s*|\[CQ:at,qq=[^\]]+\]\s*)+",
            "",
            message_str,
        ).strip()
        if not message_str:
            return

        try:
            if message_str.startswith("批量添加合并转发"):
                async for result in self._handle_batch_add_forward(event, message_str):
                    yield result
            elif message_str.startswith("添加"):
                async for result in self._handle_add(event, message_str):
                    yield result
            elif message_str.startswith("来只"):
                async for result in self._handle_send(event, message_str):
                    yield result
            elif message_str.startswith("列表"):
                async for result in self._handle_list(event, message_str):
                    yield result
            elif message_str.startswith("删图"):
                async for result in self._handle_delete_one(event, message_str):
                    yield result
            elif message_str.startswith("删除"):
                async for result in self._handle_delete_all(event, message_str):
                    yield result
            elif message_str.startswith("统计"):
                async for result in self._handle_stats(event, message_str):
                    yield result
            elif message_str.startswith("表情包管理菜单"):
                async for result in self._handle_menu(event, message_str):
                    yield result
            elif message_str.startswith("授予管理员"):
                async for result in self._handle_grant_admin(event, message_str):
                    yield result
            elif message_str.startswith("撤销管理员"):
                async for result in self._handle_revoke_admin(event, message_str):
                    yield result
            elif message_str.startswith("权重列表"):
                async for result in self._handle_weight_list(event, message_str):
                    yield result
            elif message_str.startswith("权重重置"):
                async for result in self._handle_weight_reset(event, message_str):
                    yield result
            elif message_str.startswith("权重"):
                async for result in self._handle_weight(event, message_str):
                    yield result
            elif message_str.startswith("管理员列表"):
                async for result in self._handle_admin_list(event):
                    yield result
            elif message_str.startswith("绑定"):
                async for result in self._handle_bind(event, message_str):
                    yield result
            elif message_str.startswith("解绑"):
                async for result in self._handle_unbind(event, message_str):
                    yield result
            elif message_str.startswith("别名"):
                async for result in self._handle_alias_list(event, message_str):
                    yield result
            elif message_str.startswith("屏蔽列表"):
                async for result in self._handle_block_list(event, message_str):
                    yield result
            elif message_str.startswith("解除屏蔽"):
                async for result in self._handle_unblock(event, message_str):
                    yield result
            elif message_str.startswith("屏蔽"):
                async for result in self._handle_block(event, message_str):
                    yield result
            # 其余消息：完全忽略
        except Exception as exc:
            logger.error("StickerPlugin 处理消息异常: %s", exc, exc_info=True)
            yield event.plain_result("表情包插件处理出错，请查看日志")

    # ------------------------------------------------------------------
    # A. 添加（回复消息中包含图片才触发，否则完全无视）
    # ------------------------------------------------------------------
    async def _handle_add(self, event: AstrMessageEvent, message_str: str):
        raw_keyword = message_str[2:].strip()
        if not raw_keyword:
            yield event.plain_result("用法：添加{关键词}（请回复包含图片的消息）")
            return
        # 命中已有绑定就落到该图池的主词；未命中保留原文（添加本就能新建关键词）
        resolved, _how = self._resolve_keyword(raw_keyword)
        keyword = self._write_target(resolved) if resolved else raw_keyword
        if not self._is_valid_keyword(keyword):
            yield event.plain_result("关键词不合法（不能是 Windows 保留名，结尾也不能带点或空格）")
            return
        if keyword in self.blocked_keywords:
            yield event.plain_result(f"关键词 {keyword} 已被屏蔽，无法添加")
            return

        images = self._extract_reply_images(event)
        logger.info(
            "StickerPlugin 添加: 提取到引用图片 %s",
            None if images is None else len(images),
        )
        # 兜底：引用里没有图片（平台可能不下发引用内容）时，
        # 尝试使用当前消息自带的图片，例如“添加蓝色大肥鱼”+ 图片 同一条消息发送。
        if not images:
            message_chain = getattr(event.message_obj, "message", None) or []
            images = [c for c in message_chain if isinstance(c, Image)]
            if images:
                logger.info(
                    "StickerPlugin 添加: 引用无可用图片，改用当前消息中的 %s 张图片",
                    len(images),
                )
        if not images:
            images = self._extract_quoted_forward_images(event)
            if images:
                logger.info(
                    "StickerPlugin 添加: 从引用消息中解析出 %s 张合并转发图片",
                    len(images),
                )
        if not images:
            yield event.plain_result(
                "添加失败：未获取到图片。请回复包含图片的消息，"
                "或使用“批量添加合并转发{关键词}”后发送合并转发批量入库"
            )
            return

        added, skipped, failed, blocked = await self._add_images(keyword, images)
        if blocked:
            yield event.plain_result(f"添加失败：{blocked}")
            return
        if failed:
            yield event.plain_result(
                f"成功添加 {added} 张图片（跳过 {skipped} 张重复，{failed} 张下载失败）"
            )
        else:
            yield event.plain_result(f"成功添加 {added} 张图片（跳过 {skipped} 张重复）")

    async def _handle_batch_add_forward(
        self, event: AstrMessageEvent, message_str: str
    ):
        """批量添加合并转发：先发送命令，90 秒内本人发送的合并转发自动入库。"""
        raw_keyword = message_str[len("批量添加合并转发") :].strip()
        if not raw_keyword:
            yield event.plain_result("用法：批量添加合并转发{关键词}")
            return
        keyword, _how = self._resolve_keyword(raw_keyword)
        if not keyword:
            keyword = raw_keyword
        if not self._is_valid_keyword(keyword):
            yield event.plain_result("关键词不合法（不能是 Windows 保留名，结尾也不能带点或空格）")
            return
        if keyword in self.blocked_keywords:
            yield event.plain_result(f"关键词 {keyword} 已被屏蔽，无法添加")
            return

        key = self._forward_key(event)
        self.pending_forward_add[key] = {"keyword": keyword, "time": time.time()}
        yield event.plain_result(
            f"已准备批量添加关键词 {keyword}：请在 {FORWARD_ADD_TTL} 秒内"
            "发送合并转发，将自动提取其中的图片入库"
        )

    async def _add_images(
        self, keyword: str, images: List[Image]
    ) -> Tuple[int, int, int, Optional[str]]:
        """把图片批量写入关键词目录（MD5 去重）。

        返回 (新增, 跳过重复, 下载失败, 拒绝原因)。拒绝原因随返回值走，
        不用实例变量：实例变量在并发请求下会串味（审计 M2）。
        """
        reason = self._enforce_storage()
        if reason:
            # 拒绝写入：不建目录、不落盘、不动索引
            logger.warning("拒绝添加图片（%s）：%s", keyword, reason)
            return 0, 0, 0, reason

        folder = self.data_dir / keyword
        # 目录延后创建：整批都被拒时不该在磁盘上留下空目录（P3 审计 5）
        # 目录级 MD5 缓存：原来每次添加都要把整个关键词目录重算一遍（线上 637MB 约 2.5s）
        cached_md5 = self._folder_md5s(keyword)
        existing_md5 = set(cached_md5.values())

        added = 0
        skipped = 0
        failed = 0
        refused = 0
        for img in images:
            try:
                # 统一媒体处理：本地路径 / file:// / URL / base64 均会落地为本地文件
                tmp_path = Path(await img.convert_to_file_path())
            except Exception as exc:
                logger.error("图片本地化失败: %s", exc)
                failed += 1
                continue
            if not tmp_path.is_file():
                logger.warning("图片本地化后文件不存在: %s", tmp_path)
                failed += 1
                continue
            limit_mb = self._max_image_mb()
            if limit_mb:
                try:
                    size_mb = tmp_path.stat().st_size / 1048576
                except OSError:
                    size_mb = 0
                if size_mb > limit_mb:
                    refused += 1
                    logger.warning(
                        "跳过超大图片（%s）：%.1fMB > 上限 %dMB",
                        tmp_path.name,
                        size_mb,
                        limit_mb,
                    )
                    continue
            try:
                file_md5 = self._md5(tmp_path)
            except OSError as exc:
                logger.error("计算图片 MD5 失败: %s", exc)
                continue

            # MD5 去重：与同关键词下已有文件比对，重复则跳过并记录日志
            if file_md5 in existing_md5:
                skipped += 1
                logger.info("跳过重复图片（关键词=%s, MD5=%s）", keyword, file_md5)
                continue

            ext = tmp_path.suffix.lower()
            if ext not in ALLOWED_EXTS:
                ext = ".jpg"
            folder.mkdir(parents=True, exist_ok=True)
            filename = f"{int(time.time() * 1000)}_{random.randint(1000, 9999)}{ext}"
            target = folder / filename
            try:
                # 复制而非移动：临时文件由 AstrBot 事件生命周期管理，复制更安全
                shutil.copy2(tmp_path, target)
            except OSError as exc:
                logger.error("保存图片失败: %s", exc)
                continue
            existing_md5.add(file_md5)
            self._remember_md5(keyword, filename, file_md5)
            self.index.setdefault(keyword, []).append(filename)
            added += 1

        if refused:
            self.__dict__["_last_refused_count"] = refused
        if added or skipped or failed:
            self._save_index()
        else:
            logger.info("本批全部被拒，未改动索引（关键词=%s）", keyword)
        reason = None
        if refused and not added and not skipped:
            reason = f"全部 {refused} 张都超过单图上限（{self._max_image_mb()}MB），已跳过"
        return added, skipped, failed, reason

    # ------------------------------------------------------------------
    # B. 发送（来只{关键词}）
    # ------------------------------------------------------------------
    async def _handle_send(self, event: AstrMessageEvent, message_str: str):
        keyword = message_str[2:].strip()
        raw_keyword = keyword
        keyword, _how = self._resolve_keyword(raw_keyword)
        if not keyword:
            yield event.plain_result('关键词 ' + raw_keyword + ' 不存在')
            return
        if not keyword:
            yield event.plain_result("用法：来只{关键词}")
            return
        if not self._is_valid_keyword(keyword):
            yield event.plain_result("关键词不合法（不能是 Windows 保留名，结尾也不能带点或空格）")
            return
        if self._is_blocked(keyword):
            yield event.plain_result(f"关键词 {keyword} 已被屏蔽，无法发送")
            return

        # 图池：绑定过的关键词共用一个池子；按每张图的权重抽
        picked = self._pick_from_pool(keyword)
        if picked is None:
            yield event.plain_result(f"关键词 {keyword} 下还不存在图片")
            return
        member, filename = picked
        yield event.image_result(str((self.data_dir / member / filename).resolve()))

    # ------------------------------------------------------------------
    # C. 列表（仅管理员，分页）
    # ------------------------------------------------------------------
    async def _handle_list(self, event: AstrMessageEvent, message_str: str):
        if not self._is_admin(event):
            yield event.plain_result("此指令仅限管理员")
            return

        keyword, page = self._parse_list_command(message_str[2:].strip())
        if not keyword:
            yield event.plain_result("用法：列表{关键词}{页码}（页码可选）")
            return
        resolved, _how = self._resolve_keyword(keyword)
        keyword = resolved or keyword
        if not self._is_valid_keyword(keyword):
            yield event.plain_result("关键词不合法（不能是 Windows 保留名，结尾也不能带点或空格）")
            return
        if self._is_blocked(keyword):
            yield event.plain_result(f"关键词 {keyword} 已被屏蔽")
            return

        files = [
            name
            for member, name in self._pool_pairs(keyword)
            if (self.data_dir / member / name).is_file()
        ]
        if not files:
            yield event.plain_result("该关键词下没有图片")
            return

        result = ai_impl.list_lines(files, page, PAGE_SIZE)   # 与 AI 工具同源
        if not result.get("ok"):
            yield event.plain_result(result.get("reason") or "没有数据")
            return
        lines = list(result["lines"])
        yield event.plain_result("\n".join(lines))

    # ------------------------------------------------------------------
    # D. 精准删除（仅管理员）
    # ------------------------------------------------------------------
    async def _handle_delete_one(self, event: AstrMessageEvent, message_str: str):
        if not self._is_admin(event):
            yield event.plain_result("此指令仅限管理员")
            return

        # 优先走“回复图片按 MD5 删除”：回复/同消息包含图片时，图片即删除依据
        images = self._extract_reply_images(event)
        if not images:
            message_chain = getattr(event.message_obj, "message", None) or []
            images = [c for c in message_chain if isinstance(c, Image)]
        if images:
            async for result in self._delete_by_md5(event, message_str, images):
                yield result
            return

        rest = message_str[2:].strip()
        match = re.search(r"(\d+)\s*$", rest)
        if not match:
            yield event.plain_result("用法：删图（回复要删除的图片），或删图{关键词}{序号}")
            return
        # 先剥序号再解析词干：反过来会把「词+序号」整串当关键词，永远解析失败
        keyword_part = rest[: match.start()].strip()
        keyword, _how = self._resolve_keyword(keyword_part)
        if not keyword:
            keyword = keyword_part
        index = int(match.group(1))
        if not keyword:
            yield event.plain_result("用法：删图（回复要删除的图片），或删图{关键词}{序号}")
            return
        if not self._is_valid_keyword(keyword):
            yield event.plain_result("关键词不合法（不能是 Windows 保留名，结尾也不能带点或空格）")
            return

        # 序号必须与「列表」同一个并集顺序，否则会删掉列表上看不见的那张（审计 S1）
        for member in self._group_members(keyword):
            self._prune_missing(member)
        pairs = self._pool_pairs(keyword)
        if not pairs:
            yield event.plain_result(f"关键词 {keyword} 下不存在图片")
            return
        if index < 1 or index > len(pairs):
            yield event.plain_result(f"序号无效，该关键词下共 {len(pairs)} 张图片")
            return

        member, filename = pairs[index - 1]
        target = self.data_dir / member / filename
        try:
            if target.exists():
                target.unlink()
        except OSError as exc:
            logger.error("删除图片失败: %s", exc)
            yield event.plain_result(f"删除失败：{exc}")
            return

        files = [name for name in (self.index.get(member) or []) if name != filename]
        if files:
            self.index[member] = files
        else:
            self.index.pop(member, None)
            # 只有"这个关键词一张都不剩"时才收缩绑定关系（审计 M4）
            self._drop_alias_group(member)
        self._save_index()
        yield event.plain_result(f"已删除第 {index} 张图片：{filename}")

    async def _delete_by_md5(
        self,
        event: AstrMessageEvent,
        message_str: str,
        images: List[Image],
    ):
        """按回复图片的 MD5 删除匹配图片（仅管理员）。

        不带关键词时自动在所有关键词中定位；带关键词时仅在该关键词下删除。
        """
        keyword = message_str[2:].strip()
        raw_keyword = keyword
        if raw_keyword:
            # 只有显式带了关键词才解析：空参数是"全库按 MD5 删除"，不能当成未命中
            keyword, _how = self._resolve_keyword(raw_keyword)
            if not keyword:
                yield event.plain_result('关键词 ' + raw_keyword + ' 不存在')
                return
        else:
            keyword = ""
        if keyword and not self._is_valid_keyword(keyword):
            yield event.plain_result("关键词不合法（不能是 Windows 保留名，结尾也不能带点或空格）")
            return

        # 待扫描的关键词目录：限定关键词，或全部已索引关键词。
        # 两侧都必须过滤索引键：索引文件被手改/损坏时，键里可能带 ../ 把删除
        # 带到数据目录之外（审计 audit-delete 一般 2：1.12.1 修复后才可达）。
        def _safe_members(names):
            out = []
            for name in names:
                if not self._is_valid_keyword(name):
                    logger.warning("索引里有非法关键词，已跳过：%r", name)
                    continue
                folder = self.data_dir / name
                try:
                    # 解析真实路径后再确认没跑出 data_dir
                    if folder.resolve().parent != self.data_dir.resolve():
                        logger.warning("关键词目录越界，已跳过：%r", name)
                        continue
                except OSError:
                    continue
                if folder.is_dir():
                    out.append((name, folder))
            return out

        if keyword:
            folders = _safe_members(self._group_members(keyword))
        else:
            folders = _safe_members(list(self.index))
        if not folders:
            yield event.plain_result(
                f"关键词 {keyword} 下不存在图片"
                if keyword
                else "表情包库中还没有任何关键词"
            )
            return

        # 计算回复图片的 MD5（支持一次回复多张图片）
        target_md5s = set()
        failed = 0
        for img in images:
            try:
                tmp_path = Path(await img.convert_to_file_path())
            except Exception as exc:
                logger.error("图片本地化失败: %s", exc)
                failed += 1
                continue
            if not tmp_path.is_file():
                logger.warning("图片本地化后文件不存在: %s", tmp_path)
                failed += 1
                continue
            try:
                target_md5s.add(self._md5(tmp_path))
            except OSError as exc:
                logger.error("计算图片 MD5 失败: %s", exc)
                failed += 1

        if not target_md5s:
            yield event.plain_result("删除失败：未能获取回复图片的内容")
            return

        # 在各关键词目录中按 MD5 匹配（同 MD5 的多份文件会一并删除）
        deleted = 0
        failed_delete = 0
        deleted_by_keyword = {}
        for kw, folder in folders:
            matched = []
            for f in folder.iterdir():
                if not f.is_file():
                    continue
                try:
                    if self._md5(f) in target_md5s:
                        matched.append(f)
                except OSError:
                    continue
            if not matched:
                continue
            for f in matched:
                try:
                    f.unlink()
                    deleted += 1
                except OSError as exc:
                    logger.error("删除图片失败 %s: %s", f, exc)
                    failed_delete += 1
            self._prune_missing(kw)
            deleted_by_keyword[kw] = len(matched)

        if deleted == 0 and failed_delete == 0:
            yield event.plain_result(
                f"关键词 {keyword} 下没有与回复图片匹配的文件"
                if keyword
                else "该图未在表情包库中找到，未删除任何文件"
            )
            return

        if keyword:
            parts = [f"已按 MD5 删除 {deleted} 张图片（关键词 {keyword}）"]
        else:
            summary = "、".join(
                f"{kw} {n} 张" for kw, n in deleted_by_keyword.items()
            )
            parts = [f"已按 MD5 删除 {deleted} 张图片（{summary}）"]
        if failed_delete:
            parts.append(f"{failed_delete} 张删除失败")
        if failed:
            parts.append(f"{failed} 张回复图片未能读取")
        yield event.plain_result("；".join(parts))

    # ------------------------------------------------------------------
    # E. 批量删除（仅管理员，60 秒二次确认）
    # ------------------------------------------------------------------
    async def _handle_delete_all(self, event: AstrMessageEvent, message_str: str):
        if not self._is_admin(event):
            yield event.plain_result("此指令仅限管理员")
            return

        keyword = message_str[2:].strip()
        raw_keyword = keyword
        keyword, _how = self._resolve_keyword(raw_keyword)
        if not keyword:
            yield event.plain_result('关键词 ' + raw_keyword + ' 不存在')
            return
        if not keyword:
            yield event.plain_result("用法：删除{关键词}")
            return
        if not self._is_valid_keyword(keyword):
            yield event.plain_result("关键词不合法（不能是 Windows 保留名，结尾也不能带点或空格）")
            return

        sender_id = event.get_sender_id()
        now = time.time()
        pending = self.pending_delete.get(sender_id)

        if (
            pending
            and pending["keyword"] == keyword
            and now - pending["time"] <= CONFIRM_TTL
        ):
            self.pending_delete.pop(sender_id, None)
            folder = self.data_dir / keyword
            try:
                if folder.exists():
                    shutil.rmtree(folder)
            except OSError as exc:
                logger.error("删除关键词目录失败: %s", exc)
                yield event.plain_result(f"删除失败：{exc}")
                return
            self.index.pop(keyword, None)
            self._save_index()
            self._drop_alias_group(keyword)
            yield event.plain_result(f"已删除关键词 {keyword} 的全部图片")
            return

        # 有挂起请求但超时或关键词不匹配：忽略本次确认
        if pending:
            self.pending_delete.pop(sender_id, None)
            yield event.plain_result("确认超时或关键词不匹配，请重新发送")
            return

        self.pending_delete[sender_id] = {"keyword": keyword, "time": now}
        yield event.plain_result(f"请再次发送 `删除{keyword}` 确认（60秒内）")

    # ------------------------------------------------------------------
    # F. 统计（仅管理员）
    # ------------------------------------------------------------------
    async def _handle_stats(self, event: AstrMessageEvent, message_str: str):
        if not self._is_admin(event):
            yield event.plain_result("此指令仅限管理员")
            return

        if not self.index:
            yield event.plain_result("暂无任何表情包数据")
            return

        result = ai_impl.stats_lines(self.index, top=3)   # 与 AI 工具同源
        if not result.get("ok"):
            yield event.plain_result(result.get("reason") or "暂无数据")
            return
        lines = list(result["lines"])
        yield event.plain_result("\n".join(lines))

    # ------------------------------------------------------------------
    # 菜单（所有人）
    # ------------------------------------------------------------------
    async def _handle_menu(self, event: AstrMessageEvent, message_str: str):
        try:
            image_path = await asyncio.to_thread(
                self.menu_renderer.render,
                MENU_TEXT,
            )
        except Exception as exc:
            logger.error("表情包管理菜单转图片失败：%s", exc, exc_info=True)
            image_path = None
        if image_path is not None and image_path.is_file():
            yield event.image_result(str(image_path))
            return
        for piece in self.menu_renderer.text_chunks(MENU_TEXT):
            yield event.plain_result(piece)

    # ------------------------------------------------------------------
    # G. WebUI 备份 / 恢复（AstrBot 管理面板后台）
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # AI 能力：sticker_send（所有人；屏蔽校验 + 节流 + 10s 幂等窗口）
    #           sticker_stats / sticker_list（管理员只读）
    #   取数逻辑与「来只{}」「列表」「统计」指令同源（ai_impl），不写盘、不改索引。
    # ------------------------------------------------------------------
    def _ai_settings(self) -> dict:
        """读 AI 配置：缺键回落默认值，越界值回默认（页面侧还会再校验一次）。"""
        values: dict = {}
        for key, default in AI_CONFIG_DEFAULTS.items():
            values[key] = self.config.get(key, default)
        for key in AI_BOOL_KEYS:
            values[key] = ai_common.to_bool(values.get(key), default=AI_CONFIG_DEFAULTS[key])
        for key, (low, high) in AI_INT_BOUNDS.items():
            parsed = ai_common.parse_int(values.get(key), low, high)
            values[key] = parsed if parsed is not None else AI_CONFIG_DEFAULTS[key]
        return values

    def _apply_ai_payload(self, patch: dict) -> dict:
        """保存页面传来的 AI 配置：非法/越界一律报错，不静默改数。"""
        updated: dict = {}
        for key in AI_BOOL_KEYS:
            if key in patch:
                value = ai_common.to_bool(patch.get(key), default=AI_CONFIG_DEFAULTS[key])
                self.config[key] = value
                updated[key] = value
        for key, (low, high) in AI_INT_BOUNDS.items():
            if key in patch:
                value = ai_common.parse_int(patch.get(key), low, high)
                if value is None:
                    raise ValueError("%s 必须是 %d~%d 的整数" % (key, low, high))
                self.config[key] = value
                updated[key] = value
        return updated

    async def _ai_guard(self, event: AstrMessageEvent, tool: str, *, send: bool = False):
        """统一门禁：开关（读/发分开）+ 节流（按调用者）；被拒返回错误 JSON 文本。"""
        settings = self._ai_settings()
        if not settings["sticker_ai_tools_enabled"]:
            return ai_common.fail("disabled", "表情包的 AI 工具已在配置里关闭", hint="管理员可在插件页打开")
        if send and not settings["sticker_ai_send_enabled"]:
            return ai_common.fail("disabled", "AI 主动发表情包已关闭（只读工具仍可用）")
        if not send and not settings["sticker_ai_read_enabled"]:
            return ai_common.fail("disabled", "表情包的 AI 只读工具已在配置里关闭")
        limit = int(settings["sticker_ai_throttle_limit"])
        window = int(settings["sticker_ai_throttle_window"])
        throttle = getattr(self, "_ai_throttle", None)
        if throttle is None or (throttle.limit, throttle.window) != (limit, window):
            throttle = ai_common.ToolThrottle(limit=limit, window=window)
            self._ai_throttle = throttle
        sender = "-"
        try:
            sender = str(event.get_sender_id() or "-")
        except Exception:
            sender = "-"
        key = "%s:%s" % (str(getattr(event, "unified_msg_origin", "") or "unknown"), sender)
        wait = throttle.check(tool, key)
        if wait:
            return ai_common.fail("throttled", "发得太快了，请 %d 秒后再试" % wait, retry_after=wait)
        return None

    def _read_index_files(self, keyword: str) -> list:
        """只读取数：索引里的文件名 → 过滤掉文件已丢的条目（**不写盘**）。"""
        folder = self.data_dir / keyword
        files = (self.index or {}).get(keyword, []) or []
        return ai_impl.existing_files(files, lambda name: (folder / name).is_file())

    def _ai_recent_send(self, session: str, keyword: str, window: int) -> Optional[dict]:
        """同会话同关键词在窗口内的上次发送结果（GR-12 幂等）；无则 None。"""
        if window <= 0:
            return None
        entry = self._ai_send_log.get((session, keyword))
        if not entry:
            return None
        stamp, payload = entry
        if time.time() - float(stamp) > float(window):
            return None
        return dict(payload)

    def _ai_note_send(self, session: str, keyword: str, payload: dict) -> None:
        self._ai_send_log[(session, keyword)] = (time.time(), dict(payload))
        if len(self._ai_send_log) > 512:   # 长跑进程的简单上限
            for key in list(self._ai_send_log)[:256]:
                self._ai_send_log.pop(key, None)

    @filter.llm_tool(name="sticker_send")
    async def sticker_send(self, event: AstrMessageEvent, **kwargs) -> str:
        """随机发一张表情包（直接把图片发到当前会话）。

        何时使用：用户说"发个猫的表情包/来个乐子"时。
        何时别用：不确定关键词时先用 sticker_stats 看看有什么；短时间不要重复调用。

        Args:
            keyword(string): 必填，表情包关键词（如 猫、点赞）。
        """
        blocked = await self._ai_guard(event, "sticker_send", send=True)
        if blocked:
            return blocked
        keyword = ai_impl.keyword_or_empty((kwargs or {}).get("keyword"))
        resolved, _alias_how = self._resolve_keyword(keyword)
        keyword = resolved or keyword  # 未知关键词保留原值，交给下游给候选提示
        if not keyword:
            return ai_common.fail("invalid_argument", "缺少 keyword（表情包关键词）", field="keyword")
        if self._is_blocked(keyword):
            # 整池判断：屏蔽池内任一成员，AI 也不能通过其它成员绕过（审计 S3）
            return ai_common.fail("disabled", "该关键词不可用", keyword=keyword)
        if len(keyword) > ai_impl.KEYWORD_MAX_LEN:
            return ai_common.fail(
                "invalid_argument",
                "关键词过长（最多 %d 字）" % ai_impl.KEYWORD_MAX_LEN,
                field="keyword",
            )
        if not self._is_valid_keyword(keyword):
            return ai_common.fail("invalid_argument", "关键词不合法（保留名/结尾点号等）", field="keyword")
        files = [
            name
            for member, name in self._pool_pairs(keyword)
            if (self.data_dir / member / name).is_file()
        ] or self._read_index_files(keyword)
        if not files:
            hint = ai_impl.keyword_hint(self.index, keyword)
            return ai_common.fail(
                "not_found",
                "关键词「%s」下没有图片" % keyword,
                hint=("可用关键词：" + "、".join(hint)) if hint else "还没有任何表情包",
            )
        session = str(getattr(event, "unified_msg_origin", "") or "")
        window = int(self._ai_settings()["sticker_ai_send_dedup_window"])
        recent = self._ai_recent_send(session, keyword, window)
        if recent is not None:
            recent.update({"deduped": True, "note": "%d 秒内已经发过同关键词的表情包，没有重复发送" % window})
            return ai_common.ok(recent)
        # 与人类指令同源：图池并集 + 每张图的权重（0 = 永不发送）
        pairs, weights = self._pool_weights(keyword)
        if not pairs:
            return ai_common.fail("not_found", "没有挑到可用的图片")
        member, filename = random.choices(pairs, weights=weights, k=1)[0]
        path = (self.data_dir / member / filename).resolve()
        payload = {
            "keyword": keyword,
            "file": filename,
            "count": len(pairs),
            "deduped": False,
            "text": "已发送关键词「%s」下的 1 张表情包" % keyword,
        }
        # 先占位再发送：并发同会话同关键词只有一路真正发出去（GR-12）
        self._ai_note_send(session, keyword, payload)
        try:
            await event.send(MessageChain([Image.fromFileSystem(str(path))]))
        except Exception as exc:
            self._ai_send_log.pop((session, keyword), None)   # 失败回滚，允许重试
            logger.warning("AI 发表情包失败: %s", exc)
            return ai_common.fail("capability_unavailable", "表情包没能发出去（平台拒绝或文件不可读）")
        logger.info("AI 工具 sticker_send 命中（keyword=%s）", keyword)
        return ai_common.ok(payload)

    @filter.llm_tool(name="sticker_stats")
    async def sticker_stats(self, event: AstrMessageEvent, **kwargs) -> str:
        """查看表情包库统计：关键词数、图片总数、图片最多的前 3 个关键词（管理员）。

        何时使用：管理员问"表情包有多少/哪些关键词最多"。
        何时别用：要看具体文件名用 sticker_list。
        """
        blocked = await self._ai_guard(event, "sticker_stats")
        if blocked:
            return blocked
        if not self._is_admin(event):
            return ai_common.fail("permission_denied", "统计仅管理员可用")
        result = ai_impl.stats_lines(self.index, top=3)
        if not result.get("ok"):
            return ai_common.fail("not_found", result.get("reason") or "暂无数据")
        logger.info("AI 工具 sticker_stats 命中")
        return ai_common.ok(
            {
                "total_keywords": result["total_keywords"],
                "total_images": result["total_images"],
                "top": result["top"],
                "text": "\n".join(result["lines"]),
            }
        )

    @filter.llm_tool(name="sticker_list")
    async def sticker_list(self, event: AstrMessageEvent, **kwargs) -> str:
        """分页列出某个关键词下的表情包文件名（管理员，每页 10 张）。

        何时使用：管理员问"猫这个关键词里都有哪些图"。
        何时别用：只看数量用 sticker_stats。

        Args:
            keyword(string): 必填，表情包关键词。
            page(number): 可选，第几页，默认 1。
        """
        blocked = await self._ai_guard(event, "sticker_list")
        if blocked:
            return blocked
        if not self._is_admin(event):
            return ai_common.fail("permission_denied", "列表仅管理员可用")
        keyword = ai_impl.keyword_or_empty((kwargs or {}).get("keyword"))
        resolved, _alias_how = self._resolve_keyword(keyword)
        keyword = resolved or keyword  # 未知关键词保留原值，交给下游给候选提示
        if not keyword:
            return ai_common.fail("invalid_argument", "缺少 keyword（表情包关键词）", field="keyword")
        if self._is_blocked(keyword):
            return ai_common.fail("disabled", "该关键词不可用", field="keyword")   # 与 sticker_send 统一：整池判断报
        if len(keyword) > ai_impl.KEYWORD_MAX_LEN:
            return ai_common.fail(
                "invalid_argument",
                "关键词过长（最多 %d 字）" % ai_impl.KEYWORD_MAX_LEN,
                field="keyword",
            )
        if not self._is_valid_keyword(keyword):
            return ai_common.fail("invalid_argument", "关键词不合法（保留名/路径字符等）", field="keyword")
        raw_page = (kwargs or {}).get("page")
        if str(raw_page or "").strip():
            page = ai_common.parse_int(raw_page, 1, 1000)
            if page is None:
                return ai_common.fail("invalid_argument", "page 只能是正整数", field="page")
        else:
            page = 1
        files = self._read_index_files(keyword)
        result = ai_impl.list_lines(files, page, PAGE_SIZE)
        if not result.get("ok"):
            total_pages = int(result.get("total_pages") or 0)
            if total_pages and page > total_pages:
                return ai_common.fail(
                    "invalid_argument",
                    "页码超出范围：该关键词只有第 1~%d 页（每页 %d 张）" % (total_pages, ai_impl.PAGE_SIZE),
                    field="page",
                    hint="该关键词共 %d 张图；请用 page=1 重新查" % int(result.get("total") or 0),
                )
            hint = ai_impl.keyword_hint(self.index, keyword)
            return ai_common.fail(
                "not_found",
                result.get("reason") or "没有数据",
                hint=("可用关键词：" + "、".join(hint)) if hint else "",
            )
        logger.info("AI 工具 sticker_list 命中（keyword=%s, page=%s）", keyword, page)
        return ai_common.ok(
            {
                "keyword": keyword,
                "page": result["page"],
                "total_pages": result["total_pages"],
                "total": result["total"],
                "items": result["items"],
                "text": "\n".join(result["lines"]),
            }
        )
    async def _web_config_get(self):
        return json_response(
            {
                "status": "success",
                "data": {
                    "admin_users": self._stored_admins(),   # 仅普通管理员（超管单独列出）
                    "super_admins": self._super_admins(),
                    "max_storage_mb": self._max_storage_mb(),
                    "max_image_mb": self._max_image_mb(),
                    "backup_keep": self._backup_keep(),
                    "backup_total_mb": self._backup_total_mb(),
                    "storage": self._storage_usage(),
                    "ai": self._ai_settings(),
                },
            }
        )

    async def _web_config_set(self):
        payload = await request.json(default=None)
        if not isinstance(payload, dict):
            return error_response("请求体格式不正确")
        try:
            updated = self._apply_config_payload(payload)
        except ValueError as exc:
            return error_response(str(exc))
        return json_response({"status": "success", "data": updated})

    def _max_storage_mb(self) -> int:
        try:
            return int(
                self.config.get("max_storage_mb", DEFAULT_MAX_STORAGE_MB)
                or DEFAULT_MAX_STORAGE_MB
            )
        except (TypeError, ValueError):
            return DEFAULT_MAX_STORAGE_MB

    def _max_image_mb(self) -> int:
        try:
            value = int(self.config.get("max_image_mb", DEFAULT_MAX_IMAGE_MB))
        except (TypeError, ValueError):
            return DEFAULT_MAX_IMAGE_MB
        return value if 0 <= value <= 50 else DEFAULT_MAX_IMAGE_MB

    def _backup_keep(self) -> int:
        try:
            value = int(self.config.get("backup_keep", DEFAULT_BACKUP_KEEP))
        except (TypeError, ValueError):
            return DEFAULT_BACKUP_KEEP
        return value if 1 <= value <= 20 else DEFAULT_BACKUP_KEEP

    def _backup_total_mb(self) -> int:
        try:
            value = int(self.config.get("backup_total_mb", DEFAULT_BACKUP_TOTAL_MB))
        except (TypeError, ValueError):
            return DEFAULT_BACKUP_TOTAL_MB
        return value if 100 <= value <= 20000 else DEFAULT_BACKUP_TOTAL_MB

    def _storage_usage(self) -> dict:
        """全仓唯一的用量口径：贴纸库 + 备份目录分开统计。

        贴纸库按 (st_dev, st_ino) 去重——P3 的硬链接归并会让同一份内容出现多个目录项，
        按文件累加会把用量算高。备份目录是 data_dir 的兄弟目录（见 __init__），
        原来用 rglob(data_dir) 统计永远漏掉它，导致 955MB 备份不参与上限判断。
        """
        limit_mb = self._max_storage_mb()
        seen = set()
        used = 0
        files = 0
        if self.data_dir.exists():
            for path in self.data_dir.rglob("*"):
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if not path.is_file():
                    continue
                key = (stat.st_dev, stat.st_ino)
                if key in seen:
                    continue
                seen.add(key)
                used += stat.st_size
                files += 1

        backup_bytes = 0
        backup_count = 0
        try:
            for path in self.backup_root.glob("*.zip"):
                try:
                    size = path.stat().st_size
                except OSError:
                    continue
                backup_bytes += size
                backup_count += 1
        except OSError:
            pass

        return {
            "used_mb": round(used / 1048576, 1),
            "limit_mb": limit_mb,
            "files": files,
            "backup_mb": round(backup_bytes / 1048576, 1),
            "backup_count": backup_count,
        }

    def _enforce_storage(self) -> Optional[str]:
        """超上限时返回可直接回给用户的文案，否则 None。

        以前只在启动时 warning 一次，运行中涨到多少都不管；线上 636MB/2010MB 从未触发。
        现在每次新增前都判，超了就拒绝写入（不落盘、不动索引）。
        """
        usage = self._storage_usage()
        if usage["used_mb"] > usage["limit_mb"]:
            return (
                f"存储已满（当前 {usage['used_mb']}MB / 上限 {usage['limit_mb']}MB，"
                f"共 {usage['files']} 张）：请先删除部分关键词，或调高上限后重试"
            )
        return None

    def _apply_config_payload(self, payload: dict) -> dict:
        """校验并保存后台配置，返回实际更新的字段。"""
        # 先整体校验到临时表，全部通过再落内存：避免"admin 已改、ai 报错"的半状态
        snapshot = dict(self.config)
        updated: dict = {}

        try:
            return self._apply_config_payload_inner(payload, updated)
        except Exception:
            self.config.clear()
            self.config.update(snapshot)   # 回滚内存，磁盘本来就没写
            raise

    def _apply_config_payload_inner(self, payload: dict, updated: dict) -> dict:
        if "super_admins" in payload:
            supers = payload["super_admins"]
            if not isinstance(supers, list):
                raise ValueError("super_admins 必须是列表")
            self.config["super_admins"] = self._normalize_admin_list(supers)
            updated["super_admins"] = self.config["super_admins"]
        if "admin_users" in payload:
            admins = payload["admin_users"]
            if not isinstance(admins, list):
                raise ValueError("admin_users 必须是列表")
            normalized = self._normalize_admin_list(admins)
            self.config["admin_users"] = normalized
            updated["admin_users"] = normalized
        if "max_storage_mb" in payload:
            try:
                limit = int(payload["max_storage_mb"])
            except (TypeError, ValueError):
                raise ValueError("max_storage_mb 必须是整数")
            if limit <= 0:
                raise ValueError("max_storage_mb 必须大于 0")
            self.config["max_storage_mb"] = limit
            updated["max_storage_mb"] = limit
        if "max_image_mb" in payload:
            try:
                max_image = int(payload["max_image_mb"])
            except (TypeError, ValueError):
                raise ValueError("max_image_mb 必须是整数")
            if not 0 <= max_image <= 50:
                raise ValueError("max_image_mb 必须在 0~50 之间（0 表示不限制）")
            self.config["max_image_mb"] = max_image
            updated["max_image_mb"] = max_image
        if "backup_keep" in payload:
            try:
                keep = int(payload["backup_keep"])
            except (TypeError, ValueError):
                raise ValueError("backup_keep 必须是整数")
            if not 1 <= keep <= 20:
                raise ValueError("backup_keep 必须在 1~20 之间")
            self.config["backup_keep"] = keep
            updated["backup_keep"] = keep
        if "backup_total_mb" in payload:
            try:
                total_mb = int(payload["backup_total_mb"])
            except (TypeError, ValueError):
                raise ValueError("backup_total_mb 必须是整数")
            if not 100 <= total_mb <= 20000:
                raise ValueError("backup_total_mb 必须在 100~20000 之间")
            self.config["backup_total_mb"] = total_mb
            updated["backup_total_mb"] = total_mb
        ai_patch = payload.get("ai")
        if isinstance(ai_patch, dict):
            updated["ai"] = self._apply_ai_payload(ai_patch)
        try:
            self.config.save_config()
        except Exception as exc:
            logger.error("保存插件配置失败: %s", exc)
            raise ValueError(f"保存配置失败：{exc}") from exc
        return updated

    def _backup_progress_init(self) -> dict:
        """初始化一次备份的进度对象（同一次备份里被原地更新）。"""
        total_files = sum(len(names) for names in self.index.values())
        return {
            "state": "running",
            "percent": 0,
            "done_files": 0,
            "total_files": total_files,
            "done_bytes": 0,
            "filename": None,
            "error": None,
            "started_at": time.time(),
        }

    def _run_backup_thread(self, progress: dict) -> None:
        """在线程里跑备份，并把结果写回 progress（异常必须落进 state，不能静默）。"""
        try:
            info = self._backup_to_zip(progress=progress)
            progress.update(
                {
                    "state": "done",
                    "percent": 100,
                    "filename": info["filename"],
                    "size": info["size"],
                    "pruned": info.get("pruned", []),
                }
            )
            logger.info(
                "备份完成：%s（%.1fMB，%d 张，清理旧包 %d 份）",
                info["filename"],
                info["size"] / 1048576,
                info["images"],
                len(info.get("pruned", [])),
            )
        except Exception as exc:
            logger.error("备份失败: %s", exc, exc_info=True)
            progress.update({"state": "failed", "error": str(exc)})

    def _on_backup_task_done(self, task) -> None:
        """后台任务收尾：异常必须落到 state，否则前端会永远停在"备份中"。"""
        state = self.__dict__.get("_backup_state") or {}
        try:
            exc = None if task.cancelled() else task.exception()
        except Exception:  # pragma: no cover - 取异常本身失败
            exc = None
        if state.get("state") == "running" and (task.cancelled() or exc is not None):
            state.update(
                {
                    "state": "failed",
                    "error": "任务被取消" if task.cancelled() else str(exc),
                }
            )
            logger.error("备份任务异常结束: %s", state.get("error"))

    async def _web_backup(self):
        """受理备份请求：后台线程执行，立刻返回，避免把事件循环卡住。

        原实现直接在 handler 里同步压缩（线上 637MB 约 15s），这期间整个机器人不响应，
        前端也拿不到任何进度。
        """
        state = self.__dict__.get("_backup_state") or {}
        if state.get("state") == "running":
            return json_response(
                {
                    "status": "running",
                    "message": (
                        f"备份中 {state.get('percent', 0)}%"
                        f"（{state.get('done_files', 0)}/{state.get('total_files', 0)} 个文件）"
                    ),
                    "data": state,
                }
            )

        progress = self._backup_progress_init()
        self._backup_state = progress
        task = asyncio.create_task(asyncio.to_thread(self._run_backup_thread, progress))
        # 必须持引用：不持引用时 task 可能被 GC，异常也会丢
        self._backup_task = task
        task.add_done_callback(self._on_backup_task_done)
        return json_response(
            {
                "status": "accepted",
                "message": (
                    f"备份已开始（{progress['total_files']} 个文件），"
                    "可在备份列表查看进度"
                ),
                "data": progress,
            }
        )

    async def _web_backups(self):
        items = []
        try:
            for p in sorted(
                self.backup_root.glob("sticker_backup_*.zip"), reverse=True
            ):
                st = p.stat()
                items.append(
                    {
                        "filename": p.name,
                        "size": st.st_size,
                        "created": time.strftime(
                            "%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)
                        ),
                    }
                )
        except OSError as exc:
            logger.error("读取备份列表失败: %s", exc)
            return error_response(f"读取备份列表失败：{exc}")
        return json_response({"status": "success", "data": {"backups": items}})

    async def _web_maintenance_backfill_md5(self):
        try:
            report = await asyncio.to_thread(self._backfill_md5)
        except Exception as exc:
            logger.error("MD5 回填失败: %s", exc, exc_info=True)
            return error_response(f"回填失败：{exc}")
        return json_response({"status": "success", "data": report})

    async def _web_maintenance_scan(self):
        try:
            report = await asyncio.to_thread(self._scan_orphans)
        except Exception as exc:
            logger.error("孤儿扫描失败: %s", exc, exc_info=True)
            return error_response(f"扫描失败：{exc}")
        return json_response({"status": "success", "data": report})

    async def _web_maintenance_orphans(self):
        payload = await self._request_payload()
        action = str((payload or {}).get("action") or "scan")
        if action == "scan":
            return json_response({"status": "success", "data": self._scan_orphans()})
        if action == "list":
            return json_response({"status": "success", "data": self._list_quarantine()})

        try:
            if action == "apply":
                if str((payload or {}).get("confirm") or "") != "orphans":
                    return error_response("回收孤儿需要二次确认（confirm=orphans）")
                dry = (payload or {}).get("dry_run") is not False
                data = await self._run_exclusive(self._quarantine_orphans, dry, "")
                return json_response({"status": "success", "data": data})
            if action == "restore":
                batch = str((payload or {}).get("batch") or "")
                if not batch:
                    return error_response("缺少 batch")
                data = await self._run_exclusive(self._restore_quarantine, batch)
                return json_response({"status": "success", "data": data})
            if action == "lnk":
                # 去重中断留下的 *.lnk 是临时文件，可安全清理
                if str((payload or {}).get("confirm") or "") != "lnk":
                    return error_response("清理 .lnk 残留需要二次确认（confirm=lnk）")
                removed = 0
                for entry in self.data_dir.iterdir():
                    if not entry.is_dir() or entry.name == self.QUARANTINE_DIR:
                        continue
                    for f in entry.iterdir():
                        if f.is_file() and not f.is_symlink() and f.name.endswith(".lnk"):
                            try:
                                f.unlink()
                                removed += 1
                            except OSError as exc:
                                logger.warning("清理 .lnk 失败（%s）: %s", f, exc)
                return json_response({"status": "success", "data": {"removed": removed}})
            if action == "prune":
                if str((payload or {}).get("confirm") or "") != "prune":
                    return error_response("删除隔离区不可恢复，需要二次确认（confirm=prune）")
                batch = str((payload or {}).get("batch") or "")
                data = await self._run_exclusive(self._prune_quarantine, batch)
                return json_response({"status": "success", "data": data})
        except ValueError as exc:
            return error_response(str(exc))
        except Exception as exc:
            logger.error("孤儿维护失败: %s", exc, exc_info=True)
            return error_response(f"操作失败：{exc}")
        return error_response("未知 action")

    async def _web_maintenance_dedupe(self):
        payload = await request.json(default=None)
        want_apply = isinstance(payload, dict) and payload.get("apply") is True
        if want_apply and str((payload or {}).get("confirm") or "") != "dedupe":
            # 改盘操作必须显式二次确认：防止一次误调用就动 inode
            return error_response("去重需要二次确认（confirm=dedupe）")
        dry_run = not want_apply
        try:
            report = await self._run_exclusive(self._dedupe_by_hardlink, dry_run)
        except Exception as exc:
            logger.error("去重失败: %s", exc, exc_info=True)
            return error_response(f"去重失败：{exc}")
        return json_response({"status": "success", "data": report})

    async def _web_backup_progress(self):
        state = self.__dict__.get("_backup_state") or {"state": "idle", "percent": 0}
        return json_response({"status": "success", "data": state})

    async def _web_export(self):
        """按关键词导出：产物是标准备份包，单卷小、下载不易中断。

        为什么加这个：完整备份线上已 600MB 级，而前端下载走的是"整包读进浏览器内存"
        的通道（框架行为，插件改不了），所以把"可下载单元"做小是当前唯一稳妥的解。
        """
        keyword = (request.query.get("keyword") or "").strip()
        if not keyword:
            return error_response("缺少关键词")
        if keyword not in self.index:
            return error_response(f"关键词 {keyword} 不存在")
        state = self.__dict__.get("_backup_state") or {}
        if state.get("state") == "running":
            return error_response("备份进行中，请稍后再导出")
        try:
            # 走线程：导出可能上百 MB，在协程里同步压缩会堵住事件循环（审计 M1）
            info = await asyncio.to_thread(
                self._backup_to_zip, "export", None, keyword
            )
        except Exception as exc:
            logger.error("导出关键词失败: %s", exc, exc_info=True)
            return error_response(f"导出失败：{exc}")
        return json_response(
            {
                "status": "success",
                "message": (
                    f"已导出 {keyword}：{info['images']} 张 / "
                    f"{info['size'] / 1048576:.1f}MB（{info['filename']}）"
                ),
                "data": info,
            }
        )

    async def _web_download(self):
        name = request.query.get("name", "")
        if not name:
            return error_response("缺少备份文件名")
        # 防止路径穿越：只允许 sticker_backups 目录内、名为原文件名的 zip
        target = (self.backup_root / Path(name).name).resolve()
        if (
            target.parent != self.backup_root.resolve()
            or not target.is_file()
            or target.suffix != ".zip"
        ):
            return error_response("备份文件不存在")
        # 前端拿不到浏览器原生下载进度（框架用 axios blob 通道），所以这里自己记账：
        # 边发字节边更新 state，页面轮询 /backup/download/progress 画进度条。
        size = target.stat().st_size
        state = {
            "filename": target.name,
            "total": size,
            "sent": 0,
            "percent": 0,
            "state": "downloading",
            "started_at": time.time(),
        }
        states = self.__dict__.get("_download_states") or {}
        states[target.name] = state
        self._download_states = states
        self._download_state = state

        quoted = quote(target.name)
        return stream_response(
            self._iter_backup_chunks(target, state),
            content_type="application/zip",
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{quoted}",
                "Content-Length": str(size),
                "Accept-Ranges": "none",
            },
        )

    async def _iter_backup_chunks(self, target: Path, state: dict):
        """按 1MB 分块吐出备份文件，并把已发送字节记进 state。"""
        size = state.get("total") or 0
        sent = 0
        last_flush = 0.0
        try:
            with open(target, "rb") as handle:
                while True:
                    chunk = handle.read(1 << 20)
                    if not chunk:
                        break
                    sent += len(chunk)
                    now = time.time()
                    if now - last_flush >= 0.2 or sent >= size:
                        state.update(
                            {
                                "sent": sent,
                                "percent": int(sent * 100 / size) if size else 100,
                            }
                        )
                        last_flush = now
                    yield chunk
            state.update({"sent": sent, "percent": 100, "state": "done"})
        except (GeneratorExit, asyncio.CancelledError) as exc:
            # 客户端断开：GeneratorExit/CancelledError 不是 Exception 子类，必须单独捕
            state.update({"state": "aborted", "error": type(exc).__name__})
            logger.info("下载中断（%s）：%s", target.name, type(exc).__name__)
            raise
        except Exception as exc:
            state.update({"state": "aborted", "error": str(exc)})
            logger.info("下载失败（%s）：%s", target.name, exc)
        finally:
            if state.get("state") == "downloading":
                state.update({"state": "aborted", "error": "closed"})
            state["finished_at"] = time.time()

    async def _web_download_progress(self):
        try:
            query = request.query or {}
        except Exception:      # 非 handler 上下文（测试/内部调用）没有 request
            query = {}
        name = query.get("name", "") if hasattr(query, "get") else ""
        states = self.__dict__.get("_download_states") or {}
        state = states.get(Path(name).name) if name else self.__dict__.get("_download_state")
        if not state:
            state = {"state": "idle", "percent": 0}
        return json_response({"status": "success", "data": state})

    async def _web_backup_delete(self):
        """删除备份列表中的指定压缩包（仅删除备份文件，不影响现有表情包数据）。"""
        payload = await request.json(default=None)
        if not isinstance(payload, dict):
            return error_response("请求体格式不正确")
        name = str(payload.get("name") or "").strip()
        if not name:
            return error_response("缺少备份文件名")
        # 与下载一致：只允许 sticker_backups 目录内、名为原文件名的 zip
        target = (self.backup_root / Path(name).name).resolve()
        if (
            target.parent != self.backup_root.resolve()
            or not target.is_file()
            or target.suffix != ".zip"
        ):
            return error_response("备份文件不存在")
        try:
            target.unlink()
        except OSError as exc:
            logger.error("删除备份文件失败: %s", exc)
            return error_response(f"删除失败：{exc}")
        logger.info("StickerPlugin 已删除备份文件: %s", target.name)
        return json_response(
            {
                "status": "success",
                "data": {
                    "filename": target.name,
                    "message": f"已删除备份文件 {target.name}",
                },
            }
        )

    async def _web_restore_prepare(self):
        """恢复前的一次性确认（页面在用户点击后调用）。"""
        try:
            who = str(getattr(request, "username", "") or "")
        except Exception:
            who = ""
        if not who:
            return error_response("无法识别当前登录用户")
        states = self.__dict__.get("_restore_ready") or {}
        states[who] = time.time()
        self._restore_ready = states
        return json_response({"status": "success", "data": {"expires_in": 120}})

    async def _request_payload(self):
        """取 JSON 体：真实框架是 async，测试桩可能是同步函数。"""
        try:
            payload = request.json(default=None)
        except TypeError:
            try:
                payload = request.json()
            except Exception:
                return None
        except Exception:
            return None
        if asyncio.iscoroutine(payload):
            payload = await payload
        return payload if isinstance(payload, dict) else None

    async def _web_restore(self):
        # 上传是 multipart，带不了 JSON 令牌：要求同一 dashboard 用户先调用
        # restore/prepare（页面在点击确认后立刻调），120 秒内有效且一次性。
        who = str(getattr(request, "username", "") or "")
        ready = (self.__dict__.get("_restore_ready") or {}).get(who, 0)
        if not who or time.time() - ready > 120:
            return error_response("恢复未被确认：请先在管理页点击「上传并恢复」完成确认")
        self._restore_ready.pop(who, None)
        files = await request.files()
        upload = files.get("file")
        if upload is None:
            return error_response("请上传备份压缩包")
        tmp_path = (
            self.backup_root.parent
            / f"restore_upload_{int(time.time() * 1000)}_{random.randint(1000, 9999)}.zip"
        )
        try:
            await upload.save(tmp_path)
            # 恢复是不可逆操作：先留一份快照，快照失败就中止（宁可不恢复）
            try:
                pre = await asyncio.to_thread(self._backup_to_zip, "pre-restore")
                logger.info(
                    "恢复前已自动备份：%s（%.1fMB）",
                    pre["filename"],
                    pre["size"] / 1048576,
                )
            except Exception as exc:
                logger.error("恢复前备份失败，已中止恢复: %s", exc, exc_info=True)
                return error_response(f"恢复已中止：恢复前备份失败（{exc}）")
            stats = await asyncio.to_thread(self._restore_from_zip, tmp_path)
        except Exception as exc:
            logger.error("恢复备份失败: %s", exc, exc_info=True)
            return error_response(f"恢复失败：{exc}")
        finally:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
        return json_response({"status": "success", "data": stats})

    async def _web_clear(self):
        """清空全部表情包数据（删除所有关键词目录与索引，不影响管理员/屏蔽列表）。"""
        payload = await self._request_payload()
        # 注意：必须是"没给令牌就拒绝"，不能只在给了字典时校验——
        # 页面空 body 发 A.apiPost('clear') 时 payload 是 None，旧写法直接放行（审计 S-A）
        if not isinstance(payload, dict) or str(payload.get("confirm") or "") != "clear":
            return error_response("清空不可恢复，需要二次确认（confirm=clear）")
        try:
            cleared_keywords = len(self.index)
            cleared_images = sum(
                len(names)
                for names in self.index.values()
                if isinstance(names, list)
            )

            def _wipe() -> None:
                for child in list(self.data_dir.iterdir()):
                    # 隔离区是"只隔离不删除"的保留副本，清空图库不能顺手销毁它
                    if child.is_dir() and child.name != self.QUARANTINE_DIR:
                        shutil.rmtree(child)

            await asyncio.to_thread(_wipe)
            self.index.clear()
            self.pending_delete.clear()
            # 清空图库后绑定关系没有意义，留着会变成幽灵组（审计 ⑧）
            self.alias_groups = {}
            self._refresh_alias_map()
            try:
                self._save_groups()
            except OSError as exc:
                logger.warning("清空绑定表失败: %s", exc)
            self._save_index()
        except Exception as exc:
            logger.error("清空表情包失败: %s", exc, exc_info=True)
            return error_response(f"清空失败：{exc}")
        return json_response(
            {
                "status": "success",
                "data": {
                    "cleared_keywords": cleared_keywords,
                    "cleared_images": cleared_images,
                    "message": (
                        f"已清空 {cleared_keywords} 个关键词、"
                        f"{cleared_images} 张图片"
                    ),
                },
            }
        )

    def _backup_to_zip(
        self,
        prefix: str = "sticker_backup",
        progress: Optional[dict] = None,
        only_keyword: Optional[str] = None,
    ) -> dict:
        """把当前全部表情包数据打包为 zip（含 manifest 校验清单）。

        prefix 用于区分自动备份（sticker_backup_*）与恢复前快照（pre-restore_*）。
        用 ZIP_STORED：图片本身已压缩，实测压缩比 0.96，DEFLATE 只烧 CPU（637MB 约 15s → 约 1.3s）。
        """
        self.backup_root.mkdir(parents=True, exist_ok=True)
        filename = (
            f"{prefix}_{time.strftime('%Y%m%d_%H%M%S')}_{random.randint(1000, 9999)}.zip"
        )
        target = self.backup_root / filename
        # 立刻快照索引：备份期间有新图入库时，直接遍历活字典会抛
        # RuntimeError: dictionary changed size during iteration（审计 S1）。
        if only_keyword and only_keyword in self.index:
            payload_index = {only_keyword: list(self.index[only_keyword])}
        else:
            payload_index = {k: list(v) for k, v in self.index.items()}
        # 先写 .part，成功后原子改名：中途失败不会留下能被列表/下载/用量统计
        # 当有效包的半截 zip（审计 S3）。
        part = target.with_suffix(target.suffix + ".part")
        try:
            info = self._write_backup_zip(part, payload_index, progress, only_keyword)
            os.replace(part, target)
        except BaseException:
            try:
                if part.exists():
                    part.unlink()
            except OSError:
                pass
            raise
        info["filename"] = filename
        info["size"] = target.stat().st_size
        info["pruned"] = self._prune_backups(keep_name=filename)
        return info

    def _write_backup_zip(
        self,
        target: Path,
        payload_index: dict,
        progress: Optional[dict],
        only_keyword: Optional[str],
    ) -> dict:
        """把 payload_index 写进 target（调用方负责 .part + 原子改名）。"""
        files_meta = []
        with zipfile.ZipFile(target, "w", zipfile.ZIP_STORED) as zf:
            zf.writestr(
                "index.json",
                json.dumps(payload_index, ensure_ascii=False, indent=2),
            )
            zf.writestr(
                "blocked_keywords.json",
                json.dumps(sorted(self.blocked_keywords), ensure_ascii=False, indent=2),
            )
            # 别名表：只导单个关键词时也带上它的组，恢复后别名不丢
            groups = self.__dict__.get("alias_groups") or {}
            if only_keyword:
                # 用一个池成员导出时，包内应带上它所在的整个组（审计 ⑩）
                group_name = (getattr(self, "alias_map", None) or {}).get(only_keyword) or only_keyword
                groups = (
                    {group_name: groups[group_name]} if group_name in groups else {}
                )
            # 权重（存在 SQLite 里，导出成 JSON 才能跟包走）
            store = self.__dict__.get("_store")
            weights_export = {}
            if store is not None:
                try:
                    weights_export = store.export_weights()
                except Exception as exc:
                    logger.warning("导出权重失败: %s", exc)
            zf.writestr(
                "weights.json",
                json.dumps({"version": 1, "weights": weights_export}, ensure_ascii=False, indent=2),
            )
            zf.writestr(
                "aliases.json",
                json.dumps(
                    {
                        "version": 3,
                        "groups": {
                            primary: list(members)
                            for primary, members in groups.items()
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
            )
            done_since_flush = 0
            last_flush = time.time()
            for keyword, names in payload_index.items():
                folder = self.data_dir / keyword
                for fname in names:
                    fpath = folder / fname
                    if not fpath.is_file():
                        continue
                    arc = f"{keyword}/{fname}"
                    zf.write(fpath, arc)
                    files_meta.append({"path": arc, "md5": self._md5(fpath)})
                    if progress is not None:
                        done_since_flush += 1
                        progress["done_files"] = len(files_meta)
                        try:
                            progress["done_bytes"] = progress.get("done_bytes", 0) + fpath.stat().st_size
                        except OSError:
                            pass
                        total = progress.get("total_files") or 0
                        if total:
                            progress["percent"] = int(len(files_meta) * 100 / total)
                        now = time.time()
                        if done_since_flush >= 50 or now - last_flush >= 0.5:
                            done_since_flush = 0
                            last_flush = now
            zf.writestr(
                "manifest.json",
                json.dumps(
                    {
                        "version": 2,
                        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "keywords": len(payload_index),
                        "only_keyword": only_keyword,
                        "images": len(files_meta),
                        "files": files_meta,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
            )
        return {
            "keywords": len(payload_index),
            "images": len(files_meta),
        }

    def _prune_backups(self, keep_name: Optional[str] = None) -> List[str]:
        """按份数与总量清理备份，返回被删文件名列表。

        保护名单：keep_name（本次刚生成）与 pre-restore_*（恢复前快照，只能人工删）。
        """
        # 逐条容错：某一份 stat 失败（被外部删除/权限变化）不能让整份清理静默失效（审计 M3）
        backups = []
        try:
            candidates = list(self.backup_root.glob("*.zip"))
        except OSError:
            return []
        for candidate in candidates:
            # 只淘汰自动备份与恢复快照：export_* 是用户主动导出的产物，不动
            if not (
                candidate.name.startswith("sticker_backup")
                or candidate.name.startswith("pre-restore")
            ):
                continue
            try:
                if not candidate.is_file():
                    continue
            except OSError:
                continue
            backups.append(candidate)
        protected = {name for name in (keep_name,) if name}
        removed: List[str] = []

        def _mtime(path: Path) -> float:
            # stat 可能失败（文件被外部删除/权限变化）：排序与淘汰都不能因此整份崩掉（审计 M3）
            try:
                return path.stat().st_mtime
            except OSError:
                return 0.0

        # pre-restore_* 不参与常规淘汰，但只保留最新一份：
        # 否则每次恢复都多 600MB 级快照，磁盘会被快照吃满（线上剩余空间 <5GB）。
        snapshots = sorted(
            (p for p in backups if p.name.startswith("pre-restore")),
            key=_mtime,
        )
        for stale_snapshot in snapshots[:-1]:
            try:
                stale_snapshot.unlink()
            except OSError as exc:
                logger.warning("删除旧恢复快照失败（%s）: %s", stale_snapshot.name, exc)
                continue
            backups.remove(stale_snapshot)
            removed.append(stale_snapshot.name)
        protected.update(p.name for p in backups if p.name.startswith("pre-restore"))

        def _size(path: Path) -> int:
            try:
                return path.stat().st_size
            except OSError:
                return 0

        backups.sort(key=_mtime)
        keep = self._backup_keep()
        total_limit = self._backup_total_mb() * 1024 * 1024

        def _victim() -> Optional[Path]:
            for candidate in backups:
                if candidate.name not in protected:
                    return candidate
            return None

        def _countable() -> int:
            # 份数上限只约束自动备份：pre-restore_* 受单独策略管，export_* 完全不参与（审计 M4）
            return sum(
                1
                for path in backups
                if path.name.startswith("sticker_backup")
            )

        while _countable() > keep:
            victim = _victim()
            if victim is None:
                break
            backups.remove(victim)
            try:
                victim.unlink()
            except OSError as exc:
                logger.warning("删除旧备份失败（%s）: %s", victim.name, exc)
                continue
            removed.append(victim.name)

        while sum(_size(p) for p in backups) > total_limit:
            victim = _victim()
            if victim is None:
                break
            backups.remove(victim)
            try:
                victim.unlink()
            except OSError as exc:
                logger.warning("删除旧备份失败（%s）: %s", victim.name, exc)
                continue
            removed.append(victim.name)

        if removed:
            logger.info("按保留策略清理备份 %d 份: %s", len(removed), ", ".join(removed))
        elif not backups:
            logger.info("保留策略：无备份可清理")
        return removed

    def _merge_aliases(self, groups: dict, restored_keywords: set) -> int:
        """把备份里的别名合并进当前别名表；主词必须存在（本次恢复或已有）。"""
        if not isinstance(groups, dict):
            return 0
        merged = 0
        conflicts = 0
        self.alias_groups = self.__dict__.get("alias_groups") or {}
        set(self.index) | set(restored_keywords)  # 仅用于调试时观察成员范围
        for primary, payload in groups.items():
            primary = str(primary)
            if isinstance(payload, dict):
                candidates = payload.get("members") or payload.get("aliases") or []
            elif isinstance(payload, list):
                candidates = payload
            else:
                continue
            members = []
            for item in candidates:
                text = str(item).strip()
                if text and text not in members:
                    members.append(text)
            if primary not in members:
                members.insert(0, primary)
            # 不要求成员当前就有图片：图被删了绑定关系也该留着，
            # 读取时 _group_members 会按索引过滤（P2 审计 11 的延伸）。
            if len(members) < 2:
                continue
            primary = members[0]
            bucket = self.alias_groups.setdefault(primary, [primary])
            for member in members:
                if member in bucket:
                    continue
                owner = self.alias_map.get(member)
                if owner and owner != primary:
                    conflicts += 1
                    continue
                bucket.append(member)
                merged += 1
        self._refresh_alias_map()
        if merged:
            try:
                self._save_groups()
            except OSError as exc:
                logger.error("保存合并后的别名表失败: %s", exc)
        return merged

    def _restore_from_zip(self, zip_path: Path) -> dict:
        """校验备份压缩包并合并恢复；重叠图片按 MD5 跳过。"""
        try:
            zip_file = zipfile.ZipFile(zip_path)
        except zipfile.BadZipFile as exc:
            raise ValueError(f"压缩包已损坏或不是有效的 zip 文件：{exc}") from exc
        with zip_file as zf:
            bad = zf.testzip()
            if bad is not None:
                raise ValueError(f"压缩包已损坏：{bad}")
            members = set(zf.namelist())
            if "index.json" not in members or "manifest.json" not in members:
                raise ValueError("压缩包格式不正确：缺少 index.json 或 manifest.json")
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            if manifest.get("version") not in (1, 2):
                raise ValueError("不支持的备份版本")
            archive_index = json.loads(zf.read("index.json").decode("utf-8"))
            if not isinstance(archive_index, dict):
                raise ValueError("index.json 格式不正确")

            expected: set = set()
            archive_images = 0
            for keyword, names in archive_index.items():
                if not isinstance(names, list) or not names:
                    raise ValueError(f"index.json 关键词 {keyword} 格式不正确")
                if not self._is_valid_keyword(keyword):
                    raise ValueError(f"index.json 包含非法关键词：{keyword}")
                for fname in names:
                    if not isinstance(fname, str) or not fname:
                        raise ValueError(f"index.json 关键词 {keyword} 包含非法文件名")
                    arc = f"{keyword}/{fname}"
                    if arc not in members:
                        raise ValueError(f"压缩包缺少文件：{arc}")
                    expected.add(arc)
                    archive_images += 1
            if archive_images != manifest.get("images"):
                raise ValueError(
                    f"数据校验失败：manifest 记录 {manifest.get('images')} 张图片，"
                    f"实际索引 {archive_images} 张"
                )
            if len(archive_index) != manifest.get("keywords"):
                raise ValueError(
                    f"数据校验失败：manifest 记录 {manifest.get('keywords')} 个关键词，"
                    f"实际索引 {len(archive_index)} 个"
                )
            # 顺序硬约束：先把合法的单段元数据文件放行，再校验其余成员路径。
            # 反过来的话 v2 包会被判成"包含未索引的文件"直接抛错。
            meta_members = (
                "index.json",
                "manifest.json",
                "blocked_keywords.json",
                "aliases.json",
                "admin.json",
                "weights.json",
            )
            for member in members:
                if member in meta_members:
                    continue
                parts = Path(member).parts
                if len(parts) != 2 or ".." in parts or parts[0] in (".", ".."):
                    raise ValueError(f"压缩包包含非法路径：{member}")
                if member not in expected:
                    raise ValueError(f"压缩包包含未索引的文件：{member}")

            blocked_archived: list = []
            if "blocked_keywords.json" in members:
                raw = json.loads(zf.read("blocked_keywords.json").decode("utf-8"))
                if isinstance(raw, list):
                    blocked_archived = [str(x) for x in raw]

            added = skipped = overwritten = failed = 0
            for keyword, names in archive_index.items():
                folder = self.data_dir / keyword
                folder.mkdir(parents=True, exist_ok=True)
                for fname in names:
                    arc = f"{keyword}/{fname}"
                    tmp = folder / (
                        f".restore_tmp_{int(time.time() * 1000)}_"
                        f"{random.randint(1000, 9999)}"
                    )
                    try:
                        tmp.write_bytes(zf.read(arc))
                        md5 = self._md5(tmp)
                        target = folder / fname
                        if target.is_file():
                            if self._md5(target) == md5:
                                skipped += 1
                                tmp.unlink(missing_ok=True)
                                continue
                            shutil.move(str(tmp), str(target))
                            overwritten += 1
                        else:
                            shutil.move(str(tmp), str(target))
                            added += 1
                        if fname not in self.index.setdefault(keyword, []):
                            self.index[keyword].append(fname)
                    except Exception as exc:
                        failed += 1
                        logger.error("恢复图片失败 %s: %s", arc, exc)
                        try:
                            tmp.unlink(missing_ok=True)
                        except OSError:
                            pass

            old_blocked = set(self.blocked_keywords)
            self.blocked_keywords.update(blocked_archived)
            if self.blocked_keywords != old_blocked:
                self._save_blocked()
            self._save_index()

            # 别名表：v2 包才可能有；缺失视为"无别名"，不影响 v1 恢复
            weights_applied = 0
            weights_skipped = False
            if "weights.json" in members and self.__dict__.get("_store") is not None:
                try:
                    payload = json.loads(zf.read("weights.json").decode("utf-8"))
                    raw_weights = payload.get("weights") if isinstance(payload, dict) else None
                    if not isinstance(raw_weights, dict):
                        raise ValueError("weights 字段必须是对象")
                    weights_applied = self._store.import_weights(raw_weights)
                except Exception as exc:   # 任何畸形都只跳过权重，不推翻已完成的图片恢复
                    weights_skipped = True
                    logger.warning("备份里的 weights.json 无效，已跳过：%s", exc)

            aliases_merged = 0
            if "aliases.json" in members:
                try:
                    payload = json.loads(zf.read("aliases.json").decode("utf-8"))
                    groups = payload.get("groups") if isinstance(payload, dict) else None
                    aliases_merged = self._merge_aliases(groups or {}, set(archive_index))
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    logger.warning("备份里的 aliases.json 无法解析，已跳过：%s", exc)

        return {
            "archive_keywords": len(archive_index),
            "aliases_merged": aliases_merged,
            "weights_applied": weights_applied,
            "weights_skipped": weights_skipped,
            "archive_images": archive_images,
            "added": added,
            "skipped": skipped,
            "overwritten": overwritten,
            "failed": failed,
            "blocked_merged": len(blocked_archived),
            "message": (
                f"恢复完成：归档 {len(archive_index)} 个关键词 / {archive_images} 张图片；"
                f"新增 {added} 张，覆盖 {overwritten} 张，跳过重复 {skipped} 张，"
                f"失败 {failed} 张"
            ),
        }

    # ------------------------------------------------------------------
    # H. 屏蔽关键词（仅管理员）
    # ------------------------------------------------------------------
    # ---------------- 图片权重 ----------------
    WEIGHT_MAX = 99

    async def _reply_images(self, event):
        """取被回复消息里的图片（与删图同一套提取逻辑）。"""
        return self._extract_reply_images(event) or []

    def _locate_by_md5(self, md5s) -> list:
        """在索引里定位这些 MD5 对应的 (关键词, 文件名)，走目录缓存避免重算。"""
        targets = {m for m in md5s if m}
        if not targets:
            return []
        hits = []
        for keyword in list(self.index):
            try:
                mapping = self._folder_md5s(keyword)
            except Exception:
                continue
            for filename, digest in mapping.items():
                if digest in targets:
                    hits.append((keyword, filename))
        return hits

    async def _handle_weight(self, event: AstrMessageEvent, message_str: str):
        """权重{数字}（回复一张图）：设置该图在所属关键词里的出现权重。0 = 永不发送。"""
        if not self._is_admin(event):
            yield event.plain_result("此指令仅限管理员")
            return
        raw = message_str[len("权重") :].strip()
        try:
            weight = int(raw)
        except (TypeError, ValueError):
            yield event.plain_result("用法：回复一张图片并发送「权重5」（0~99，0 表示以后不再发送）")
            return
        if not 0 <= weight <= self.WEIGHT_MAX:
            yield event.plain_result(f"权重必须是 0~{self.WEIGHT_MAX} 的整数（0 = 永不发送）")
            return
        images = await self._reply_images(event)
        if not images:
            yield event.plain_result("请回复一张表情包图片，再发送「权重%d」" % weight)
            return
        if self.__dict__.get("_store") is None:
            yield event.plain_result("当前是纯 JSON 存储模式（STICKER_STORAGE=json），权重不可用")
            return
        md5s = set()
        failed = 0
        for img in images:
            try:
                path = Path(await img.convert_to_file_path())
                md5s.add(self._md5(path))
            except Exception as exc:
                failed += 1
                logger.warning("计算图片 MD5 失败: %s", exc)
        hits = self._locate_by_md5(md5s)
        if not hits:
            yield event.plain_result("这张图不在表情包库里（先添加再设权重）")
            return
        changed = 0
        for keyword, filename in hits:
            try:
                if self._store.set_weight(keyword, filename, weight):
                    changed += 1
            except Exception as exc:
                logger.error("设置权重失败（%s/%s）: %s", keyword, filename, exc)
        if not changed:
            yield event.plain_result("没有可更新的图片条目")
            return
        note = "（0 = 以后不再发送）" if weight == 0 else ""
        yield event.plain_result(f"已把 {changed} 张图的权重设为 {weight}{note}")

    async def _handle_weight_list(self, event: AstrMessageEvent, message_str: str):
        if not self._is_admin(event):
            yield event.plain_result("此指令仅限管理员")
            return
        keyword = message_str[len("权重列表") :].strip()
        if self.__dict__.get("_store") is None:
            yield event.plain_result("当前是纯 JSON 存储模式，权重不可用")
            return
        members = self._group_members(keyword) if keyword else list(self.index)
        if keyword and keyword not in self.index and not members:
            yield event.plain_result(f"关键词 {keyword} 不存在")
            return
        lines = []
        for member in members:
            try:
                mapping = self._store.weights_of(member)
            except Exception:
                continue
            # 不能用 w or 1：0 是合法值（永不发送），会被 or 吞成 1（审计 S1）
            rows = sorted(
                (name, int(w)) for name, w in mapping.items() if int(w) != 1
            )
            if not rows:
                continue
            lines.append(f"[{member}]")
            for name, w in rows[:20]:
                lines.append(f"  {name} → {w}" + ("（永不发送）" if int(w) == 0 else ""))
            if len(rows) > 20:
                lines.append(f"  …另有 {len(rows) - 20} 条未显示")
        if not lines:
            yield event.plain_result("没有非默认权重的图片（默认权重都是 1）")
            return
        yield event.plain_result("图片权重（仅列非默认）：\n" + "\n".join(lines))

    async def _handle_weight_reset(self, event: AstrMessageEvent, message_str: str):
        if not self._is_admin(event):
            yield event.plain_result("此指令仅限管理员")
            return
        keyword = message_str[len("权重重置") :].strip()
        if self.__dict__.get("_store") is None:
            yield event.plain_result("当前是纯 JSON 存储模式，权重不可用")
            return
        if keyword:
            members = self._group_members(keyword)
            if not members:
                yield event.plain_result(f"关键词 {keyword} 不存在")
                return
            total = 0
            for member in members:
                total += self._store.reset_weights(member)
        else:
            total = self._store.reset_weights(None)
        yield event.plain_result(f"已重置 {total} 张图片的权重为 1")

    # ---------------- 管理员授予 ----------------
    @staticmethod
    def _normalize_admin_entry(entry) -> str:
        """把一个管理员条目归一化：剥 <@…> / [CQ:at,…] 包装、去空白。

        官方通道 @ 人不产生 At 组件，正文里留的是字面量 <@ID>；早期实现把原文
        又当第二个目标塞进配置，导致同一个人存两条（ID 与 <@ID>）。
        """
        text = str(entry or "").strip()
        if not text:
            return ""
        # 不依赖 ID 长度：短 ID、带 name 的 CQ 码都要能剥干净（审计 G1）
        text = re.sub(r"<@!?([^<>\s]+)>", r"\1", text)
        text = re.sub(r"\[CQ:at[^\]]*?qq=([^,\]]+)[^\]]*\]", r"\1", text)
        text = text.replace("<", "").replace(">", "").strip()
        if ":" in text:
            platform, _, user = text.partition(":")
            platform, user = platform.strip(), user.strip()
            return f"{platform}:{user}" if platform and user else (platform or user)
        return text

    def _normalize_admin_list(self, items) -> list:
        """归一化并去重（同一个人只保留一条）。"""
        if isinstance(items, str):
            items = [items]            # 误传字符串时不能被逐字符拆开
        elif not isinstance(items, (list, tuple, set)):
            items = []
        out: list = []
        for item in items or []:
            text = self._normalize_admin_entry(item)
            if not text:
                continue
            if any(x == text for x in out):
                continue
            out.append(text)
        return out

    def _super_admins(self) -> list:
        return self._normalize_admin_list(self.config.get("super_admins", []) or [])

    def _is_super_admin(self, event) -> bool:
        """调用者是否超级管理员（只在 WebUI 配置，聊天指令不能改）。"""
        sender = str(event.get_sender_id() or "")
        platform_id = str(event.get_platform_id() or "")
        for entry in self._super_admins():
            try:
                if platform_compat.admin_entry_matches(entry, platform_id, sender):
                    return True
            except Exception:
                if entry == sender:
                    return True
        return False

    def _migrate_admin_entries(self) -> None:
        """启动时归一化管理员表：早期实现会把同一个人存成 ID 与 <@ID> 两条。"""
        try:
            raw_admins = list(self.config.get("admin_users", []) or [])
            raw_supers = list(self.config.get("super_admins", []) or [])
        except Exception:
            return
        admins = self._normalize_admin_list(raw_admins)
        supers = self._normalize_admin_list(raw_supers)
        if admins == raw_admins and supers == raw_supers:
            return
        removed = len(raw_admins) - len(admins)
        self.config["admin_users"] = admins
        self.config["super_admins"] = supers
        try:
            self.config.save_config()
            logger.warning(
                "管理员表已归一化：合并/清理 %d 条重复或带 <@…> 包装的条目（当前 %d 位管理员 / %d 位超级管理员）",
                removed, len(admins), len(supers),
            )
        except Exception as exc:
            logger.error("归一化管理员表保存失败: %s", exc)

    def _stored_admins(self) -> list:
        """落盘用的纯 admin_users（不含超级管理员）。

        合并表只能用于权限判定：写回合并表会把超级管理员固化成普通管理员，
        撤掉 super 之后他仍保有管理员权限（审计 S1）。
        """
        raw = self.config.get("admin_users", []) or []
        if not isinstance(raw, list):
            raw = [raw]
        return self._normalize_admin_list(raw)

    def _admin_entries(self) -> list:
        """权限判定用：普通管理员 + 超级管理员（不用于落盘）。"""
        entries = self._stored_admins()
        for extra in self._super_admins():
            if extra not in entries:
                entries.append(extra)      # 超级管理员天然也是管理员
        return entries

    def _extract_admin_targets(self, event) -> list:
        """三路兜底取目标 ID：消息链 At → 正文 <@id> → 引用消息发送者。

        官方通道 @他人不产生 At 组件（只留字面量），所以正文正则不是可选项。
        """
        found: list = []
        self_id = ""
        try:
            self_id = str(event.get_self_id() or "")
        except Exception:
            self_id = ""

        def _push(value) -> None:
            text = str(value or "").strip()
            if not text or text in ADMIN_ID_PLACEHOLDERS:
                return
            if self_id and text == self_id:
                return
            if text not in found:
                found.append(text)

        for component in platform_compat.message_components(event):
            if type(component).__name__ == "At":
                _push(getattr(component, "qq", None))

        raw_text = ""
        try:
            raw_text = str(event.message_str or "")
        except Exception:
            raw_text = ""
        for match in AT_ID_RE.finditer(raw_text):
            _push(match.group(1))

        try:
            reply = getattr(getattr(event, "message_obj", None), "message", None) or []
        except Exception:
            reply = []
        for component in reply:
            if type(component).__name__ == "Reply":
                _push(getattr(component, "sender_id", None))

        return found

    def _audit_admin(self, action: str, actor: str, target: str, result: str) -> None:
        """管理员变更留痕（jsonl，一行一条；写失败只警告不阻断）。"""
        line = json.dumps(
            {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "action": action,
                "actor": actor,
                "target": target,
                "result": result,
            },
            ensure_ascii=False,
        )
        try:
            path = self.data_dir / "admin_audit.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError as exc:
            logger.warning("写入管理员审计失败: %s", exc)

    def _write_admins(self, entries: list, *, actor: str, action: str, target: str) -> None:
        # 先落盘再生效：否则保存失败时会出现"回你保存失败，但该人已经能用"（P2 审计 8）
        previous = list(self.config.get("admin_users") or [])
        self.config["admin_users"] = entries
        try:
            self.config.save_config()
        except Exception:
            self.config["admin_users"] = previous
            raise
        self._audit_admin(action, actor, target, "ok")

    def _mask_id(self, value: str) -> str:
        text = str(value or "")
        if len(text) <= 8:
            return text
        return f"{text[:4]}…{text[-4:]}"

    async def _handle_grant_admin(self, event: AstrMessageEvent, message_str: str):
        # 判定用合并表（超管也算管理员），写入用纯表（不把超管写进 admin_users）
        admins = self._stored_admins()
        known = self._admin_entries()
        actor = str(event.get_sender_id() or "")
        if not known:
            # 决策 A：首个管理员只能来自 WebUI，避免"谁先说谁是管理员"（超管也算）
            yield event.plain_result(
                "当前还没有管理员：请先在 AstrBot WebUI 的「表情包管理」页配置管理员，"
                "之后才能用本指令授予他人"
            )
            self._audit_admin("grant", actor, "-", "no-admin-bootstrap")
            return
        if not self._is_admin(event):
            yield event.plain_result("此指令仅限管理员")
            self._audit_admin("grant", actor, "-", "denied")
            return
        if not self._is_super_admin(event):
            # 分级：授予会扩散权限，只允许 WebUI 指定的超级管理员操作
            yield event.plain_result(
                "只有超级管理员可以授予管理员（超级管理员在 WebUI「表情包管理」页设置）"
            )
            self._audit_admin("grant", actor, "-", "not-super")
            return

        raw = message_str[len("授予管理员") :].strip()
        targets = self._extract_admin_targets(event)
        if raw:
            targets.append(raw)
        # 原文里可能还带 <@ID> / [CQ:at,…]：先归一化再去重，否则同一个人会存两条
        targets = self._normalize_admin_list(targets)
        targets = [t for t in targets if t not in ADMIN_ID_PLACEHOLDERS]
        if not targets:
            yield event.plain_result(
                "用法：@某人 后发「授予管理员」，或直接发「授予管理员{ID}」"
            )
            return

        platform_id = str(event.get_platform_id() or "")
        added, existed = [], []
        entries = list(admins)
        for target in targets:
            entry = platform_compat.scoped_key(platform_id, target)
            if any(
                platform_compat.admin_entry_matches(existing, platform_id, target)
                for existing in known          # 合并表：超管也算"已经是管理员"
            ):
                existed.append(target)
                continue
            entries.append(entry)
            added.append(entry)
        if added:
            try:
                self._write_admins(entries, actor=actor, action="grant", target=",".join(added))
            except Exception as exc:
                logger.error("保存管理员失败: %s", exc)
                yield event.plain_result(f"保存失败：{exc}")
                return
        parts = []
        if added:
            parts.append(f"已授予 {len(added)} 人管理员：" + "、".join(self._mask_id(x) for x in added))
        if existed:
            parts.append("已是管理员：" + "、".join(self._mask_id(x) for x in existed))
        yield event.plain_result("；".join(parts) or "没有变化")

    async def _handle_revoke_admin(self, event: AstrMessageEvent, message_str: str):
        admins = self._stored_admins()
        known = self._admin_entries()
        actor = str(event.get_sender_id() or "")
        if not known:
            yield event.plain_result(
                "当前还没有管理员：请先在 AstrBot WebUI 的「表情包管理」页配置管理员"
            )
            return
        if not self._is_admin(event):
            yield event.plain_result("此指令仅限管理员")
            self._audit_admin("revoke", actor, "-", "denied")
            return
        if not self._is_super_admin(event):
            yield event.plain_result(
                "只有超级管理员可以撤销管理员（超级管理员在 WebUI「表情包管理」页设置）"
            )
            self._audit_admin("revoke", actor, "-", "not-super")
            return

        raw = message_str[len("撤销管理员") :].strip()
        targets = self._extract_admin_targets(event)
        if raw:
            targets.append(raw)
        # 与授予对称：先归一化（剥 <@ID> 包装）再去重，否则带包装的目标永远匹配不上
        targets = self._normalize_admin_list(targets)
        targets = [t for t in targets if t not in ADMIN_ID_PLACEHOLDERS]
        if not targets:
            yield event.plain_result(
                "用法：@某人 后发「撤销管理员」，或直接发「撤销管理员{ID}」"
            )
            return

        platform_id = str(event.get_platform_id() or "")
        entries = list(admins)
        removed = []
        for target in targets:
            keep = [
                entry
                for entry in entries
                if not platform_compat.admin_entry_matches(entry, platform_id, target)
            ]
            if len(keep) == len(entries):
                continue
            if not keep:
                yield event.plain_result("不能撤销最后一个管理员（否则没人能再管理）")
                self._audit_admin("revoke", actor, target, "last-admin")
                return
            entries = keep
            removed.append(target)
        if not removed:
            yield event.plain_result("目标不是管理员")
            return
        try:
            self._write_admins(entries, actor=actor, action="revoke", target=",".join(removed))
        except Exception as exc:
            logger.error("保存管理员失败: %s", exc)
            yield event.plain_result(f"保存失败：{exc}")
            return
        # 文案要与实效一致：他可能仍是超级管理员（super_admins 只能 WebUI 改）
        still_super = [
            t for t in removed
            if any(
                platform_compat.admin_entry_matches(entry, platform_id, t)
                for entry in self._super_admins()
            )
        ]
        msg = f"已撤销 {len(removed)} 人管理员权限"
        if still_super:
            msg += (
                "；但 " + "、".join(self._mask_id(x) for x in still_super)
                + " 仍是超级管理员（超级管理员只能在 WebUI 移除）"
            )
        yield event.plain_result(msg)

    async def _handle_admin_list(self, event: AstrMessageEvent):
        if not self._is_admin(event):
            yield event.plain_result("此指令仅限管理员")
            return
        admins = self._admin_entries()
        if not admins:
            yield event.plain_result(
                "当前还没有管理员：请先在 AstrBot WebUI 的「表情包管理」页配置"
            )
            return
        supers = set(self._super_admins())
        lines = [f"管理员（{len(admins)}，🦸 = 超级管理员）："]
        for entry in admins:
            mark = "🦸" if entry in supers else "👤"
            if ":" in entry:
                pid, uid = entry.split(":", 1)
                lines.append(f"{mark} {self._mask_id(uid)}（平台 {pid}）")
            else:
                lines.append(f"{mark} {self._mask_id(entry)}（全平台）")
        yield event.plain_result("\n".join(lines))

    # ---------------- 维护：MD5 回填 ----------------
    def _backfill_md5(self, limit_keywords: Optional[int] = None) -> dict:
        """把 MD5 一次性回填进库（迁移后 DB 里 md5 全空，去重/按图删图用不上）。

        用 _folder_md5s 走同一条路径：它会把算出的 MD5 回写 DB，并自带缓存。
        线上 637MB 按 1MB 分块约 1-3 秒。
        """
        started = time.time()
        scanned = filled = 0
        keywords = list(self.index)
        if limit_keywords:
            keywords = keywords[:limit_keywords]
        for keyword in keywords:
            try:
                mapping = self._folder_md5s(keyword)
            except Exception as exc:
                logger.warning("回填 MD5 失败（%s）: %s", keyword, exc)
                continue
            scanned += len(mapping)
            filled += sum(1 for value in mapping.values() if value)
        report = {
            "keywords": len(keywords),
            "images": scanned,
            "with_md5": filled,
            "seconds": round(time.time() - started, 2),
        }
        logger.info(
            "MD5 回填完成：%d 关键词 / %d 张 / 耗时 %.1fs",
            report["keywords"],
            report["images"],
            report["seconds"],
        )
        return report

    # ---------------- 维护：孤儿对账 / 去重 ----------------
    QUARANTINE_DIR = ".orphans"

    def _maintenance_lock(self):
        """去重/隔离/还原/清空互斥：两个改盘操作同时跑会互相把文件搬回去。

        注意：这把锁**只能在工作线程里持有**。在事件循环线程里 `with` 跨 await 持锁，
        第二个维护请求会阻塞整条循环，锁永远等不到释放（曾把进程挂死）。
        """
        lock = self.__dict__.get("_maintenance_mutex")
        if lock is None:
            lock = threading.Lock()
            self._maintenance_mutex = lock
        return lock

    async def _run_exclusive(self, func, *args):
        """在工作线程里持锁执行，避免事件循环线程持锁 + 并发互等。"""
        lock = self._maintenance_lock()

        def _call():
            with lock:
                return func(*args)

        return await asyncio.to_thread(_call)

    def _quarantine_root(self) -> Path:
        return self.data_dir / self.QUARANTINE_DIR

    def _quarantine_orphans(self, dry_run: bool = True, batch: str = "") -> dict:
        """把孤儿移进隔离区（不删除）。默认干跑。

        移动而非删除：孤儿大多是"文件已落盘、索引还没写"的半成品，
        删掉等于丢图；隔离后可用 _restore_quarantine 原样搬回。
        """
        report = self._scan_orphans()
        if report.get("error"):
            return {"error": report["error"]}

        # 执行时按磁盘全量重扫：展示用的 disk_orphan_files 有 [:200] 截断
        items = []
        try:
            for entry in self.data_dir.iterdir():
                if not entry.is_dir() or entry.name in ("__pycache__", self.QUARANTINE_DIR):
                    continue
                for f in sorted(entry.iterdir()):
                    if f.is_symlink() or not f.is_file() or f.name.endswith(".lnk"):
                        continue
                    if entry.name in self.index and f.name in self.index[entry.name]:
                        continue
                    items.append(f"{entry.name}/{f.name}")
        except OSError as exc:
            return {"error": str(exc)}
        # 全盘重扫已覆盖"磁盘独有目录"，不再单独追加，否则同一文件会被计两次

        stamp = batch or time.strftime("%Y%m%d_%H%M%S")
        total_bytes = 0
        for rel in items:
            try:
                total_bytes += (self.data_dir / rel).stat().st_size
            except OSError:
                pass

        result = {
            "dry_run": dry_run,
            "batch": stamp,
            "files": len(items),
            "move_mb": round(total_bytes / 1048576, 1),
            "items": items[:200],
        }
        if dry_run or not items:
            return result

        done, failed = 0, 0
        target_root = self._quarantine_root() / stamp
        for rel in items:
            source = self.data_dir / rel
            target = target_root / rel
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(source, target)
                done += 1
            except OSError as exc:
                failed += 1
                logger.warning("隔离孤儿失败（%s）: %s", rel, exc)
        for keyword in report.get("disk_only_keywords") or []:
            folder = self.data_dir / keyword
            try:
                if folder.is_dir() and not any(folder.iterdir()):
                    folder.rmdir()
            except OSError:
                pass
        result.update({"done": done, "failed": failed})
        if done:
            logger.info("已隔离 %d 个孤儿文件（%.1fMB）到 %s", done, result["move_mb"], stamp)
        return result

    def _list_quarantine(self) -> dict:
        root = self._quarantine_root()
        batches = []
        if root.is_dir():
            for entry in sorted(root.iterdir()):
                if not entry.is_dir():
                    continue
                files = 0
                total = 0
                for f in entry.rglob("*"):
                    if f.is_file():
                        files += 1
                        try:
                            total += f.stat().st_size
                        except OSError:
                            pass
                batches.append({"batch": entry.name, "files": files, "mb": round(total / 1048576, 1)})
        return {"batches": batches}

    def _restore_quarantine(self, batch: str) -> dict:
        """把某批隔离文件原样搬回原位；同名已存在则跳过（不覆盖现有图）。"""
        root = self._quarantine_root() / Path(batch).name
        if not root.is_dir():
            raise ValueError("隔离批次不存在")
        restored, skipped, failed = 0, 0, 0
        for f in sorted(root.rglob("*")):
            if not f.is_file():
                continue
            rel = f.relative_to(root)
            target = self.data_dir / rel
            try:
                if target.exists():
                    skipped += 1
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(f, target)
                restored += 1
            except OSError as exc:
                failed += 1
                logger.warning("还原隔离文件失败（%s）: %s", rel, exc)
        try:
            for d in sorted(root.rglob("*"), reverse=True):
                if d.is_dir() and not any(d.iterdir()):
                    d.rmdir()
            if root.is_dir() and not any(root.iterdir()):
                root.rmdir()
        except OSError:
            pass
        return {"restored": restored, "skipped": skipped, "failed": failed}

    def _prune_quarantine(self, batch: str = "") -> dict:
        """手动清空隔离区（用户选择永久保留，所以只能显式清）。"""
        root = (self._quarantine_root() / Path(batch).name) if batch else self._quarantine_root()
        if not root.is_dir():
            raise ValueError("隔离区不存在")
        files, total = 0, 0
        for f in root.rglob("*"):
            if f.is_file():
                files += 1
                try:
                    total += f.stat().st_size
                except OSError:
                    pass
        shutil.rmtree(root)
        logger.info("已清空隔离区 %s：%d 个文件，释放 %.1fMB", root.name, files, total / 1048576)
        return {"files": files, "freed_mb": round(total / 1048576, 1)}

    def _scan_orphans(self) -> dict:
        """只读对账：磁盘有但索引没有、索引有但磁盘没有、空目录。

        额外给出孤儿占用体积、内容唯一的孤儿体积（不可从别处恢复）、
        以及去重崩溃残留的 *.lnk 数量——三者决定"能不能安全回收"。
        """
        disk = {}
        sizes = {}
        symlinks = 0
        lnk_residue = []
        try:
            for entry in self.data_dir.iterdir():
                if not entry.is_dir() or entry.name in ("__pycache__", self.QUARANTINE_DIR):
                    continue
                names = []
                try:
                    for f in entry.iterdir():
                        if f.is_symlink():
                            symlinks += 1
                            continue          # 符号链接可能指向数据目录外，不纳入统计
                        if not f.is_file():
                            continue
                        if f.name.endswith(".lnk"):
                            lnk_residue.append(f"{entry.name}/{f.name}")
                            continue          # 去重中断的临时文件，单独计数
                        names.append(f.name)
                        try:
                            sizes[(entry.name, f.name)] = f.stat().st_size
                        except OSError:
                            pass
                except OSError:
                    continue
                disk[entry.name] = names
        except OSError as exc:
            logger.error("扫描贴纸目录失败: %s", exc)
            return {"error": str(exc)}

        indexed = {k: list(v) for k, v in self.index.items()}
        disk_only_keywords = sorted(set(disk) - set(indexed))
        index_only_keywords = sorted(set(indexed) - set(disk))
        missing_files = []
        for keyword, names in indexed.items():
            present = set(disk.get(keyword, []))
            for name in names:
                if name not in present:
                    missing_files.append(f"{keyword}/{name}")
        # 已索引关键词里、磁盘上多出来的文件（既不在索引、也永远不会被发送）
        disk_orphan_files = []
        for keyword, files in disk.items():
            if keyword not in indexed:
                continue
            extra = set(files) - set(indexed[keyword])
            for name in sorted(extra):
                disk_orphan_files.append(f"{keyword}/{name}")
        # 孤儿体积：① 已索引词内的多余文件 + ② 磁盘独有目录里的全部文件
        # 已索引内容的 MD5 集合（用目录级缓存，避免为了统计把全库重算一遍）
        indexed_md5 = set()
        for keyword, names in indexed.items():
            try:
                mapping = self._folder_md5s(keyword)
            except Exception as exc:
                logger.warning("统计已索引 MD5 失败（%s）: %s", keyword, exc)
                continue
            # 只取索引真正引用的文件：目录里可能有孤儿，拿整目录会让孤儿"自己证明自己已存在"
            for name in names:
                digest = mapping.get(name)
                if digest:
                    indexed_md5.add(digest)
        orphan_paths = []
        for rel in disk_orphan_files:
            keyword, _, name = rel.partition("/")
            orphan_paths.append((keyword, name))
        for keyword in disk_only_keywords:
            for name in disk.get(keyword, []):
                orphan_paths.append((keyword, name))
        all_orphan_pairs = list(orphan_paths)   # 未截断，供执行用

        orphan_bytes = 0
        orphan_unique_bytes = 0
        adoptable = []
        for keyword, name in orphan_paths:
            size = sizes.get((keyword, name), 0)
            orphan_bytes += size
            digest = None
            try:
                digest = self._md5(self.data_dir / keyword / name)
            except OSError:
                digest = None
            if digest and digest in indexed_md5:
                continue          # 内容在索引里已有：可安全回收/归并
            orphan_unique_bytes += size
            adoptable.append(f"{keyword}/{name}")

        empty_dirs = sorted(k for k, files in disk.items() if not files)
        return {
            "disk_only_keywords": disk_only_keywords,
            "index_only_keywords": index_only_keywords,
            "missing_files": missing_files[:200],
            "missing_files_total": len(missing_files),
            "disk_orphan_files": disk_orphan_files[:200],
            "disk_orphan_files_total": len(disk_orphan_files),
            "orphan_mb": round(orphan_bytes / 1048576, 1),
            "orphan_unique_mb": round(orphan_unique_bytes / 1048576, 1),
            "all_orphan_count": len(all_orphan_pairs),   # 展示列表会截断，执行按这个数走
            "orphan_adoptable": adoptable[:200],
            "orphan_adoptable_total": len(adoptable),
            "lnk_residue": lnk_residue[:50],
            "lnk_residue_total": len(lnk_residue),
            "symlinks_skipped": symlinks,
            "empty_dirs": empty_dirs,
        }

    def _dedupe_by_hardlink(self, dry_run: bool = True) -> dict:
        """把内容相同的图片归并成硬链接（同一份数据只占一次空间）。

        只链不删：每个关键词目录里的文件名都保留，索引零改动，可逆。
        """
        groups: dict = {}
        try:
            base_dev = self.data_dir.stat().st_dev
        except OSError:
            base_dev = None

        # 范围：索引里的文件 + 孤儿（磁盘有、索引没引用）。
        # 孤儿也参与分组，等于"内容重复的孤儿直接并到已有那份上"——只加链接不删文件。
        candidates = []
        for keyword, names in self.index.items():
            for name in names:
                candidates.append(self.data_dir / keyword / name)
        try:
            for entry in self.data_dir.iterdir():
                if not entry.is_dir() or entry.name in ("__pycache__", self.QUARANTINE_DIR):
                    continue
                for f in entry.iterdir():
                    if f.is_symlink() or not f.is_file() or f.name.endswith(".lnk"):
                        continue
                    if entry.name in self.index and f.name in self.index[entry.name]:
                        continue          # 已在候选里
                    candidates.append(f)
        except OSError as exc:
            logger.warning("枚举去重候选失败: %s", exc)

        for path in candidates:
            try:
                stat = path.stat()
            except OSError:
                continue
            if stat.st_nlink > 1:
                continue                  # 已经是硬链接，无需再并
            if base_dev is not None and stat.st_dev != base_dev:
                continue                  # 跨设备不能硬链接
            key = (stat.st_size, self._md5(path))
            groups.setdefault(key, []).append(path)

        plans = []
        reclaimed = 0
        for (size, _digest), paths in groups.items():
            if len(paths) < 2:
                continue
            paths.sort(key=lambda p: p.stat().st_mtime)
            keep, duplicates = paths[0], paths[1:]
            plans.append(
                {
                    "keep": str(keep.relative_to(self.data_dir)),
                    "linked": [str(p.relative_to(self.data_dir)) for p in duplicates],
                    "bytes": size * len(duplicates),
                }
            )
            reclaimed += size * len(duplicates)

        result = {
            "dry_run": dry_run,
            "groups": len(plans),
            "files": sum(len(item["linked"]) for item in plans),
            "reclaimed_mb": round(reclaimed / 1048576, 1),
            "plans": plans[:200],
        }
        if dry_run:
            return result

        done, failed = 0, 0
        for item in plans:
            keep = self.data_dir / item["keep"]
            for rel in item["linked"]:
                target = self.data_dir / rel
                try:
                    if keep.stat().st_dev != target.stat().st_dev:
                        raise OSError("跨设备，无法硬链接")
                    tmp = target.with_suffix(target.suffix + ".lnk")
                    if tmp.exists():
                        tmp.unlink()
                    os.link(keep, tmp)
                    os.replace(tmp, target)
                    done += 1
                except OSError as exc:
                    failed += 1
                    logger.warning("硬链接归并失败（%s）: %s", rel, exc)
                    try:
                        if tmp.exists():
                            tmp.unlink()
                    except OSError:
                        pass
        result["done"] = done
        result["failed"] = failed
        if done:
            logger.info("硬链接去重完成：%d 个文件，回收约 %.1fMB", done, result["reclaimed_mb"])
        return result

    # ---------------- 别名组指令 ----------------
    def _group_of(self, keyword: str) -> str:
        return (getattr(self, "alias_map", None) or {}).get(keyword) or ""

    def _group_members_full(self, group: str) -> list:
        members = list(self.alias_groups.get(group) or [])
        if group not in members:
            members.insert(0, group)
        return members

    async def _handle_bind(self, event: AstrMessageEvent, message_str: str):
        """绑定{关键词A}到{关键词B}：把 A 并进 B 所在的图池（并集）。

        A、B 都可以是真实关键词；A 也可以是纯别名（不在索引里）。
        """
        if not self._is_admin(event):
            yield event.plain_result("此指令仅限管理员")
            return
        payload = message_str[len("绑定") :].strip()
        if "到" not in payload:
            yield event.plain_result("用法：绑定{关键词A}到{关键词B}")
            return
        alias, primary = (part.strip() for part in payload.split("到", 1))
        if not alias or not primary:
            yield event.plain_result("用法：绑定{关键词A}到{关键词B}")
            return
        if alias == primary:
            yield event.plain_result("同一个关键词，无需绑定")
            return
        if not self._is_valid_keyword(alias) or not self._is_valid_keyword(primary):
            yield event.plain_result(
                "关键词不合法（不能是保留指令名、Windows 保留名，结尾也不能带点或空格）"
            )
            return

        # 目标组：主词若本身是别的组成员，跟随到那个组
        target_group = self._group_of(primary) or primary
        target_members = self._group_members_full(target_group)
        if target_group not in self.index:
            alive = [m for m in target_members if m in self.index]
            if not alive:
                yield event.plain_result(f"{primary} 下不存在图片，请先添加")
                return
            target_group = alive[0]
            target_members = self._group_members_full(target_group)
        if alias in target_members:
            yield event.plain_result(f"{alias} 已经在 {target_group} 的图池里")
            return

        snapshot = {k: list(v) for k, v in self.alias_groups.items()}
        # A 若已在别的池子里：整池（含它的兄弟关键词）一起并进来，
        # 否则单绑 A 会把兄弟留在孤儿组里（第一版就踩了这个坑）。
        # A 可能只是组员而不是组名：必须按它所在组取整池（审计 S2）
        source_group = self._group_of(alias)
        alias_members = (
            self._group_members_full(source_group) if source_group else [alias]
        )
        for member in alias_members:
            if member not in target_members:
                target_members.append(member)
        # 清掉所有已被吸收的旧组键，避免一个成员同时挂在两个组
        absorbed = set(target_members)
        for name in list(self.alias_groups):
            if name == target_group:
                continue
            if name in absorbed or absorbed & set(self.alias_groups[name]):
                self.alias_groups.pop(name, None)
        self.alias_groups[target_group] = target_members
        self._refresh_alias_map()
        try:
            self._save_groups()
        except OSError as exc:
            self.alias_groups = snapshot
            self._refresh_alias_map()
            logger.error("保存关键词绑定失败: %s", exc)
            yield event.plain_result(f"保存绑定失败：{exc}")
            return
        yield event.plain_result(
            f"已绑定：{alias} 并入 {target_group} 的图池"
            f"（来只{target_group} 与 来只{alias} 抽同一个池子）"
        )

    async def _handle_unbind(self, event: AstrMessageEvent, message_str: str):
        """解绑{关键词}：只从组里摘掉它，其它成员的绑定关系不受影响。"""
        if not self._is_admin(event):
            yield event.plain_result("此指令仅限管理员")
            return
        word = message_str[len("解绑") :].strip()
        if not word:
            yield event.plain_result("用法：解绑{关键词}")
            return
        group = self._group_of(word)
        if not group:
            yield event.plain_result(f"{word} 没有绑定其它关键词")
            return
        left = [m for m in self._group_members_full(group) if m != word]
        snapshot = {k: list(v) for k, v in self.alias_groups.items()}
        self.alias_groups.pop(group, None)
        if len(left) >= 2:
            self.alias_groups[left[0]] = left
        self._refresh_alias_map()
        try:
            self._save_groups()
        except OSError as exc:
            self.alias_groups = snapshot
            self._refresh_alias_map()
            logger.error("保存关键词绑定失败: %s", exc)
            yield event.plain_result(f"保存绑定失败：{exc}")
            return
        tail = f"（仍绑定：{'、'.join(left)}）" if len(left) >= 2 else "（该图池已解散）"
        yield event.plain_result(f"已解绑：{word}{tail}")

    async def _handle_alias_list(self, event: AstrMessageEvent, message_str: str):
        # 绑定总览会暴露全部关键词关系，按管理员处理（CHANGELOG 也是这么写的）
        if not self._is_admin(event):
            yield event.plain_result("此指令仅限管理员")
            return
        keyword = message_str[len("别名") :].strip()
        if not keyword:
            if not self.alias_groups:
                yield event.plain_result("还没有任何别名绑定")
                return
            lines = ["关键词绑定总览（同组 = 同一个图池）："]
            for primary, _members in sorted(self.alias_groups.items()):
                lines.append("- " + "、".join(self._group_members_full(primary)))
            yield event.plain_result("\n".join(lines))
            return
        keyword, how = self._resolve_keyword(keyword)
        if not keyword:
            yield event.plain_result(f"关键词 {message_str[len('别名'):].strip()} 不存在")
            return
        aliases = self.alias_groups.get(keyword) or []
        if not aliases:
            yield event.plain_result(f"{keyword} 没有别名")
            return
        note = "" if how == "exact" else "（按别名解析）"
        yield event.plain_result(
            f"{keyword}{note} 的别名：{'、'.join(aliases)}"
        )

    async def _handle_block(self, event: AstrMessageEvent, message_str: str):
        if not self._is_admin(event):
            yield event.plain_result("此指令仅限管理员")
            return

        keyword = message_str[2:].strip()
        raw_keyword = keyword
        keyword, _how = self._resolve_keyword(raw_keyword)
        if not keyword:
            yield event.plain_result('关键词 ' + raw_keyword + ' 不存在')
            return
        if not keyword:
            yield event.plain_result("用法：屏蔽{关键词}")
            return
        if not self._is_valid_keyword(keyword):
            yield event.plain_result("关键词不合法（不能是 Windows 保留名，结尾也不能带点或空格）")
            return
        if keyword in self.blocked_keywords:
            yield event.plain_result(f"关键词 {keyword} 已在屏蔽列表中")
            return

        self.blocked_keywords.add(keyword)
        self._save_blocked()
        yield event.plain_result(f"已屏蔽关键词：{keyword}")

    async def _handle_unblock(self, event: AstrMessageEvent, message_str: str):
        if not self._is_admin(event):
            yield event.plain_result("此指令仅限管理员")
            return

        keyword = message_str[4:].strip()
        if not keyword:
            yield event.plain_result("用法：解除屏蔽{关键词}")
            return
        resolved, _how = self._resolve_keyword(keyword)
        keyword = resolved or keyword
        if keyword not in self.blocked_keywords:
            yield event.plain_result(f"关键词 {keyword} 不在屏蔽列表中")
            return

        self.blocked_keywords.discard(keyword)
        self._save_blocked()
        yield event.plain_result(f"已解除屏蔽：{keyword}")

    async def _handle_block_list(self, event: AstrMessageEvent, message_str: str):
        if not self._is_admin(event):
            yield event.plain_result("此指令仅限管理员")
            return

        if not self.blocked_keywords:
            yield event.plain_result("暂无屏蔽关键词")
            return
        yield event.plain_result(
            "屏蔽关键词列表：\n" + "\n".join(sorted(self.blocked_keywords))
        )

    # ------------------------------------------------------------------
    # 工具方法
    # ------------------------------------------------------------------
    @staticmethod
    def _extract_reply_images(event: AstrMessageEvent) -> Optional[List[Image]]:
        """从消息链的 Reply 组件中提取被引用消息的全部 Image。

        返回 None 表示消息没有引用任何消息；返回 [] 表示引用了消息但其中没有图片。
        """
        message_obj = getattr(event, "message_obj", None)
        if message_obj is None:
            return None
        chain = getattr(message_obj, "message", None) or []
        for comp in chain:
            if isinstance(comp, Reply):
                reply_chain = getattr(comp, "chain", None) or []
                images = [c for c in reply_chain if isinstance(c, Image)]
                return images
        return None

    def _forward_key(self, event: AstrMessageEvent) -> str:
        group = event.get_group_id()
        sender = event.get_sender_id() or "unknown"
        if group:
            base = f"group:{group}:{sender}"
        else:
            base = f"user:{sender}"
        return platform_compat.scoped_key(event.get_platform_id(), base)

    @staticmethod
    def _is_forward_event(event: AstrMessageEvent) -> bool:
        """是否为合并转发消息（官方 102 / OneBot Forward|Node|Nodes）。"""
        return platform_compat.is_forward_event(event)

    async def _process_forward_add(self, event: AstrMessageEvent):
        """处于“等待合并转发”状态时，解析本次转发并批量添加。"""
        key = self._forward_key(event)
        state = self.pending_forward_add.get(key)
        if not state:
            return
        self.pending_forward_add.pop(key, None)
        if time.time() - state["time"] > FORWARD_ADD_TTL:
            yield event.plain_result(
                "等待超时，请重新发送 批量添加合并转发{关键词} 后再发合并转发"
            )
            return
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        payload = await platform_compat.extract_forward(event)
        images = list(payload.images) if payload is not None else []
        saw_forward_body = bool(payload.saw_body) if payload is not None else False

        if not images:
            logger.warning(
                "StickerPlugin 合并转发解析失败，原始结构: %s",
                platform_compat.describe_raw_structure(raw),
            )
            if saw_forward_body:
                yield event.plain_result("该合并转发中没有解析到图片")
            else:
                yield event.plain_result("未从合并转发中解析到内容，请重试")
            return

        logger.info("StickerPlugin 合并转发解析到 %d 张图片", len(images))
        keyword = state["keyword"]
        if keyword in self.blocked_keywords:
            yield event.plain_result(f"关键词 {keyword} 已被屏蔽，无法添加")
            return
        added, skipped, failed, blocked = await self._add_images(keyword, images)
        if blocked:
            yield event.plain_result(f"添加失败：{blocked}")
            return
        if failed:
            yield event.plain_result(
                f"已从合并转发添加 {added} 张图片"
                f"（跳过 {skipped} 张重复，{failed} 张下载失败）"
            )
        else:
            yield event.plain_result(
                f"已从合并转发添加 {added} 张图片（跳过 {skipped} 张重复）"
            )

    def _extract_quoted_forward_images(
        self, event: AstrMessageEvent
    ) -> Optional[List[Image]]:
        """尝试直接从引用消息的原始 msg_elements 中提取合并转发图片。"""
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if raw is None:
            return None
        elements = getattr(raw, "msg_elements", None)
        if not isinstance(elements, list) or not elements:
            return None
        urls = self._collect_forward_urls([elements[0]])
        if not urls:
            return None
        return [Image.fromURL(url) for url in urls]

    @classmethod
    def _collect_forward_images(cls, elements: list) -> List[Image]:
        """递归提取合并转发元素中的全部图片，返回去重后的 Image 列表。"""
        return [Image.fromURL(url) for url in cls._collect_forward_urls(elements)]

    @classmethod
    def _collect_forward_urls(cls, elements) -> List[str]:
        """兼容层委托：递归提取合并转发元素中的图片 URL。"""
        return platform_compat.collect_forward_urls(elements)

    @classmethod
    def _extract_forward_summary_urls(cls, content: str) -> List[str]:
        """兼容层委托：从 QQ 官方 102 摘要文本中提取图片 URL。"""
        return platform_compat.extract_forward_summary_urls(content)

    @staticmethod
    def _describe_raw_structure(raw) -> str:
        """兼容层委托：简要描述原始消息结构。"""
        return platform_compat.describe_raw_structure(raw)

    #: Windows 会把这些名字当设备名，not 目录名；创建目录会失败（BUG-022）
    _WINDOWS_RESERVED = frozenset(
        {"CON", "PRN", "AUX", "NUL"}
        | {f"COM{i}" for i in range(1, 10)}
        | {f"LPT{i}" for i in range(1, 10)}
    )

    @staticmethod
    def _is_valid_keyword(keyword: str) -> bool:
        if not keyword:
            return False
        if keyword in RESERVED_KEYWORDS:
            return False
        if re.search(r"\s", keyword):
            return False
        # Windows 保留名（含扩展名形式，如 con.txt）与结尾点/空格：目录建不出来
        if keyword.split(".")[0].upper() in StickerPlugin._WINDOWS_RESERVED:
            return False
        if keyword != keyword.rstrip(" ."):
            return False
        # 防御非法目录名 / 路径穿越
        if keyword in (".", "..") or "/" in keyword or "\\" in keyword:
            return False
        if any(ch in keyword for ch in '<>:"|?*'):
            return False
        return True

    @staticmethod
    def _parse_list_command(rest: str) -> Tuple[str, int]:
        """解析列表参数：关键词 + 可选页码（末尾数字）。"""
        match = re.search(r"(\d+)\s*$", rest)
        if match:
            return rest[: match.start()].strip(), int(match.group(1))
        return rest, 1

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        admins = self._admin_entries()   # 已归一化，且包含超级管理员
        sender_id = str(event.get_sender_id() or "")
        platform_id = str(event.get_platform_id() or "")
        is_admin = any(
            platform_compat.admin_entry_matches(entry, platform_id, sender_id)
            for entry in admins
        )
        if not is_admin:
            logger.warning(
                "StickerPlugin 管理员校验未通过: platform=%s sender_id=%s admin_users=%s",
                platform_id,
                sender_id,
                admins,
            )
        return is_admin

    def _prune_missing(self, keyword: str) -> List[str]:
        """自修复：移除索引中物理文件已丢失的条目，返回仍存在的文件名列表。"""
        folder = self.data_dir / keyword
        existing: List[str] = []
        changed = False
        for name in list(self.index.get(keyword, [])):
            if (folder / name).is_file():
                existing.append(name)
            else:
                changed = True
                logger.warning("自修复：移除不存在的图片索引 %s/%s", keyword, name)
        if changed:
            if existing:
                self.index[keyword] = existing
            else:
                self.index.pop(keyword, None)
            self._save_index()
        return existing

    @staticmethod
    def _md5(path: Path, chunk_size: int = 1 << 20) -> str:
        """算文件 MD5。默认 1MB 分块：8KB 分块实测只有 254MB/s，1MB 是 630MB/s。"""
        digest = hashlib.md5()
        with open(path, "rb") as fp:
            for chunk in iter(lambda: fp.read(chunk_size), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _folder_md5s(self, keyword: str) -> dict:
        """返回该关键词目录的 {文件名: md5}，带缓存。

        缓存按 (size, mtime_ns) 校验，不只是文件名——同名文件被删后重建、内容变了，
        光看名字会拿到旧 MD5（用例 test_folder_md5s_recomputes_changed_content 覆盖）。
        缓存不读文件内容，只多一次 stat，因此删图/手工改/恢复备份都不需要显式失效。
        """
        folder = self.data_dir / keyword
        cache = self.__dict__.setdefault("_md5_cache", {})
        cached = cache.setdefault(keyword, {})
        store = self.__dict__.get("_store")
        current = {}
        try:
            for entry in folder.iterdir():
                try:
                    stat = entry.stat()
                except OSError:
                    continue
                if entry.is_file():
                    current[entry.name] = (stat.st_size, stat.st_mtime_ns)
        except OSError:
            current = {}

        if not cached and store is not None:
            # 冷启动用库里的 MD5 做种子：否则首次添加仍要把整个目录重算一遍。
            # 种子必须带上真实 (size, mtime_ns)，否则会被下面的校验判为失效又重算。
            try:
                for name, digest in store.md5s_of(keyword).items():
                    if name in current:
                        size, mtime_ns = current[name]
                        cached[name] = (digest, size, mtime_ns)
            except Exception as exc:
                logger.warning("读取 SQLite MD5 失败（将重算）：%s", exc)

        result = {}
        for name, (size, mtime_ns) in current.items():
            hit = cached.get(name)
            if hit and hit[1] == size and hit[2] == mtime_ns:
                result[name] = hit[0]
                continue
            try:
                digest = self._md5(folder / name)
            except OSError as exc:
                logger.warning("计算 MD5 失败（%s/%s）: %s", keyword, name, exc)
                continue
            result[name] = digest
            cached[name] = (digest, size, mtime_ns)

        for stale in [name for name in cached if name not in current]:
            cached.pop(stale, None)
        if store is not None:
            try:
                store.set_md5s(keyword, result)
            except Exception as exc:
                logger.warning("回写 SQLite MD5 失败：%s", exc)
        return result

    def _remember_md5(self, keyword: str, filename: str, digest: str) -> None:
        """新增文件后把 MD5 写进缓存（避免同一批次里对刚写的文件再算一次）。"""
        cache = self.__dict__.setdefault("_md5_cache", {})
        cached = cache.setdefault(keyword, {})
        try:
            stat = (self.data_dir / keyword / filename).stat()
        except OSError:
            cached.pop(filename, None)
            return
        cached[filename] = (digest, stat.st_size, stat.st_mtime_ns)

    @property
    def db_path(self) -> Path:
        """惰性路径：测试里直接改 data_dir 时不会写到真实目录。"""
        return self.data_dir / "index.db"

    def _md5_for_sync(self, keyword: str, filename: str):
        """给 Store.sync_index 用的增量 MD5 提供器：缓存里没有就返回 None（列留空后续补）。"""
        cache = self.__dict__.get("_md5_cache") or {}
        hit = (cache.get(keyword) or {}).get(filename)
        if not hit:
            return None, None, None
        digest = hit[0] if isinstance(hit, tuple) else hit
        try:
            stat_info = (self.data_dir / keyword / filename).stat()
            return digest, stat_info.st_size, Path(filename).suffix.lower()
        except OSError:
            return digest, None, Path(filename).suffix.lower()

    @staticmethod
    def _note_sqlite_race(exc: Exception) -> None:
        """把「并发竞态」与「真的配置错了」区分开，避免用户被误导。"""
        text = str(exc).lower()
        if any(key in text for key in ("locked", "duplicate column", "busy")):
            logger.warning(
                "这是并发打开数据库的竞态（不是配置问题）：另一实例可能正在迁移，"
                "本次以纯 JSON 运行，权重功能暂不可用；重启一次即可恢复"
            )

    def _init_storage(self) -> None:
        """建立 SQLite 存储（失败或 STICKER_STORAGE=json 时保持纯 JSON）。"""
        if _store_mod.storage_mode() == "json":
            logger.info("存储模式：json（STICKER_STORAGE=json，不启用 SQLite）")
            return
        try:
            store = _store_mod.Store(self.db_path)
        except Exception as exc:
            logger.error("打开 SQLite 失败，回落纯 JSON：%s", exc)
            self._note_sqlite_race(exc)
            return
        self._store = store
        try:
            counts = store.counts()
            json_images = sum(len(v) for v in self.index.values())
            if counts["images"] > 0 and json_images > counts["images"]:
                # JSON 比库新（json 模式期间新增、或上次写库失败）：以 JSON 为准重建库。
                # 反过来「库非空就无条件覆盖内存」会永久抹掉 JSON 领先的行（P1 审计 S1）。
                logger.warning(
                    "JSON(%d 张) 比 SQLite(%d 张) 新，按 JSON 重建库",
                    json_images,
                    counts["images"],
                )
                rebuilt = store.migrate(self.index, self._md5_for_sync)
                if rebuilt["images"] != json_images:
                    raise RuntimeError(
                        f"重建校验失败：JSON {json_images} 张 vs DB {rebuilt['images']} 张"
                    )
                counts = rebuilt
            if counts["images"] == 0:
                # 库空：把 JSON 索引迁移进来（幂等，迁移前先留一份 .bak）
                index_file = self.data_dir / "index.json"
                if index_file.exists():
                    try:
                        backup = index_file.with_suffix(".json.bak")
                        if not backup.exists():
                            backup.write_bytes(index_file.read_bytes())
                    except OSError:
                        pass
                expected = sum(len(v) for v in self.index.values())
                migrated = store.migrate(self.index, self._md5_for_sync)
                if migrated["images"] != expected:
                    raise RuntimeError(
                        f"迁移校验失败：JSON {expected} 张 vs DB {migrated['images']} 张"
                    )
                logger.info(
                    "迁移完成并校验通过：%d 关键词 / %d 张",
                    migrated["keywords"],
                    migrated["images"],
                )
            else:
                loaded = store.load_index()
                if loaded:
                    self.index = loaded
                    logger.info(
                        "索引已从 SQLite 载入：%d 关键词 / %d 张",
                        len(loaded),
                        sum(len(v) for v in loaded.values()),
                    )
        except Exception as exc:
            logger.error("SQLite 初始化失败，回落纯 JSON：%s", exc)
            self._note_sqlite_race(exc)
            try:
                # 迁移/校验失败会留下半份数据：清空内容并打标记，避免下次启动信它
                store.clear_content()
                store.conn.execute(
                    "INSERT OR REPLACE INTO meta(k, v) VALUES(?, ?)",
                    ("migration_failed", "1"),
                )
                store.conn.commit()
            except Exception:
                pass
            try:
                store.close()
            except Exception:
                pass
            self._store = None
            # DB 载入可能已覆盖过内存索引：回落时以 JSON 为准重新读一次
            self._load_index()

    # ---------------- 别名组 ----------------
    def _load_groups(self) -> None:
        """读取 keyword_groups.json（v3：组 → 成员列表；兼容 v1/v2）。

        v3 用"组"存成员，另建 关键词→组 的映射：
        解绑只要从组里删掉一个成员，其它成员的关系不受影响。
        """
        self.alias_groups = {}
        try:
            if self.alias_path.exists():
                raw = json.loads(self.alias_path.read_text(encoding="utf-8"))
                groups = (raw or {}).get("groups") if isinstance(raw, dict) else None
                if isinstance(groups, dict):
                    for key, payload in groups.items():
                        members: list = []
                        if isinstance(payload, list):          # v3
                            candidates = payload
                            primary = str(key).strip()
                        elif isinstance(payload, dict):        # v1/v2
                            primary = str(payload.get("primary") or key).strip()
                            candidates = payload.get("members") or payload.get("aliases") or []
                        else:
                            continue
                        for item in candidates:
                            text = str(item).strip()
                            if text and text not in members:
                                members.append(text)
                        # v3 的成员表是完整的：组键不在成员里说明它是历史残留，
                        # 不能再插回去，否则删掉的成员会"复活"（审计 M4）
                        if primary and primary not in members and not isinstance(payload, list):
                            members.insert(0, primary)
                        if len(members) >= 2:
                            self.alias_groups[primary] = members
        except (json.JSONDecodeError, OSError) as exc:
            logger.error("读取关键词绑定表失败（按未绑定处理）: %s", exc)
        self._refresh_alias_map()
        # 基线：区分"别的实例新增的组"和"我自己删掉的组"，否则合并会把删掉的又救回来
        self._groups_baseline = {k: list(v) for k, v in self.alias_groups.items()}

    def _refresh_alias_map(self) -> None:
        """重建 关键词→组 的映射（组名取首个成员，保证稳定）。"""
        mapping = {}
        for primary, members in self.alias_groups.items():
            # 组名自身也要进映射（手写/旧格式里成员列表可能不含主词）
            for member in (primary, *members):
                if str(member).strip():
                    mapping[str(member).strip()] = primary
        self.alias_map = mapping

    def _drop_alias_group(self, keyword: str) -> None:
        """关键词被删除时从所属组里摘掉它；组不足 2 人则解散。"""
        groups = self.__dict__.get("alias_groups") or {}
        snapshot = {k: list(v) for k, v in groups.items()}
        primary = self.alias_map.get(keyword)
        changed = False
        targets = {primary} if primary else set()
        targets |= {name for name in groups if keyword in groups[name]}
        for name in targets:
            if name not in groups:
                continue
            left = [m for m in groups[name] if m != keyword]
            groups.pop(name, None)
            if len(left) >= 2:
                # 组名取剩余第一个成员，避免出现"组名不在成员里"的幽灵组（审计 M4）
                groups[left[0]] = left
            changed = True
        if not changed:
            return
        self._refresh_alias_map()
        try:
            self._save_groups()
        except OSError as exc:
            # 与绑定/解绑一致：失败必须回滚内存，否则重启后行为反向（审计 S9）
            self.alias_groups = snapshot
            self._refresh_alias_map()
            logger.warning("清理关键词绑定失败（%s），已回滚: %s", keyword, exc)

    def _save_groups(self) -> None:
        # 读-改-写：两个实例各改一次时，后写者把磁盘上已存在的组合并进来，
        # 避免静默丢掉对方刚写的绑定（审计 M7）
        try:
            if self.alias_path.exists():
                disk = json.loads(self.alias_path.read_text(encoding="utf-8"))
                disk_groups = (disk or {}).get("groups") if isinstance(disk, dict) else None
                if isinstance(disk_groups, dict):
                    baseline = self.__dict__.get("_groups_baseline") or {}
                    for name, members in disk_groups.items():
                        name = str(name)
                        if name in self.alias_groups or name in baseline:
                            # 已知的组（包括我刚删掉的）不参与合并，避免把删除救回来
                            continue
                        if isinstance(members, list):
                            merged = [str(m) for m in members if str(m).strip()]
                        elif isinstance(members, dict):
                            merged = [
                                str(m)
                                for m in (members.get("members") or members.get("aliases") or [])
                                if str(m).strip()
                            ]
                        else:
                            continue
                        if len(merged) >= 2 and not set(merged) & set(self.alias_map):
                            self.alias_groups[name] = merged
                    self._refresh_alias_map()
        except (json.JSONDecodeError, OSError) as exc:
            logger.debug("保存绑定表前合并磁盘内容失败（忽略）：%s", exc)
        payload = {
            "version": 3,
            "groups": {
                primary: list(members)
                for primary, members in self.alias_groups.items()
            },
        }
        _atomic_write_json(self.alias_path, payload)
        self._groups_baseline = {k: list(v) for k, v in self.alias_groups.items()}

    def _group_members(self, keyword: str) -> list:
        """该关键词所在图池的成员（含自身），只保留索引里真实存在的。

        图池是并集语义：绑定后 来只A 与 来只B 都从成员合集里抽图，磁盘与索引都不动。
        """
        index = getattr(self, "index", None) or {}
        groups = getattr(self, "alias_groups", None) or {}
        primary = (getattr(self, "alias_map", None) or {}).get(keyword)
        if primary:
            members = list(groups.get(primary) or [])
            if primary not in members:
                members.insert(0, primary)
        else:
            members = [keyword]
        seen, resolved = set(), []
        for member in members:
            if member in seen:
                continue
            seen.add(member)
            if member in index:
                resolved.append(member)
        return resolved or [keyword]

    def _pool_pairs(self, keyword: str) -> list:
        """图池里的 (关键词, 文件名)，顺序稳定，列表/删图/发送/导出共用。

        这里是所有读取的唯一入口，所以路径穿越防护放在这里：索引里的文件名
        只要带分隔符或 .. 就一律跳过（否则 来只/删图/AI 工具都会被索引内容带出数据目录）。
        """
        pairs = []
        for member in self._group_members(keyword):
            for name in self.index.get(member) or []:
                text = str(name)
                if not text or text in (".", "..") or "/" in text or "\\" in text:
                    logger.warning("索引里有非法文件名，已跳过：%s/%s", member, name)
                    continue
                pairs.append((member, text))
        return pairs

    def _weight_of(self, keyword: str, filename: str) -> int:
        """图片权重：1 = 默认；0 = 永不发送。DB 不可用时一律按 1。"""
        store = self.__dict__.get("_store")
        if store is None:
            return 1
        try:
            return max(0, int(store.weight_of(keyword, filename)))
        except Exception as exc:
            logger.warning("读取权重失败（%s/%s）: %s", keyword, filename, exc)
            return 1

    def _pool_weights(self, keyword: str):
        """返回 (可选 pairs, 对应权重)；权重全为 0 时退回均匀，避免整池发不出图。"""
        pairs = [
            (member, name)
            for member, name in self._pool_pairs(keyword)
            if (self.data_dir / member / name).is_file()
        ]
        if not pairs:
            return [], []
        weights = [self._weight_of(member, name) for member, name in pairs]
        if sum(weights) <= 0:
            # 权重 0 的语义就是"永不发送"：整池都是 0 时不该硬发一张（审计 M3）
            logger.info("关键词 %s 的图池权重全为 0，视为无可发送图片", keyword)
            return [], []
        return pairs, weights

    def _pick_from_pool(self, keyword: str):
        """按权重从图池抽一张，返回 (关键词, 文件名) 或 None。"""
        pairs, weights = self._pool_weights(keyword)
        if not pairs:
            return None
        try:
            return random.choices(pairs, weights=weights, k=1)[0]
        except ValueError:      # 理论上不会发生，兜底均匀
            return random.choice(pairs)

    def _is_blocked(self, keyword: str) -> bool:
        """池内任一成员被屏蔽，整个池都不可用。"""
        blocked = getattr(self, "blocked_keywords", None) or set()
        return any(member in blocked for member in self._group_members(keyword))

    def _write_target(self, keyword: str) -> str:
        """新增图片落到组内第一个存在的主词，避免同一池分散到多个目录。"""
        members = self._group_members(keyword)
        return members[0] if members else keyword

    def _resolve_keyword(self, raw: str):
        """解析口：真关键词优先，其次别名。返回 (关键词或 None, 方式)。

        注意：这只解决"这个名字对应哪个词"，图池的并集读取用 _group_members。
        """
        text = (raw or "").strip()
        if not text:
            return None, "empty"
        index = getattr(self, "index", None) or {}
        alias_map = getattr(self, "alias_map", None) or {}
        if text in index:
            return text, "exact"
        target = alias_map.get(text)
        if target and target in index:
            return target, "alias"
        return None, "unknown"

    def _load_index(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if self.index_path.exists():
            try:
                raw = json.loads(self.index_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self.index = {
                        str(k): [str(x) for x in v if isinstance(x, str)]
                        for k, v in raw.items()
                        if isinstance(v, list)
                    }
            except (json.JSONDecodeError, OSError) as exc:
                logger.error("读取索引文件失败，将使用空索引: %s", exc)
                self.index = {}
        else:
            self.index = {}
            self._save_index()

    def _load_blocked(self):
        self.blocked_keywords = set()
        if self.blocked_path.exists():
            try:
                raw = json.loads(self.blocked_path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    self.blocked_keywords = {str(x) for x in raw if isinstance(x, str)}
            except (json.JSONDecodeError, OSError) as exc:
                logger.error("读取屏蔽列表失败: %s", exc)

    def _save_blocked(self):
        try:
            _atomic_write_json(self.blocked_path, sorted(self.blocked_keywords))
        except OSError as exc:
            logger.error("保存屏蔽列表失败: %s", exc)

    def _save_index(self):
        # JSON 镜像始终写：旧版本可读、备份格式不变、DB 故障时仍能降级
        try:
            _atomic_write_json(self.index_path, self.index)
        except OSError as exc:
            logger.error("保存索引失败: %s", exc)
        store = self.__dict__.get("_store")
        if store is not None:
            try:
                store.sync_index(self.index, self._md5_for_sync)
            except Exception as exc:
                logger.error("写入 SQLite 失败（JSON 镜像仍有效）: %s", exc)

    def _check_storage(self):
        """启动时检查一次并告警（真正的拦截在 _enforce_storage，每次新增前调用）。"""
        usage = self._storage_usage()
        if usage["used_mb"] > usage["limit_mb"]:
            logger.warning(
                "表情包存储已超过 %dMB（当前 %.1fMB，共 %d 张；备份另占 %.1fMB / %d 份），请清理",
                usage["limit_mb"],
                usage["used_mb"],
                usage["files"],
                usage["backup_mb"],
                usage["backup_count"],
            )
