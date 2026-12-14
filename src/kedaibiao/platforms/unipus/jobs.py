"""U校园 AI 版（unipus）隔离后台任务 Worker 入口。"""

from __future__ import annotations

from typing import Any

from kedaibiao.workers.bridge import run_service_job_in_worker
from kedaibiao.workers.runner import WorkerContext


def run_brush_worker(ctx: WorkerContext) -> dict[str, Any]:
    """独立子进程入口：U校园刷课 / 刷学习时长 / 自动刷满目标时长。"""
    p = ctx.params
    initial_job: dict[str, Any] = {
        "job_id": ctx.job_id,
        "kind": "brush",
        "platform": ctx.platform or "unipus",
        "title": str(p.get("title") or "U校园刷课"),
        "course": str(p.get("course") or ""),
        "minutes": float(p.get("minutes") or 10.0),
        "confirm": bool(p.get("confirm", False)),
        "submit_pending": bool(p.get("submit_pending", False)),
        "only_required": bool(p.get("only_required", True)),
        "llm_subjective": bool(p.get("llm_subjective", False)),
        "until_target": bool(p.get("until_target", False)),
        "target_hours": p.get("target_hours"),
        "mode": str(p.get("mode") or "duration"),
        "duration_strategy": str(p.get("duration_strategy") or "task"),
        "max_groups": int(p.get("max_groups") or 60),
        "status": "running",
        "progress": 0,
        "summary": "任务已启动，正在独立进程中执行…",
        "error": "",
        "logs": [],
        "counts": dict(p.get("counts") or {}),
        "owner_id": ctx.owner_id,
        "account_id": ctx.account_id,
        "account_label": str(p.get("account_label") or ""),
        "account_username": str(p.get("account_username") or ""),
        "_slot_key": str(p.get("_slot_key") or ""),
    }

    def _run(child: Any) -> None:
        child._run_brush(
            ctx.job_id,
            ctx.platform or "unipus",
            str(p.get("course") or ""),
            float(p.get("minutes") or 10.0),
            bool(p.get("confirm", False)),
            bool(p.get("submit_pending", False)),
            bool(p.get("only_required", True)),
            float(p.get("interval") or 20.0),
            ctx.owner_id,
            ctx.cookie_file,
            ctx.credentials,
            bool(p.get("do_duration", True)),
            str(p.get("mode") or "duration"),
            int(p.get("max_groups") or 60),
            str(p.get("subjective_placeholder") or ""),
            bool(p.get("llm_subjective", False)),
            bool(p.get("resubmit_incomplete", False)),
            int(p.get("rooms") or 6),
            str(p.get("duration_strategy") or "task"),
            bool(p.get("until_target", False)),
            p.get("target_hours"),
            float(p.get("round_minutes") or 30.0),
        )

    return run_service_job_in_worker(
        ctx,
        initial_job=initial_job,
        runner=_run,
        sync_keys=(
            "kind",
            "course",
            "minutes",
            "confirm",
            "submit_pending",
            "only_required",
            "llm_subjective",
            "until_target",
            "target_hours",
            "mode",
            "duration_strategy",
            "max_groups",
            "progress",
            "counts",
            "account_label",
            "account_username",
        ),
    )


def run_auto_complete_all_worker(ctx: WorkerContext) -> dict[str, Any]:
    """独立子进程入口：U校园账号级一键统计与全清。"""
    p = ctx.params
    initial_job: dict[str, Any] = {
        "job_id": ctx.job_id,
        "kind": "auto-all",
        "platform": ctx.platform or "unipus",
        "title": str(p.get("title") or "U校园一键全清"),
        "confirm": bool(p.get("confirm", False)),
        "do_tasks": bool(p.get("do_tasks", True)),
        "do_duration": bool(p.get("do_duration", True)),
        "only_required": bool(p.get("only_required", True)),
        "llm_subjective": bool(p.get("llm_subjective", False)),
        "courses": list(p.get("courses") or []),
        "status": "running",
        "progress": 0,
        "summary": "正在独立进程中扫描该账号未完成教材与目标时长…",
        "error": "",
        "logs": [],
        "counts": dict(p.get("counts") or {}),
        "owner_id": ctx.owner_id,
        "account_id": ctx.account_id,
        "account_label": str(p.get("account_label") or ""),
        "account_username": str(p.get("account_username") or ""),
        "_slot_key": str(p.get("_slot_key") or ""),
    }

    def _run(child: Any) -> None:
        child._run_unipus_auto_complete_all(
            ctx.job_id,
            ctx.platform or "unipus",
            list(p.get("courses") or []),
            bool(p.get("do_tasks", True)),
            bool(p.get("do_duration", True)),
            bool(p.get("confirm", False)),
            bool(p.get("only_required", True)),
            bool(p.get("llm_subjective", False)),
            str(p.get("subjective_placeholder") or ""),
            float(p.get("interval") or 20.0),
            int(p.get("max_groups_per_course") or 200),
            float(p.get("round_minutes") or 30.0),
            bool(p.get("include_ended", False)),
            ctx.owner_id,
            ctx.cookie_file,
            ctx.credentials,
        )

    return run_service_job_in_worker(
        ctx,
        initial_job=initial_job,
        runner=_run,
        sync_keys=(
            "kind",
            "confirm",
            "do_tasks",
            "do_duration",
            "only_required",
            "llm_subjective",
            "courses",
            "progress",
            "counts",
            "account_label",
            "account_username",
        ),
    )


def run_batch_submit_worker(ctx: WorkerContext) -> dict[str, Any]:
    """独立子进程入口：U校园批量提交未完成任务组。"""
    p = ctx.params
    initial_job: dict[str, Any] = {
        "job_id": ctx.job_id,
        "kind": "batch-submit",
        "platform": ctx.platform or "unipus",
        "course": str(p.get("course") or ""),
        "confirm": bool(p.get("confirm", False)),
        "limit": int(p.get("limit") or 0),
        "interval": float(p.get("interval") or 8.0),
        "skip_done": bool(p.get("skip_done", True)),
        "llm_subjective": bool(p.get("llm_subjective", False)),
        "status": "running",
        "summary": "",
        "error": "",
        "logs": [],
        "items": [],
        "counts": dict(p.get("counts") or {}),
        "owner_id": ctx.owner_id,
        "account_id": ctx.account_id,
        "account_label": str(p.get("account_label") or ""),
        "account_username": str(p.get("account_username") or ""),
        "_slot_key": str(p.get("_slot_key") or ""),
    }

    def _run(child: Any) -> None:
        child._run_batch_submit(
            ctx.job_id,
            ctx.platform or "unipus",
            str(p.get("course") or ""),
            bool(p.get("confirm", False)),
            int(p.get("limit") or 0),
            float(p.get("interval") or 8.0),
            bool(p.get("skip_done", True)),
            ctx.owner_id,
            ctx.cookie_file,
            ctx.credentials,
            bool(p.get("llm_subjective", False)),
            str(p.get("subjective_placeholder") or ""),
        )

    return run_service_job_in_worker(
        ctx,
        initial_job=initial_job,
        runner=_run,
        sync_keys=(
            "kind",
            "course",
            "confirm",
            "limit",
            "interval",
            "skip_done",
            "llm_subjective",
            "items",
            "counts",
            "account_label",
            "account_username",
        ),
    )


__all__ = [
    "run_auto_complete_all_worker",
    "run_batch_submit_worker",
    "run_brush_worker",
]
