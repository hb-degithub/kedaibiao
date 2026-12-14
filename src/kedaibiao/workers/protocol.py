"""Worker UDS 通信帧协议（纯标准库）。

帧格式（大端序）：
    +-------------------+------------------------+--------------------+-----------------------+
    | header_len (4B)   | header_json (UTF-8)    | binary_len (4B)    | binary_payload (raw)  |
    +-------------------+------------------------+--------------------+-----------------------+

把 JSON 元信息与二进制载荷（如超星实时 JPEG 截图）分两段写，既能传结构化控制指令，
又避免高频图像传输的 Base64 编码开销。
"""

from __future__ import annotations

import json
import socket
import struct
from typing import Any

_LEN_STRUCT = struct.Struct(">I")
MAX_FRAME_BYTES = 16 * 1024 * 1024


class ProtocolError(OSError):
    """帧损坏或超出大小上限。"""


def encode_frame(header: dict[str, Any], binary: bytes = b"") -> bytes:
    header_bytes = json.dumps(header, ensure_ascii=False).encode("utf-8")
    if len(header_bytes) > MAX_FRAME_BYTES:
        raise ProtocolError(f"IPC JSON 头过大: {len(header_bytes)} 字节")
    if len(binary) > MAX_FRAME_BYTES:
        raise ProtocolError(f"IPC 二进制载荷过大: {len(binary)} 字节")
    return (
        _LEN_STRUCT.pack(len(header_bytes))
        + header_bytes
        + _LEN_STRUCT.pack(len(binary))
        + binary
    )


def read_exact(sock: socket.socket, size: int) -> bytes:
    if size == 0:
        return b""
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise EOFError("IPC 连接提前关闭")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_frame(sock: socket.socket) -> tuple[dict[str, Any], bytes]:
    raw_hlen = read_exact(sock, 4)
    (hlen,) = _LEN_STRUCT.unpack(raw_hlen)
    if hlen > MAX_FRAME_BYTES:
        raise ProtocolError(f"非法 IPC JSON 头长度: {hlen}")
    header_bytes = read_exact(sock, hlen)
    try:
        header = json.loads(header_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError(f"IPC JSON 头解析失败: {exc}") from exc
    if not isinstance(header, dict):
        raise ProtocolError("IPC JSON 头必须是对象")

    raw_blen = read_exact(sock, 4)
    (blen,) = _LEN_STRUCT.unpack(raw_blen)
    if blen > MAX_FRAME_BYTES:
        raise ProtocolError(f"非法 IPC 二进制载荷长度: {blen}")
    binary = read_exact(sock, blen)
    return header, binary


__all__ = ["MAX_FRAME_BYTES", "ProtocolError", "encode_frame", "read_exact", "read_frame"]
