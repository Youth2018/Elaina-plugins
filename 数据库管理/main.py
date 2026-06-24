"""数据库管理 — ElainaBot v2 数据库管理插件

功能模块:
  1. 数据库备份模块 — 完整备份 (VACUUM INTO) + 增量备份 + 版本管理 + 可选加密
  2. 数据导出模块 — SQL/JSON/CSV/XML 四格式, 表级/记录级, 条件过滤
  3. 数据读取模块 — 备份预览, 导出文件解析, 目录浏览
  4. 数据检查模块 — 哈希校验 + SQLite integrity_check + 一致性检查 + 报告
  5. 用户界面     — CLI 指令 + Web 管理面板 (数据库管理-panel.html)
  6. 系统特性     — 完整日志, AES 加密, 访问控制, 异常恢复

CLI 指令 (默认仅主人可用):
  数据库管理            显示帮助菜单
  数据库备份            执行完整备份
  增量备份              执行增量备份 (需先有完整备份)
  备份列表              列出所有备份
  检查全部备份          检查所有备份完整性
  检查备份 <kind> <name> 检查指定备份 (kind: full/incremental)
  导出数据 <db> <table> [格式]  导出表 (格式: sql/json/csv/xml, 默认 json)
  导出列表              列出所有导出文件

备份保存到: 框架同级 backup/ 目录 (可在 Web 面板配置, 支持 ELAINA_BACKUP_DIR 环境变量)
"""

from __future__ import annotations

import asyncio
import os
import re
from typing import Any

from core.base.logger import PLUGIN, get_logger, report_error
from core.plugin.decorators import handler, on_load, on_unload
from core.plugin.web_pages import register_page, unregister_page

# 导入子模块 (触发 @register_route 注册)
# 使用相对导入 (框架作为包 plugins.数据库管理 加载)
from . import panel_routes  # noqa: F401
from .core_config import store as cfg_store
from .core_backup import (
    do_full_backup, do_incremental_backup, list_backups, get_backup_info,
)
from .core_export import do_export, list_exports, SUPPORTED_FORMATS
from .core_checker import check_backup, check_all_backups
from .core_crypto import crypto_status
from .core_paths import get_path_info, init_paths, get_framework_root

__plugin_meta__ = {
    'name': '数据库管理',
    'author': 'ElainaBot',
    'description': '数据库备份(完整/增量)+多格式导出(SQL/JSON/CSV/XML)+数据读取预览+完整性检查+Web面板+加密',
    'version': '1.0.0',
    'github': 'https://github.com/ElainaCore/Elaina-plugins',
    'license': 'MIT',
}

log = get_logger(PLUGIN, '数据库管理')

_BASE = os.path.dirname(os.path.abspath(__file__))
_HTML_PATH = os.path.join(_BASE, '数据库管理-panel.html')
_PAGE_KEY = 'db-manager'

# 后台任务引用 (防 GC)
_scheduler_task: asyncio.Task | None = None
_tasks: set[asyncio.Task] = set()


# ==================== 工具函数 ====================

def _fmt_size(n: int) -> str:
    """字节大小格式化。"""
    if n < 1024:
        return f'{n} B'
    if n < 1024 ** 2:
        return f'{n / 1024:.1f} KB'
    if n < 1024 ** 3:
        return f'{n / 1024 ** 2:.2f} MB'
    return f'{n / 1024 ** 3:.2f} GB'


def _check_owner(event) -> bool:
    """检查是否为 owner (CLI 访问控制)。"""
    owner_only = cfg_store.get('owner_only_cli', True)
    if not owner_only:
        return True
    # 从 event.raw 取 author.id, 与框架 owner_ids 比对
    try:
        from core.base.config import cfg as _cfg
        owners = _cfg.get('bot', 'owner_ids') or []
        if event.user_id in owners:
            return True
    except Exception:
        pass
    return False


async def _require_owner(event) -> bool:
    """主人校验, 失败时回复提示。"""
    await cfg_store.maybe_reload()
    if _check_owner(event):
        return True
    await event.reply('⛔ 此操作仅限主人使用', msg_type=0)
    return False


# ==================== CLI 指令 ====================

