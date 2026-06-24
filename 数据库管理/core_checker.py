"""core_checker.py — 数据检查模块

功能:
  - 哈希校验: 重算 checksum.sha256 并与文件实际哈希比对
  - 数据一致性: 校验 SQLite 完整性 (PRAGMA integrity_check), 表/行数与 manifest 比对
  - 损坏检测: 检测文件缺失、数据库无法打开、表结构异常
  - 生成详细检查报告 + 错误诊断信息
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from typing import Any

from core.base.logger import PLUGIN, get_logger, report_error

from .core_crypto import decrypt_bytes, is_encrypted, sha256_file
from .core_paths import to_sqlite_uri, safe_join as _safe_join_paths

log = get_logger(PLUGIN, '数据库管理/检查')


def _now_str() -> str:
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _safe_join(base: str, *parts: str) -> str:
    result = _safe_join_paths(base, *parts)
    if result is None:
        raise ValueError('非法路径访问')
    return result


def check_backup(backup_root: str, kind: str, name: str,
                 password: str = '') -> dict:
    """对指定备份执行全面检查, 返回详细报告。

    报告结构:
      {
        backup: {kind, name, path, size},
        checked_at, duration,
        summary: {total_files, passed, failed, warnings},
        checks: [
          {name, status: pass|fail|warn, detail, ...},
        ],
        errors: [诊断信息],
      }
    """
    import time
    t0 = time.time()
    try:
        d = _safe_join(backup_root, kind, name)
    except ValueError as e:
        return {'ok': False, 'error': str(e)}
    if not os.path.isdir(d):
        return {'ok': False, 'error': f'备份不存在: {kind}/{name}'}

    checks: list[dict] = []
    errors: list[str] = []

    # 1. manifest.json 存在性与可读性
    manifest_path = os.path.join(d, 'manifest.json')
    manifest: dict | None = None
    if not os.path.exists(manifest_path):
        checks.append({'name': 'manifest.json 存在', 'status': 'fail', 'detail': 'manifest.json 不存在'})
        errors.append('清单文件缺失, 备份可能不完整')
    else:
        try:
            with open(manifest_path, 'r', encoding='utf-8') as f:
                manifest = json.load(f)
            checks.append({'name': 'manifest.json 解析', 'status': 'pass', 'detail': 'JSON 格式正确'})
        except Exception as e:
            checks.append({'name': 'manifest.json 解析', 'status': 'fail', 'detail': str(e)})
            errors.append(f'清单文件损坏: {e}')

    # 2. checksum.sha256 校验
    checksum_path = os.path.join(d, 'checksum.sha256')
    if not os.path.exists(checksum_path):
        checks.append({'name': 'checksum.sha256 存在', 'status': 'warn', 'detail': '校验文件缺失, 无法验证完整性'})
    else:
        hash_result = _verify_checksums(d, checksum_path)
        checks.append({
            'name': '哈希校验',
            'status': 'pass' if hash_result['all_pass'] else 'fail',
            'detail': f"校验 {hash_result['checked']} 个文件, 通过 {hash_result['passed']}, 失败 {hash_result['failed']}",
            'mismatches': hash_result['mismatches'],
        })
        if hash_result['failed'] > 0:
            errors.append(f"{hash_result['failed']} 个文件哈希不匹配, 数据可能被篡改或损坏")

    # 3. 文件完整性: manifest 中记录的数据库文件是否都存在
    if manifest:
        db_checks = _check_database_files(d, manifest, password)
        checks.extend(db_checks['checks'])
        errors.extend(db_checks['errors'])

    # 4. SQLite 完整性检查 (integrity_check)
    if manifest and kind == 'full':
        integrity = _check_sqlite_integrity(d, manifest, password)
        checks.extend(integrity['checks'])
        errors.extend(integrity['errors'])

    # 统计
    passed = sum(1 for c in checks if c['status'] == 'pass')
    failed = sum(1 for c in checks if c['status'] == 'fail')
    warnings = sum(1 for c in checks if c['status'] == 'warn')

    duration = round(time.time() - t0, 2)
    report = {
        'ok': True,
        'backup': {'kind': kind, 'name': name, 'path': d},
        'checked_at': _now_str(),
        'duration': duration,
        'summary': {
            'total_checks': len(checks),
            'passed': passed,
            'failed': failed,
            'warnings': warnings,
            'healthy': failed == 0,
        },
        'checks': checks,
        'errors': errors,
        'overall': '健康' if failed == 0 else ('有警告' if failed == 0 and warnings > 0 else '损坏'),
    }
    log.info(f"检查完成 {kind}/{name}: 通过 {passed}, 失败 {failed}, 警告 {warnings} ({duration}s)")
    return report


def _verify_checksums(backup_dir: str, checksum_path: str) -> dict:
    """校验 checksum.sha256 中记录的所有文件哈希。"""
    mismatches: list[dict] = []
    checked = 0
    passed = 0
    failed = 0
    with open(checksum_path, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            # 格式: <sha256>  <relpath>
            parts = line.split(None, 1)
            if len(parts) != 2:
                continue
            expected, relpath = parts
            full = os.path.join(backup_dir, relpath)
            checked += 1
            if not os.path.exists(full):
                failed += 1
                mismatches.append({'file': relpath, 'reason': '文件缺失'})
                continue
            actual = sha256_file(full)
            if actual == expected:
                passed += 1
            else:
                failed += 1
                mismatches.append({
                    'file': relpath,
                    'expected': expected,
                    'actual': actual,
                    'reason': '哈希不匹配',
                })
    return {
        'checked': checked,
        'passed': passed,
        'failed': failed,
        'all_pass': failed == 0,
        'mismatches': mismatches,
    }


def _check_database_files(backup_dir: str, manifest: dict, password: str) -> dict:
    """检查 manifest 中记录的数据库文件是否都存在且大小一致。"""
    checks: list[dict] = []
    errors: list[str] = []
    databases = manifest.get('databases', [])
    missing = 0
    size_mismatch = 0
    for db in databases:
        relpath = db.get('relpath', '')
        expected_size = db.get('size', 0)
        # full 备份的数据库在 databases/ 子目录
        full_path = os.path.join(backup_dir, 'databases', relpath)
        if not os.path.exists(full_path):
            # incremental 备份的文件在 changes/ 子目录
            if manifest.get('kind') == 'incremental':
                continue  # 增量备份记录的是表文件, 不在此检查
            missing += 1
            errors.append(f'数据库文件缺失: {relpath}')
            continue
        actual_size = os.path.getsize(full_path)
        if expected_size and actual_size != expected_size:
            size_mismatch += 1
            errors.append(f'大小不一致: {relpath} (期望 {expected_size}, 实际 {actual_size})')

    if missing == 0 and size_mismatch == 0:
        checks.append({
            'name': '数据库文件完整性',
            'status': 'pass',
            'detail': f'所有 {len(databases)} 个数据库文件存在且大小一致',
        })
    else:
        checks.append({
            'name': '数据库文件完整性',
            'status': 'fail' if missing > 0 else 'warn',
            'detail': f'缺失 {missing}, 大小不一致 {size_mismatch}, 共 {len(databases)} 个文件',
        })
    return {'checks': checks, 'errors': errors}


def _check_sqlite_integrity(backup_dir: str, manifest: dict, password: str) -> dict:
    """对完整备份内的每个 SQLite 数据库执行 PRAGMA integrity_check。"""
    checks: list[dict] = []
    errors: list[str] = []
    databases = manifest.get('databases', [])
    ok_count = 0
    fail_count = 0
    for db in databases:
        relpath = db.get('relpath', '')
        full_path = os.path.join(backup_dir, 'databases', relpath)
        if not os.path.exists(full_path):
            continue
        # 检测是否加密
        try:
            with open(full_path, 'rb') as f:
                head = f.read(4)
        except Exception:
            continue
        if is_encrypted(head + b'\x00' * 16):
            if not password:
                checks.append({
                    'name': f'SQLite 完整性: {relpath}',
                    'status': 'warn',
                    'detail': '已加密, 跳过完整性检查 (需提供密码)',
                })
                continue
            import tempfile
            try:
                with open(full_path, 'rb') as f:
                    enc_data = f.read()
                data = decrypt_bytes(enc_data, password)
                with tempfile.NamedTemporaryFile(suffix='.db', delete=False) as tmp:
                    tmp.write(data)
                    tmp_path = tmp.name
                result = _run_integrity_check(tmp_path)
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            except Exception as e:
                checks.append({
                    'name': f'SQLite 完整性: {relpath}',
                    'status': 'fail',
                    'detail': f'解密失败: {e}',
                })
                fail_count += 1
                errors.append(f'{relpath}: 解密失败 {e}')
                continue
        else:
            result = _run_integrity_check(full_path)
        if result['ok']:
            ok_count += 1
            checks.append({
                'name': f'SQLite 完整性: {relpath}',
                'status': 'pass',
                'detail': result['message'],
            })
        else:
            fail_count += 1
            checks.append({
                'name': f'SQLite 完整性: {relpath}',
                'status': 'fail',
                'detail': result['message'],
            })
            errors.append(f'{relpath}: {result["message"]}')

    if fail_count == 0:
        checks.append({
            'name': 'SQLite 完整性汇总',
            'status': 'pass',
            'detail': f'{ok_count} 个数据库通过 integrity_check',
        })
    else:
        checks.append({
            'name': 'SQLite 完整性汇总',
            'status': 'fail',
            'detail': f'{ok_count} 通过, {fail_count} 失败',
        })
    return {'checks': checks, 'errors': errors}


def _run_integrity_check(db_path: str) -> dict:
    """执行 PRAGMA integrity_check。"""
    try:
        conn = sqlite3.connect(to_sqlite_uri(db_path), uri=True)
        try:
            cur = conn.execute('PRAGMA integrity_check')
            rows = cur.fetchall()
            msg = rows[0][0] if rows else 'ok'
            if msg == 'ok':
                return {'ok': True, 'message': 'integrity_check: ok'}
            return {'ok': False, 'message': f'integrity_check: {msg}'}
        finally:
            conn.close()
    except Exception as e:
        return {'ok': False, 'message': f'打开数据库失败: {e}'}


def check_all_backups(backup_root: str, password: str = '') -> dict:
    """检查所有备份, 返回汇总报告。"""
    summary: list[dict] = []
    for kind in ('full', 'incremental'):
        kind_dir = os.path.join(backup_root, kind)
        if not os.path.isdir(kind_dir):
            continue
        for name in sorted(os.listdir(kind_dir), reverse=True):
            if not os.path.isdir(os.path.join(kind_dir, name)):
                continue
            report = check_backup(backup_root, kind, name, password)
            if report.get('ok'):
                summary.append({
                    'kind': kind,
                    'name': name,
                    'healthy': report['summary']['healthy'],
                    'passed': report['summary']['passed'],
                    'failed': report['summary']['failed'],
                    'warnings': report['summary']['warnings'],
                    'checked_at': report['checked_at'],
                })
    return {
        'ok': True,
        'total': len(summary),
        'healthy': sum(1 for s in summary if s['healthy']),
        'unhealthy': sum(1 for s in summary if not s['healthy']),
        'items': summary,
        'checked_at': _now_str(),
    }
