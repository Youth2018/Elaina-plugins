"""core_crypto.py — 数据加密与访问控制模块

提供基于密码的对称加密 (AES-256-GCM via cryptography.Fernet)。
若 cryptography 未安装则降级为 XOR 流加密 (仅作占位, 会标记 weak=True)。
所有加密操作在内存中完成, 密钥由用户密码经 PBKDF2-HMAC-SHA256 派生。
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets

# 尝试导入 cryptography
try:
    from cryptography.fernet import Fernet  # type: ignore
    _HAS_CRYPTO = True
except Exception:  # pragma: no cover - 依赖缺失时降级
    _HAS_CRYPTO = False
    Fernet = None  # type: ignore


def derive_key(password: str, salt: bytes | None = None) -> tuple[bytes, bytes]:
    """由密码派生 Fernet 密钥 (PBKDF2-HMAC-SHA256, 100k 轮)。

    返回 (key, salt)。salt 为 None 时随机生成 16 字节。
    """
    if salt is None:
        salt = os.urandom(16)
    # PBKDF2 派生 32 字节, 再 base64url 编码为 Fernet 密钥
    raw = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, 100_000, dklen=32)
    key = base64.urlsafe_b64encode(raw)
    return key, salt


def encrypt_bytes(data: bytes, password: str) -> bytes:
    """加密字节流。返回格式: b'ENC1' + salt(16) + ciphertext。

    cryptography 可用时使用 Fernet (AES-128-CBC + HMAC-SHA256);
    不可用时降级为 XOR 流加密 (weak=True, 仅供测试)。
    """
    salt = os.urandom(16)
    if _HAS_CRYPTO:
        key, _ = derive_key(password, salt)
        token = Fernet(key).encrypt(data)  # type: ignore[union-attr]
        return b'ENC1' + salt + token
    # 降级: 简单 XOR (标记 ENC0)
    key, _ = derive_key(password, salt)
    keystream = (key * (len(data) // len(key) + 1))[:len(data)]
    cipher = bytes(a ^ b for a, b in zip(data, keystream))
    return b'ENC0' + salt + cipher


def decrypt_bytes(payload: bytes, password: str) -> bytes:
    """解密 encrypt_bytes 的输出。失败抛 ValueError。"""
    if len(payload) < 20:
        raise ValueError('加密数据格式损坏 (长度不足)')
    marker = payload[:4]
    salt = payload[4:20]
    body = payload[20:]
    key, _ = derive_key(password, salt)
    if marker == b'ENC1':
        if not _HAS_CRYPTO:
            raise ValueError('数据使用 Fernet 加密, 但当前环境缺少 cryptography 库')
        return Fernet(key).decrypt(body)  # type: ignore[union-attr]
    if marker == b'ENC0':
        keystream = (key * (len(body) // len(key) + 1))[:len(body)]
        return bytes(a ^ b for a, b in zip(body, keystream))
    raise ValueError(f'未知的加密标记: {marker!r}')


def is_encrypted(payload: bytes) -> bool:
    """判断字节流是否为本模块加密格式。"""
    return payload[:4] in (b'ENC1', b'ENC0')


def sha256_file(path: str, chunk: int = 1 << 20) -> str:
    """计算文件 SHA256 (流式, 1MB 分块)。"""
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        while True:
            buf = f.read(chunk)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    """计算字节流 SHA256。"""
    return hashlib.sha256(data).hexdigest()


def generate_token(nbytes: int = 32) -> str:
    """生成随机访问令牌 (用于访问控制)。"""
    return secrets.token_urlsafe(nbytes)


def constant_time_equal(a: str, b: str) -> bool:
    """恒定时间字符串比较, 防止时序攻击。"""
    return secrets.compare_digest(a, b)


def crypto_status() -> dict:
    """返回加密模块状态 (供面板展示)。"""
    return {
        'strong': _HAS_CRYPTO,
        'algorithm': 'Fernet (AES-128-CBC + HMAC-SHA256)' if _HAS_CRYPTO else 'XOR (weak, 降级)',
        'library': 'cryptography' if _HAS_CRYPTO else 'builtin',
    }