@handler(r'^数据库管理$', name='数据库管理菜单', desc='显示数据库管理插件帮助菜单', owner_only=True)
async def cmd_menu(event, match):
    if not await _require_owner(event):
        return
    menu = (
        '🗄️ **数据库管理**\n\n'
        '**备份操作**\n'
        '• `数据库备份` — 执行完整备份\n'
        '• `增量备份` — 执行增量备份\n'
        '• `备份列表` — 查看所有备份\n\n'
        '**检查操作**\n'
        '• `检查全部备份` — 检查所有备份完整性\n'
        '• `检查备份 <full|incr> <名称>` — 检查指定备份\n\n'
        '**导出操作**\n'
        '• `导出数据 <库路径> <表> [格式]` — 导出表数据\n'
        '  格式: sql/json/csv/xml (默认 json)\n'
        '• `导出列表` — 查看所有导出文件\n\n'
        '**路径诊断**\n'
        '• `数据库路径` — 显示路径配置与跨平台兼容性信息\n\n'
        '> 完整功能请访问 Web 面板「数据库管理」'
    )
    await event.reply(menu)


@handler(r'^数据库路径$', name='数据库路径诊断', desc='显示路径配置与跨平台信息', owner_only=True)
async def cmd_paths(event, match):
    if not await _require_owner(event):
        return
    await cfg_store.maybe_reload()
    info = get_path_info()
    paths_ok = cfg_store.is_paths_ok()
    backup_dir = cfg_store.get('backup_dir')
    framework_dir = cfg_store.get('framework_data_dir')
    status_emoji = '✅' if paths_ok else ('⚠️' if paths_ok is False else '❓')
    paths_status = '✅ 就绪' if paths_ok else '⚠️ 异常, 请检查面板配置'
    fw_root = info['framework_root']
    env_fw = info['env_ELAINA_FRAMEWORK_ROOT'] or '(未设置)'
    env_data = info['env_ELAINA_DATA_DIR'] or '(未设置)'
    env_bk = info['env_ELAINA_BACKUP_DIR'] or '(未设置)'
    msg = (
        f'{status_emoji} **数据库路径诊断**\n\n'
        f'**解析后路径**\n'
        f'• 框架根: `{fw_root}`\n'
        f'• 框架数据: `{framework_dir}`\n'
        f'• 备份目录: `{backup_dir}`\n\n'
        f'**环境变量覆盖**\n'
        f'• ELAINA_FRAMEWORK_ROOT: `{env_fw}`\n'
        f'• ELAINA_DATA_DIR: `{env_data}`\n'
        f'• ELAINA_BACKUP_DIR: `{env_bk}`\n\n'
        f'**运行环境**\n'
        f"• 系统: {info['platform']} ({info['os_name']})\n"
        f"• 分隔符: `{info['os_sep']}`\n"
        f"• Python: {info['python_version']}\n\n"
        f'**路径状态**: {paths_status}'
    )
    await event.reply(msg)


@handler(r'^数据库备份$', name='完整备份', desc='执行完整数据库备份', owner_only=True)
async def cmd_full_backup(event, match):
    if not await _require_owner(event):
        return
    await event.reply('⏳ 正在执行完整备份, 请稍候...', msg_type=0)
    try:
        result = await do_full_backup()
    except Exception as e:
        report_error(PLUGIN, '数据库管理', e, context={'op': 'full_backup_cli'})
        await event.reply(f'❌ 备份失败: {e}', msg_type=0)
        return
    if result.get('ok'):
        msg = (
            '✅ **完整备份成功**\n\n'
            f"• 备份名称: `{result['backup_name']}`\n"
            f"• 数据库数: {result['db_count']}\n"
            f"• 总大小: {_fmt_size(result['total_size'])}\n"
            f"• 耗时: {result['duration']}s"
        )
        await event.reply(msg)
    else:
        await event.reply(f"❌ 备份失败: {result.get('error', '未知错误')}", msg_type=0)


@handler(r'^增量备份$', name='增量备份', desc='执行增量数据库备份', owner_only=True)
async def cmd_incremental_backup(event, match):
    if not await _require_owner(event):
        return
    await event.reply('⏳ 正在执行增量备份, 请稍候...', msg_type=0)
    try:
        result = await do_incremental_backup()
    except Exception as e:
        report_error(PLUGIN, '数据库管理', e, context={'op': 'incr_backup_cli'})
        await event.reply(f'❌ 备份失败: {e}', msg_type=0)
        return
    if result.get('ok'):
        msg = (
            '✅ **增量备份成功**\n\n'
            f"• 备份名称: `{result['backup_name']}`\n"
            f"• 基线备份: `{result['baseline']}`\n"
            f"• 导出表数: {result['table_count']}\n"
            f"• 总行数: {result['total_rows']}\n"
            f"• 耗时: {result['duration']}s"
        )
        await event.reply(msg)
    else:
        await event.reply(f"❌ 备份失败: {result.get('error', '未知错误')}", msg_type=0)


