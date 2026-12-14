"""隔离 Worker 与 ``ConsoleService`` 现有后台跑批实现之间的轻量桥接层。

让每个平台模块（``pigai`` / ``unipus`` / ``chaoxing`` / ``itest``）可以运行在独立
子进程中，同时把增量日志、进度、``counts`` / ``events`` / ``attempts`` 等字段实时
镜像回 SQLite WAL ``jobs`` / ``job_logs`` 表，并响应 UDS 取消信号。
"""

from __future__ import annotations

import copy
import threading
from collections.abc import Callable
from typing import Any

from kedaibiao.config.settings import resolve_environ
from kedaibiao.workers.runner import WorkerContext


def run_service_job_in_worker(
    ctx: WorkerContext,
    *,
    initial_job: dict[str, Any],
    runner: Callable[[Any], None],
    sync_keys: tuple[str, ...] = (),
    poll_interval: float = 0.4,
    on_setup: Callable[[Any], None] | None = None,
) -> dict[str, Any]:
    """在当前隔离 Worker 进程内构造轻量 ``ConsoleService`` 执行指定后台逻辑并同步状态。"""
    from kedaibiao.api.service import ConsoleService  # noqa: PLC0415

    env = dict(ctx.environ) if ctx.environ else dict(resolve_environ(ctx.root))
    env["KEDAIBIAO_HOTPLUG_WORKER_MODE"] = "in_process"

    child = ConsoleService(root=ctx.root, environ=env)
    child._cancelled = lambda _jid=ctx.job_id: ctx.is_cancelled()  # type: ignore[method-assign]

    job_copy = copy.deepcopy(initial_job)
    job_copy.setdefault("job_id", ctx.job_id)
    job_copy.setdefault("platform", ctx.platform)
    job_copy.setdefault("status", "running")
    job_copy.setdefault("logs", [])

    with child._lock:
        child._jobs.append(job_copy)
        child._jobs_by_id[ctx.job_id] = job_copy
        slot_key = str(job_copy.get("_slot_key") or "")
        if slot_key:
            child._active_jobs_by_key[slot_key] = ctx.job_id
            child._job_slot_key[ctx.job_id] = slot_key

    stop_sync = threading.Event()
    synced_logs = 0
    last_title = str(job_copy.get("title") or "")
    last_summary = str(job_copy.get("summary") or "")
    last_meta_snapshot: dict[str, Any] = {}

    def _flush_once() -> dict[str, Any] | None:
        nonlocal synced_logs, last_title, last_summary, last_meta_snapshot
        with child._lock:
            cur = child._jobs_by_id.get(ctx.job_id)
            if cur is None:
                return None
            logs_snap = list(cur.get("logs") or [])
            summary = str(cur.get("summary") or "")
            title = str(cur.get("title") or "")
            status = str(cur.get("status") or "running")
            error = str(cur.get("error") or "")
            meta_patch: dict[str, Any] = {}
            for key in sync_keys:
                if key in cur:
                    meta_patch[key] = copy.deepcopy(cur[key])
            if title and title != last_title:
                meta_patch["title"] = title

        if len(logs_snap) > synced_logs:
            for item in logs_snap[synced_logs:]:
                if isinstance(item, dict):
                    lvl = str(item.get("level") or "info")
                    msg = str(item.get("text") or item.get("message") or "")
                    if msg:
                        ctx.log(lvl, msg)
            synced_logs = len(logs_snap)

        if title and title != last_title:
            ctx.store.update_job(ctx.job_id, summary=summary or None)
            last_title = title
        if summary != last_summary or meta_patch != last_meta_snapshot:
            ctx.update(
                summary=summary if summary != last_summary else None,
                meta=meta_patch if meta_patch != last_meta_snapshot else None,
            )
            last_summary = summary
            last_meta_snapshot = meta_patch
        return {"status": status, "summary": summary, "error": error}

    def _sync_loop() -> None:
        while not stop_sync.wait(poll_interval):
            try:
                _flush_once()
            except Exception:  # noqa: BLE001
                pass

    sync_thread = threading.Thread(
        target=_sync_loop,
        name=f"kdb-bridge-{ctx.job_id}",
        daemon=True,
    )
    sync_thread.start()
    try:
        if on_setup is not None:
            on_setup(child)
        runner(child)
    finally:
        stop_sync.set()
        if sync_thread.is_alive():
            sync_thread.join(timeout=1.0)
        final_state = _flush_once() or {}
        try:
            child.job_supervisor.shutdown(stop_jobs=False)
        except Exception:  # noqa: BLE001
            pass

    final_status = str(final_state.get("status") or "succeeded")
    if final_status == "running":
        final_status = "cancelled" if ctx.is_cancelled() else "succeeded"
    return {
        "status": final_status,
        "summary": str(final_state.get("summary") or ""),
        "error": str(final_state.get("error") or ""),
    }


__all__ = ["run_service_job_in_worker"]
