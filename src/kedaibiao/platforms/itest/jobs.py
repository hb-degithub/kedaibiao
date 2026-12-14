"""iTEST（itest）隔离后台任务 Worker 入口。"""

from __future__ import annotations

from typing import Any

from kedaibiao.workers.bridge import run_service_job_in_worker
from kedaibiao.workers.runner import WorkerContext


def run_itest_auto_worker(ctx: WorkerContext) -> dict[str, Any]:
    """独立子进程入口：执行 iTEST 一键自动化（取卷 → 听力 → 作答 → 核验 → 复核）。"""
    from kedaibiao.api.service import Viewer  # noqa: PLC0415

    params = ctx.params
    exam_id = str(params.get("exam_id") or "")
    raw_wait = params.get("autosave_wait")
    autosave_wait = float(raw_wait) if raw_wait is not None else None
    viewer = (
        Viewer(
            user_id=ctx.owner_id,
            is_superadmin=bool(params.get("is_superadmin")),
            username=str(params.get("username") or ""),
        )
        if ctx.owner_id > 0
        else None
    )

    initial_job: dict[str, Any] = {
        "job_id": ctx.job_id,
        "kind": "itest-auto",
        "platform": ctx.platform or "itest",
        "exam_id": exam_id,
        "title": str(params.get("title") or f"iTEST 自动作答 · {exam_id}"),
        "status": "running",
        "logs": [],
        "steps": [],
        "verify": None,
        "manual": [],
        "paper": None,
        "error": "",
        "owner_id": ctx.owner_id,
        "account_id": ctx.account_id,
        "account_label": str(params.get("account_label") or ""),
        "account_username": str(params.get("account_username") or ""),
    }

    def _run(child: Any) -> None:
        child._run_itest_auto(ctx.job_id, exam_id, viewer, autosave_wait)

    return run_service_job_in_worker(
        ctx,
        initial_job=initial_job,
        runner=_run,
        sync_keys=(
            "kind",
            "exam_id",
            "steps",
            "verify",
            "manual",
            "paper",
            "account_label",
            "account_username",
        ),
    )


__all__ = ["run_itest_auto_worker"]