@handler(r'^备份列表$', name='备份列表', desc='列出所有备份', owner_only=True)
async def cmd_backup_list(event, match):
    if not await _require_owner(event):
        return
    await cfg_store.maybe_reload()
    backup_root = cfg_store.get('backup_dir')
    if not backup_root or not os.path.isdir(backup_root):
        await event.reply('❌ 备份目录未配置或不存在', msg_type=0)
        return
    backups = list_backups(backup_root)
    full = backups.get('full', [])
    incr = backups.get('incremental', [])
    if not full and not incr:
        await event.reply('📭 暂无备份记录', msg_type=0)
        return
    lines = ['🗄️ **备份列表**\n']
    if full:
        lines.append('**完整备份**')
        for b in full[:10]:
            lines.append(f"• `{b['name']}` — {_fmt_size(b.get('size', 0))} ({b.get('created_at', '')})")
        if len(full) > 10:
            lines.append(f'  ... 共 {len(full)} 个')
        lines.append('')
    if incr:
        lines.append('**增量备份**')
        for b in incr[:10]:
            lines.append(f"• `{b['name']}` — {_fmt_size(b.get('size', 0))} (基线: {b.get('extra', {}).get('baseline', '?')})")
        if len(incr) > 10:
            lines.append(f'  ... 共 {len(incr)} 个')
    await event.reply('\n'.join(lines))


@handler(r'^检查全部备份$', name='检查全部备份', desc='检查所有备份完整性', owner_only=True)
async def cmd_check_all(event, match):
    if not await _require_owner(event):
        return
    await event.reply('⏳ 正在检查所有备份, 请稍候...', msg_type=0)
    await cfg_store.maybe_reload()
    backup_root = cfg_store.get('backup_dir')
    password = cfg_store.get('backup_password', '')
    try:
        result = await asyncio.to_thread(check_all_backups, backup_root, password)
    except Exception as e:
        report_error(PLUGIN, '数据库管理', e, context={'op': 'check_all_cli'})
        await event.reply(f'❌ 检查失败: {e}', msg_type=0)
        return
    if result.get('ok'):
        msg = (
            '🔍 **备份检查报告**\n\n'
            f"• 备份总数: {result['total']}\n"
            f"• 健康: {result['healthy']}\n"
            f"• 异常: {result['unhealthy']}\n"
        )
        if result['unhealthy'] > 0:
            msg += '\n**异常备份**:\n'
            for item in result['items']:
                if not item['healthy']:
                    msg += f"• `{item['kind']}/{item['name']}` — 失败 {item['failed']} 项\n"
        await event.reply(msg)
    else:
        await event.reply(f"❌ 检查失败: {result.get('error')}", msg_type=0)


@handler(r'^检查备份\s+(\S+)\s+(\S+)$', name='检查指定备份', desc='检查指定备份完整性', owner_only=True)
async def cmd_check_one(event, match):
    if not await _require_owner(event):
        return
    kind_raw = match.group(1)
    name = match.group(2)
    kind = 'full' if kind_raw.lower().startswith('full') else 'incremental'
    await event.reply(f'⏳ 正在检查 {kind}/{name} ...', msg_type=0)
    await cfg_store.maybe_reload()
    backup_root = cfg_store.get('backup_dir')
    password = cfg_store.get('backup_password', '')
    try:
        report = await asyncio.to_thread(check_backup, backup_root, kind, name, password)
    except Exception as e:
        report_error(PLUGIN, '数据库管理', e, context={'op': 'check_one_cli', 'kind': kind, 'name': name})
        await event.reply(f'❌ 检查失败: {e}', msg_type=0)
        return
    if not report.get('ok'):
        await event.reply(f"❌ {report.get('error', '检查失败')}", msg_type=0)
        return
    s = report['summary']
    status_emoji = '✅' if s['healthy'] else '⚠️'
    msg = (
        f"{status_emoji} **检查报告: {kind}/{name}**\n\n"
        f"• 通过: {s['passed']}\n"
        f"• 失败: {s['failed']}\n"
        f"• 警告: {s['warnings']}\n"
        f"• 耗时: {report['duration']}s\n"
        f"• 结论: **{report['overall']}**"
    )
    if report['errors']:
        msg += '\n\n**错误诊断**:\n'
        for err in report['errors'][:5]:
            msg += f'• {err[:80]}\n'
    await event.reply(msg)


