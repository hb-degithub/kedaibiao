"""批改网（pigai）隔离后台任务 Worker 入口。"""

from __future__ import annotations

from typing import Any

from kedaibiao.workers.bridge import run_service_job_in_worker
from kedaibiao.workers.runner import WorkerContext


def run_grade_loop_worker(ctx: WorkerContext) -> dict[str, Any]:
    """独立子进程入口：执行批改网「写 → 交 → 等分 → 改写 → 再交」评分循环。"""
    from kedaibiao.api.service import Viewer  # noqa: PLC0415

    params = ctx.params
    rid = str(params.get("rid") or "")
    target_score = float(params.get("target_score") or 90.0)
    max_attempts = int(params.get("max_attempts") or 3)
    initial_essay = str(params.get("initial_essay") or "")
    analysis_timeout = float(params.get("analysis_timeout") or 180.0)
    resubmit_without_score = bool(params.get("resubmit_without_score", False))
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
        "platform": ctx.platform or "pigai",
        "rid": rid,
        "title": str(params.get("title") or f"批改网作文 {rid} 提分循环"),
        "target_score": target_score,
        "max_attempts": max_attempts,
        "analysis_timeout": analysis_timeout,
        "resubmit_without_score": resubmit_without_score,
        "status": "running",
        "events": [],
        "attempts": [],
        "stop_reason": "",
        "message": "",
        "best_score": None,
        "initial_essay": initial_essay,
        "owner_id": ctx.owner_id,
        "account_id": ctx.account_id,
        "account_label": str(params.get("account_label") or ""),
        "account_username": str(params.get("account_username") or ""),
    }

    def _run(child: Any) -> None:
        child._run_grade_loop(
            ctx.job_id,
            ctx.platform or "pigai",
            rid,
            target_score,
            max_attempts,
            initial_essay,
            viewer,
            analysis_timeout,
            resubmit_without_score,
            ctx.account_id,
        )

    return run_service_job_in_worker(
        ctx,
        initial_job=initial_job,
        runner=_run,
        sync_keys=(
            "rid",
            "target_score",
            "max_attempts",
            "analysis_timeout",
            "resubmit_without_score",
            "events",
            "attempts",
            "stop_reason",
            "message",
            "best_score",
            "account_label",
            "account_username",
        ),
    )


__all__ = ["run_grade_loop_worker"]
