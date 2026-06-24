"""core_export.py — 数据导出模块

支持四种格式: SQL / JSON / CSV / XML
支持: 表级导出、记录级导出、条件过滤 (WHERE)、数据转换、批量处理
导出文件保存到 <backup_dir>/exports/ 下。
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import sqlite3
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Any
from xml.dom import minidom

from core.base.logger import PLUGIN, get_logger, report_error

from .core_config import store as cfg_store
from .core_paths import to_portable_path, to_sqlite_uri, ensure_dir, safe_join

log = get_logger(PLUGIN, '数据库管理/导出')


def _now_str() -> str:
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _now_dir() -> str:
    return datetime.now().strftime('%Y-%m-%d_%H-%M-%S')


SUPPORTED_FORMATS = ('sql', 'json', 'csv', 'xml')


def list_framework_databases(framework_dir: str) -> list[dict]:
    """列出框架数据库 + 每个库的表 (供面板选择导出目标)。"""
    result: list[dict] = []
    if not os.path.isdir(framework_dir):
        return result
    for root, _dirs, files in os.walk(framework_dir):
        for fn in files:
            if not fn.endswith('.db'):
                continue
            full = os.path.join(root, fn)
            rel = to_portable_path(os.path.relpath(full, framework_dir))
            try:
                size = os.path.getsize(full)
            except OSError:
                size = 0
            tables: list[dict] = []
            try:
                conn = sqlite3.connect(to_sqlite_uri(full), uri=True)
                try:
                    cur = conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                    )
                    for (tname,) in cur.fetchall():
                        try:
                            cnt = conn.execute(f'SELECT COUNT(*) FROM "{tname}"').fetchone()[0]
                        except Exception:
                            cnt = -1
                        # 取列信息
                        try:
                            cols = [c[1] for c in conn.execute(f'PRAGMA table_info("{tname}")').fetchall()]
                        except Exception:
                            cols = []
                        tables.append({'name': tname, 'rows': cnt, 'columns': cols})
                finally:
                    conn.close()
            except Exception as e:
                log.warning(f'读取 {rel} 表结构失败: {e}')
            result.append({'relpath': rel, 'name': fn, 'size': size, 'tables': tables})
    result.sort(key=lambda x: x['relpath'])
    return result


def _query_rows(db_path: str, table: str, where: str = '',
                limit: int = 0, offset: int = 0) -> tuple[list[str], list[dict]]:
    """查询表数据。返回 (列名列表, 行字典列表)。"""
    conn = sqlite3.connect(to_sqlite_uri(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        # 取列名
        cur = conn.execute(f'PRAGMA table_info("{table}")')
        columns = [r[1] for r in cur.fetchall()]
        if not columns:
            # 可能是视图, 用 SELECT * 探测
            cur = conn.execute(f'SELECT * FROM "{table}" LIMIT 0')
            columns = [d[0] for d in cur.description]
        sql = f'SELECT * FROM "{table}"'
        params: list[Any] = []
        if where:
            sql += f' WHERE {where}'
        if limit and limit > 0:
            sql += f' LIMIT {int(limit)}'
            if offset and offset > 0:
                sql += f' OFFSET {int(offset)}'
        cur = conn.execute(sql, params)
        rows = [dict(r) for r in cur.fetchall()]
        return columns, rows
    finally:
        conn.close()


def _format_value_sql(v: Any) -> str:
    """将 Python 值格式化为 SQL 字面量。"""
    if v is None:
        return 'NULL'
    if isinstance(v, bool):
        return '1' if v else '0'
    if isinstance(v, (int, float)):
        return str(v)
    # 字符串: 转义单引号
    s = str(v).replace("'", "''")
    return f"'{s}'"


def export_sql(db_path: str, table: str, where: str = '', limit: int = 0,
               offset: int = 0) -> str:
    """导出为 SQL INSERT 语句。"""
    columns, rows = _query_rows(db_path, table, where, limit, offset)
    out = io.StringIO()
    out.write(f'-- 导出: {table}\n')
    out.write(f'-- 时间: {_now_str()}\n')
    out.write(f'-- 行数: {len(rows)}\n\n')
    col_list = ', '.join(f'"{c}"' for c in columns)
    for row in rows:
        vals = ', '.join(_format_value_sql(row.get(c)) for c in columns)
        out.write(f'INSERT INTO "{table}" ({col_list}) VALUES ({vals});\n')
    out.write(f'\n-- 导出结束, 共 {len(rows)} 行\n')
    return out.getvalue()


def export_json(db_path: str, table: str, where: str = '', limit: int = 0,
                offset: int = 0) -> str:
    """导出为 JSON。"""
    columns, rows = _query_rows(db_path, table, where, limit, offset)
    payload = {
        'table': table,
        'exported_at': _now_str(),
        'row_count': len(rows),
        'columns': columns,
        'rows': rows,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2, default=str)


def export_csv(db_path: str, table: str, where: str = '', limit: int = 0,
               offset: int = 0) -> str:
    """导出为 CSV。"""
    columns, rows = _query_rows(db_path, table, where, limit, offset)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(columns)
    for row in rows:
        writer.writerow([row.get(c) for c in columns])
    return out.getvalue()


def export_xml(db_path: str, table: str, where: str = '', limit: int = 0,
               offset: int = 0) -> str:
    """导出为 XML。"""
    columns, rows = _query_rows(db_path, table, where, limit, offset)
    root = ET.Element('export')
    meta = ET.SubElement(root, 'meta')
    ET.SubElement(meta, 'table').text = table
    ET.SubElement(meta, 'exported_at').text = _now_str()
    ET.SubElement(meta, 'row_count').text = str(len(rows))
    ET.SubElement(meta, 'columns').text = ','.join(columns)
    data = ET.SubElement(root, 'data')
    for row in rows:
        rec = ET.SubElement(data, 'row')
        for c in columns:
            cell = ET.SubElement(rec, c)
            v = row.get(c)
            cell.text = '' if v is None else str(v)
    rough = ET.tostring(root, encoding='unicode')
    return minidom.parseString(rough).toprettyxml(indent='  ')


_EXPORTERS = {
    'sql': export_sql,
    'json': export_json,
    'csv': export_csv,
    'xml': export_xml,
}


async def do_export(db_relpath: str, table: str, fmt: str = 'json',
                    where: str = '', limit: int = 0, offset: int = 0) -> dict:
    """执行导出。返回 {ok, file, size, rows, format, error}。

    db_relpath: 相对 framework_data_dir 的路径。
    """
    fmt = fmt.lower()
    if fmt not in SUPPORTED_FORMATS:
        return {'ok': False, 'error': f'不支持的格式: {fmt} (支持: {", ".join(SUPPORTED_FORMATS)})'}
    await cfg_store.maybe_reload()
    framework_dir = cfg_store.get('framework_data_dir')
    backup_root = cfg_store.get('backup_dir')
    if not framework_dir or not backup_root:
        return {'ok': False, 'error': '框架数据目录或备份目录未配置'}

    db_path = os.path.join(framework_dir, db_relpath)
    if not os.path.isfile(db_path):
        return {'ok': False, 'error': f'数据库不存在: {db_relpath}'}

    exporter = _EXPORTERS[fmt]
    try:
        content = await asyncio.to_thread(exporter, db_path, table, where, limit, offset)
    except Exception as e:
        report_error(PLUGIN, '数据库管理/导出', e, context={
            'db': db_relpath, 'table': table, 'format': fmt, 'where': where})
        return {'ok': False, 'error': f'导出失败: {e}'}

    # 保存到 exports 目录 (跨平台目录创建)
    export_dir = os.path.join(backup_root, cfg_store.get('export_dir_name', 'exports'))
    if not ensure_dir(export_dir):
        return {'ok': False, 'error': f'无法创建导出目录: {export_dir}'}
    # db_relpath 已是可移植格式 ('/' 分隔), 只需替换 / 与 .
    safe_db = db_relpath.replace('/', '__').replace('.', '_')
    timestamp = _now_dir()
    filename = f'{safe_db}__{table}__{timestamp}.{fmt}'
    file_path = os.path.join(export_dir, filename)
    with open(file_path, 'w', encoding='utf-8') as f:
        f.write(content)
    size = os.path.getsize(file_path)
    # 统计行数
    _, rows = _query_rows(db_path, table, where, limit, offset)

    log.info(f'导出完成: {db_relpath}/{table} -> {fmt} ({len(rows)} 行, {size} 字节)')
    return {
        'ok': True,
        'file': filename,
        'file_path': file_path,
        'size': size,
        'rows': len(rows),
        'format': fmt,
        'table': table,
        'db': db_relpath,
    }


def list_exports(backup_root: str) -> list[dict]:
    """列出所有导出文件。"""
    export_dir = os.path.join(backup_root, 'exports')
    if not os.path.isdir(export_dir):
        return []
    result = []
    for fn in sorted(os.listdir(export_dir), reverse=True):
        full = os.path.join(export_dir, fn)
        if not os.path.isfile(full):
            continue
        try:
            size = os.path.getsize(full)
        except OSError:
            size = 0
        mtime = datetime.fromtimestamp(os.path.getmtime(full)).strftime('%Y-%m-%d %H:%M:%S')
        # 解析文件名: db__table__timestamp.ext
        parts = fn.rsplit('.', 1)
        ext = parts[1] if len(parts) == 2 else ''
        stem = parts[0]
        result.append({
            'filename': fn,
            'format': ext,
            'size': size,
            'modified': mtime,
            'stem': stem,
        })
    return result


def read_export_file(backup_root: str, filename: str, max_chars: int = 50000) -> dict:
    """读取导出文件内容 (带截断预览)。使用 safe_join 防路径穿越。"""
    export_dir = os.path.join(backup_root, 'exports')
    file_path = safe_join(export_dir, filename)
    if not file_path or not os.path.isfile(file_path):
        return {'ok': False, 'error': '文件不存在或路径非法'}
    try:
        size = os.path.getsize(file_path)
        with open(file_path, 'r', encoding='utf-8') as f:
            content = f.read(max_chars + 1)
        truncated = len(content) > max_chars
        if truncated:
            content = content[:max_chars] + f'\n\n... [已截断, 共 {size} 字节, 仅显示前 {max_chars} 字符]'
        return {
            'ok': True,
            'filename': filename,
            'size': size,
            'content': content,
            'truncated': truncated,
        }
    except Exception as e:
        return {'ok': False, 'error': str(e)}


async def delete_export(backup_root: str, filename: str) -> bool:
    """删除导出文件。使用 safe_join 防路径穿越。"""
    export_dir = os.path.join(backup_root, 'exports')
    file_path = safe_join(export_dir, filename)
    if not file_path or not os.path.isfile(file_path):
        return False
    await asyncio.to_thread(os.remove, file_path)
    log.info(f'已删除导出文件: {filename}')
    return True