@handler(r'^导出数据\s+(\S+)\s+(\S+)(?:\s+(\S+))?$', name='导出数据', desc='导出表数据 (sql/json/csv/xml)', owner_only=True)
async def cmd_export(event, match):
    if not await _require_owner(event):
        return
    db = match.group(1)
    table = match.group(2)
    fmt = (match.group(3) or 'json').lower()
    if fmt not in SUPPORTED_FORMATS:
        await event.reply(f'❌ 不支持的格式: {fmt}\n支持: {", ".join(SUPPORTED_FORMATS)}', msg_type=0)
        return
    await event.reply(f'⏳ 正在导出 {db}/{table} ({fmt})...', msg_type=0)
    try:
        result = await do_export(db, table, fmt)
    except Exception as e:
        report_error(PLUGIN, '数据库管理', e, context={'op': 'export_cli', 'db': db, 'table': table, 'fmt': fmt})
        await event.reply(f'❌ 导出失败: {e}', msg_type=0)
        return
    if result.get('ok'):
        msg = (
            '✅ **导出成功**\n\n'
            f"• 文件: `{result['file']}`\n"
            f"• 格式: {result['format']}\n"
            f"• 行数: {result['rows']}\n"
            f"• 大小: {_fmt_size(result['size'])}"
        )
        await event.reply(msg)
    else:
        await event.reply(f"❌ 导出失败: {result.get('error')}", msg_type=0)


@handler(r'^导出列表$', name='导出列表', desc='列出所有导出文件', owner_only=True)
async def cmd_export_list(event, match):
    if not await _require_owner(event):
        return
    await cfg_store.maybe_reload()
    backup_root = cfg_store.get('backup_dir')
    exports = list_exports(backup_root) if backup_root else []
    if not exports:
        await event.reply('📭 暂无导出文件', msg_type=0)
        return
    lines = ['📤 **导出文件列表**\n']
    for e in exports[:15]:
        lines.append(f"• `{e['filename']}` — {e['format'].upper()} — {_fmt_size(e['size'])}")
    if len(exports) > 15:
        lines.append(f'\n... 共 {len(exports)} 个文件')
    await event.reply('\n'.join(lines))


# ==================== 自动备份调度 ====================

async def _scheduler_loop():
    """自动备份调度循环。"""
    await asyncio.sleep(10)
    while True:
        interval_hours = 24
        try:
            await cfg_store.maybe_reload()
            if not cfg_store.get('auto_backup_enabled', False):
                await asyncio.sleep(300)
                continue
            interval_hours = max(1, int(cfg_store.get('auto_backup_interval_hours', 24)))
            log.info('自动备份触发: 完整备份')
            result = await do_full_backup()
            if result.get('ok'):
                log.info(f"自动备份成功: {result['backup_name']}")
            else:
                log.error(f"自动备份失败: {result.get('error')}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            report_error(PLUGIN, '数据库管理', e, context={'op': 'scheduler'})
        await asyncio.sleep(interval_hours * 3600)


def _start_scheduler():
    global _scheduler_task
    if _scheduler_task is not None and not _scheduler_task.done():
        return
    _scheduler_task = asyncio.create_task(_scheduler_loop())
    _tasks.add(_scheduler_task)
    _scheduler_task.add_done_callback(_tasks.discard)


def _stop_scheduler():
    global _scheduler_task
    if _scheduler_task is not None and not _scheduler_task.done():
        _scheduler_task.cancel()
    _scheduler_task = None


# ==================== 生命周期 ====================

@on_load
async def init():
    """插件加载: 初始化配置 + 注册面板 + 启动调度。"""
    await cfg_store.init()
    log.info('数据库管理插件加载中...')

    # 注册 Web 面板
    icon = (
        '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" '
        'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<ellipse cx="12" cy="5" rx="9" ry="3"/>'
        '<path d="M3 5v14a9 3 0 0 0 18 0V5"/>'
        '<path d="M3 12a9 3 0 0 0 18 0"/></svg>'
    )
    if os.path.exists(_HTML_PATH):
        register_page(
            key=_PAGE_KEY,
            label='数据库管理',
            source='plugin',
            source_name='数据库管理',
            html_file=_HTML_PATH,
            icon=icon,
        )
        log.info('Web 面板已注册')
    else:
        log.warning(f'面板 HTML 不存在: {_HTML_PATH}')

    # 启动自动备份调度
    _start_scheduler()

    status = crypto_status()
    log.info(
        f'数据库管理插件已加载 '
        f'(加密: {status["algorithm"]}, 备份目录: {cfg_store.get("backup_dir")})'
    )


@on_unload
def cleanup():
    """插件卸载: 注销面板 + 停止调度。"""
    _stop_scheduler()
    # 取消所有残留任务
    for t in list(_tasks):
        t.cancel()
    _tasks.clear()
    unregister_page(_PAGE_KEY)
    log.info('数据库管理插件已卸载')
