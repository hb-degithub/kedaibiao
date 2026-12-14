"""独立 Worker 进程入口与执行上下文。

以 ``python -m kedaibiao.workers.runner --job-id ... --db ... --sock ... --entrypoint ...``
启动，通过 ``stdin`` 一次性接收凭据、环境快照与任务参数 JSON，随后立即关闭 ``stdin``，
绝不在命令行参数或磁盘明文文件中暴露敏感凭据。
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import inspect
import json
import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

from kedaibiao.core.models import Credentials
from kedaibiao.workers.ipc import WorkerIPCServer
from kedaibiao.workers.store import JobStore

log = logging.getLogger(__name__)


class WorkerCancelledError(RuntimeError):
    """任务收到取消请求后优雅中止。"""


def _coerce_credentials(raw: Any) -> Credentials | None:
    if raw is None:
        return None
    if isinstance(raw, Credentials):
        return raw
    if isinstance(raw, dict):
        return Credentials(
            username=str(raw.get("username") or ""),
            password=str(raw.get("password") or ""),
            extra=dict(raw.get("extra") or {}),
        )
    return None


class WorkerContext:
    """暴露给任务入口函数的运行时上下文。"""

    def __init__(
        self,
        *,
        job_id: str,
        db_path: str | Path,
        root: str | Path = ".",
        module_id: str = "",
        module_generation: int = 1,
        module_version: str = "",
        platform: str = "",
        owner_id: int = 0,
        account_id: int | None = None,
        params: dict[str, Any] | None = None,
        environ: dict[str, str] | None = None,
        cookie_file: str | None = None,
        credentials: Credentials | dict[str, Any] | None = None,
        store: JobStore | None = None,
    ) -> None:
        self.job_id = job_id
        self.db_path = Path(db_path)
        self.root = Path(root)
        self.module_id = module_id
        self.module_generation = int(module_generation)
        self.module_version = module_version
        self.platform = platform
        self.owner_id = int(owner_id)
        self.account_id = account_id
        self.params: dict[str, Any] = dict(params or {})
        self.environ: dict[str, str] = dict(environ or {})
        self.cookie_file = cookie_file
        self.credentials = _coerce_credentials(credentials)
        self._store = store
        self._owns_store = store is None
        self._cancel_event = threading.Event()
        self._commands: dict[str, Callable[[dict[str, Any]], Any]] = {}
        self._lock = threading.RLock()

    @property
    def store(self) -> JobStore:
        if self._store is None:
            self._store = JobStore(self.db_path)
            self._owns_store = True
        return self._store

    def close(self) -> None:
        if self._owns_store and self._store is not None:
            self._store.close()
            self._store = None

    def log(self, level: str, message: str) -> None:
        self.store.append_log(self.job_id, level, message)

    def update(self, *, summary: str | None = None, meta: dict[str, Any] | None = None) -> None:
        if summary is not None:
            self.store.update_job(self.job_id, summary=summary)
        if meta:
            self.store.merge_meta(self.job_id, meta)

    def request_cancel(self) -> None:
        self._cancel_event.set()
        try:
            self.store.mark_cancel_requested(self.job_id)
        except Exception:  # noqa: BLE001
            pass

    def is_cancelled(self) -> bool:
        if self._cancel_event.is_set():
            return True
        try:
            if self.store.is_cancel_requested(self.job_id):
                self._cancel_event.set()
                return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def sleep_interruptible(self, seconds: float) -> bool:
        """分片等待；返回 True 表示期间收到了停止请求。"""
        remaining = max(0.0, float(seconds))
        while remaining > 0:
            if self.is_cancelled():
                return True
            step = min(0.5, remaining)
            if self._cancel_event.wait(step):
                return True
            remaining -= step
        return self.is_cancelled()

    def register_command(self, name: str, fn: Callable[[dict[str, Any]], Any]) -> None:
        with self._lock:
            self._commands[name] = fn

    def dispatch_command(self, name: str, payload: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
        with self._lock:
            fn = self._commands.get(name)
        if fn is None:
            return {"ok": False, "error": f"未知 Worker 指令: {name!r}"}, b""
        result = fn(payload)
        if isinstance(result, bytes):
            return {"ok": True}, result
        if (
            isinstance(result, tuple)
            and len(result) == 2
            and isinstance(result[0], dict)
            and isinstance(result[1], (bytes, bytearray))
        ):
            return result[0], bytes(result[1])
        if isinstance(result, dict):
            return {"ok": True, "data": result}, b""
        return {"ok": True, "data": result}, b""


def load_entrypoint(spec: str) -> Callable[..., Any]:
    module_name, sep, attr_path = str(spec).partition(":")
    if not sep or not module_name or not attr_path:
        raise ValueError(f"非法 Worker 入口格式 {spec!r}，应为 'module.path:callable'")
    mod = importlib.import_module(module_name)
    obj: Any = mod
    for part in attr_path.split("."):
        obj = getattr(obj, part)
    if not callable(obj):
        raise TypeError(f"Worker 入口 {spec!r} 不是可调用对象")
    return obj


def _jsonable_result(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    return {"value": str(value)}


def execute_worker(
    ctx: WorkerContext,
    entrypoint: str,
    *,
    sock_path: str | Path | None = None,
) -> dict[str, Any]:
    """在当前线程/进程内运行 Worker 生命周期（含 UDS IPC、心跳与状态收口）。"""
    ipc_server: WorkerIPCServer | None = None
    stop_hb = threading.Event()
    hb_thread: threading.Thread | None = None

    def _handle_ipc(method: str, payload: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
        if method == "ping":
            return {
                "ok": True,
                "job_id": ctx.job_id,
                "pid": os.getpid(),
                "module_id": ctx.module_id,
                "module_generation": ctx.module_generation,
            }, b""
        if method == "status":
            job = ctx.store.get_job(ctx.job_id, include_logs=False)
            return {"ok": True, "job": job}, b""
        if method == "cancel":
            ctx.request_cancel()
            return {"ok": True, "cancel_requested": True}, b""
        if method == "command":
            cmd_name = str(payload.get("name") or "")
            cmd_payload = payload.get("payload")
            if not isinstance(cmd_payload, dict):
                cmd_payload = {}
            return ctx.dispatch_command(cmd_name, cmd_payload)
        return {"ok": False, "error": f"不支持的 IPC 方法: {method!r}"}, b""

    def _heartbeat_loop() -> None:
        while not stop_hb.wait(5.0):
            try:
                ctx.store.touch_heartbeat(ctx.job_id)
            except Exception:  # noqa: BLE001
                pass

    try:
        actual_sock = ""
        if sock_path is not None:
            ipc_server = WorkerIPCServer(sock_path, _handle_ipc)
            actual_sock = str(ipc_server.start())
        ctx.store.update_job(ctx.job_id, pid=os.getpid(), socket_path=actual_sock)
        hb_thread = threading.Thread(
            target=_heartbeat_loop,
            name=f"kdb-hb-{ctx.job_id}",
            daemon=True,
        )
        hb_thread.start()

        fn = load_entrypoint(entrypoint)
        raw_out = fn(ctx)
        if inspect.isawaitable(raw_out):
            raw_out = asyncio.run(raw_out)

        result = _jsonable_result(raw_out)
        status = str(result.get("status") or ("cancelled" if ctx.is_cancelled() else "succeeded"))
        summary = str(result.get("summary") or "")
        error = str(result.get("error") or "")
        ctx.store.finish_job(
            ctx.job_id,
            status=status,
            summary=summary or None,
            result=result,
            error=error or None,
        )
        return {"status": status, "summary": summary, "result": result}
    except WorkerCancelledError as exc:
        ctx.store.finish_job(ctx.job_id, status="cancelled", summary=str(exc) or "已取消")
        return {"status": "cancelled", "summary": str(exc)}
    except BaseException as exc:  # noqa: BLE001 - Worker 必须把错误写入数据库再退出
        log.exception("Worker 任务 %s 执行失败", ctx.job_id)
        err = f"{type(exc).__name__}: {exc}"
        try:
            ctx.store.append_log(ctx.job_id, "error", f"✗ 任务失败：{err}")
            ctx.store.finish_job(ctx.job_id, status="failed", error=err)
        except Exception:  # noqa: BLE001
            pass
        return {"status": "failed", "error": err}
    finally:
        stop_hb.set()
        if hb_thread is not None and hb_thread.is_alive():
            hb_thread.join(timeout=1.0)
        if ipc_server is not None:
            ipc_server.close()
        ctx.close()


async def run_pipeline_worker(ctx: WorkerContext) -> dict[str, Any]:
    """内置通用跑批 Worker 入口，供 ``pipeline.run`` 复用。"""
    from kedaibiao.config.settings import load_settings  # noqa: PLC0415
    from kedaibiao.core.models import TaskKind  # noqa: PLC0415
    from kedaibiao.platforms import load_builtin_adapters  # noqa: PLC0415
    from kedaibiao.runtime import build_runtime  # noqa: PLC0415
    from kedaibiao.tasks.pipeline import PipelineConfig  # noqa: PLC0415

    load_builtin_adapters()
    live = bool(ctx.params.get("live", False))
    limit = int(ctx.params.get("limit") or 0)
    raw_kinds = ctx.params.get("kinds") or []
    kinds = frozenset(TaskKind(str(k)) for k in raw_kinds if str(k).strip())

    settings = load_settings(root=ctx.root, environ=ctx.environ).merged({"dry_run": not live})
    runtime = build_runtime(
        root=ctx.root,
        settings=settings,
        config=PipelineConfig(
            dry_run=not live,
            min_confidence=settings.min_confidence,
            kinds=kinds,
            max_assignments=limit,
        ),
        environ=ctx.environ,
        cookie_file=ctx.cookie_file,
        owner_id=ctx.owner_id,
    )

    def _on_event(event: Any) -> None:
        name = getattr(event, "name", "event")
        payload = getattr(event, "payload", {})
        if name in ("run.finish", "assignment.done", "answer.low_confidence"):
            ctx.log("info", f"[{name}] {json.dumps(payload, ensure_ascii=False, default=str)}")

    runtime.bus.on("*", _on_event)
    try:
        report = await runtime.run(ctx.platform, credentials=ctx.credentials)
        status = "succeeded" if report.failed == 0 else "failed"
        records = [
            {
                "assignment_id": r.assignment_id,
                "status": r.status.value,
                "note": r.error or str(r.detail.get("reason", "")),
            }
            for r in report.records
        ]
        ctx.log(
            "ok" if report.failed == 0 else "warn",
            f"→ 跑批 {ctx.job_id} 结束：{report.summary()}",
        )
        return {
            "status": status,
            "summary": report.summary(),
            "records": records,
        }
    finally:
        runtime.close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kedaibiao.workers.runner")
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--sock", default="")
    parser.add_argument("--entrypoint", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    raw_stdin = sys.stdin.read()
    try:
        sys.stdin.close()
    except OSError:
        pass
    payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
    if not isinstance(payload, dict):
        raise ValueError("stdin 启动载荷必须是 JSON 对象")

    for extra_path in payload.get("extra_sys_path") or ():
        if extra_path and extra_path not in sys.path:
            sys.path.insert(0, str(extra_path))

    ctx = WorkerContext(
        job_id=args.job_id,
        db_path=args.db,
        root=payload.get("root") or ".",
        module_id=str(payload.get("module_id") or ""),
        module_generation=int(payload.get("module_generation") or 1),
        module_version=str(payload.get("module_version") or ""),
        platform=str(payload.get("platform") or ""),
        owner_id=int(payload.get("owner_id") or 0),
        account_id=payload.get("account_id"),
        params=payload.get("params") or {},
        environ=payload.get("environ") or {},
        cookie_file=payload.get("cookie_file"),
        credentials=payload.get("credentials"),
    )
    out = execute_worker(ctx, args.entrypoint, sock_path=args.sock or None)
    return 0 if out.get("status") in ("succeeded", "cancelled") else 1


if __name__ == "__main__":
    raise SystemExit(main())
