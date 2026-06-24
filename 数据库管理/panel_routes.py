"""panel_routes.py — Web 面板 HTTP 路由

所有路由以 /api/ext/dbmanager/ 开头, 由 web/api.py 动态分发。
本模块在 main.py 中被 import 即触发 @register_route 注册。
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from aiohttp import web

from core.base.logger import PLUGIN, report_error
from core.plugin.web_pages import register_route

from .core_config import store as cfg_store
from .core_backup import (
    do_full_backup, do_incremental_backup, list_backups, get_backup_info,
    delete_backup,
)
from .core_export import (
    list_framework_databases, do_export, list_exports, read_export_file,
    delete_export, SUPPORTED_FORMATS,
)
from .core_reader import (
    read_backup_manifest, list_backup_files, preview_backup_database,
    parse_export_content, browse_backup_tree,
)
from .core_checker import check_backup, check_all_backups
from .core_crypto import crypto_status, constant_time_equal
from .core_paths import (
    get_path_info, init_paths, normalize_path, resolve_backup_dir,
    resolve_framework_data_dir,
)

_API = '/api/ext/dbmanager'


def _json(data: Any, status: int = 200) -> web.Response:
    return web.json_response(data, status=status)


def _err(msg: str, status: int = 400, **extra: Any) -> web.Response:
    return _json({'ok': False, 'error': msg, **extra}, status=status)


# ==================== 配置 ====================

@register_route('GET', f'{_API}/config', auth=True)
async def get_config(request: web.Request) -> web.Response:
    await cfg_store.maybe_reload()
    cfg = cfg_store.get_all()
    # 同时返回原始值 (未经路径解析), 便于面板显示用户实际填写的内容
    raw = cfg_store.get_all_raw()
    cfg['backup_dir_raw'] = raw.get('backup_dir', '')
    cfg['framework_data_dir_raw'] = raw.get('framework_data_dir', '')
    # 不返回明文密码, 只返回是否已设置
    cfg['backup_password_set'] = bool(cfg.get('backup_password'))
    cfg['access_token_set'] = bool(cfg.get('access_token'))
    cfg.pop('backup_password', None)
    cfg.pop('access_token', None)
    cfg['paths_ok'] = cfg_store.is_paths_ok()
    return _json({'ok': True, 'config': cfg})


@register_route('POST', f'{_API}/config', auth=True)
async def save_config(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return _err('请求体不是有效 JSON')
    updates: dict[str, Any] = {}
    allowed_keys = {
        'backup_dir', 'framework_data_dir', 'auto_backup_enabled',
        'auto_backup_interval_hours', 'max_full_backups', 'max_incremental_backups',
        'encrypt_backups', 'backup_password', 'export_dir_name',
        'default_export_format', 'export_page_size', 'verify_on_backup',
        'access_token', 'owner_only_cli', 'log_operations',
    }
    for k, v in body.items():
        if k in allowed_keys:
            # 路径项允许传空字符串 (表示使用默认值/环境变量)
            if k in ('backup_dir', 'framework_data_dir') and v == '':
                updates[k] = ''
            else:
                updates[k] = v
    if not updates:
        return _err('没有可更新的配置项')
    await cfg_store.set_many(updates)
    return _json({'ok': True, 'updated': list(updates.keys()), 'paths_ok': cfg_store.is_paths_ok()})


# ==================== 路径诊断 ====================

@register_route('GET', f'{_API}/paths', auth=True)
async def api_path_info(request: web.Request) -> web.Response:
    """返回路径诊断信息 (环境变量、推断路径、平台信息)。"""
    info = get_path_info()
    await cfg_store.maybe_reload()
    info['resolved_backup_dir'] = cfg_store.get('backup_dir')
    info['resolved_framework_data_dir'] = cfg_store.get('framework_data_dir')
    info['paths_ok'] = cfg_store.is_paths_ok()
    return _json({'ok': True, 'paths': info})


@register_route('POST', f'{_API}/paths/init', auth=True)
async def api_paths_init(request: web.Request) -> web.Response:
    """手动触发路径初始化 (创建目录、校验可访问性)。"""
    await cfg_store.maybe_reload()
    backup_dir = cfg_store.get('backup_dir')
    framework_dir = cfg_store.get('framework_data_dir')
    result = await asyncio.to_thread(init_paths, backup_dir, framework_dir)
    return _json(result)


# ==================== 加密状态 ====================

@register_route('GET', f'{_API}/crypto-status', auth=True)
async def get_crypto_status(request: web.Request) -> web.Response:
    return _json({'ok': True, 'status': crypto_status()})


# ==================== 备份 ====================

@register_route('GET', f'{_API}/backups', auth=True)
async def api_list_backups(request: web.Request) -> web.Response:
    await cfg_store.maybe_reload()
    backup_root = cfg_store.get('backup_dir')
    if not backup_root:
        return _err('备份目录未配置')
    return _json({'ok': True, 'backups': list_backups(backup_root)})


@register_route('GET', f'{_API}/backup_detail', auth=True)
async def api_backup_detail(request: web.Request) -> web.Response:
    await cfg_store.maybe_reload()
    backup_root = cfg_store.get('backup_dir')
    kind = request.query.get('kind', '')
    name = request.query.get('name', '')
    if kind not in ('full', 'incremental'):
        return _err('kind 必须为 full 或 incremental')
    info = get_backup_info(backup_root, kind, name)
    if not info:
        return _err('备份不存在', 404)
    return _json({'ok': True, 'backup': info})


@register_route('POST', f'{_API}/backup/full', auth=True)
async def api_full_backup(request: web.Request) -> web.Response:
    try:
        result = await do_full_backup()
    except Exception as e:
        report_error(PLUGIN, '数据库管理/面板', e, context={'op': 'full_backup'})
        return _err(f'备份失败: {e}', 500)
    return _json(result, 200 if result.get('ok') else 500)


@register_route('POST', f'{_API}/backup/incremental', auth=True)
async def api_incremental_backup(request: web.Request) -> web.Response:
    try:
        result = await do_incremental_backup()
    except Exception as e:
        report_error(PLUGIN, '数据库管理/面板', e, context={'op': 'incremental_backup'})
        return _err(f'备份失败: {e}', 500)
    return _json(result, 200 if result.get('ok') else 500)


@register_route('DELETE', f'{_API}/backup_delete', auth=True)
async def api_delete_backup(request: web.Request) -> web.Response:
    await cfg_store.maybe_reload()
    backup_root = cfg_store.get('backup_dir')
    kind = request.query.get('kind', '')
    name = request.query.get('name', '')
    if kind not in ('full', 'incremental'):
        return _err('kind 必须为 full 或 incremental')
    try:
        ok = await delete_backup(backup_root, kind, name)
    except Exception as e:
        return _err(f'删除失败: {e}', 500)
    if not ok:
        return _err('备份不存在或删除失败', 404)
    return _json({'ok': True})


# ==================== 检查 ====================

@register_route('GET', f'{_API}/check/all', auth=True)
async def api_check_all(request: web.Request) -> web.Response:
    await cfg_store.maybe_reload()
    backup_root = cfg_store.get('backup_dir')
    password = request.query.get('password', '') or cfg_store.get('backup_password', '')
    try:
        result = await asyncio.to_thread(check_all_backups, backup_root, password)
    except Exception as e:
        return _err(f'检查失败: {e}', 500)
    return _json(result)


@register_route('GET', f'{_API}/check_one', auth=True)
async def api_check_one(request: web.Request) -> web.Response:
    await cfg_store.maybe_reload()
    backup_root = cfg_store.get('backup_dir')
    kind = request.query.get('kind', '')
    name = request.query.get('name', '')
    password = request.query.get('password', '') or cfg_store.get('backup_password', '')
    if kind not in ('full', 'incremental'):
        return _err('kind 必须为 full 或 incremental')
    try:
        report = await asyncio.to_thread(check_backup, backup_root, kind, name, password)
    except Exception as e:
        return _err(f'检查失败: {e}', 500)
    return _json(report)


# ==================== 读取 / 预览 ====================

@register_route('GET', f'{_API}/browse', auth=True)
async def api_browse(request: web.Request) -> web.Response:
    await cfg_store.maybe_reload()
    backup_root = cfg_store.get('backup_dir')
    return _json(browse_backup_tree(backup_root))


@register_route('GET', f'{_API}/manifest', auth=True)
async def api_manifest(request: web.Request) -> web.Response:
    await cfg_store.maybe_reload()
    backup_root = cfg_store.get('backup_dir')
    kind = request.query.get('kind', '')
    name = request.query.get('name', '')
    return _json(read_backup_manifest(backup_root, kind, name))


@register_route('GET', f'{_API}/files', auth=True)
async def api_files(request: web.Request) -> web.Response:
    await cfg_store.maybe_reload()
    backup_root = cfg_store.get('backup_dir')
    kind = request.query.get('kind', '')
    name = request.query.get('name', '')
    return _json({'ok': True, 'files': list_backup_files(backup_root, kind, name)})


@register_route('GET', f'{_API}/preview', auth=True)
async def api_preview(request: web.Request) -> web.Response:
    await cfg_store.maybe_reload()
    backup_root = cfg_store.get('backup_dir')
    kind = request.query.get('kind', '')
    name = request.query.get('name', '')
    db_relpath = request.query.get('db', '')
    table = request.query.get('table', '')
    page = int(request.query.get('page', '1'))
    page_size = int(request.query.get('page_size', '50'))
    password = request.query.get('password', '') or cfg_store.get('backup_password', '')
    if not db_relpath:
        return _err('缺少 db 参数')
    result = await asyncio.to_thread(
        preview_backup_database, backup_root, kind, name, db_relpath, table, page, page_size, password
    )
    return _json(result)


# ==================== 导出 ====================

@register_route('GET', f'{_API}/databases', auth=True)
async def api_databases(request: web.Request) -> web.Response:
    await cfg_store.maybe_reload()
    framework_dir = cfg_store.get('framework_data_dir')
    return _json({'ok': True, 'databases': await asyncio.to_thread(list_framework_databases, framework_dir)})


@register_route('GET', f'{_API}/exports', auth=True)
async def api_list_exports(request: web.Request) -> web.Response:
    await cfg_store.maybe_reload()
    backup_root = cfg_store.get('backup_dir')
    return _json({'ok': True, 'exports': list_exports(backup_root)})


@register_route('POST', f'{_API}/export', auth=True)
async def api_export(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return _err('请求体不是有效 JSON')
    db = body.get('db', '')
    table = body.get('table', '')
    fmt = body.get('format', 'json')
    where = body.get('where', '')
    limit = int(body.get('limit', 0) or 0)
    offset = int(body.get('offset', 0) or 0)
    if not db or not table:
        return _err('缺少 db 或 table 参数')
    result = await do_export(db, table, fmt, where, limit, offset)
    return _json(result, 200 if result.get('ok') else 400)


@register_route('GET', f'{_API}/export_read', auth=True)
async def api_read_export(request: web.Request) -> web.Response:
    await cfg_store.maybe_reload()
    backup_root = cfg_store.get('backup_dir')
    filename = request.query.get('filename', '')
    max_chars = int(request.query.get('max_chars', '50000'))
    result = await asyncio.to_thread(read_export_file, backup_root, filename, max_chars)
    return _json(result, 200 if result.get('ok') else 404)


@register_route('POST', f'{_API}/exports/parse', auth=True)
async def api_parse_export(request: web.Request) -> web.Response:
    """解析已上传的导出文件内容 (前端传 filename, 后端读取并解析)。"""
    try:
        body = await request.json()
    except Exception:
        return _err('请求体不是有效 JSON')
    filename = body.get('filename', '')
    await cfg_store.maybe_reload()
    backup_root = cfg_store.get('backup_dir')
    raw = await asyncio.to_thread(read_export_file, backup_root, filename, 5_000_000)
    if not raw.get('ok'):
        return _json(raw, 404)
    parsed = parse_export_content(filename, raw['content'])
    return _json({**parsed, 'filename': filename, 'size': raw.get('size', 0)})


@register_route('DELETE', f'{_API}/export_delete', auth=True)
async def api_delete_export(request: web.Request) -> web.Response:
    await cfg_store.maybe_reload()
    backup_root = cfg_store.get('backup_dir')
    filename = request.query.get('filename', '')
    try:
        ok = await delete_export(backup_root, filename)
    except Exception as e:
        return _err(f'删除失败: {e}', 500)
    if not ok:
        return _err('文件不存在', 404)
    return _json({'ok': True})


# ==================== 概览 ====================

@register_route('GET', f'{_API}/overview', auth=True)
async def api_overview(request: web.Request) -> web.Response:
    """概览: 备份数量、导出数量、磁盘占用、加密状态。"""
    await cfg_store.maybe_reload()
    backup_root = cfg_store.get('backup_dir')
    backups = list_backups(backup_root) if backup_root else {'full': [], 'incremental': []}
    exports = list_exports(backup_root) if backup_root else []
    full_size = sum(b.get('size', 0) for b in backups.get('full', []))
    incr_size = sum(b.get('size', 0) for b in backups.get('incremental', []))
    export_size = sum(e.get('size', 0) for e in exports)
    return _json({
        'ok': True,
        'full_backup_count': len(backups.get('full', [])),
        'incremental_backup_count': len(backups.get('incremental', [])),
        'export_count': len(exports),
        'full_size': full_size,
        'incremental_size': incr_size,
        'export_size': export_size,
        'total_size': full_size + incr_size + export_size,
        'crypto': crypto_status(),
        'config_loaded': True,
    })
