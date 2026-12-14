"""希沃品课（pinco）动作声明与处理器。"""

from __future__ import annotations

import json
import logging
from typing import Any

from kedaibiao.api.actions import (
    KIND_LABEL,
    ActionInputError,
    ActionParam,
    ActionSpec,
    Handler,
    _course_scoped_failure,
    _skipped_note,
    column,
    detail,
    field,
    fmt_deadline,
    register,
    table,
    table_section,
    text_section,
)
from kedaibiao.core.models import Assignment, QuestionType
from kedaibiao.platforms.base import NotSupportedError

log = logging.getLogger(__name__)

_PINCO_MATERIAL_SIZE = "materialSize"
_PINCO_MATERIAL_SOURCE = "materialSource"
_PINCO_MEDIA = "media"
_PINCO_MEDIA_FILE_SIZE = "fileSize"
_PINCO_MEDIA_TYPE = "type"

_PINCO_SECRET_HINTS = (
    "download",
    "token",
    "cookie",
    "authorization",
    "csrf",
    "sign",
    "secret",
    "password",
)
_PINCO_SECRET_KEYS = frozenset({"url", "thumbnailurl"})

_QUESTION_TYPE_LABEL = {
    QuestionType.SINGLE: "单选",
    QuestionType.MULTIPLE: "多选",
    QuestionType.JUDGE: "判断",
    QuestionType.FILL: "填空",
    QuestionType.ESSAY: "简答",
    QuestionType.UNKNOWN: "未知",
}


def _pinco_platform(adapter: Any) -> str:
    return getattr(adapter, "name", "pinco")


def _pinco_require(params: dict[str, Any], key: str, label: str) -> str:
    value = str(params.get(key) or "").strip()
    if not value:
        raise ActionInputError(f"缺少{label}（{key}）")
    return value


def _pinco_size_mb(raw: Any) -> str:
    data = raw if isinstance(raw, dict) else {}
    size = data.get(_PINCO_MATERIAL_SIZE)
    if size is None:
        media = data.get(_PINCO_MEDIA)
        if isinstance(media, dict):
            size = media.get(_PINCO_MEDIA_FILE_SIZE)
    if size is None:
        return "—"
    try:
        number = float(size)
    except (TypeError, ValueError):
        return "—"
    if number <= 0:
        return "—"
    return f"{number / (1024 * 1024):.1f}"


def _pinco_percent(progress: Any) -> str:
    try:
        value = float(progress)
    except (TypeError, ValueError):
        return "—"
    return f"{value * 100:.0f}%"


def _pinco_number(
    params: dict[str, Any],
    key: str,
    label: str,
    default: float,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    raw = params.get(key)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError) as error:
        raise ActionInputError(f"{label}（{key}）必须是数字") from error
    if minimum is not None and value < minimum:
        raise ActionInputError(f"{label}（{key}）不能小于 {minimum:g}")
    if maximum is not None and value > maximum:
        raise ActionInputError(f"{label}（{key}）不能大于 {maximum:g}")
    return value


def _pinco_stop_text(stopped: str) -> str:
    return {
        "dry_run": "干跑",
        "target_reached": "已达标",
        "max_pages": "页数上限",
        "max_total_seconds": "时长上限",
        "ratio_stalled": "进度不涨已停",
    }.get(stopped, stopped or "—")


def _pinco_material_source(raw: Any) -> str:
    data = raw if isinstance(raw, dict) else {}
    source = data.get(_PINCO_MATERIAL_SOURCE)
    if source is not None:
        return f"materialSource={source}"
    media = data.get(_PINCO_MEDIA)
    if isinstance(media, dict) and media.get(_PINCO_MEDIA_TYPE) is not None:
        return f"media.type={media[_PINCO_MEDIA_TYPE]}"
    return "—"


def _pinco_redact(value: Any, depth: int = 0) -> Any:
    if depth > 6:
        return "…"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            lower = name.lower()
            if lower in _PINCO_SECRET_KEYS or any(
                hint in lower for hint in _PINCO_SECRET_HINTS
            ):
                out[name] = "（已隐藏：含签名或凭据）"
            else:
                out[name] = _pinco_redact(item, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_pinco_redact(item, depth + 1) for item in list(value)[:50]]
    if isinstance(value, str) and len(value) > 300:
        return value[:300] + "…"
    return value


