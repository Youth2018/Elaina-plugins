"""core_config.py — 配置管理与热重载

框架文件监视器只看 .py, data/config.yaml 需自行 mtime 轮询。
本模块封装带热重载的配置存储。

路径策略 (跨平台兼容):
  - backup_dir / framework_data_dir 默认值由 core_paths 模块动态推导
  - 配置文件中可使用 ~ / ${ENV_VAR} / 相对路径 / 绝对路径
  - 读取时自动规范化为绝对路径
  - 环境变量 ELAINA_BACKUP_DIR / ELAINA_DATA_DIR 优先级最高
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

import core.plugin.context as _ctx_mod

from .core_paths import (
    normalize_path,
    resolve_backup_dir,
    resolve_framework_data_dir,
    get_default_backup_dir,
    get_framework_data_dir,
    init_paths,
    ensure_dir,
)

_ctx = _ctx_mod.ctx

# 默认配置: 路径相关项留空字符串, 由 core_paths 动态推导
# 这样配置文件首次创建时不会写入硬编码绝对路径, 而是依赖环境变量或框架根推断
DEFAULT_CONFIG: dict[str, Any] = {
    # 备份设置 (空字符串 = 由 core_paths 推导, 支持环境变量覆盖)
    'backup_dir': '',
    'framework_data_dir': '',
    'auto_backup_enabled': False,
    'auto_backup_interval_hours': 24,
    'max_full_backups': 10,
    'max_incremental_backups': 30,
    'encrypt_backups': False,
    'backup_password': '',
    # 导出设置
    'export_dir_name': 'exports',
    'default_export_format': 'json',
    'export_page_size': 1000,
    # 检查设置
    'verify_on_backup': True,
    # 访问控制
    'access_token': '',
    'owner_only_cli': True,
    # 日志
    'log_operations': True,
}


class ConfigStore:
    """带 mtime 热重载的配置存储 (线程安全 via lock)。

    路径项在 get() 时动态解析:
      1. 环境变量 ELAINA_BACKUP_DIR / ELAINA_DATA_DIR 优先
      2. 配置文件中的 backup_dir / framework_data_dir (规范化)
      3. core_paths 推导的默认值 (框架根同级 backup/, 框架根/data)
    """

    def __init__(self) -> None:
        self._cfg: dict[str, Any] = dict(DEFAULT_CONFIG)
        self._mtime: float = 0.0
        self._path: str = ''
        self._lock = asyncio.Lock()
        self._loaded = False
        self._paths_ok: bool | None = None  # 路径初始化状态缓存

    async def init(self) -> None:
        """初始化: 确保配置文件存在并加载。"""
        self._path = _ctx.get_data_path('数据库管理.yaml')
        # ensure_config 会补齐缺项并返回完整 dict
        try:
            self._cfg = _ctx.ensure_config(DEFAULT_CONFIG, '数据库管理.yaml')
        except Exception:
            self._cfg = dict(DEFAULT_CONFIG)
        try:
            self._mtime = os.path.getmtime(self._path)
        except OSError:
            self._mtime = 0.0
        self._loaded = True
        # 首次加载时初始化路径
        await self._ensure_paths()

    async def _ensure_paths(self) -> None:
        """确保备份目录与框架数据目录存在并可访问。"""
        backup_dir = self.get('backup_dir')
        framework_dir = self.get('framework_data_dir')
        result = init_paths(backup_dir, framework_dir)
        self._paths_ok = result['ok']
        if result['errors']:
            from core.base.logger import PLUGIN, get_logger
            log = get_logger(PLUGIN, '数据库管理/配置')
            for err in result['errors']:
                log.error(f'路径初始化: {err}')
            for warn in result.get('warnings', []):
                log.warning(f'路径初始化: {warn}')
        else:
            from core.base.logger import PLUGIN, get_logger
            log = get_logger(PLUGIN, '数据库管理/配置')
            log.info(f'路径就绪: backup={result["backup_dir"]}, data={result["framework_data_dir"]}')
            if result.get('warnings'):
                for warn in result['warnings']:
                    log.warning(f'路径警告: {warn}')

    async def maybe_reload(self, force: bool = False) -> None:
        """检查 mtime, 变化时重新加载 (零开销返回)。"""
        if not self._loaded:
            await self.init()
            return
        try:
            mt = os.path.getmtime(self._path)
        except OSError:
            return
        if not force and mt == self._mtime:
            return
        cfg = await _ctx.read_config_async('数据库管理.yaml') or {}
        async with self._lock:
            merged = dict(DEFAULT_CONFIG)
            merged.update(cfg)
            self._cfg = merged
            self._mtime = mt
        # 配置变更后重新检查路径
        self._paths_ok = None
        await self._ensure_paths()

    def get(self, key: str, default: Any = None) -> Any:
        """同步读 (返回当前内存中的值)。

        对于路径项 (backup_dir / framework_data_dir), 自动解析:
          1. 环境变量优先
          2. 配置文件值 (规范化)
          3. core_paths 默认值
        """
        if key == 'backup_dir':
            configured = self._cfg.get('backup_dir', '')
            return resolve_backup_dir(configured or None)
        if key == 'framework_data_dir':
            configured = self._cfg.get('framework_data_dir', '')
            return resolve_framework_data_dir(configured or None)
        return self._cfg.get(key, default if default is not None else DEFAULT_CONFIG.get(key))

    def get_raw(self, key: str, default: Any = None) -> Any:
        """读取配置原始值 (不经过路径解析)。"""
        return self._cfg.get(key, default if default is not None else DEFAULT_CONFIG.get(key))

    def get_all(self) -> dict[str, Any]:
        """返回所有配置 (路径项已解析)。"""
        result = dict(self._cfg)
        result['backup_dir'] = self.get('backup_dir')
        result['framework_data_dir'] = self.get('framework_data_dir')
        return result

    def get_all_raw(self) -> dict[str, Any]:
        """返回所有配置原始值 (路径项未解析)。"""
        return dict(self._cfg)

    def is_paths_ok(self) -> bool | None:
        """返回路径初始化状态 (None=未检查, True=OK, False=有错误)。"""
        return self._paths_ok

    async def set(self, key: str, value: Any) -> None:
        """写单个配置项并持久化。

        路径项会先规范化再保存。
        """
        if key in ('backup_dir', 'framework_data_dir') and value:
            value = normalize_path(value)
        async with self._lock:
            self._cfg[key] = value
            await _ctx.save_config_async(dict(self._cfg), '数据库管理.yaml')
            try:
                self._mtime = os.path.getmtime(self._path)
            except OSError:
                pass
        # 路径变更后重新检查
        if key in ('backup_dir', 'framework_data_dir'):
            self._paths_ok = None
            await self._ensure_paths()

    async def set_many(self, updates: dict[str, Any]) -> None:
        """批量写配置。"""
        normalized = dict(updates)
        for k in ('backup_dir', 'framework_data_dir'):
            if k in normalized and normalized[k]:
                normalized[k] = normalize_path(normalized[k])
        async with self._lock:
            self._cfg.update(normalized)
            await _ctx.save_config_async(dict(self._cfg), '数据库管理.yaml')
            try:
                self._mtime = os.path.getmtime(self._path)
            except OSError:
                pass
        # 路径变更后重新检查
        if any(k in ('backup_dir', 'framework_data_dir') for k in updates):
            self._paths_ok = None
            await self._ensure_paths()


# 全局单例
store = ConfigStore()
