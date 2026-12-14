"""超星学习通（chaoxing）隔离后台任务 Worker 入口（含 UDS 实时画面/滑块/人工接管透传）。"""

from __future__ import annotations

from typing import Any

from kedaibiao.workers.bridge import run_service_job_in_worker
from kedaibiao.workers.runner import WorkerContext


def run_chaoxing_worker(ctx: WorkerContext) -> dict[str, Any]:
    """独立子进程入口：执行学习通考试/测验/刷课任务，并暴露 UDS 实时控制指令。"""
    from kedaibiao.api.service import Viewer  # noqa: PLC0415

    params = ctx.params
    action = str(params.get("action") or "exam")
    job_params = dict(params.get("job_params") or {})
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
        "kind": f"chaoxing-{action}",
        "platform": ctx.platform or "chaoxing",
        "action": action,
        "params": dict(job_params),
        "title": str(params.get("title") or f"学习通任务 ({action})"),
        "status": "running",
        "logs": [],
        "items": [],
        "steps": [],
        "score": None,
        "score_text": "",
        "submitted": False,
        "submit_note": "",
        "has_live": False,
        "human": "",
        "summary": "",
        "error": "",
        "owner_id": ctx.owner_id,
        "account_id": ctx.account_id,
        "account_label": str(params.get("account_label") or ""),
        "account_username": str(params.get("account_username") or ""),
    }

    def _setup(child: Any) -> None:
        ctx.register_command(
            "chaoxing.live",
            lambda _p: (
                {"ok": True, "has_frame": bool(frame)}
                if (frame := child.chaoxing_live(ctx.job_id))
                else {"ok": True, "has_frame": False},
                frame or b"",
            ),
        )
        ctx.register_command(
            "chaoxing.captcha",
            lambda _p: (
                {"ok": True, "captcha": child.chaoxing_captcha(ctx.job_id)},
                b"",
            ),
        )
        ctx.register_command(
            "chaoxing.pointer",
            lambda p: (
                child.chaoxing_pointer(
                    ctx.job_id,
                    str(p.get("kind") or ""),
                    float(p.get("nx") or 0.0),
                    float(p.get("ny") or 0.0),
                ),
                b"",
            ),
        )
        ctx.register_command(
            "chaoxing.human",
            lambda _p: ({"ok": bool(child.mark_human(ctx.job_id))}, b""),
        )

    def _run(child: Any) -> None:
        child._run_chaoxing_job(ctx.job_id, action, job_params, viewer)

    return run_service_job_in_worker(
        ctx,
        initial_job=initial_job,
        runner=_run,
        on_setup=_setup,
        sync_keys=(
            "kind",
            "action",
            "params",
            "items",
            "steps",
            "score",
            "score_text",
            "submitted",
            "submit_note",
            "has_live",
            "human",
            "account_label",
            "account_username",
        ),
    )


__all__ = ["run_chaoxing_worker"]
