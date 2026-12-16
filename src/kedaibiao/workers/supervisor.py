"""后台任务监督器：子进程拉起、主控重启重连（Reattach）与 UDS 控制转发。"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, is_dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from kedaibiao.workers.ipc import ipc_request, resolve_socket_path
from kedaibiao.workers.runner import WorkerContext, execute_worker
from kedaibiao.workers.store import MAX_CONCURRENT_JOBS, JobStore

log = logging.getLogger(__name__)


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _serialize_credentials(creds: Any) -> dict[str, Any] | None:
    if creds is None:
        return None
    if isinstance(creds, dict):
        return creds
    if is_dataclass(creds) and not isinstance(creds, type):
        return asdict(creds)
    return {
        "username": str(getattr(creds, "username", "") or ""),
        "password": str(getattr(creds, "password", "") or ""),
        "extra": dict(getattr(creds, "extra", {}) or {}),
    }


class JobSupervisor:
    """控制面任务监督器。负责 Worker 进程生命周期与跨重启重连。"""

    def __init__(
        self,
        db_path: str | Path,
        runtime_dir: str | Path,
        *,
        worker_mode: str = "subprocess",
        max_concurrent: int = MAX_CONCURRENT_JOBS,
        python_executable: str | None = None,
        on_job_finished: Callable[[str], None] | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.runtime_dir = Path(runtime_dir)
        self.worker_mode = worker_mode
        self.max_concurrent = max_concurrent
        self.python_executable = python_executable or sys.executable
        self._on_job_finished = on_job_finished
        self.store = JobStore(self.db_path)
        self._lock = threading.RLock()
        self._closed = threading.Event()
        self._inproc_contexts: dict[str, WorkerContext] = {}
        self._procs: dict[str, subprocess.Popen[bytes]] = {}
        self._reattached_watchers: set[str] = set()

    def _fire_finished(self, module_id: str) -> None:
        if self._on_job_finished is not None and module_id:
            try:
                self._on_job_finished(module_id)
            except Exception:  # noqa: BLE001
                log.debug("on_job_finished 回调异常", exc_info=True)

    def spawn(
        self,
        *,
        job_type: str,
        entrypoint: str,
        module_id: str,
        module_generation: int = 1,
        module_version: str = "",
        platform: str = "",
        owner_id: int = 0,
        account_id: int | None = None,
        slot_key: str = "",
        title: str = "",
        params: dict[str, Any] | None = None,
        environ: dict[str, str] | None = None,
        cookie_file: str | None = None,
        credentials: Any = None,
        meta: dict[str, Any] | None = None,
        root: str | Path = ".",
        extra_sys_path: list[str] | tuple[str, ...] = (),
        job_id: str | None = None,
    ) -> dict[str, Any]:
        jid = job_id or f"w-{int(time.time())}-{uuid.uuid4().hex[:6]}"
        sock_path = resolve_socket_path(self.runtime_dir / "jobs" / f"{jid}.sock")
        job = self.store.create_job(
            job_id=jid,
            module_id=module_id,
            job_type=job_type,
            module_generation=module_generation,
            module_version=module_version,
            platform=platform or module_id,
            owner_id=owner_id,
            account_id=account_id,
            slot_key=slot_key,
            title=title,
            socket_path=str(sock_path),
            entrypoint=entrypoint,
            meta=meta,
            max_concurrent=self.max_concurrent,
        )

        if self.worker_mode == "in_process":
            ctx = WorkerContext(
                job_id=jid,
                db_path=self.db_path,
                root=root,
                module_id=module_id,
                module_generation=module_generation,
                module_version=module_version,
                platform=platform or module_id,
                owner_id=owner_id,
                account_id=account_id,
                params=params,
                environ=environ,
                cookie_file=cookie_file,
                credentials=credentials,
            )
            with self._lock:
                self._inproc_contexts[jid] = ctx

            def _run_thread() -> None:
                try:
                    execute_worker(ctx, entrypoint, sock_path=sock_path)
                finally:
                    with self._lock:
                        self._inproc_contexts.pop(jid, None)
                    self._fire_finished(module_id)

            threading.Thread(
                target=_run_thread,
                name=f"kdb-worker-{jid}",
                daemon=True,
            ).start()
            return job

        # 子进程隔离模式：独立会话拉起，凭据仅走 stdin 管道
        src_root = str(Path(__file__).resolve().parents[2])
        child_env = os.environ.copy()
        existing_pp = child_env.get("PYTHONPATH", "")
        pp_parts = [src_root] + ([existing_pp] if existing_pp else [])
        child_env["PYTHONPATH"] = os.pathsep.join(pp_parts)

        launch_payload = {
            "root": str(root),
            "module_id": module_id,
            "module_generation": int(module_generation),
            "module_version": module_version,
            "platform": platform or module_id,
            "owner_id": int(owner_id),
            "account_id": account_id,
            "params": dict(params or {}),
            "environ": dict(environ or {}),
            "cookie_file": cookie_file,
            "credentials": _serialize_credentials(credentials),
            "extra_sys_path": [str(p) for p in extra_sys_path if p],
        }
        stdin_bytes = json.dumps(launch_payload, ensure_ascii=False).encode("utf-8")

        cmd = [
            self.python_executable,
            "-m",
            "kedaibiao.workers.runner",
            "--job-id",
            jid,
            "--db",
            str(self.db_path),
            "--sock",
            str(sock_path),
            "--entrypoint",
            entrypoint,
        ]
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=True,
            close_fds=True,
            env=child_env,
        )
        assert proc.stdin is not None
        try:
            proc.stdin.write(stdin_bytes)
            proc.stdin.flush()
        finally:
            proc.stdin.close()

        self.store.update_job(jid, pid=proc.pid)
        job["pid"] = proc.pid
        with self._lock:
            self._procs[jid] = proc

        def _watch_proc() -> None:
            try:
                rc = proc.wait()
                if self._closed.is_set():
                    return
                stderr_tail = ""
                if proc.stderr is not None:
                    try:
                        raw_err = proc.stderr.read() or b""
                        stderr_tail = raw_err.decode("utf-8", errors="replace").strip()[-500:]
                    except OSError:
                        pass
                try:
                    current = self.store.get_job(jid, include_logs=False)
                except Exception:  # noqa: BLE001 - 主控正在关闭时 store 可能已关
                    return
                if current is not None and current.get("status") == "running":
                    err_msg = f"Worker 进程异常退出 (exit={rc})"
                    if stderr_tail:
                        err_msg += f": {stderr_tail}"
                    self.store.finish_job(jid, status="failed", error=err_msg)
            finally:
                with self._lock:
                    self._procs.pop(jid, None)
                if proc.stderr is not None:
                    try:
                        proc.stderr.close()
                    except OSError:
                        pass
                if not self._closed.is_set():
                    self._fire_finished(module_id)

        threading.Thread(
            target=_watch_proc,
            name=f"kdb-reap-{jid}",
            daemon=True,
        ).start()
        return job

    def reattach(self) -> dict[str, list[str]]:
        """控制面启动时扫描残留 running 任务，存活的重新接管，死掉的核销并释放互斥锁。"""
        reattached: list[str] = []
        reconciled: list[str] = []
        now_ts = time.time()

        for job in self.store.running_jobs():
            jid = str(job["job_id"])
            pid = job.get("pid")
            sock_path = str(job.get("socket_path") or "")
            module_id = str(job.get("module_id") or "")

            alive = False
            if _pid_alive(pid):
                if sock_path and Path(sock_path).exists():
                    try:
                        resp, _ = ipc_request(sock_path, "ping", timeout=0.5)
                        alive = bool(resp.get("ok"))
                    except OSError:
                        alive = False
                else:
                    # 刚拉起尚未完成 bind 的极短窗口内，允许按启动时间宽限 5 秒
                    started = str(job.get("started_at") or "")
                    try:
                        age = now_ts - datetime.fromisoformat(started).timestamp()
                        alive = age < 5.0
                    except ValueError:
                        alive = False

            if alive:
                self._start_reattached_watcher(jid, int(pid) if pid else None, module_id)
                reattached.append(jid)
                continue

            self.store.append_log(jid, "error", "✗ 检测到 Worker 进程已离线，主控已核销任务并释放账号槽位")
            self.store.finish_job(
                jid,
                status="failed",
                error="Worker 进程已退出（主控重连核销）",
            )
            self._fire_finished(module_id)
            reconciled.append(jid)

        return {"reattached": reattached, "reconciled": reconciled}

    def _start_reattached_watcher(self, jid: str, pid: int | None, module_id: str) -> None:
        with self._lock:
            if jid in self._reattached_watchers or jid in self._procs:
                return
            self._reattached_watchers.add(jid)

        def _watch_reattached() -> None:
            try:
                while not self._closed.is_set():
                    try:
                        current = self.store.get_job(jid, include_logs=False)
                    except Exception:  # noqa: BLE001
                        return
                    if current is None or current.get("status") != "running":
                        break
                    if not _pid_alive(pid):
                        if self._closed.wait(0.05):
                            return
                        try:
                            recheck = self.store.get_job(jid, include_logs=False)
                        except Exception:  # noqa: BLE001
                            return
                        if recheck is not None and recheck.get("status") == "running":
                            self.store.append_log(
                                jid,
                                "error",
                                "✗ 检测到重连 Worker 进程已退出，主控已核销任务并释放账号槽位",
                            )
                            self.store.finish_job(
                                jid,
                                status="failed",
                                error="Worker 进程异常退出（重连监控核销）",
                            )
                        break
                    self._closed.wait(0.1)
            finally:
                with self._lock:
                    self._reattached_watchers.discard(jid)
                if not self._closed.is_set():
                    self._fire_finished(module_id)

        threading.Thread(
            target=_watch_reattached,
            name=f"kdb-reattach-{jid}",
            daemon=True,
        ).start()

    def cancel(self, job_id: str) -> dict[str, Any] | None:
        job = self.store.get_job(job_id, include_logs=True)
        if job is None:
            return None
        if job.get("status") != "running":
            return job
        self.store.mark_cancel_requested(job_id)
        self.store.append_log(job_id, "warn", "· 收到停止请求：正在通知 Worker 安全退出…")

        with self._lock:
            ctx = self._inproc_contexts.get(job_id)
        if ctx is not None:
            ctx.request_cancel()

        sock_path = str(job.get("socket_path") or "")
        if sock_path and Path(sock_path).exists():
            try:
                ipc_request(sock_path, "cancel", timeout=2.0)
            except OSError:
                pass
        return self.store.get_job(job_id, include_logs=True)

    def command(
        self,
        job_id: str,
        name: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 10.0,
    ) -> tuple[dict[str, Any], bytes]:
        job = self.store.get_job(job_id, include_logs=False)
        if job is None:
            raise KeyError(f"任务不存在: {job_id}")
        sock_path = str(job.get("socket_path") or "")
        if not sock_path or not Path(sock_path).exists():
            raise RuntimeError(f"任务 {job_id} 当前没有可用控制通道")
        return ipc_request(
            sock_path,
            "command",
            {"name": name, "payload": payload or {}},
            timeout=timeout,
        )

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        return self.store.get_job(job_id, include_logs=True)

    def list_jobs(
        self,
        *,
        platform: str | None = None,
        owner_id: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        return self.store.list_jobs(platform=platform, owner_id=owner_id, limit=limit)

    def running_jobs(self) -> list[dict[str, Any]]:
        return self.store.running_jobs()

    def active_counts_by_module(self) -> dict[str, dict[int, int]]:
        return self.store.active_counts_by_module()

    def job_stats_rows(
        self,
        *,
        platform: str | None = None,
        owner_id: int | None = None,
        exclude_pipeline: bool = True,
    ) -> list[dict[str, Any]]:
        return self.store.job_stats_rows(
            platform=platform,
            owner_id=owner_id,
            exclude_pipeline=exclude_pipeline,
        )

    def wait_for_idle(self, timeout: float = 15.0) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() < deadline:
            if not self.store.running_jobs():
                return True
            time.sleep(0.05)
        return not self.store.running_jobs()

    def shutdown(self, *, stop_jobs: bool = False, wait_seconds: float = 10.0) -> dict[str, Any]:
        if self._closed.is_set():
            return {"cancelled": [], "remaining": [], "detached": not stop_jobs}
        cancelled: list[str] = []
        remaining: list[str] = []
        if stop_jobs:
            for job in self.store.running_jobs():
                jid = str(job["job_id"])
                self.cancel(jid)
                cancelled.append(jid)
            if cancelled and wait_seconds > 0:
                self.wait_for_idle(timeout=wait_seconds)
            remaining = [str(j["job_id"]) for j in self.store.running_jobs()]
        self._closed.set()
        self.store.close()
        return {"cancelled": cancelled, "remaining": remaining, "detached": not stop_jobs}


__all__ = ["JobSupervisor"]
