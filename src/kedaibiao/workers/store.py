"""SQLite WAL 后台任务与流式日志持久化。

控制面与独立 Worker 子进程共用同一个数据库文件（开启 WAL 与 ``busy_timeout=10000``），
这样即使 Web 主控重启，进行中的任务进度、日志、代次信息与互斥锁依然完整保留。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from kedaibiao.db import SqliteStore

MAX_CONCURRENT_JOBS = 16


class JobBusyError(RuntimeError):
    """同账号已有任务在跑，或全局并发任务已达上限。"""


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False) if value is not None else "{}"


def _json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


class JobStore(SqliteStore):
    """独立任务持久化存储（``jobs`` 与 ``job_logs``）。"""

    def schema(self) -> str:
        return """
        CREATE TABLE IF NOT EXISTS jobs (
            job_id TEXT PRIMARY KEY,
            module_id TEXT NOT NULL,
            job_type TEXT NOT NULL,
            module_generation INTEGER NOT NULL DEFAULT 1,
            module_version TEXT NOT NULL DEFAULT '',
            platform TEXT NOT NULL DEFAULT '',
            owner_id INTEGER NOT NULL DEFAULT 0,
            account_id INTEGER,
            slot_key TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'running',
            pid INTEGER,
            socket_path TEXT NOT NULL DEFAULT '',
            entrypoint TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            meta_json TEXT NOT NULL DEFAULT '{}',
            result_json TEXT NOT NULL DEFAULT '{}',
            error TEXT NOT NULL DEFAULT '',
            cancel_requested INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            started_at TEXT NOT NULL,
            heartbeat_at TEXT NOT NULL,
            finished_at TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
        CREATE INDEX IF NOT EXISTS idx_jobs_slot ON jobs(slot_key, status);
        CREATE INDEX IF NOT EXISTS idx_jobs_platform_started ON jobs(platform, started_at);

        CREATE TABLE IF NOT EXISTS job_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL,
            at TEXT NOT NULL,
            level TEXT NOT NULL DEFAULT 'info',
            message TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_job_logs_job_id ON job_logs(job_id, id);
        """

    def migrate(self) -> None:
        self.add_column_if_missing("jobs", "entrypoint", "TEXT NOT NULL DEFAULT ''")
        self.add_column_if_missing("jobs", "module_version", "TEXT NOT NULL DEFAULT ''")
        self.add_column_if_missing("jobs", "result_json", "TEXT NOT NULL DEFAULT '{}'")
        self.index("idx_jobs_status", "jobs", ("status",))
        self.index("idx_jobs_slot", "jobs", ("slot_key", "status"))
        self.index("idx_jobs_platform_started", "jobs", ("platform", "started_at"))
        self.index("idx_job_logs_job_id", "job_logs", ("job_id", "id"))

    def create_job(
        self,
        *,
        job_id: str,
        module_id: str,
        job_type: str,
        module_generation: int = 1,
        module_version: str = "",
        platform: str = "",
        owner_id: int = 0,
        account_id: int | None = None,
        slot_key: str = "",
        title: str = "",
        socket_path: str = "",
        entrypoint: str = "",
        meta: dict[str, Any] | None = None,
        max_concurrent: int = MAX_CONCURRENT_JOBS,
    ) -> dict[str, Any]:
        now = _now_iso()
        with self.cursor() as cur:
            if not self._conn.in_transaction:
                cur.execute("BEGIN IMMEDIATE")
            if slot_key:
                row = cur.execute(
                    "SELECT job_id FROM jobs WHERE slot_key=? AND status='running' LIMIT 1",
                    (slot_key,),
                ).fetchone()
                if row is not None:
                    raise JobBusyError(
                        f"当前账号已有任务在跑（{row['job_id']}），请等待完成或停止后再启动"
                    )
            cnt_row = cur.execute(
                "SELECT COUNT(*) AS cnt FROM jobs WHERE status='running'"
            ).fetchone()
            if cnt_row is not None and int(cnt_row["cnt"]) >= max_concurrent:
                raise JobBusyError(
                    f"当前并发后台任务已达上限（{max_concurrent} 个），请等待部分任务完成或停止后再启动"
                )
            cur.execute(
                """
                INSERT INTO jobs (
                    job_id, module_id, job_type, module_generation, module_version,
                    platform, owner_id, account_id, slot_key, title, status,
                    pid, socket_path, entrypoint, summary, meta_json, result_json,
                    error, cancel_requested, created_at, started_at, heartbeat_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', NULL, ?, ?, '', ?, '{}', '', 0, ?, ?, ?, NULL)
                """,
                (
                    job_id,
                    module_id,
                    job_type,
                    int(module_generation),
                    module_version,
                    platform,
                    int(owner_id),
                    account_id,
                    slot_key,
                    title,
                    socket_path,
                    entrypoint,
                    _json_dumps(meta or {}),
                    now,
                    now,
                    now,
                ),
            )
        job = self.get_job(job_id, include_logs=True)
        assert job is not None
        return job

    def update_job(
        self,
        job_id: str,
        *,
        pid: int | None = None,
        socket_path: str | None = None,
        status: str | None = None,
        summary: str | None = None,
        meta: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        cancel_requested: bool | None = None,
        heartbeat_at: str | None = None,
        finished_at: str | None = None,
    ) -> None:
        sets: list[str] = []
        args: list[Any] = []
        if pid is not None:
            sets.append("pid=?")
            args.append(int(pid))
        if socket_path is not None:
            sets.append("socket_path=?")
            args.append(socket_path)
        if status is not None:
            sets.append("status=?")
            args.append(status)
        if summary is not None:
            sets.append("summary=?")
            args.append(summary)
        if meta is not None:
            sets.append("meta_json=?")
            args.append(_json_dumps(meta))
        if result is not None:
            sets.append("result_json=?")
            args.append(_json_dumps(result))
        if error is not None:
            sets.append("error=?")
            args.append(error)
        if cancel_requested is not None:
            sets.append("cancel_requested=?")
            args.append(1 if cancel_requested else 0)
        if heartbeat_at is not None:
            sets.append("heartbeat_at=?")
            args.append(heartbeat_at)
        if finished_at is not None:
            sets.append("finished_at=?")
            args.append(finished_at)
        if not sets:
            return
        args.append(job_id)
        self.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE job_id=?", args)

    def merge_meta(self, job_id: str, patch: dict[str, Any]) -> None:
        with self.cursor() as cur:
            row = cur.execute("SELECT meta_json FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                return
            current = _json_loads(row["meta_json"], {})
            if not isinstance(current, dict):
                current = {}
            current.update(patch)
            cur.execute(
                "UPDATE jobs SET meta_json=?, heartbeat_at=? WHERE job_id=?",
                (_json_dumps(current), _now_iso(), job_id),
            )

    def touch_heartbeat(self, job_id: str) -> None:
        self.execute("UPDATE jobs SET heartbeat_at=? WHERE job_id=?", (_now_iso(), job_id))

    def mark_cancel_requested(self, job_id: str) -> dict[str, Any] | None:
        self.execute("UPDATE jobs SET cancel_requested=1 WHERE job_id=?", (job_id,))
        return self.get_job(job_id, include_logs=True)

    def is_cancel_requested(self, job_id: str) -> bool:
        val = self.scalar("SELECT cancel_requested FROM jobs WHERE job_id=?", (job_id,))
        return bool(val)

    def finish_job(
        self,
        job_id: str,
        *,
        status: str,
        summary: str | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        now = _now_iso()
        self.update_job(
            job_id,
            status=status,
            summary=summary,
            result=result,
            error=error,
            heartbeat_at=now,
            finished_at=now,
        )

    def append_log(self, job_id: str, level: str, message: str) -> int:
        return self.execute(
            "INSERT INTO job_logs (job_id, at, level, message) VALUES (?, ?, ?, ?)",
            (job_id, _now_iso(), level, str(message)),
        )

    def get_logs(self, job_id: str, *, after_id: int = 0, limit: int = 400) -> list[dict[str, Any]]:
        rows = self.fetchall(
            """
            SELECT id, at, level, message
            FROM job_logs
            WHERE job_id=? AND id>?
            ORDER BY id ASC
            LIMIT ?
            """,
            (job_id, int(after_id), int(limit)),
        )
        return rows

    def _row_to_dict(self, row: dict[str, Any], *, include_logs: bool = False) -> dict[str, Any]:
        meta = _json_loads(row.get("meta_json"), {})
        if not isinstance(meta, dict):
            meta = {}
        result = _json_loads(row.get("result_json"), {})
        if not isinstance(result, dict):
            result = {}
        out: dict[str, Any] = {
            **meta,
            "job_id": row["job_id"],
            "module_id": row["module_id"],
            "job_type": row["job_type"],
            "module_generation": int(row["module_generation"]),
            "module_version": row.get("module_version") or "",
            "platform": row.get("platform") or "",
            "owner_id": int(row.get("owner_id") or 0),
            "account_id": row.get("account_id"),
            "title": row.get("title") or "",
            "status": row.get("status") or "running",
            "pid": row.get("pid"),
            "socket_path": row.get("socket_path") or "",
            "summary": row.get("summary") or "",
            "result": result,
            "error": row.get("error") or "",
            "cancel_requested": bool(row.get("cancel_requested")),
            "created_at": row.get("created_at"),
            "started_at": row.get("started_at"),
            "heartbeat_at": row.get("heartbeat_at"),
            "finished_at": row.get("finished_at"),
            "isolated": True,
        }
        if include_logs:
            out["logs"] = [
                {
                    "id": r["id"],
                    "at": r["at"],
                    "level": r["level"],
                    "message": r["message"],
                    "text": r["message"],
                }
                for r in self.get_logs(row["job_id"])
            ]
        return out

    def get_job(self, job_id: str, *, include_logs: bool = True) -> dict[str, Any] | None:
        row = self.fetchone("SELECT * FROM jobs WHERE job_id=?", (job_id,))
        if row is None:
            return None
        return self._row_to_dict(row, include_logs=include_logs)

    def list_jobs(
        self,
        *,
        platform: str | None = None,
        owner_id: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        args: list[Any] = []
        if platform:
            clauses.append("platform=?")
            args.append(platform)
        if owner_id is not None:
            clauses.append("owner_id=?")
            args.append(int(owner_id))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        args.append(int(limit))
        rows = self.fetchall(
            f"SELECT * FROM jobs {where} ORDER BY started_at DESC, rowid DESC LIMIT ?",
            args,
        )
        return [self._row_to_dict(r, include_logs=False) for r in rows]

    def running_jobs(self) -> list[dict[str, Any]]:
        rows = self.fetchall(
            "SELECT * FROM jobs WHERE status='running' ORDER BY started_at ASC, rowid ASC"
        )
        return [self._row_to_dict(r, include_logs=False) for r in rows]

    def active_counts_by_module(self) -> dict[str, dict[int, int]]:
        rows = self.fetchall(
            """
            SELECT module_id, module_generation, COUNT(*) AS cnt
            FROM jobs
            WHERE status='running'
            GROUP BY module_id, module_generation
            """
        )
        counts: dict[str, dict[int, int]] = {}
        for row in rows:
            mid = str(row["module_id"])
            gen = int(row["module_generation"] or 1)
            counts.setdefault(mid, {})[gen] = int(row["cnt"])
        return counts

    def job_stats_rows(
        self,
        *,
        platform: str | None = None,
        owner_id: int | None = None,
        exclude_pipeline: bool = True,
    ) -> list[dict[str, Any]]:
        """返回用于统计汇总的最小任务字段（job_id / platform / job_type / status / owner_id）。"""
        clauses: list[str] = []
        args: list[Any] = []
        if platform:
            clauses.append("platform=?")
            args.append(platform)
        if owner_id is not None:
            clauses.append("owner_id=?")
            args.append(int(owner_id))
        if exclude_pipeline:
            clauses.append("job_type != 'pipeline.run'")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return self.fetchall(
            f"SELECT job_id, platform, job_type, status, owner_id FROM jobs {where}",
            args,
        )


__all__ = ["JobBusyError", "JobStore", "MAX_CONCURRENT_JOBS"]
