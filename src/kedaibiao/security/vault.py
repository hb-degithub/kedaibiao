"""本机凭据保管：把「记住的密码」加密后放进账号库。

## 这是「混淆」，不是「加密存储」

明文密码要能被**无人值守**地用来重登，所以解密密钥必须在同一台机器上可读 ——
任何能读 ``data/.vault-key`` 的人都能解开。所以别把它当密码保险箱：

- ✅ 防的是：误把数据库拷进仓库 / 截图 / 上传备份时明文外泄；
- ❌ 防不住：本机有读权限的人、以及能读 ``data/`` 目录的进程。

控制台默认**关闭**，用户显式勾选「记住密码」才会写入。

## 构造

``HMAC-SHA256`` 派生密钥（scrypt）→ 用 HMAC 计数器模式生成密钥流异或明文 →
再附一个独立派生密钥算出的 HMAC-SHA256 标签做完整性校验。全部标准库，
不引第三方依赖（核心包零依赖是硬约束）。

存储格式::

    v1:<salt_hex>:<nonce_hex>:<ciphertext_hex>:<tag_hex>
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from contextlib import suppress
from pathlib import Path

#: 版本前缀，将来换构造时可以并存
VERSION = "v1"

_SCRYPT_N = 2 ** 14
_SCRYPT_R = 8
_SCRYPT_P = 1
_KEY_BYTES = 32
_SALT_BYTES = 16
_NONCE_BYTES = 16
_TAG_BYTES = 32


class VaultError(RuntimeError):
    """保管箱读写失败（密钥缺失、密文损坏、标签不匹配）。"""


def _key_file(data_dir: str | Path) -> Path:
    return Path(data_dir) / ".vault-key"


def load_or_create_key(data_dir: str | Path) -> bytes:
    """读本机主密钥；不存在就生成一个（0600，只在本机）。

    放 ``data/`` 下 —— 那个目录已经在 ``.gitignore`` 里，不会被提交。

    ⚠️ **密钥是随机字节，不能当文本 ``strip()``**：32 字节里完全可能出现末尾的
    ``0x20``/``0x09``/``0x0A``（约 4.5% 的概率），strip 之后长度不够 32 就会被
    判成「密钥文件损坏」，而下次读到的密钥也已经和写进去的不是同一把 ——
    现象是「同一个目录随机读不出钥匙」。
    """
    path = _key_file(data_dir)
    if path.is_file():
        raw = path.read_bytes()
        if len(raw) >= _KEY_BYTES:
            return raw[:_KEY_BYTES]
        # 兼容手工/echo 写入（带换行）的密钥文件：只在**长度不够**时才 strip 一次
        stripped = raw.strip()
        if len(stripped) >= _KEY_BYTES:
            return stripped[:_KEY_BYTES]
        raise VaultError(f"密钥文件损坏：{path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(_KEY_BYTES)
    path.write_bytes(key)
    with suppress(OSError):   # 非 POSIX 或权限受限时不影响可用性
        path.chmod(0o600)
    return key


def _derive(master: bytes, salt: bytes, purpose: bytes) -> bytes:
    return hashlib.scrypt(
        master, salt=salt + purpose, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P,
        dklen=_KEY_BYTES, maxmem=64 * 1024 * 1024,
    )


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    """HMAC-SHA256 计数器模式密钥流。"""
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hmac.new(key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def encrypt(master: bytes, plaintext: str) -> str:
    """加密一个秘密（通常是平台密码）；返回可入库的单行字符串。"""
    if not plaintext:
        raise VaultError("空内容不需要加密")
    salt = secrets.token_bytes(_SALT_BYTES)
    nonce = secrets.token_bytes(_NONCE_BYTES)
    enc_key = _derive(master, salt, b"enc")
    mac_key = _derive(master, salt, b"mac")
    data = plaintext.encode("utf-8")
    stream = _keystream(enc_key, nonce, len(data))
    cipher = bytes(a ^ b for a, b in zip(data, stream, strict=True))
    tag = hmac.new(mac_key, nonce + cipher, hashlib.sha256).digest()
    return ":".join([
        VERSION, salt.hex(), nonce.hex(), cipher.hex(), tag.hex(),
    ])


def decrypt(master: bytes, token: str) -> str:
    """解密；任何不一致都抛 :class:`VaultError`，绝不返回半截明文。"""
    parts = (token or "").split(":")
    if len(parts) != 5 or parts[0] != VERSION:
        raise VaultError("密文格式不对（期望 v1:salt:nonce:cipher:tag）")
    _, salt_hex, nonce_hex, cipher_hex, tag_hex = parts
    try:
        salt = bytes.fromhex(salt_hex)
        nonce = bytes.fromhex(nonce_hex)
        cipher = bytes.fromhex(cipher_hex)
        tag = bytes.fromhex(tag_hex)
    except ValueError as exc:
        raise VaultError("密文里有非法十六进制字符") from exc
    enc_key = _derive(master, salt, b"enc")
    mac_key = _derive(master, salt, b"mac")
    expected = hmac.new(mac_key, nonce + cipher, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, tag):
        raise VaultError("完整性校验失败（密文被改过，或换了机器/密钥）")
    stream = _keystream(enc_key, nonce, len(cipher))
    data = bytes(a ^ b for a, b in zip(cipher, stream, strict=True))
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:  # pragma: no cover - 校验通过后几乎不可能
        raise VaultError("解密结果不是合法 UTF-8") from exc


__all__ = [
    "VaultError",
    "decrypt",
    "encrypt",
    "load_or_create_key",
]
