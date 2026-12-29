"""东软智慧教育（neusoft）动作声明与处理器。"""

from __future__ import annotations

import asyncio
from typing import Any

from kedaibiao.api.actions import (
    ActionInputError,
    ActionParam,
    ActionSpec,
    Handler,
    column,
    detail,
    field,
    message,
    register,
    table,
    table_section,
    text_section,
)


async def _neusoft_find_course(adapter: Any, params: dict[str, Any]) -> Any:
    """按课程号或课程名定位一门课。"""
    key = str(params.get("course") or "").strip()
    if not key:
        raise ActionInputError("缺少课程号（course）")
    courses = await adapter.list_courses()
    for item in courses:
        if item.remote_id == key:
            return item
    for item in courses:
        if item.name == key:
            return item
    raise ActionInputError(f"没有找到课程 {key}（用 `action neusoft courses` 看课程号）")


async def _neusoft_resources(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """某门课的资源清单与完成度（只读）。"""
    course = await _neusoft_find_course(adapter, params)
    items = await adapter.list_course_resources(course)
    type_names = {1: "视频", 3: "文档", 4: "图片"}
    rows = [
        {
            "res_id": item.res_id,
            "name": item.name or "—",
            "type": type_names.get(item.res_type, f"其他({item.res_type})"),
            "status": "已完成" if item.is_completed else "未完成",
            "completable": "是" if item.is_completable else "否",
            "completed_bool": bool(item.is_completed),
            "completable_bool": bool(item.is_completable),
            "supported_bool": bool(getattr(item, "is_study_supported", item.is_completable)),
        }
        for item in items
    ]
    completable_total = sum(1 for item in items if item.is_completable)
    completed_total = sum(
        1 for item in items if item.is_completable and item.is_completed
    )
    pending = completable_total - completed_total
    pct = round(completed_total / completable_total * 100) if completable_total else None
    pct_text = f" · {completed_total}/{completable_total} ({pct}%)" if completable_total else ""
    return table(
        platform=adapter.name,
        action="resources",
        label="课程资源",
        title=f"{course.name} · 资源 {len(items)} 个{pct_text}（待完成 {pending}）",
        note="只读。刷课请用 study 动作 —— 它按回读的学习状态判定，不是看接口返回。",
        columns=[
            column("res_id", "资源号", mono=True),
            column("name", "名称"),
            column("type", "类型"),
            column("status", "状态"),
            column("completable", "可刷"),
        ],
        rows=rows,
        empty_hint="这门课没有资源。",
    )


async def _neusoft_progress(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """并发检测全部（或指定学期/单门）东软课程的资源完成度（只读）。"""
    term_filter = str(params.get("term") or "").strip()
    course_filter = str(params.get("course") or "").strip()
    courses = list(await adapter.list_courses())
    if course_filter:
        courses = [
            c
            for c in courses
            if c.remote_id == course_filter or c.name == course_filter
        ]
        if not courses:
            raise ActionInputError(
                f"没有找到课程 {course_filter}（用 `action neusoft courses` 看课程号）"
            )
    elif term_filter:
        courses = [
            c
            for c in courses
            if term_filter in str(c.term or "")
            or str((c.raw or {}).get("term_id") or "") == term_filter
        ]

    sem = asyncio.Semaphore(6)

    async def _probe(c: Any) -> dict[str, Any]:
        async with sem:
            try:
                items = list(await adapter.list_course_resources(c))
            except Exception as exc:  # noqa: BLE001 - 单门课失败不拖垮整批检测
                return {
                    "id": c.remote_id,
                    "name": c.name or c.remote_id,
                    "term": c.term or "—",
                    "teacher": c.teacher or "—",
                    "done": 0,
                    "total": 0,
                    "pending": 0,
                    "supported_pending": 0,
                    "image_pending": 0,
                    "total_resources": 0,
                    "progress_pct": None,
                    "progress": "检测失败",
                    "status": "检测失败",
                    "error": str(exc),
                }
        comp = [r for r in items if getattr(r, "is_completable", True)]
        done = sum(1 for r in comp if getattr(r, "is_completed", False))
        total = len(comp)
        pending = total - done
        supported_pending = sum(
            1
            for r in comp
            if not getattr(r, "is_completed", False)
            and getattr(r, "is_study_supported", True)
        )
        image_pending = max(0, pending - supported_pending)
        pct = round(done / total * 100) if total > 0 else None
        if total == 0:
            status = "无资源"
            progress_text = "无学习资源"
        elif pending == 0:
            status = "已完成"
            progress_text = f"{done}/{total} (100%)"
        elif supported_pending > 0:
            status = (
                f"待刷 {supported_pending} 项（含 {image_pending} 图）"
                if image_pending
                else f"待刷 {supported_pending} 项"
            )
            progress_text = f"{done}/{total} ({pct}%)"
        else:
            status = f"仅剩 {image_pending} 张图片"
            progress_text = f"{done}/{total} ({pct}%)"
        return {
            "id": c.remote_id,
            "name": c.name or c.remote_id,
            "term": c.term or "—",
            "teacher": c.teacher or "—",
            "done": done,
            "total": total,
            "pending": pending,
            "supported_pending": supported_pending,
            "image_pending": image_pending,
            "total_resources": len(items),
            "progress_pct": pct,
            "progress": progress_text,
            "status": status,
            "error": "",
        }

    rows = list(await asyncio.gather(*(_probe(c) for c in courses)))
    with_pending = sum(1 for r in rows if r["pending"] > 0)
    total_pending = sum(int(r["pending"]) for r in rows)
    total_supported_pending = sum(int(r["supported_pending"]) for r in rows)
    completed_courses = sum(1 for r in rows if r["total"] > 0 and r["pending"] == 0)
    empty_courses = sum(1 for r in rows if r["total"] == 0 and not r["error"])
    return table(
        platform=adapter.name,
        action="progress",
        label="课程完成度",
        title=(
            f"东软课程完成度（共 {len(rows)} 门：待完成 {with_pending} 门 / "
            f"{total_pending} 项，已全完 {completed_courses} 门，无资源 {empty_courses} 门）"
        ),
        note=(
            f"只读检测：可自动刷视频/文档待完成 {total_supported_pending} 项；"
            "图片类资源平台计入待完成但不支持自动刷，已单独标注。"
        ),
        columns=[
            column("name", "课程"),
            column("term", "学期"),
            column("progress", "完成度", mono=True),
            column("status", "状态"),
            column("total_resources", "总资源", mono=True),
        ],
        rows=rows,
        empty_hint="没有可检测的课程。",
    )


async def _neusoft_study(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """刷课（写操作）。默认只刷 1 个，用于先验证账号状态。"""
    course = await _neusoft_find_course(adapter, params)
    raw_limit = str(params.get("limit") or "").strip()
    try:
        limit = int(raw_limit) if raw_limit else 1
    except ValueError as exc:
        raise ActionInputError(f"limit 必须是整数，收到 {raw_limit!r}") from exc
    if limit <= 0:
        raise ActionInputError("limit 必须大于 0")
    report = await adapter.play_course(course, only_pending=True, limit=limit)
    return detail(
        platform=adapter.name,
        action="study",
        label="刷课",
        title=f"{course.name} · 本次处理 {limit} 个资源",
        note=(
            "完成状态以**回读** studyStatus==2 为准：接口返回 code=0 但回读没完成，"
            "会记在失败里，不会算成功。"
        ),
        fields=[
            field("完成", len(report.completed)),
            field("跳过（已完成）", len(report.skipped)),
            field("失败（回读未完成）", len(report.failed)),
        ],
        sections=[
            text_section("完成的资源号", "\n".join(report.completed) or "—"),
            text_section("失败的资源号", "\n".join(report.failed) or "—"),
        ],
    )


async def _neusoft_attendance(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """考勤场次列表（只读）。"""
    from kedaibiao.platforms.neusoft.attendance import is_open, is_signed, needs_location

    term_id = str(params.get("term") or "").strip()
    items = await adapter.list_attendance(term_id)
    rows = []
    for item in items:
        signed = is_signed(item)
        rows.append(
            {
                "attendance_id": item.attendance_id,
                "course": item.course_name or "—",
                "status": "已签" if signed else ("可签" if is_open(item) else "已结束"),
                "type": str(item.type or "—"),
                "location": "需定位" if needs_location(item) else "—",
            }
        )
    return table(
        platform=adapter.name,
        action="attendance",
        label="考勤",
        title=f"考勤场次（{len(rows)} 场）",
        note="只读。签到请用 sign 动作；已签 / 已结束 / 需定位缺坐标的会被拦在请求之前。",
        columns=[
            column("attendance_id", "场次号", mono=True),
            column("course", "课程"),
            column("status", "状态"),
            column("type", "类型"),
            column("location", "定位"),
        ],
        rows=rows,
        empty_hint="这个学期没有考勤记录。",
    )


async def _neusoft_score(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """回读某次作答的成绩（只读）。"""
    assignment_id = str(params.get("assignment_id") or "").strip()
    if not assignment_id:
        raise ActionInputError("需要任务号（作业列表里那一列）")

    data = await adapter.fetch_score(assignment_id)
    graded = bool(data.get("graded"))
    earned = data.get("earned")
    full = data.get("full")
    pct = data.get("score_pct")
    fields = [
        field("任务号", assignment_id),
        field(
            "成绩",
            f"{earned} / {full}（{pct}%）" if graded else "平台还没批改，暂无分数",
        ),
        field("已批改题数", f"{data.get('scored_questions')} / {data.get('question_count')}"),
    ]
    rows = [
        {
            "no": row.get("no"),
            "type": row.get("type"),
            "stem": row.get("stem"),
            "answer": row.get("answer") or "—",
            "score": "—" if row.get("score") is None else row.get("score"),
            "full": "—" if row.get("full") is None else row.get("full"),
        }
        for row in data.get("rows") or []
    ]
    return detail(
        platform=adapter.name,
        action="score",
        label="成绩",
        title=f"{data.get('name') or assignment_id} · 成绩",
        note=(
            "只读：这份成绩是从试卷结构里回读的（每题 candidateScore 之和）。"
            if graded
            else "只读。平台还没批改这份卷子，所以现在没有分数 —— 过一会儿再看。"
        ),
        fields=fields,
        sections=[
            table_section(
                "逐题得分",
                [
                    column("no", "题号", mono=True),
                    column("type", "题型"),
                    column("stem", "题干"),
                    column("answer", "提交的答案"),
                    column("score", "得分", mono=True),
                    column("full", "满分", mono=True),
                ],
                rows,
            )
        ],
    )


async def _neusoft_sign(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """提交签到（写操作，不可逆）。"""
    attendance_id = str(params.get("attendance_id") or "").strip()
    if not attendance_id:
        raise ActionInputError("缺少场次号（attendance_id）")
    items = await adapter.list_attendance(str(params.get("term") or "").strip())
    target = next((item for item in items if item.attendance_id == attendance_id), None)
    if target is None:
        raise ActionInputError(
            f"没有找到场次 {attendance_id}（用 `action neusoft attendance` 看场次号）"
        )
    ok = await adapter.sign(
        target,
        latitude=str(params.get("latitude") or "").strip() or None,
        longitude=str(params.get("longitude") or "").strip() or None,
        address=str(params.get("address") or "").strip(),
    )
    if not ok:
        return message(
            platform=adapter.name,
            action="sign",
            label="签到",
            title=f"场次 {attendance_id} 未提交",
            message="没有提交：该场次找不到本人明细（可能不在这个教学班），或已被前置条件拦下。",
        )
    return message(
        platform=adapter.name,
        action="sign",
        label="签到",
        title=f"场次 {attendance_id} 已提交",
        message=(
            "签到请求已受理。**code=0 不等于签到落库** —— 请再跑一次 attendance 动作，"
            "看到状态变成「已签」才算真的签上。"
        ),
    )


def get_actions() -> tuple[tuple[ActionSpec, Handler], ...]:
    return (
        (
            ActionSpec(
                platform="neusoft",
                name="resources",
                label="课程资源",
                description="某门课的资源清单与完成度（只读）",
                params=(ActionParam("course", "课程号或课程名", required=True),),
            ),
            _neusoft_resources,
        ),
        (
            ActionSpec(
                platform="neusoft",
                name="progress",
                label="课程完成度",
                description="并发检测全部或指定学期课程的视频/文档资源完成度（只读）",
                params=(
                    ActionParam("term", "学期名或学期号", hint="留空 = 全部学期"),
                    ActionParam("course", "课程号或课程名", hint="留空 = 全部课程"),
                ),
            ),
            _neusoft_progress,
        ),
        (
            ActionSpec(
                platform="neusoft",
                name="study",
                label="刷课",
                description="刷完指定数量未完成资源（★ 写操作；以回读状态判定完成）",
                params=(
                    ActionParam("course", "课程号或课程名", required=True),
                    ActionParam("limit", "本次刷几个", type="int", hint="默认 1"),
                ),
                mutates=True,
            ),
            _neusoft_study,
        ),
        (
            ActionSpec(
                platform="neusoft",
                name="attendance",
                label="考勤",
                description="本学期考勤场次与签到状态（只读）",
                params=(ActionParam("term", "学期号", hint="留空 = 最新学期"),),
            ),
            _neusoft_attendance,
        ),
        (
            ActionSpec(
                platform="neusoft",
                name="score",
                label="成绩",
                description="回读某次作答的成绩（只读；没批改时会明说）",
                params=(ActionParam("assignment_id", "任务号", required=True),),
            ),
            _neusoft_score,
        ),
        (
            ActionSpec(
                platform="neusoft",
                name="sign",
                label="签到",
                description="提交签到（★ 写操作，不可逆；需定位的场次要给坐标）",
                params=(
                    ActionParam("attendance_id", "场次号", required=True),
                    ActionParam("term", "学期号"),
                    ActionParam("latitude", "纬度", hint="需定位场次必填"),
                    ActionParam("longitude", "经度", hint="需定位场次必填"),
                    ActionParam("address", "地址描述"),
                ),
                mutates=True,
            ),
            _neusoft_sign,
        ),
    )


def register_actions() -> None:
    for spec, handler in get_actions():
        register(spec, handler)


__all__ = ["get_actions", "register_actions"]
