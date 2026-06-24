"""core_reader.py — 数据读取模块

功能:
  - 读取备份文件 (完整/增量) 的 manifest, 展示结构化信息
  - 预览备份内的 SQLite 数据库 (表/行/结构)
  - 解析导出文件 (JSON/CSV/XML/SQL), 结构化展示内容
  - 浏览备份目录树
"""

from __future__ import annotations

import csv
import io
import json
import os
import sqlite3
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Any

from core.base.logger import PLUGIN, get_logger, report_error

from .core_crypto import decrypt_bytes, is_encrypted
from .core_paths import (
    to_portable_path,
    to_sqlite_uri,
    safe_join as _safe_join_paths,
    ensure_dir,
    from_portable_path,
)

log = get_logger(PLUGIN, '数据库管理/读取')


def _safe_join(base: str, *parts: str) -> str:
    """安全拼接路径, 防穿越。返回 None 表示非法。"""
    result = _safe_join_paths(base, *parts)
    if result is None:
        raise ValueError('非法路径访问')
    return result


def read_backup_manifest(backup_root: str, kind: str, name: str) -> dict:
    """读取备份的 manifest.json。"""
    try:
        d = _safe_join(backup_root, kind, name)
    except ValueError as e:
        return {'ok': False, 'error': str(e)}
    manifest_path = os.path.join(d, 'manifest.json')
    if not os.path.exists(manifest_path):
        return {'ok': False, 'error': 'manifest.json 不存在'}
    try:
        with open(manifest_path, 'r', encoding='utf-8') as f:
            manifest = json.load(f)
        return {'ok': True, 'manifest': manifest, 'path': d}
    except Exception as e:
        return {'ok': False, 'error': f'读取 manifest 失败: {e}'}


def list_backup_files(backup_root: str, kind: str, name: str) -> list[dict]:
    """列出备份内的所有文件 (树形结构扁平化)。"""
    try:
        d = _safe_join(backup_root, kind, name)
    except ValueError:
        return []
    if not os.path.isdir(d):
        return []
    result: list[dict] = []
    for root, _dirs, files in os.walk(d):
        for fn in files:
            full = os.path.join(root, fn)
            rel = to_portable_path(os.path.relpath(full, d))
            try:
                size = os.path.getsize(full)
            except OSError:
                size = 0
            result.append({
                'relpath': rel,
                'name': fn,
                'size': size,
                'ext': os.path.splitext(fn)[1].lstrip('.'),
            })
    result.sort(key=lambda x: x['relpath'])
    return result


def preview_backup_database(backup_root: str, kind: str, name: str,
                            db_relpath: str, table: str = '',
                            page: int = 1, page_size: int = 50,
                            password: str = '') -> dict:
    """预览备份内的 SQLite 数据库。

    db_relpath: 相对备份目录的路径 (即 manifest 中 databases[].relpath)。
    若数据库被加密, 需提供 password 解密到内存后查询。
    """
    try:
        d = _safe_join(backup_root, kind, name)
    except ValueError as e:
        return {'ok': False, 'error': str(e)}
    # 数据库实际路径: <backup_dir>/databases/<db_relpath>
    db_path = os.path.join(d, 'databases', db_relpath)
    if not os.path.isfile(db_path):
        return {'ok': False, 'error': f'数据库文件不存在: {db_relpath}'}

    # 检查是否加密
    with open(db_path, 'rb') as f:
        head = f.read(4)
    is_enc = is_encrypted(head + b'\x00' * 16)
    if is_enc:
        if not password:
            return {'ok': False, 'error': '该备份已加密, 请提供密码', 'encrypted': True}
        try:
            with open(db_path, 'rb') as f:
                enc_data = f.read()
            data = decrypt_bytes(enc_data, password)
        except Exception as e:
            return {'ok': False, 'error': f'解密失败: {e}', 'encrypted': True}
        # 写到临时文件查询
        import tempfile
        with tempfile.NamedTemporaryFile(suffix='.db', delete=False) as tmp:
            tmp.write(data)
            tmp_path = tmp.name
        try:
            return _query_sqlite(tmp_path, table, page, page_size, encrypted=True)
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    return _query_sqlite(db_path, table, page, page_size, encrypted=False)


