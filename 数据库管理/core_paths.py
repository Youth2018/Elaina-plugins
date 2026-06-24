"""core_paths.py — 跨平台路径规范化与基础路径管理

功能:
  1. 路径规范化: 统一处理 Windows/Linux 路径分隔符, 展开 ~ 与环境变量
  2. 基础路径管理: 支持环境变量 ELAINA_BACKUP_DIR / ELAINA_DATA_DIR 优先, 配置文件次之
  3. 目录自动创建: ensure_dir() 原子化创建, 处理并发与权限
  4. 路径校验: 防路径穿越, 确保子路径不逃逸基础目录
  5. 跨平台兼容: 所有持久化路径用 '/' 分隔 (manifest/checksum 中),
                  文件系统操作用 os.path.join (自动适应平台)

设计原则:
  - 配置文件中可使用 ~ / ${ENV_VAR} / 相对路径 / 绝对路径
  - 解析后的路径一定是绝对路径 (normpath 后)
  - 框架数据库目录默认从框架根 data/ 推导, 不再硬编码
  - 备份目录默认从框架根同级 backup/ 推导, 可被环境变量覆盖
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any

from core.base.logger import PLUGIN, get_logger

log = get_logger(PLUGIN, '数据库管理/路径')

# ==================== 框架根推断 ====================

# 框架根目录: ElainaBot_v2/
# 通过 core 模块的位置推断 (core/base/paths.py -> 向上两级)
# 这样无论插件部署在何处, 都能正确找到框架数据目录
try:
    import core as _core_pkg
    _FRAMEWORK_ROOT_CANDIDATE = os.path.dirname(os.path.dirname(os.path.abspath(_core_pkg.__file__)))
except Exception:
    # 回退: 从当前文件位置推断 (插件目录/数据库管理/core_paths.py)
    _FRAMEWORK_ROOT_CANDIDATE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def get_framework_root() -> str:
    """获取框架根目录 (ElainaBot_v2/)。

    优先级:
      1. 环境变量 ELAINA_FRAMEWORK_ROOT
      2. 从 core 包位置推断
      3. 从本文件位置推断 (回退)

    返回规范化后的绝对路径。
    """
    env = os.environ.get('ELAINA_FRAMEWORK_ROOT')
    if env:
        return _normalize(env)
    return _normalize(_FRAMEWORK_ROOT_CANDIDATE)


def get_framework_data_dir() -> str:
    """获取框架数据目录 (默认 <framework_root>/data)。

    优先级:
      1. 环境变量 ELAINA_DATA_DIR
      2. 框架根下的 data/ 目录
    """
    env = os.environ.get('ELAINA_DATA_DIR')
    if env:
        return _normalize(env)
    return _normalize(os.path.join(get_framework_root(), 'data'))


def get_default_backup_dir() -> str:
    """获取默认备份目录 (默认 <framework_root>/../backup 即与框架同级)。

    优先级:
      1. 环境变量 ELAINA_BACKUP_DIR
      2. 框架根同级的 backup/ 目录
    """
    env = os.environ.get('ELAINA_BACKUP_DIR')
    if env:
        return _normalize(env)
    # 框架根的上一级 + backup
    return _normalize(os.path.join(os.path.dirname(get_framework_root()), 'backup'))


# ==================== 路径规范化 ====================

_ENV_VAR_PATTERN = re.compile(r'\$\{([^}]+)\}')


def _normalize(path: str) -> str:
    """规范化路径: 展开 ~, ${ENV_VAR}, 转绝对路径, 统一分隔符。

    - 展开 ~ 为用户家目录 (跨平台)
    - 展开 ${VAR} / $VAR 为环境变量值
    - 相对路径基于框架根解析为绝对路径
    - normpath 去除冗余分隔符与 ..
    """
    if not path:
        return ''
    # 1. 展开 ${VAR:default} 与 ${VAR}
    def _repl(m):
        expr = m.group(1)
        if ':' in expr:
            name, _, default = expr.partition(':')
            return os.environ.get(name.strip(), default)
        return os.environ.get(expr.strip(), '')
    path = _ENV_VAR_PATTERN.sub(_repl, path)
    # 2. 展开 $VAR (简单形式, 非贪婪到非单词字符)
    path = re.sub(r'\$(\w+)', lambda m: os.environ.get(m.group(1), ''), path)
    # 3. 展开 ~
    path = os.path.expanduser(path)
    # 4. 相对路径基于框架根解析
    if not os.path.isabs(path):
        path = os.path.join(get_framework_root(), path)
    # 5. normpath
    return os.path.normpath(path)


def normalize_path(path: str, base: str | None = None) -> str:
    """规范化任意路径, 可选指定基目录。

    Args:
        path: 输入路径 (可含 ~ / ${VAR} / 相对)
        base: 相对路径的基准目录 (默认框架根)
    Returns:
        规范化的绝对路径
    """
    if not path:
        return ''
    # 展开 ~ 与 ${VAR}
    def _repl(m):
        expr = m.group(1)
        if ':' in expr:
            name, _, default = expr.partition(':')
            return os.environ.get(name.strip(), default)
        return os.environ.get(expr.strip(), '')
    path = _ENV_VAR_PATTERN.sub(_repl, path)
    path = re.sub(r'\$(\w+)', lambda m: os.environ.get(m.group(1), ''), path)
    path = os.path.expanduser(path)
    if not os.path.isabs(path):
        base_dir = base if base else get_framework_root()
        path = os.path.join(base_dir, path)
    return os.path.normpath(path)


def to_portable_path(path: str) -> str:
    """将路径转为可移植格式 (用 '/' 分隔)。

    用于 manifest.json / checksum.sha256 等需跨平台读取的文件。
    """
    if not path:
        return ''
    return path.replace('\\', '/')


def from_portable_path(portable: str, base: str | None = None) -> str:
    """将可移植格式路径转回当前平台路径。

    Args:
        portable: 用 '/' 分隔的路径 (可能是相对或绝对)
        base: 相对路径的基准目录
    """
    if not portable:
        return ''
    # 如果是绝对路径 (Unix 风格 /xxx 或 Windows 风格 C:/xxx), 直接 normpath
    if portable.startswith('/') or re.match(r'^[A-Za-z]:[\\/]', portable):
        return os.path.normpath(portable)
    # 相对路径基于 base 解析
    base_dir = base if base else get_framework_root()
    return os.path.normpath(os.path.join(base_dir, portable))


# ==================== 目录创建与校验 ====================

def ensure_dir(path: str) -> bool:
    """确保目录存在, 不存在则递归创建 (含所有父目录)。

    Returns:
        True 如果目录存在或创建成功, False 失败
    """
    if not path:
        return False
    try:
        os.makedirs(path, exist_ok=True)
        return os.path.isdir(path)
    except OSError as e:
        log.error(f'创建目录失败 {path}: {e}')
        return False


def ensure_dir_async_friendly(path: str) -> bool:
    """ensure_dir 的同步别名, 显式标注可在 asyncio.to_thread 中调用。"""
    return ensure_dir(path)


def is_subpath(child: str, parent: str) -> bool:
    """检查 child 是否在 parent 目录内 (防路径穿越)。

    Args:
        child: 待检查的路径
        parent: 基准目录
    Returns:
        True 如果 child 是 parent 的子路径或等于 parent
    """
    if not child or not parent:
        return False
    try:
        c = os.path.realpath(child)
        p = os.path.realpath(parent)
        return c == p or c.startswith(p + os.sep)
    except OSError:
        return False


def safe_join(base: str, *parts: str) -> str | None:
    """安全路径拼接: 确保结果不逃逸 base 目录。

    Returns:
        规范化路径, 或 None 如果检测到路径穿越
    """
    if not base:
        return None
    base_real = os.path.realpath(base)
    target = os.path.realpath(os.path.join(base, *parts))
    if not (target == base_real or target.startswith(base_real + os.sep)):
        log.warning(f'路径穿越检测: base={base}, parts={parts}, target={target}')
        return None
    return target


# ==================== 配置项路径解析 ====================

def resolve_backup_dir(configured: str | None = None) -> str:
    """解析备份目录路径。

    优先级:
      1. 环境变量 ELAINA_BACKUP_DIR
      2. 配置文件中的 backup_dir
      3. 默认 (框架根同级 backup/)
    """
    env = os.environ.get('ELAINA_BACKUP_DIR')
    if env:
        return _normalize(env)
    if configured:
        return _normalize(configured)
    return get_default_backup_dir()


def resolve_framework_data_dir(configured: str | None = None) -> str:
    """解析框架数据目录路径。

    优先级:
      1. 环境变量 ELAINA_DATA_DIR
      2. 配置文件中的 framework_data_dir
      3. 默认 (框架根/data)
    """
    env = os.environ.get('ELAINA_DATA_DIR')
    if env:
        return _normalize(env)
    if configured:
        return _normalize(configured)
    return get_framework_data_dir()


def resolve_export_dir(backup_dir: str, export_dir_name: str = 'exports') -> str:
    """解析导出目录路径 (在备份目录下)。"""
    return os.path.normpath(os.path.join(backup_dir, export_dir_name))


# ==================== 初始化检查 ====================

def init_paths(backup_dir: str, framework_data_dir: str) -> dict[str, Any]:
    """初始化所有需要的目录, 返回检查结果。

    确保以下目录存在:
      - backup_dir/
      - backup_dir/full/
      - backup_dir/incremental/
      - backup_dir/exports/
      - framework_data_dir/ (应已存在, 仅校验)

    Returns:
        {
            ok: bool,
            backup_dir: str,  # 规范化后的路径
            framework_data_dir: str,
            export_dir: str,
            errors: [str],
            warnings: [str],
        }
    """
    errors: list[str] = []
    warnings: list[str] = []

    # 规范化
    backup_dir = _normalize(backup_dir)
    framework_data_dir = _normalize(framework_data_dir)

    # 校验框架数据目录
    if not os.path.isdir(framework_data_dir):
        errors.append(f'框架数据目录不存在: {framework_data_dir}')
    else:
        # 校验是否有 log 子目录 (框架标准结构)
        log_dir = os.path.join(framework_data_dir, 'log')
        if not os.path.isdir(log_dir):
            warnings.append(f'框架数据目录下未找到 log/ 子目录: {log_dir}')

    # 创建备份目录结构
    for sub in ('', 'full', 'incremental', 'exports'):
        target = os.path.join(backup_dir, sub) if sub else backup_dir
        if not ensure_dir(target):
            errors.append(f'创建目录失败: {target}')

    export_dir = resolve_export_dir(backup_dir)

    return {
        'ok': len(errors) == 0,
        'backup_dir': backup_dir,
        'framework_data_dir': framework_data_dir,
        'export_dir': export_dir,
        'errors': errors,
        'warnings': warnings,
    }


def get_path_info() -> dict[str, str]:
    """获取当前路径配置信息 (用于面板展示与诊断)。"""
    fw_root = get_framework_root()
    return {
        'framework_root': fw_root,
        'framework_data_dir': get_framework_data_dir(),
        'default_backup_dir': get_default_backup_dir(),
        'env_ELAINA_FRAMEWORK_ROOT': os.environ.get('ELAINA_FRAMEWORK_ROOT', ''),
        'env_ELAINA_DATA_DIR': os.environ.get('ELAINA_DATA_DIR', ''),
        'env_ELAINA_BACKUP_DIR': os.environ.get('ELAINA_BACKUP_DIR', ''),
        'os_name': os.name,
        'os_sep': os.sep,
        'python_version': sys.version.split()[0],
        'platform': sys.platform,
    }


# ==================== SQLite URI 辅助 ====================

def to_sqlite_uri(path: str, readonly: bool = True) -> str:
    """将文件系统路径转为 SQLite URI 格式 (用于 immutable 只读打开)。

    Args:
        path: 文件系统路径 (Windows 或 Linux 风格)
        readonly: 是否只读 (immutable=1)
    Returns:
        'file:<path>?immutable=1' 格式的 URI
    """
    # SQLite URI 要求路径用 / 分隔, Windows 盘符 C:\ -> C:/
    portable = to_portable_path(path)
    # 处理 Windows 网络路径 \\server\share -> //server/share
    if portable.startswith('//'):
        uri_path = portable
    else:
        uri_path = portable
    if readonly:
        return f'file:{uri_path}?immutable=1'
    return f'file:{uri_path}'


def to_vacuum_into_uri(dest_path: str) -> str:
    """VACUUM INTO 目标路径转 URI (必须用 / 分隔, 不加 immutable)。"""
    return to_portable_path(dest_path)
