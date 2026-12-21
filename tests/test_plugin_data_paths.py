"""数据目录迁到 AstrBot 插件数据目录：路径解析 + 旧位置一次性迁移。

背景：1.12.x 把数据写在 data/stickers/、data/sticker_backups/、data/sticker_menu_cache/
与 data/config/sticker_plugin_config.json；宿主的备份/迁移按 data/plugin_data/ 收，
散在 data/ 根下的不受管。1.13.0 起统一到 data/plugin_data/sticker_plugin/。
"""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from conftest import import_main


@pytest.fixture
def rooted(tmp_path, monkeypatch):
    """把 ASTRBOT_ROOT 指到 tmp_path，返回 (main, data_base)。"""
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    main = import_main()
    return main, tmp_path / "data"


def _seed_legacy(base: Path) -> None:
    (base / "stickers" / "猫").mkdir(parents=True)
    (base / "stickers" / "猫" / "a.jpg").write_bytes(b"img")
    (base / "stickers" / "index.json").write_text("{\"猫\": [\"a.jpg\"]}", encoding="utf-8")
    (base / "sticker_backups").mkdir(parents=True)
    (base / "sticker_backups" / "b.zip").write_bytes(b"zip")
    (base / "sticker_menu_cache").mkdir(parents=True)
    (base / "sticker_menu_cache" / "menu-x.png").write_bytes(b"png")
    (base / "config").mkdir(parents=True)
    (base / "config" / "sticker_plugin_config.json").write_text(
        "{\"admin_users\": []}", encoding="utf-8"
    )


def test_resolved_paths_are_under_plugin_data(rooted):
    main, base = rooted
    root = base / "plugin_data" / "sticker_plugin"
    assert main._resolve_data_dir() == root / "stickers"
    assert main._resolve_config_path() == root / "config" / "sticker_plugin_config.json"
    assert main._resolve_data_dir().parent == main._plugin_data_root()


def test_backup_root_and_menu_cache_derive_from_new_root(rooted):
    """既定设计不变：备份/菜单缓存仍是 data_dir 的兄弟目录。"""
    main, base = rooted
    data_dir = main._resolve_data_dir()
    assert data_dir.parent / "sticker_backups" == base / "plugin_data" / "sticker_plugin" / "sticker_backups"
    assert data_dir.parent / "sticker_menu_cache" == base / "plugin_data" / "sticker_plugin" / "sticker_menu_cache"


def test_migrate_moves_all_legacy_locations(rooted):
    main, base = rooted
    _seed_legacy(base)

    main._migrate_legacy_storage()

    root = base / "plugin_data" / "sticker_plugin"
    assert (root / "stickers" / "猫" / "a.jpg").read_bytes() == b"img"
    assert (root / "stickers" / "index.json").is_file()
    assert (root / "sticker_backups" / "b.zip").read_bytes() == b"zip"
    assert (root / "sticker_menu_cache" / "menu-x.png").is_file()
    assert (root / "config" / "sticker_plugin_config.json").is_file()
    for old in ("stickers", "sticker_backups", "sticker_menu_cache",
                "config/sticker_plugin_config.json"):
        assert not (base / old).exists(), f"旧位置应已搬走：{old}"
    assert (base / "config").is_dir(), "data/config 目录本身是宿主的，只搬走那一个文件"


def test_migrate_is_idempotent(rooted):
    main, base = rooted
    _seed_legacy(base)
    main._migrate_legacy_storage()
    main._migrate_legacy_storage()
    assert (base / "plugin_data" / "sticker_plugin" / "stickers" / "猫" / "a.jpg").is_file()


def test_migrate_does_not_overwrite_existing_new_data(rooted):
    main, base = rooted
    new = base / "plugin_data" / "sticker_plugin" / "stickers" / "新词"
    new.mkdir(parents=True)
    (new / "new.jpg").write_bytes(b"new")
    (base / "stickers" / "旧词").mkdir(parents=True)
    (base / "stickers" / "旧词" / "old.jpg").write_bytes(b"old")

    main._migrate_legacy_storage()

    assert (new / "new.jpg").is_file(), "新数据不能被覆盖"
    assert (base / "stickers" / "旧词" / "old.jpg").is_file(), "目标已存在时旧数据必须原地不动"


def test_migrate_noop_creates_nothing_when_no_legacy(rooted):
    main, base = rooted
    main._migrate_legacy_storage()
    assert not (base / "plugin_data" / "sticker_plugin").exists()


def test_init_calls_migration_before_resolving_paths(rooted):
    """接线检查：迁移必须在 __init__ 里真的被调用（否则老数据永远读不到）。"""
    main, _ = rooted
    src = inspect.getsource(main.StickerPlugin.__init__)
    assert "_migrate_legacy_storage()" in src
    assert src.index("_migrate_legacy_storage()") < src.index("_resolve_config_path()")


def test_cross_device_partial_copy_does_not_leave_partial_target(rooted, monkeypatch):
    """跨盘复制中途失败：不能留下半满的 dst，否则下次启动 dst.exists() 跳过、永久缺文件。"""
    import errno as _errno
    import os as _os

    main, base = rooted
    _seed_legacy(base)

    with monkeypatch.context() as m:
        def fake_rename(src, dst):
            raise OSError(_errno.EXDEV, "cross-device link")

        def fake_copytree(src, dst, **kw):
            _os.makedirs(dst, exist_ok=True)
            (Path(dst) / "partial.txt").write_text("x", encoding="utf-8")
            raise OSError(_errno.ENOSPC, "no space left")

        m.setattr(main.os, "rename", fake_rename)
        m.setattr(main.shutil, "copytree", fake_copytree)
        main._migrate_legacy_storage()

    root = base / "plugin_data" / "sticker_plugin"
    assert not (root / "stickers").exists(), "失败后目标不能出现"
    assert (base / "stickers" / "猫" / "a.jpg").is_file(), "源必须完好"
    assert list(root.glob(".stickers.migrating.*")) == [], "临时目录必须清掉"

    main._migrate_legacy_storage()  # 换回正常实现能重试成功
    assert (root / "stickers" / "猫" / "a.jpg").is_file()
    assert not (base / "stickers").exists()


def test_fallback_to_relative_data_when_astrbot_missing(monkeypatch):
    """get_astrbot_data_path 不可用时回退 Path("data")，仍落在 plugin_data/<插件名>。"""
    import sys

    monkeypatch.setitem(sys.modules, "astrbot.core.utils.astrbot_path", None)
    main = import_main()
    assert main._plugin_data_base() == Path("data")
    assert main._plugin_data_root() == Path("data") / "plugin_data" / "sticker_plugin"
    assert main._resolve_data_dir() == Path("data") / "plugin_data" / "sticker_plugin" / "stickers"


def test_init_e2e_reads_migrated_config_and_index(rooted):
    """端到端：旧配置/旧索引必须经 __init__ 的迁移后才能被读进来（不是源码顺序断言）。"""
    main, base = rooted
    _seed_legacy(base)

    class _Ctx:
        def __init__(self):
            self.web_apis = []

        def register_web_api(self, *args, **kwargs):
            self.web_apis.append(args)

    bot = main.StickerPlugin(_Ctx())
    assert bot.data_dir == base / "plugin_data" / "sticker_plugin" / "stickers"
    assert "猫" in bot.index and bot.index["猫"] == ["a.jpg"]
    assert isinstance(bot.config, dict)
    assert bot.config.get("admin_users") == []
    assert not (base / "stickers").exists()