def _query_sqlite(db_path: str, table: str, page: int, page_size: int,
                  encrypted: bool) -> dict:
    """查询 SQLite 数据库 (表列表 + 表数据预览)。"""
    try:
        conn = sqlite3.connect(to_sqlite_uri(db_path), uri=True)
        conn.row_factory = sqlite3.Row
    except Exception as e:
        return {'ok': False, 'error': f'打开数据库失败: {e}', 'encrypted': encrypted}
    try:
        # 列出所有表
        cur = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
        tables = [r[0] for r in cur.fetchall()]
        table_info: list[dict] = []
        for t in tables:
            try:
                cnt = conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
            except Exception:
                cnt = -1
            table_info.append({'name': t, 'rows': cnt})

        if not table:
            # 只返回表列表
            return {
                'ok': True,
                'encrypted': encrypted,
                'tables': table_info,
                'table': '',
                'rows': [],
                'columns': [],
                'page': 1,
                'page_size': page_size,
                'total': 0,
            }

        # 查询指定表数据
        if table not in tables:
            return {'ok': False, 'error': f'表不存在: {table}', 'tables': table_info, 'encrypted': encrypted}
        cur = conn.execute(f'PRAGMA table_info("{table}")')
        columns = [r[1] for r in cur.fetchall()]
        total = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        offset = (page - 1) * page_size if page > 0 else 0
        cur = conn.execute(f'SELECT * FROM "{table}" LIMIT ? OFFSET ?', (page_size, offset))
        rows = [dict(r) for r in cur.fetchall()]
        return {
            'ok': True,
            'encrypted': encrypted,
            'tables': table_info,
            'table': table,
            'columns': columns,
            'rows': rows,
            'page': page,
            'page_size': page_size,
            'total': total,
            'total_pages': (total + page_size - 1) // page_size if page_size else 1,
        }
    except Exception as e:
        return {'ok': False, 'error': str(e), 'encrypted': encrypted}
    finally:
        conn.close()


def parse_export_content(filename: str, content: str) -> dict:
    """解析导出文件内容, 返回结构化数据。

    根据 filename 后缀决定解析方式:
      .json -> 解析 JSON, 返回 rows/columns
      .csv -> 解析 CSV, 返回 rows/columns
      .xml -> 解析 XML, 返回 rows/columns
      .sql -> 按行解析 INSERT 语句 (尽力解析)
    """
    ext = os.path.splitext(filename)[1].lstrip('.').lower()
    try:
        if ext == 'json':
            return _parse_json(content)
        if ext == 'csv':
            return _parse_csv(content)
        if ext == 'xml':
            return _parse_xml(content)
        if ext == 'sql':
            return _parse_sql(content)
        return {'ok': False, 'error': f'不支持解析的格式: {ext}'}
    except Exception as e:
        return {'ok': False, 'error': f'解析失败: {e}'}


def _parse_json(content: str) -> dict:
    data = json.loads(content)
    if isinstance(data, dict) and 'rows' in data:
        columns = data.get('columns') or (list(data['rows'][0].keys()) if data['rows'] else [])
        return {
            'ok': True,
            'format': 'json',
            'columns': columns,
            'rows': data['rows'],
            'total': len(data['rows']),
            'meta': {k: v for k, v in data.items() if k not in ('rows', 'columns')},
        }
    if isinstance(data, list):
        columns = list(data[0].keys()) if data else []
        return {'ok': True, 'format': 'json', 'columns': columns, 'rows': data, 'total': len(data), 'meta': {}}
    return {'ok': False, 'error': 'JSON 结构无法识别'}


