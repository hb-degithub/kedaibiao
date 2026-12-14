"""Per-job Unix Domain Socket（UDS）服务端与客户端（纯标准库）。"""

from __future__ import annotations

import hashlib
import logging
import os
import socket
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from kedaibiao.workers.protocol import encode_frame, read_frame

log = logging.getLogger(__name__)

#: Linux sun_path 上限为 108 字节；留足余量，超过时回退到短路径
_MAX_UNIX_PATH_BYTES = 95

IPCHandler = Callable[[str, dict[str, Any]], tuple[dict[str, Any], bytes]]


def resolve_socket_path(desired: str | Path) -> Path:
    """保证 UDS 路径不超过操作系统 sun_path 长度限制并确保父目录为 0700。"""
    path = Path(desired)
    if len(str(path).encode("utf-8")) <= _MAX_UNIX_PATH_BYTES:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            path.parent.chmod(0o700)
        except OSError:
            pass
        return path

    uid = os.getuid() if hasattr(os, "getuid") else 0
    short_dir = Path(tempfile.gettempdir()) / f"kdb-ipc-{uid}"
    short_dir.mkdir(parents=True, exist_ok=True)
    try:
        short_dir.chmod(0o700)
    except OSError:
        pass
    digest = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:20]
    return short_dir / f"{digest}.sock"


class WorkerIPCServer:
    """运行在 Worker 子进程内的轻量 UDS RPC 服务端。"""

    def __init__(self, sock_path: str | Path, handler: IPCHandler) -> None:
        self.sock_path = resolve_socket_path(sock_path)
        self._handler = handler
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> Path:
        if not hasattr(socket, "AF_UNIX"):
            raise RuntimeError("当前平台不支持 AF_UNIX Socket")
        self.sock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if self.sock_path.exists():
                self.sock_path.unlink()
        except OSError:
            pass

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(str(self.sock_path))
            try:
                self.sock_path.chmod(0o600)
            except OSError:
                pass
            srv.listen(16)
            srv.settimeout(0.5)
        except Exception:
            srv.close()
            raise

        self._sock = srv
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._accept_loop,
            name=f"kdb-ipc-{self.sock_path.stem}",
            daemon=True,
        )
        self._thread.start()
        return self.sock_path

    def _accept_loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._serve_conn,
                args=(conn,),
                daemon=True,
            ).start()

    def _serve_conn(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(10.0)
            try:
                req, _ = read_frame(conn)
                method = str(req.get("method") or "")
                payload = req.get("payload")
                if not isinstance(payload, dict):
                    payload = {}
                resp_header, resp_bin = self._handler(method, payload)
                conn.sendall(encode_frame(resp_header, resp_bin))
            except Exception as exc:  # noqa: BLE001
                try:
                    conn.sendall(
                        encode_frame({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                    )
                except OSError:
                    pass

    def close(self) -> None:
        self._stop.set()
        srv = self._sock
        self._sock = None
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        try:
            if self.sock_path.exists():
                self.sock_path.unlink()
        except OSError:
            pass


def ipc_request(
    sock_path: str | Path,
    method: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 5.0,
) -> tuple[dict[str, Any], bytes]:
    """向 Worker UDS 发起一次同步 RPC 调用。"""
    path = Path(sock_path)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(path))
        sock.sendall(encode_frame({"method": method, "payload": payload or {}}))
        return read_frame(sock)


__all__ = ["IPCHandler", "WorkerIPCServer", "ipc_request", "resolve_socket_path"]