def _pinco_raw_summary(raw: Any) -> str:
    try:
        text = json.dumps(
            _pinco_redact(raw or {}), ensure_ascii=False, indent=2, default=str
        )
    except (TypeError, ValueError):
        return "（原始字段无法序列化）"
    return text[:4000]


def _pinco_brief(exc: BaseException) -> str:
    return (str(exc).strip() or type(exc).__name__)[:200]


async def _pinco_find_course(adapter: Any, course_id: str) -> Any:
    name = _pinco_platform(adapter)
    for course in await adapter.list_courses():
        if course.remote_id == course_id:
            return course
    raise ActionInputError(f"在 {name} 里找不到课程号 {course_id!r}")


async def _pinco_locate_assignment(
    adapter: Any, assignment_id: str
) -> tuple[Assignment, Any]:
    name = _pinco_platform(adapter)
    for course in await adapter.list_courses():
        for item in await adapter.list_assignments(course):
            if item.remote_id == assignment_id:
                return item, course
    raise ActionInputError(
        f"在 {name} 的作业列表里找不到作业 {assignment_id!r} —— "
        "请从「作业列表」复制作业号"
    )


async def _pinco_learning(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """学习任务 = 课程材料：列材料、大小、学习进度（只读）。"""
    name = _pinco_platform(adapter)
    only = str(params.get("course") or "").strip()
    courses = list(await adapter.list_courses())
    if only:
        courses = [course for course in courses if course.remote_id == only]
        if not courses:
            raise ActionInputError(f"没有找到课程号 {only!r}")

    rows: list[dict[str, Any]] = []
    failures: list[str] = []

    for course in courses:
        try:
            items = list(await adapter.list_learning_tasks(course))
        except Exception as error:  # noqa: BLE001
            if only or not _course_scoped_failure(adapter, error):
                raise
            failures.append(f"{course.name or course.remote_id}（{error}）")
            continue
        for item in items:
            rows.append(
                {
                    "course": course.name or course.remote_id,
                    "course_id": course.remote_id,
                    "material_id": item.remote_id,
                    "name": item.title,
                    "size_mb": _pinco_size_mb(item.raw),
                    "progress": _pinco_percent(item.progress),
                    "source": _pinco_material_source(item.raw),
                }
            )

    scope = f"（课程 {only}）" if only else "（全部课程）"
    return table(
        platform=name,
        action="learning",
        label="学习任务 / 材料进度",
        title=f"学习任务 / 材料{scope} —— {len(rows)} 项",
        note=(
            "只读。品课的「学习任务」就是课程材料（PPT/PDF/视频）：没有题目，"
            "也不会提交任何内容。「来源」列是平台原始 materialSource/media.type 码，"
            "语义未确认，只如实展示。"
            + (
                "学习通的作业/测验/考试来自课程页「考试」tab（含状态与已回显分数）。"
                if name == "chaoxing"
                else ""
            )
            + _skipped_note(failures, len(courses))
        ),
        columns=[
            column("course", "课程"),
            column("course_id", "课程号", mono=True),
            column("material_id", "材料号", mono=True),
            column("name", "名称"),
            column("size_mb", "大小(MB)"),
            column("progress", "学习进度(%)"),
            column("source", "来源"),
        ],
        rows=rows,
        empty_hint="这些课程下没有课程材料（或平台没有返回）。",
    )


async def _pinco_material(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """材料详情：大小、进度、下载地址与原始字段摘要（只读）。"""
    name = _pinco_platform(adapter)
    course_id = _pinco_require(params, "course", "课程号")
    material_id = _pinco_require(params, "material_id", "材料号")
    course = await _pinco_find_course(adapter, course_id)
    item = await adapter.fetch_material_detail(course, material_id)

    if item.downloadable is None:
        downloadable = "—"
    else:
        downloadable = "可下载" if item.downloadable else "不可下载"

    return detail(
        platform=name,
        action="material",
        label="材料详情",
        title=f"材料详情 · {item.name or material_id}",
        note=(
            "只读。下载地址带签名/时效，只在本次响应里展示 —— 不要保存、转发"
            "或写进文档；下面的原始字段摘要已把签名地址与凭据的值替换掉。"
        ),
        fields=[
            field("材料号", item.material_id or material_id),
            field("材料名", item.name or "—"),
            field("课程", course.name or course.remote_id),
            field("大小(MB)", _pinco_size_mb(item.raw)),
            field("学习进度", _pinco_percent(item.progress)),
            field("可下载", downloadable),
            field("下载地址", item.download_url or "（平台未提供下载地址）"),
        ],
        sections=[
            text_section(
                "原始字段摘要（签名地址与凭据已隐藏）", _pinco_raw_summary(item.raw)
            ),
        ],
    )


def _pinco_answer_slot(raw: Any) -> tuple[Any, Any, Any]:
    data = raw if isinstance(raw, dict) else {}
    block = data.get("answer")
    if not isinstance(block, dict):
        block = {}
    score = block.get("score", data.get("score"))
    review = block.get("review", data.get("review", ""))
    submitted = block.get("submitted", data.get("submitted"))
    return score, review, submitted


def _pinco_score_text(score: Any) -> str:
    if score is None:
        return "—"
    try:
        number = float(score)
    except (TypeError, ValueError):
        return str(score)
    if number < 0:
        return "未评分"
    return f"{number:g}"


def _pinco_options_text(question: Any) -> str:
    options = list(getattr(question, "options", None) or [])
    if not options:
        return "—"
    text = " / ".join(
        f"{chr(ord('A') + index)}. {option}" for index, option in enumerate(options)
    )
    return text[:200]


async def _pinco_answers(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """作业题目与作答槽：逐题列题型/题干/选项 + 已有作答状态（只读）。"""
    name = _pinco_platform(adapter)
    assignment_id = _pinco_require(params, "assignment_id", "作业号")
    target, course = await _pinco_locate_assignment(adapter, assignment_id)

    try:
        questions = list(await adapter.fetch_questions(target))
    except NotSupportedError as exc:
        raise ActionInputError(str(exc)) from exc

    rows: list[dict[str, Any]] = []
    for index, question in enumerate(questions):
        score, review, submitted = _pinco_answer_slot(question.raw)
        rows.append(
            {
                "index": index + 1,
                "qid": question.remote_id or "",
                "type": _QUESTION_TYPE_LABEL.get(question.type, question.type.value),
                "stem": question.stem or "（平台未提供文字题干，题面可能在图片里）",
                "options": _pinco_options_text(question),
                "score": _pinco_score_text(score),
                "review": str(review or "").strip()[:80] or "—",
                "submitted": (
                    "—" if submitted is None else ("已提交" if submitted else "未提交")
                ),
            }
        )

    return detail(
        platform=name,
        action="answers",
        label="作业题目与作答槽",
        title=f"{target.title or assignment_id} · 作答槽",
        note=(
            "只读：这里只列出题目与平台已有的作答槽状态，不拼提交报文，"
            "也不调用任何写接口。score 为 -1 表示平台尚未评分。"
        ),
        fields=[
            field("作业号", target.remote_id),
            field("名称", target.title or "—"),
            field("课程", target.course_name or course.name or "—"),
            field("类型", KIND_LABEL.get(target.kind, target.kind.value)),
            field("截止", fmt_deadline(target.deadline) or "—"),
            field("状态", "已完成" if target.finished else "未完成"),
            field("题目数", len(questions)),
        ],
        sections=[
            table_section(
                "题目与作答槽",
                [
                    column("index", "#"),
                    column("qid", "题目号", mono=True),
                    column("type", "题型"),
                    column("stem", "题干"),
                    column("options", "选项"),
                    column("score", "score"),
                    column("review", "review"),
                    column("submitted", "submitted"),
                ],
                rows,
            )
        ],
    )


async def _pinco_connection(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """连接自检：会话 / is_logged_in / health_check / 课程数量。"""
    name = _pinco_platform(adapter)
    display = getattr(adapter, "display_name", "") or name
    session = getattr(adapter, "session", None)
    logged_in = bool(await adapter.is_logged_in())

    try:
        healthy = await adapter.health_check()
        health_text = "通过" if healthy else "失败"
    except Exception as exc:  # noqa: BLE001
        log.debug("品课连接自检：health_check 抛异常", exc_info=True)
        health_text = f"失败（{type(exc).__name__}: {_pinco_brief(exc)}）"

    if not logged_in:
        course_text = "未读取（未登录）"
    else:
        try:
            course_text = str(len(await adapter.list_courses()))
        except Exception as exc:  # noqa: BLE001
            log.debug("品课连接自检：课程列表读取失败", exc_info=True)
            course_text = f"读取失败（{type(exc).__name__}: {_pinco_brief(exc)}）"

    fields = [
        field("平台", f"{display}（{name}）"),
        field("会话", "已接管" if session is not None else "没有会话"),
        field("账号", getattr(session, "username", "") or "—"),
        field("is_logged_in", "有效" if logged_in else "无效或未登录"),
        field("health_check", health_text),
        field("课程数量", course_text),
    ]
    expires_at = getattr(session, "expires_at", None)
    if expires_at:
        fields.append(field("会话到期", fmt_deadline(expires_at)))

    return detail(
        platform=name,
        action="connection",
        label="连接自检",
        title=f"连接自检 · {display}",
        note="这是一次真实访问平台的只读自检，不会提交任何内容。",
        fields=fields,
        sections=[
            text_section(
                "自检项说明",
                "is_logged_in：本地会话状态（不访问平台）；"
                "health_check：匿名 GET /system/currentTime，只说明网络/协议通；"
                "课程数量：GetV1CourseStudentworkbench，能读出来才说明登录态与业务"
                "接口都可用。健康检查通过但课程数量读取失败时，问题多半在会话/csrf，"
                "而不是网络。",
            )
        ],
    )


async def _pinco_progress(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """按页推进材料学习进度（「刷课」）—— 写操作，confirm=true 才真写。"""
    from kedaibiao.platforms.pinco.progress import ProgressPolicy

    name = _pinco_platform(adapter)
    course_id = _pinco_require(params, "course", "课程号")
    material_id = str(params.get("material_id") or "").strip()
    confirm = str(params.get("confirm") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "是",
    }
    target = _pinco_number(params, "target", "目标进度", 1.0, minimum=0.0, maximum=1.0)
    max_seconds = _pinco_number(params, "max_seconds", "每份时间上限", 60.0, minimum=5.0)
    page_interval = _pinco_number(
        params, "page_interval", "翻页间隔", 1.0, minimum=0.2
    )
    max_materials = int(
        _pinco_number(params, "max_materials", "本次最多处理几份", 3, minimum=1)
    )

    course = await _pinco_find_course(adapter, course_id)
    materials = list(await adapter.list_learning_tasks(course))
    remaining = 0
    if material_id:
        targets = [item for item in materials if item.remote_id == material_id]
        if not targets:
            raise ActionInputError(f"课程 {course_id} 里没有材料号 {material_id!r}")
    else:
        unfinished = [item for item in materials if item.progress + 1e-9 < target]
        targets = unfinished[:max_materials]
        remaining = max(0, len(unfinished) - len(targets))

    policy = ProgressPolicy(
        page_interval_seconds=page_interval,
        max_total_seconds=max_seconds,
        refresh_every_pages=10,
        ratio_stall_checks=2,
    )
    rows: list[dict[str, Any]] = []
    for item in targets:
        report = await adapter.advance_learning(
            course,
            item.remote_id,
            dry_run=not confirm,
            policy=policy,
            target_ratio=target,
        )
        rows.append(
            {
                "material_id": item.remote_id,
                "name": item.title,
                "before": _pinco_percent(report.ratio_before),
                "after": _pinco_percent(report.ratio_after),
                "pages": (
                    f"{report.planned_pages}（计划）"
                    if report.dry_run and report.total_pages
                    else ("—" if report.dry_run else str(report.sent_pages))
                ),
                "stopped": _pinco_stop_text(report.stopped),
            }
        )

    mode = "写入" if confirm else "干跑"
    fields = [
        field("课程", course.name or course_id),
        field("模式", mode),
        field("目标进度", _pinco_percent(target)),
        field("本次材料", f"{len(targets)} 份"),
    ]
    if remaining:
        fields.append(field("剩余未处理", f"{remaining} 份（可再执行一次继续）"))

    note = (
        "写操作：会按页推进平台上的学习进度（不可撤销，建议一次少推几份）。"
        if confirm
        else (
            "干跑：只读材料/进度，**没有发送任何写请求**。"
            "确认无误后把 confirm 填 true 再执行一次才会真的翻页。"
        )
    )
    if confirm:
        stalled = [row for row in rows if row["stopped"] == "进度不涨已停"]
        if stalled:
            note += " 有材料的进度连续回读都没涨，已按熔断停止。"

    return detail(
        platform=name,
        action="progress",
        label="推进学习进度（写操作）",
        title=f"推进学习进度 · {course.name or course_id}（{mode}）",
        note=note,
        fields=fields,
        sections=[
            {
                "label": "处理结果",
                "kind": "table",
                "columns": [
                    column("material_id", "材料号", mono=True),
                    column("name", "名称"),
                    column("before", "进度前"),
                    column("after", "进度后"),
                    column("pages", "翻页"),
                    column("stopped", "停止原因"),
                ],
                "rows": rows,
            }
        ],
    )


async def _pinco_signin(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """课堂签到（写操作）—— 把签到链接里的 attendanceCode 提交给考勤接口。"""
    name = _pinco_platform(adapter)
    raw = _pinco_require(params, "code", "签到码 / 签到链接")
    confirm = str(params.get("confirm") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "是",
    }
    try:
        outcome = await adapter.sign_in(raw, dry_run=not confirm)
    except ValueError as exc:
        raise ActionInputError(str(exc)) from exc

    mode = "写入" if confirm else "干跑"
    if outcome.dry_run:
        result_text = "未发送（干跑）"
    elif outcome.signed:
        result_text = "已发送，签到成功"
    else:
        result_text = "已发送，平台拒绝"

    fields = [
        field("平台", getattr(adapter, "display_name", "") or name),
        field("模式", mode),
        field("签到码", f"{outcome.masked_key}（{len(outcome.attendance_key)} 位）"),
        field("结果", result_text),
    ]
    if outcome.error_code is not None:
        fields.append(field("平台错误码", outcome.error_code))
    if not outcome.dry_run and not outcome.signed:
        fields.append(field("失败原因", outcome.message))

    if outcome.dry_run:
        note = (
            "干跑：只解析签到码，**没有发送任何请求**。"
            "确认链接/码无误后把 confirm 填 true 再执行一次才会真的签到。"
        )
    elif outcome.signed:
        note = (
            "写操作：已调用 PostV1TeachingAttendanceAttend，平台接受了这次签到。"
            "签到码是滚动码，不能复用；考勤统计以平台为准。"
        )
    else:
        note = (
            "写操作：请求已发出，但平台拒绝了这次签到（见失败原因）。"
            "签到码是滚动码，过期/换码后需要重新取当次的链接再试。"
        )

    return detail(
        platform=name,
        action="signin",
        label="课堂签到（写操作）",
        title=f"课堂签到 · {mode}",
        note=note,
        fields=fields,
        sections=[
            text_section(
                "机制与证据边界",
                "学生端 H5 /student/signin?attendanceCode=... 读链接里的 attendanceCode，"
                "再发 PostV1TeachingAttendanceAttend {attendanceKey: <码>}。"
                "字段名与失败码（7207 码无效 / 7208 已结束 / 10419 不匹配）已实测；"
                "成功路径来自学生端 H5 静态代码，尚未用有效签到码实测。"
                "老师端二维码约 10 秒一换，请粘贴当次链接，不要复用旧码。",
            )
        ],
    )


async def _pinco_submit(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """交作业：取题 → 计划 →（人工确认后）保存答案 → 校验 → 提交 → 回读。"""
    from kedaibiao.platforms.pinco.guard import SubmissionRefused
    from kedaibiao.platforms.pinco.models import PlanState

    name = _pinco_platform(adapter)
    assignment_id = _pinco_require(params, "assignment_id", "作业号")
    course = str(params.get("course") or "").strip()
    confirm = str(params.get("confirm") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "是",
        "确认",
        "交卷",
    }

    plan = await adapter.plan()
    item = plan.find(assignment_id)
    if item is not None and course:
        cname = str(getattr(item, "course_name", "") or "")
        cid = str(getattr(item, "course_id", "") or "")
        if course not in cname and course != cid:
            raise ActionInputError(
                f"作业 {assignment_id!r} 不在课程 {course!r} 下（实际：{cname or cid or '未知'}）"
            )
    if item is None:
        raise ActionInputError(
            f"计划里没有作业 {assignment_id!r}：先确认作业号，或用 course 限定课程"
        )

    human = list(getattr(item, "human_questions", []) or [])
    base_rows = [
        {
            "assignment_id": item.assignment_id,
            "title": str(getattr(item, "title", "") or "")[:40],
            "course": str(getattr(item, "course_name", "") or "")[:24],
            "state": str(getattr(item.state, "value", item.state)),
            "questions": len(getattr(item, "questions", []) or []),
            "human": len(human),
            "reason": str(getattr(item, "reason", "") or "")[:60],
        }
    ]
    columns = [
        column("assignment_id", "作业号", mono=True),
        column("title", "作业"),
        column("course", "课程"),
        column("state", "计划状态"),
        column("questions", "题数"),
        column("human", "需人工"),
        column("reason", "说明"),
    ]

    if not confirm:
        return table(
            platform=name,
            action="submit",
            label="交作业（干跑：只出计划）",
            columns=columns,
            rows=base_rows,
            note="这是干跑：只取题生成计划，没有保存答案、没有提交。"
            "核对无误后加 confirm=true 才真的交。",
            meta={"dry_run": True, "digest_hint": "控制台复核链路会带 digest 二次校验"},
        )

    if getattr(item, "state", None) is PlanState.NEEDS_HUMAN or human:
        detail_text = "；".join(
            f"{(getattr(q, 'stem', '') or '')[:24]}（{getattr(q, 'reason', '')}）"
            for q in human[:5]
        )
        raise ActionInputError(
            f"作业 {assignment_id!r} 有 {len(human)} 道题需要人工处理，整份不能自动交："
            f"{detail_text or '有题目需人工'}"
        )
    if getattr(item, "state", None) is not PlanState.PLANNED:
        raise ActionInputError(
            f"作业 {assignment_id!r} 的计划状态是 "
            f"{getattr(item.state, 'value', item.state)}，只有 planned 才能交"
        )

    try:
        adapter.confirm_plan(plan)
    except SubmissionRefused as exc:
        raise ActionInputError(f"复核计划被拒绝：{exc}") from exc

    from kedaibiao.api.service import _pinco_submission_payload

    assignment, answers = _pinco_submission_payload(item)
    result = await adapter.submit(assignment, answers)

    readback: dict[str, Any] = {}
    try:
        state = await adapter.fetch_submission_state(assignment)
        readback = {
            "submitted": getattr(state, "submitted", None),
            "expired": getattr(state, "expired", None),
            "score": getattr(state, "score", None),
        }
    except Exception:  # noqa: BLE001
        readback = {}

    rows = [
        {
            "assignment_id": assignment_id,
            "title": str(getattr(item, "title", "") or "")[:40],
            "ok": "是" if getattr(result, "ok", False) else "否",
            "submitted": str(readback.get("submitted")),
            "score": "" if result.score is None else str(result.score),
            "message": str(getattr(result, "message", "") or "")[:80],
        }
    ]
    return table(
        platform=name,
        action="submit",
        label="交作业（已提交）",
        columns=[
            column("assignment_id", "作业号", mono=True),
            column("title", "作业"),
            column("ok", "提交成功"),
            column("submitted", "平台侧已提交"),
            column("score", "得分"),
            column("message", "说明"),
        ],
        rows=rows,
        note="链路：计划 → 保存答案 → 回读校验 → 提交 → 回读平台状态。"
        "任何一步失败都会中止，不会交白卷。",
        meta={
            "dry_run": False,
            "readback": readback,
            "answered": sum(
                1 for a in answers if not getattr(a, "is_empty", lambda: False)()
            ),
        },
    )


def get_actions() -> tuple[tuple[ActionSpec, Handler], ...]:
    return (
        (
            ActionSpec(
                platform="pinco",
                name="learning",
                label="学习任务 / 材料进度",
                description="课程材料与学习进度（只读；课程号留空 = 全部课程）",
                params=(ActionParam("course", "课程号", hint="留空 = 全部课程"),),
            ),
            _pinco_learning,
        ),
        (
            ActionSpec(
                platform="pinco",
                name="material",
                label="材料详情",
                description=(
                    "按课程号 + 材料号取材料详情与下载地址"
                    "（只读；下载地址带签名，只展示不落库）"
                ),
                params=(
                    ActionParam("course", "课程号", required=True),
                    ActionParam("material_id", "材料号", required=True),
                ),
            ),
            _pinco_material,
        ),
        (
            ActionSpec(
                platform="pinco",
                name="answers",
                label="作业题目与作答槽",
                description="逐题列出题型/题干/选项与已有作答槽状态（只读，不提交）",
                params=(ActionParam("assignment_id", "作业号", required=True),),
            ),
            _pinco_answers,
        ),
        (
            ActionSpec(
                platform="pinco",
                name="connection",
                label="连接自检",
                description="检查品课会话、健康检查与课程数量（只读，会真的访问平台）",
            ),
            _pinco_connection,
        ),
        (
            ActionSpec(
                platform="pinco",
                name="progress",
                label="推进学习进度（写操作）",
                description=(
                    "按页推进材料学习进度：先打开课件拿总页数，再逐页上报 maxPageIndex。"
                    "默认干跑（只算不写），confirm=true 才真的翻页。"
                ),
                params=(
                    ActionParam("course", "课程号", required=True),
                    ActionParam(
                        "material_id",
                        "材料号",
                        hint="留空 = 该课程下未达标的材料（最多 max_materials 份）",
                    ),
                    ActionParam("target", "目标进度 0~1", hint="默认 1.0"),
                    ActionParam(
                        "confirm",
                        "确认写入",
                        hint="填 true 才会真的翻页；留空 = 干跑（默认）",
                    ),
                    ActionParam("max_seconds", "每份时间上限（秒）", hint="默认 60"),
                    ActionParam(
                        "max_materials",
                        "本次最多处理几份",
                        hint="默认 3；只对 material_id 留空时生效",
                    ),
                    ActionParam(
                        "page_interval", "翻页间隔（秒）", hint="默认 1.0，不得小于 0.2"
                    ),
                ),
                mutates=True,
            ),
            _pinco_progress,
        ),
        (
            ActionSpec(
                platform="pinco",
                name="submit",
                label="交作业（完整链路）",
                description=(
                    "取题 → 计划 →（confirm=true 后）逐题保存答案 → 回读校验"
                    " → 提交 → 回读平台状态。"
                    "需人工/低置信度的题一律拒绝；默认干跑（只出计划，不写）。"
                ),
                params=(
                    ActionParam("assignment_id", "作业号", required=True),
                    ActionParam(
                        "course", "课程号", hint="留空 = 全部课程（只用于定位）"
                    ),
                    ActionParam(
                        "confirm",
                        "确认交卷",
                        hint="填 true 才真的保存答案并提交（不可逆）；留空 = 干跑",
                    ),
                ),
                mutates=True,
            ),
            _pinco_submit,
        ),
        (
            ActionSpec(
                platform="pinco",
                name="signin",
                label="课堂签到（写操作）",
                description=(
                    "把老师发的签到链接/签到码提交给考勤接口"
                    "（PostV1TeachingAttendanceAttend）。默认干跑，confirm=true 才真发。"
                ),
                params=(
                    ActionParam(
                        "code",
                        "签到码 / 签到链接",
                        required=True,
                        hint="支持 /student/signin?attendanceCode=... 整条链接，或直接填码",
                    ),
                    ActionParam(
                        "confirm",
                        "确认写入",
                        hint="填 true 才会真的签到；留空 = 干跑（默认）",
                    ),
                ),
                mutates=True,
            ),
            _pinco_signin,
        ),
    )


def register_actions() -> None:
    for spec, handler in get_actions():
        register(spec, handler)


__all__ = ["get_actions", "register_actions"]