def _parse_csv(content: str) -> dict:
    reader = csv.DictReader(io.StringIO(content))
    rows = list(reader)
    columns = reader.fieldnames or []
    return {'ok': True, 'format': 'csv', 'columns': list(columns), 'rows': rows, 'total': len(rows), 'meta': {}}


def _parse_xml(content: str) -> dict:
    root = ET.fromstring(content)
    # 预期结构: <export><meta/><data><row><col>val</col></row></data></export>
    data_elem = root.find('data')
    if data_elem is None:
        return {'ok': False, 'error': 'XML 缺少 <data> 节点'}
    rows = []
    columns: list[str] = []
    for row_elem in data_elem.findall('row'):
        row: dict[str, Any] = {}
        for child in row_elem:
            row[child.tag] = child.text or ''
            if child.tag not in columns:
                columns.append(child.tag)
        rows.append(row)
    meta = {}
    meta_elem = root.find('meta')
    if meta_elem is not None:
        for child in meta_elem:
            meta[child.tag] = child.text or ''
    return {'ok': True, 'format': 'xml', 'columns': columns, 'rows': rows, 'total': len(rows), 'meta': meta}


def _parse_sql(content: str) -> dict:
    """尽力解析 SQL INSERT 语句 (行级, 不执行)。"""
    import re
    # 非贪婪匹配: (.*?) 避免跨多条 INSERT 语句; 用 \); 锚定每条结尾
    pattern = re.compile(
        r'INSERT\s+INTO\s+"?(\w+)"?\s*\(([^)]*)\)\s*VALUES\s*\((.*?)\)\s*;',
        re.IGNORECASE | re.DOTALL,
    )
    rows: list[dict[str, Any]] = []
    columns: list[str] = []
    table = ''
    for m in pattern.finditer(content):
        table = m.group(1)
        cols = [c.strip().strip('"') for c in m.group(2).split(',')]
        if not columns:
            columns = cols
        # 简单分割 VALUES (处理引号内逗号)
        vals = _split_sql_values(m.group(3))
        row = dict(zip(cols, vals))
        rows.append(row)
    return {
        'ok': True,
        'format': 'sql',
        'table': table,
        'columns': columns,
        'rows': rows,
        'total': len(rows),
        'meta': {},
    }


def _split_sql_values(s: str) -> list[str]:
    """简单分割 SQL VALUES 列表 (处理引号内逗号)。"""
    result: list[str] = []
    cur = []
    in_quote = False
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "'" and (i + 1 >= len(s) or s[i + 1] != "'"):
            in_quote = not in_quote
            cur.append(ch)
        elif ch == "'" and i + 1 < len(s) and s[i + 1] == "'":
            cur.append(ch)
            cur.append(s[i + 1])
            i += 1
        elif ch == ',' and not in_quote:
            result.append(''.join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    if cur:
        result.append(''.join(cur).strip())
    return result


def browse_backup_tree(backup_root: str) -> dict:
    """浏览备份根目录树 (顶层结构)。"""
    if not os.path.isdir(backup_root):
        return {'ok': False, 'error': '备份目录不存在'}
    tree: dict[str, Any] = {'name': os.path.basename(backup_root) or backup_root, 'children': []}
    for entry in ('full', 'incremental', 'exports'):
        ed = os.path.join(backup_root, entry)
        if not os.path.isdir(ed):
            continue
        node = {'name': entry, 'children': []}
        for sub in sorted(os.listdir(ed), reverse=True):
            sp = os.path.join(ed, sub)
            if os.path.isdir(sp):
                try:
                    size = _dir_size(sp)
                except Exception:
                    size = 0
                node['children'].append({'name': sub, 'type': 'dir', 'size': size})
            elif os.path.isfile(sp):
                try:
                    size = os.path.getsize(sp)
                except OSError:
                    size = 0
                node['children'].append({'name': sub, 'type': 'file', 'size': size})
        tree['children'].append(node)
    return {'ok': True, 'tree': tree}


def _dir_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return total
