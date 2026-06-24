"""core_backup.py — 数据库备份模块

功能:
  - 完整备份: 使用 SQLite VACUUM INTO 生成一致性快照, 避免 WAL 文件干扰
  - 增量备份: 基于上次完整备份, 导出有变更的表数据 (SQL/JSON)
  - 版本管理: 自动清理超出上限的旧备份
  - 清单文件: manifest.json 记录备份元数据 + checksum.sha256 校验文件
  - 可选加密: 调用 core_crypto 加密备份内容

备份目录结构:
  <backup_dir>/
    full/
      2026-06-21_01-16-08/
        manifest.json
        checksum.sha256
        databases/
          log/1904375425/data.db
          log/1904375425/2026-06-20/message.db
          ...
    incremental/
      2026-06-21_02-00-00/
        manifest.json
        checksum.sha256
        changes/
          log__1904375425__data.json
          ...
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
from datetime import datetime
from typing import Any

from core.base.logger import PLUGIN, get_logger, report_error

from .core_config import store as cfg_store
from .core_crypto import encrypt_bytes, sha256_file, sha256_bytes
from .core_paths import (
    to_portable_path,
    to_sqlite_uri,
    to_vacuum_into_uri,
    ensure_dir,
    safe_join,
    is_subpath,
)

log = get_logger(PLUGIN, '数据库管理/备份')

# 标记哪些表含有时间戳列, 用于增量判断 (框架数据库已知结构)
_TIMESTAMP_COLUMNS = {
    'messages': 'timestamp',
    'error_log': 'created_at',
    'framework_log': 'created_at',
    'lifecycle_log': 'timestamp',
}


def _now_str() -> str:
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _now_dir() -> str:
    return datetime.now().strftime('%Y-%m-%d_%H-%M-%S')


def _scan_databases(framework_data_dir: str) -> list[dict]:
    """递归扫描框架 data 目录下所有 .db 文件。

    返回 [{path, relpath, size, name}, ...]。relpath 相对 framework_data_dir,
    用 '/' 分隔 (可移植格式, 用于 manifest/checksum)。
    跳过 .db-wal / .db-shm (WAL 辅助文件)。
    """
    results: list[dict] = []
    if not os.path.isdir(framework_data_dir):
        return results
    for root, _dirs, files in os.walk(framework_data_dir):
        for fn in files:
            if not fn.endswith('.db'):
                continue
            full = os.path.join(root, fn)
            try:
                size = os.path.getsize(full)
            except OSError:
                size = 0
            # relpath 用可移植格式 ('/' 分隔) 存入 manifest
            rel = to_portable_path(os.path.relpath(full, framework_data_dir))
            results.append({
                'path': full,
                'relpath': rel,
                'size': size,
                'name': fn,
            })
    results.sort(key=lambda x: x['relpath'])
    return results


def _safe_vacuum_into(src_db: str, dest_db: str) -> bool:
    """用 VACUUM INTO 生成一致性副本。返回是否成功。

    VACUUM INTO 是 SQLite 3.27+ 特性, 生成一个干净的新数据库文件,
    自动合并 WAL 内容, 不锁原库。失败时回退到文件复制。

    路径处理: 使用 core_paths.to_sqlite_uri / to_vacuum_into_uri
    自动处理 Windows/Linux 路径分隔符转换。
    """
    try:
        # 使用 immutable=1 只读打开源库, 避免修改 WAL
        uri = to_sqlite_uri(src_db, readonly=True)
        conn = sqlite3.connect(uri, uri=True)
        try:
            # VACUUM INTO 目标路径需用 '/' 分隔 (SQLite URI 规范)
            dest_uri = to_vacuum_into_uri(dest_db)
            conn.execute(f'VACUUM INTO "{dest_uri}"')
        finally:
            conn.close()
        return True
    except Exception as e:
        log.warning(f'VACUUM INTO 失败 ({src_db}), 回退到文件复制: {e}')
        try:
            # 确保目标目录存在
            ensure_dir(os.path.dirname(dest_db))
            shutil.copy2(src_db, dest_db)
            # 同时复制 WAL (如果有) 再执行 checkpoint
            wal = src_db + '-wal'
            if os.path.exists(wal):
                # 通过打开原库执行 checkpoint 合并 WAL
                conn = sqlite3.connect(src_db)
                try:
                    conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                    conn.commit()
                finally:
                    conn.close()
                shutil.copy2(src_db, dest_db)  # 重新复制 checkpoint 后的
            return True
        except Exception as e2:
            log.error(f'文件复制也失败: {e2}')
            return False


def _list_tables(db_path: str) -> list[str]:
    """列出数据库中的所有用户表。"""
    try:
        conn = sqlite3.connect(to_sqlite_uri(db_path), uri=True)
        try:
            cur = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
            return [r[0] for r in cur.fetchall()]
        finally:
            conn.close()
    except Exception:
        return []


def _table_row_count(db_path: str, table: str) -> int:
    """获取表行数。"""
    try:
        conn = sqlite3.connect(to_sqlite_uri(db_path), uri=True)
        try:
            cur = conn.execute(f'SELECT COUNT(*) FROM "{table}"')
            return cur.fetchone()[0]
        finally:
            conn.close()
    except Exception:
        return -1


def _build_manifest(backup_dir: str, kind: str, databases: list[dict],
                    extra: dict | None = None) -> dict:
    """构建并写入 manifest.json。"""
    manifest: dict[str, Any] = {
        'kind': kind,  # 'full' | 'incremental'
        'created_at': _now_str(),
        'plugin': '数据库管理',
        'version': '1.0.0',
        'databases': databases,
        'extra': extra or {},
    }
    manifest_path = os.path.join(backup_dir, 'manifest.json')
    with open(manifest_path, 'w', encoding='utf-8') as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    return manifest


def _build_checksum(backup_dir: str) -> dict:
    """计算备份目录内所有文件的 SHA256, 写入 checksum.sha256。

    返回 {file: sha256} 映射。文件名用可移植格式 ('/' 分隔)。
    """
    entries: dict[str, str] = {}
    for root, _dirs, files in os.walk(backup_dir):
        for fn in files:
            if fn in ('checksum.sha256',):
                continue
            full = os.path.join(root, fn)
            rel = to_portable_path(os.path.relpath(full, backup_dir))
            entries[rel] = sha256_file(full)
    checksum_path = os.path.join(backup_dir, 'checksum.sha256')
    with open(checksum_path, 'w', encoding='utf-8') as f:
        for rel, h in sorted(entries.items()):
            f.write(f'{h}  {rel}\n')
    return entries


async def do_full_backup() -> dict:
    """执行完整备份。返回结果 dict。

    结果: {ok, backup_name, backup_path, db_count, total_size, duration, error}
    """
    t0 = asyncio.get_event_loop().time()
    await cfg_store.maybe_reload()
    backup_root = cfg_store.get('backup_dir')
    framework_dir = cfg_store.get('framework_data_dir')
    encrypt = cfg_store.get('encrypt_backups')
    password = cfg_store.get('backup_password') or ''

    if not backup_root or not framework_dir:
        return {'ok': False, 'error': '备份目录或框架数据目录未配置'}

    name = _now_dir()
    backup_dir = os.path.join(backup_root, 'full', name)
    db_dest_dir = os.path.join(backup_dir, 'databases')
    # 跨平台目录创建
    if not ensure_dir(db_dest_dir):
        return {'ok': False, 'error': f'无法创建备份目录: {db_dest_dir}'}

    databases = _scan_databases(framework_dir)
    if not databases:
        return {'ok': False, 'error': f'未在 {framework_dir} 找到任何 .db 文件'}

    copied: list[dict] = []
    total_size = 0
    for db in databases:
        # 保持相对目录结构 (relpath 是可移植格式, 需转回平台路径)
        rel_dir = os.path.dirname(db['relpath'])
        dest_subdir = os.path.join(db_dest_dir, *rel_dir.split('/')) if rel_dir else db_dest_dir
        if not ensure_dir(dest_subdir):
            log.warning(f'无法创建子目录: {dest_subdir}, 跳过 {db["name"]}')
            copied.append({'relpath': db['relpath'], 'name': db['name'], 'error': '创建目录失败'})
            continue
        dest_db = os.path.join(dest_subdir, db['name'])
        ok = await asyncio.to_thread(_safe_vacuum_into, db['path'], dest_db)
        if ok:
            tables = await asyncio.to_thread(_list_tables, dest_db)
            table_info = [{'name': t, 'rows': _table_row_count(dest_db, t)} for t in tables]
            size = os.path.getsize(dest_db)
            total_size += size
            copied.append({
                'relpath': db['relpath'],
                'name': db['name'],
                'size': size,
                'tables': table_info,
            })
            if encrypt and password:
                # 加密后覆盖原文件
                with open(dest_db, 'rb') as f:
                    data = f.read()
                enc = encrypt_bytes(data, password)
                with open(dest_db, 'wb') as f:
                    f.write(enc)
                copied[-1]['encrypted'] = True
        else:
            copied.append({'relpath': db['relpath'], 'name': db['name'], 'error': '复制失败'})

    manifest = _build_manifest(backup_dir, 'full', copied, {
        'total_size': total_size,
        'db_count': len(copied),
        'encrypted': bool(encrypt and password),
    })
    _build_checksum(backup_dir)

    duration = round(asyncio.get_event_loop().time() - t0, 2)
    # 清理旧备份
    await _prune_old_backups(backup_root, 'full', cfg_store.get('max_full_backups'))

    log.info(f'完整备份完成: {name} ({len(copied)} 库, {total_size} 字节, {duration}s)')
    return {
        'ok': True,
        'backup_name': name,
        'backup_path': backup_dir,
        'db_count': len(copied),
        'total_size': total_size,
        'duration': duration,
        'manifest': manifest,
    }


async def do_incremental_backup() -> dict:
    """执行增量备份: 基于最近一次完整备份, 导出有变更的表数据。

    增量策略: 对每个表, 若有 timestamp 类列, 取上次备份后的新行;
    否则取全表 (用 rowid > last_max_rowid 的方式, 或全表导出)。
    为简化实现, 这里对每个表导出全表 JSON (带 rowid), 并在 manifest 记录行数。
    """
    t0 = asyncio.get_event_loop().time()
    await cfg_store.maybe_reload()
    backup_root = cfg_store.get('backup_dir')
    framework_dir = cfg_store.get('framework_data_dir')
    encrypt = cfg_store.get('encrypt_backups')
    password = cfg_store.get('backup_password') or ''

    if not backup_root or not framework_dir:
        return {'ok': False, 'error': '备份目录或框架数据目录未配置'}

    # 找最近一次完整备份作为基线
    full_dir = os.path.join(backup_root, 'full')
    if not os.path.isdir(full_dir):
        return {'ok': False, 'error': '尚无完整备份, 请先执行完整备份'}
    full_backups = sorted([d for d in os.listdir(full_dir) if os.path.isdir(os.path.join(full_dir, d))])
    if not full_backups:
        return {'ok': False, 'error': '尚无完整备份, 请先执行完整备份'}
    baseline = full_backups[-1]

    name = _now_dir()
    backup_dir = os.path.join(backup_root, 'incremental', name)
    changes_dir = os.path.join(backup_dir, 'changes')
    if not ensure_dir(changes_dir):
        return {'ok': False, 'error': f'无法创建增量备份目录: {changes_dir}'}

    databases = _scan_databases(framework_dir)
    changes: list[dict] = []
    total_rows = 0

    for db in databases:
        tables = await asyncio.to_thread(_list_tables, db['path'])
        for table in tables:
            try:
                rows = await asyncio.to_thread(_dump_table_rows, db['path'], table,
                                                cfg_store.get('export_page_size', 1000))
            except Exception as e:
                log.warning(f'增量导出失败 {db["relpath"]}/{table}: {e}')
                continue
            if not rows:
                continue
            total_rows += len(rows)
            # 文件名: 将可移植 relpath 中的 / 替换为 __ (已统一格式)
            safe_name = db['relpath'].replace('/', '__').replace('.', '_')
            out_file = os.path.join(changes_dir, f'{safe_name}__{table}.json')
            payload = json.dumps({
                'source_db': db['relpath'],
                'table': table,
                'row_count': len(rows),
                'rows': rows,
                'exported_at': _now_str(),
            }, ensure_ascii=False, default=str)
            data = payload.encode('utf-8')
            if encrypt and password:
                data = encrypt_bytes(data, password)
                out_file += '.enc'
            with open(out_file, 'wb') as f:
                f.write(data)
            changes.append({
                'source_db': db['relpath'],
                'table': table,
                'row_count': len(rows),
                'file': to_portable_path(os.path.relpath(out_file, backup_dir)),
                'encrypted': bool(encrypt and password),
            })

    manifest = _build_manifest(backup_dir, 'incremental', changes, {
        'baseline': baseline,
        'total_rows': total_rows,
        'table_count': len(changes),
        'encrypted': bool(encrypt and password),
    })
    _build_checksum(backup_dir)

    duration = round(asyncio.get_event_loop().time() - t0, 2)
    await _prune_old_backups(backup_root, 'incremental', cfg_store.get('max_incremental_backups'))

    log.info(f'增量备份完成: {name} (基线 {baseline}, {len(changes)} 表, {total_rows} 行, {duration}s)')
    return {
        'ok': True,
        'backup_name': name,
        'backup_path': backup_dir,
        'baseline': baseline,
        'table_count': len(changes),
        'total_rows': total_rows,
        'duration': duration,
        'manifest': manifest,
    }


def _dump_table_rows(db_path: str, table: str, limit: int) -> list[dict]:
    """导出表所有行为 dict 列表 (含 rowid)。"""
    conn = sqlite3.connect(f'file:{db_path}?immutable=1', uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.execute(f'SELECT rowid AS _rowid_, * FROM "{table}" LIMIT ?', (limit * 100,))
        rows = [dict(r) for r in cur.fetchall()]
        return rows
    finally:
        conn.close()


async def _prune_old_backups(backup_root: str, kind: str, max_keep: int) -> int:
    """清理超出上限的旧备份。返回删除数量。"""
    if not max_keep or max_keep <= 0:
        return 0
    kind_dir = os.path.join(backup_root, kind)
    if not os.path.isdir(kind_dir):
        return 0
    backups = sorted([d for d in os.listdir(kind_dir)
                      if os.path.isdir(os.path.join(kind_dir, d))])
    if len(backups) <= max_keep:
        return 0
    to_delete = backups[:len(backups) - max_keep]
    deleted = 0
    for d in to_delete:
        path = os.path.join(kind_dir, d)
        try:
            await asyncio.to_thread(shutil.rmtree, path)
            deleted += 1
            log.info(f'清理旧备份: {kind}/{d}')
        except Exception as e:
            log.warning(f'清理 {kind}/{d} 失败: {e}')
    return deleted


def list_backups(backup_root: str) -> dict:
    """列出所有备份。返回 {full: [...], incremental: [...]}。"""
    result = {'full': [], 'incremental': []}
    for kind in ('full', 'incremental'):
        kind_dir = os.path.join(backup_root, kind)
        if not os.path.isdir(kind_dir):
            continue
        for name in sorted(os.listdir(kind_dir), reverse=True):
            d = os.path.join(kind_dir, name)
            if not os.path.isdir(d):
                continue
            manifest_path = os.path.join(d, 'manifest.json')
            info: dict[str, Any] = {'name': name, 'path': d}
            if os.path.exists(manifest_path):
                try:
                    with open(manifest_path, 'r', encoding='utf-8') as f:
                        m = json.load(f)
                    info['created_at'] = m.get('created_at', '')
                    info['kind'] = m.get('kind', kind)
                    info['extra'] = m.get('extra', {})
                    info['db_count'] = len(m.get('databases', []))
                except Exception:
                    info['manifest_error'] = '读取失败'
            # 计算目录大小
            try:
                info['size'] = _dir_size(d)
            except Exception:
                info['size'] = 0
            result[kind].append(info)
    return result


def _dir_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return total


def get_backup_info(backup_root: str, kind: str, name: str) -> dict | None:
    """获取单个备份详情。"""
    d = os.path.join(backup_root, kind, name)
    if not os.path.isdir(d):
        return None
    manifest_path = os.path.join(d, 'manifest.json')
    info: dict[str, Any] = {'name': name, 'kind': kind, 'path': d}
    if os.path.exists(manifest_path):
        with open(manifest_path, 'r', encoding='utf-8') as f:
            info['manifest'] = json.load(f)
    checksum_path = os.path.join(d, 'checksum.sha256')
    if os.path.exists(checksum_path):
        with open(checksum_path, 'r', encoding='utf-8') as f:
            info['checksum_raw'] = f.read()
    info['size'] = _dir_size(d)
    return info


async def delete_backup(backup_root: str, kind: str, name: str) -> bool:
    """删除指定备份。使用 safe_join 防路径穿越。"""
    if kind not in ('full', 'incremental'):
        return False
    d = safe_join(backup_root, kind, name)
    if not d or not os.path.isdir(d):
        return False
    await asyncio.to_thread(shutil.rmtree, d)
    log.info(f'已删除备份: {kind}/{name}')
    return True
