"""平台只读动作注册表。

## 为什么要有这一层

各平台除框架契约（课程/作业/题目/提交）之外都有自己的只读能力，例如批改网的
「待办作业 / 历史作文 / 作文详情 / 作业号查询」。

如果没有这一层，控制台就得为每个平台写专属页面 —— 每接一个平台改一次前端。
改成让**后端把动作结果翻译成展示信封**（table / detail / message），前端只看
信封的 ``kind`` 渲染，于是新增平台 = 后端加一个注册函数，前端零改动。

## 分层

- 动作的**声明**（有哪些动作、要什么参数）在这里；
- 动作的**实现**调用适配器的公开方法，不碰适配器内部；
- 平台异常一律翻成 ``ConsoleError(kind="platform_error")``，
  让 HTTP 层统一成 502，而不是漏一个 500 堆栈给用户。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from kedaibiao.core.models import Assignment, QuestionType, TaskKind
from kedaibiao.platforms.base import NotSupportedError

log = logging.getLogger(__name__)

PLATFORM_ERROR = "platform_error"


@dataclass(frozen=True, slots=True)
class ActionParam:
    name: str
    label: str
    type: str = "string"  # string | int
    required: bool = False
    hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "label": self.label,
            "type": self.type,
            "required": self.required,
        }
        if self.hint:
            out["hint"] = self.hint
        return out


@dataclass(frozen=True, slots=True)
class ActionSpec:
    platform: str
    name: str
    label: str
    description: str = ""
    params: tuple[ActionParam, ...] = ()
    #: True = 框架契约里本来就有的通用能力（courses / assignments），它们有专属
    #: 功能页。控制台的「工具」页应过滤掉这些，避免与专属页重复。
    builtin: bool = False
    #: True = 这个动作会改平台侧状态（交卷、填答案、开考计时）。控制台据此把
    #: 「只读」徽标换成「写操作」，避免用户把它当查询点。
    mutates: bool = False
    #: True = 这个动作**不需要连平台**（只读本地缓存 / 调外部模型）。
    #: 动作层据此跳过登录：否则会话一过期，「AI 答题」这种纯本地动作也会报登录失败。
    local: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "description": self.description,
            "params": [p.to_dict() for p in self.params],
            "builtin": self.builtin,
            "mutates": self.mutates,
            "local": self.local,
        }


class ActionInputError(ValueError):
    """动作参数不合法 —— 由服务层翻成 400 ``bad_request``。

    和 ``platform_error`` 区分开：那是「平台那边出问题」，这是「你给的东西不对」。
    """


#: 处理器签名：(适配器实例, 参数 dict) -> 展示信封
Handler = Callable[[Any, dict[str, Any]], Awaitable[dict[str, Any]]]

_SPECS: dict[str, dict[str, ActionSpec]] = {}
_HANDLERS: dict[tuple[str, str], Handler] = {}


def register(spec: ActionSpec, handler: Handler) -> None:
    """登记一个只读动作。同名重复登记会覆盖（便于热改）。"""
    _SPECS.setdefault(spec.platform, {})[spec.name] = spec
    _HANDLERS[(spec.platform, spec.name)] = handler


def register_platform(platform: str) -> list[ActionSpec]:
    """返回某平台已登记的动作（按登记顺序）。"""
    return list(_SPECS.get(platform, {}).values())


def has_action(platform: str, name: str) -> bool:
    return (platform, name) in _HANDLERS


def get_handler(platform: str, name: str) -> Handler:
    return _HANDLERS[(platform, name)]


# --------------------------------------------------------------------------
# 展示信封
# --------------------------------------------------------------------------


def column(key: str, label: str, mono: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {"key": key, "label": label}
    if mono:
        out["mono"] = True
    return out


def envelope(
    *,
    platform: str,
    action: str,
    label: str,
    kind: str,
    title: str = "",
    note: str = "",
    **payload: Any,
) -> dict[str, Any]:
    return {
        "platform": platform,
        "action": action,
        "label": label,
        "kind": kind,
        "title": title or label,
        "note": note,
        **payload,
    }


def table(
    *,
    platform: str,
    action: str,
    label: str,
    columns: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    title: str = "",
    note: str = "",
    empty_hint: str = "没有数据",
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return envelope(
        platform=platform,
        action=action,
        label=label,
        kind="table",
        title=title or f"{label}（{len(rows)} 项）",
        note=note,
        columns=columns,
        rows=rows,
        empty_hint=empty_hint,
        # 给前端的机器可读附加信息（进度分母、失败数等）；没有就不带这个键，
        # 免得旧前端把 null 当成「有 meta」。
        **({"meta": meta} if meta else {}),
    )


def detail(
    *,
    platform: str,
    action: str,
    label: str,
    fields: list[dict[str, Any]],
    sections: list[dict[str, Any]],
    title: str = "",
    note: str = "",
) -> dict[str, Any]:
    return envelope(
        platform=platform,
        action=action,
        label=label,
        kind="detail",
        title=title or label,
        note=note,
        fields=fields,
        sections=sections,
    )


def message(
    *, platform: str, action: str, label: str, message: str, title: str = ""
) -> dict[str, Any]:
    return envelope(
        platform=platform,
        action=action,
        label=label,
        kind="message",
        title=title or label,
        message=message,
    )


def field(label: str, value: Any) -> dict[str, Any]:
    return {"label": label, "value": "" if value is None else str(value)}


def text_section(label: str, text: str) -> dict[str, Any]:
    return {"label": label, "kind": "text", "text": text or ""}


def table_section(
    label: str, columns: list[dict[str, Any]], rows: list[dict[str, Any]]
) -> dict[str, Any]:
    return {"label": label, "kind": "table", "columns": columns, "rows": rows}


def fmt_deadline(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    return str(value)


def parse_flag(params: dict[str, Any], key: str) -> bool:
    """解析动作布尔开关参数（支持 bool、1/0、true/yes/on/是）。"""
    raw = params.get(key)
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() in ("1", "true", "yes", "y", "on", "是")


_field = field
_text_section = text_section
_table_section = table_section
_fmt_deadline = fmt_deadline


# --------------------------------------------------------------------------
# 批改网（pigai）—— 已迁移至 kedaibiao.platforms.pigai.actions
# --------------------------------------------------------------------------

KIND_LABEL = {
    TaskKind.COURSE: "课程",
    TaskKind.HOMEWORK: "作业",
    TaskKind.EXAM: "考试",
    TaskKind.PRACTICE: "练习",
}
_KIND_LABEL = KIND_LABEL


def _register_pigai() -> None:
    from kedaibiao.platforms.pigai.actions import register_actions

    register_actions()




# --------------------------------------------------------------------------
# iTEST（itest）—— 已迁移至 kedaibiao.platforms.itest.actions
# --------------------------------------------------------------------------


def _register_itest() -> None:
    from kedaibiao.platforms.itest.actions import register_actions

    register_actions()


def _wrap_itest(fn: Any) -> Any:
    fn._kdb_itest_wrapper = True
    return fn


@_wrap_itest
def _itest_runner(adapter: Any) -> Any:
    from kedaibiao.platforms.itest.actions import _itest_runner as _impl

    return _impl(adapter)


@_wrap_itest
def _itest_cache(adapter: Any, kind: str, exam_id: str) -> Path:
    from kedaibiao.platforms.itest.actions import _itest_cache as _impl

    return _impl(adapter, kind, exam_id)


@_wrap_itest
def _itest_cached_answers(adapter: Any, exam_id: str) -> dict[str, str]:
    from kedaibiao.platforms.itest.actions import _itest_cached_answers as _impl

    return _impl(adapter, exam_id)


@_wrap_itest
def _itest_shot_dir(adapter: Any) -> Path:
    from kedaibiao.platforms.itest.actions import _itest_shot_dir as _impl

    return _impl(adapter)


@_wrap_itest
def _itest_parse_answers(raw: Any) -> dict[str, str]:
    from kedaibiao.platforms.itest.actions import _itest_parse_answers as _impl

    return _impl(raw)


@_wrap_itest
async def _itest_exam_entry(adapter: Any, exam_id: str) -> tuple[str, str]:
    from kedaibiao.platforms.itest.actions import _itest_exam_entry as _impl

    return await _impl(adapter, exam_id)


@_wrap_itest
def _itest_paper_blocking(adapter: Any, exam_id: str, ks_id: str = "") -> dict[str, Any]:
    from kedaibiao.platforms.itest.actions import _itest_paper_blocking as _impl

    return _impl(adapter, exam_id, ks_id)


@_wrap_itest
def _itest_fill_blocking(
    adapter: Any,
    exam_id: str,
    answers: dict[str, str],
    *,
    submit: bool,
    ks_id: str = "",
) -> dict[str, Any]:
    from kedaibiao.platforms.itest.actions import _itest_fill_blocking as _impl

    return _impl(adapter, exam_id, answers, submit=submit, ks_id=ks_id)


@_wrap_itest
async def _itest_paper(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    from kedaibiao.platforms.itest.actions import _itest_paper as _impl

    return await _impl(adapter, params)


@_wrap_itest
async def _itest_answers(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    from kedaibiao.platforms.itest.actions import _itest_answers as _impl

    return await _impl(adapter, params)


@_wrap_itest
async def _itest_fill(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    from kedaibiao.platforms.itest.actions import _itest_fill as _impl

    return await _impl(adapter, params)


@_wrap_itest
async def _itest_submit(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    from kedaibiao.platforms.itest.actions import _itest_submit as _impl

    return await _impl(adapter, params)



# --------------------------------------------------------------------------
# 希沃品课（pinco）—— 已迁移至 kedaibiao.platforms.pinco.actions
# --------------------------------------------------------------------------


def _register_pinco() -> None:
    from kedaibiao.platforms.pinco.actions import register_actions

    register_actions()


# --------------------------------------------------------------------------
# U校园（unipus）—— 已迁移至 kedaibiao.platforms.unipus.actions
# --------------------------------------------------------------------------


def _unipus_study_pick_groups(
    tree: dict[str, Any], *, unit_id: str = ""
) -> tuple[list[dict[str, Any]], list[str]]:
    from kedaibiao.platforms.unipus.actions import _unipus_study_pick_groups as _impl

    return _impl(tree, unit_id=unit_id)


async def _unipus_unit_micros(
    client: Any,
    instance_id: str,
    unit_id: str,
    open_id: str,
    cache: dict[str, list[str]],
    warnings: list[str],
) -> list[str]:
    from kedaibiao.platforms.unipus.actions import _unipus_unit_micros as _impl

    return await _impl(client, instance_id, unit_id, open_id, cache, warnings)


async def _unipus_study_unit_records(
    client: Any,
    *,
    resource_id: str,
    unit_ids: list[str],
    app_user_id: str,
    open_id: str,
    warnings: list[str],
) -> dict[str, dict[str, Any]]:
    from kedaibiao.platforms.unipus.actions import _unipus_study_unit_records as _impl

    return await _impl(
        client,
        resource_id=resource_id,
        unit_ids=unit_ids,
        app_user_id=app_user_id,
        open_id=open_id,
        warnings=warnings,
    )


def _register_unipus() -> None:
    from kedaibiao.platforms.unipus.actions import register_actions

    register_actions()


# --------------------------------------------------------------------------
# 东软智慧教育（neusoft）—— 已迁移至 kedaibiao.platforms.neusoft.actions
# --------------------------------------------------------------------------


def _register_neusoft() -> None:
    from kedaibiao.platforms.neusoft.actions import register_actions

    register_actions()


def load_builtin_actions() -> int:
    """登记所有内置动作。新增平台在这里加一行注册函数即可。"""
    _register_pigai()
    _register_itest()
    _register_pinco()
    _register_unipus()
    _register_neusoft()
    _register_chaoxing()
    return len(_HANDLERS)


# --------------------------------------------------------------------------
# 通用动作：框架契约里本来就有的读能力，所有平台都有
# --------------------------------------------------------------------------


def _course_scoped_failure(adapter: Any, error: Exception) -> bool:
    """这门课坏了，是否允许「跳过它、继续抓别的课」。

    平台通过 ``skippable_course_errors`` 声明哪些异常是课程级业务错误
    （品课：``6569 课程不存在``）。没声明的平台保持严格 —— 一门课出错就上抛。
    登录失效 / 网络错误**永远不跳过**，否则会被误读成「这门课没有作业」。
    """
    types = tuple(getattr(adapter, "skippable_course_errors", ()) or ())
    return bool(types) and isinstance(error, types)


def _skipped_note(failures: list[str], total: int) -> str:
    if not failures:
        return ""

    def trim(text: str) -> str:
        return text if len(text) <= 40 else text[:37] + "…"

    shown = "、".join(trim(item) for item in failures[:3])
    more = f" 等 {len(failures)} 门" if len(failures) > 3 else ""
    return f"另有 {len(failures)}/{total} 门课读取失败已跳过（课程级错误）：{shown}{more}。"



def _caps(adapter: Any) -> Any:
    return getattr(adapter, "capabilities", None)


async def _generic_courses(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    name = getattr(adapter, "name", "?")
    caps = _caps(adapter)
    if caps is not None and not getattr(caps, "list_courses", False):
        raise ActionInputError(f"{name} 不支持读取课程列表")

    courses = await adapter.list_courses()
    rows = []
    has_progress = False
    for c in courses:
        raw = c.raw if isinstance(c.raw, dict) else {}
        finish = raw.get("finish_point_num")
        total = raw.get("total_point_num")
        progress = "—"
        pct = None
        if isinstance(finish, (int, float)) and isinstance(total, (int, float)) and total:
            progress = f"{int(finish)}/{int(total)}"
            pct = round(float(finish) / float(total), 3)
            has_progress = True
        elif isinstance(finish, (int, float)) and isinstance(total, (int, float)):
            progress = f"{int(finish)}/{int(total)}"
            has_progress = True
        rows.append(
            {
                "id": c.remote_id,
                "name": c.name,
                "teacher": c.teacher or "—",
                "term": c.term or "—",
                "progress": progress,
                "progress_pct": pct,
                "activated": (
                    "已激活" if raw.get("activated") is True
                    else ("未激活" if raw.get("activated") is False else "—")
                ),
                "activated_raw": raw.get("activated"),
                "in_bookshelf": raw.get("in_bookshelf"),
            }
        )
    columns = [
        column("id", "课程号", mono=True),
        column("name", "名称"),
    ]
    if has_progress:
        columns.append(column("progress", "完成进度", mono=True))
    if any(row.get("activated") is not None for row in rows):
        columns.append(column("activated", "激活", mono=True))
    columns.extend([column("teacher", "教师"), column("term", "学期")])
    return table(
        platform=name,
        action="courses",
        label="课程",
        title=f"课程列表（{len(rows)} 门）",
        columns=columns,
        rows=rows,
        empty_hint="该平台没有返回任何课程。",
    )


async def _list_assignments_maybe_with_state(adapter: Any, course: Any) -> list[Any]:
    """读作业列表；适配器支持 ``with_state`` 就顺便回读完成度。

    U校园的目录接口本身没有完成度，``finished`` 必须逐组回读 ``progress/v2``
    （N 次请求，顺序执行）。所以默认不读，只有显式要求时才付这个代价。
    """
    import inspect

    try:
        supported = "with_state" in inspect.signature(adapter.list_assignments).parameters
    except (TypeError, ValueError):  # C 扩展/装饰器包裹时拿不到签名
        supported = False
    if supported:
        return list(await adapter.list_assignments(course, with_state=True))
    return list(await adapter.list_assignments(course))


def _assignment_score(raw: dict[str, Any]) -> str:
    """把各平台原始字段里的成绩统一成可读文案。

    优先级：``score_text`` → 数值 ``score`` → ``score_raw``（批改网）→ ``score_note``（未公布原因）。
    """
    score_text = str(raw.get("score_text") or "").strip()
    if score_text:
        return score_text
    score_val = raw.get("score")
    if score_val not in (None, ""):
        if isinstance(score_val, (int, float)):
            return f"{float(score_val):g} 分"
        text = str(score_val).strip()
        if text:
            try:
                num = float(text)
                return f"{num:g} 分"
            except ValueError:
                return text
    score_raw = str(raw.get("score_raw") or "").strip()
    if score_raw:
        try:
            num = float(score_raw)
            return f"{num:g} 分"
        except ValueError:
            return score_raw
    return str(raw.get("score_note") or "").strip()


def _assignment_row(
    item: Any, *, course_name: str, raw: dict[str, Any], with_state: bool
) -> dict[str, Any]:
    """把一条 Assignment 变成表格行（两条读取路径共用，字段口径必须一致）。"""
    return {
        "course": course_name or "—",
        "id": item.remote_id,
        # 前端双击详情 / 提交都按 assignment_id 调接口；
        # 这里显式给一份，免得前端去猜列名映射。
        "assignment_id": item.remote_id,
        "title": item.title,
        "kind": _KIND_LABEL.get(item.kind, item.kind.value),
        "deadline": _fmt_deadline(item.deadline) or "—",
        "state": _assignment_state(item, with_state=with_state),
        "score": _assignment_score(raw),
        "score_note": str(raw.get("score_note") or ""),
        "submitted_at": str(raw.get("submitted_at") or raw.get("submit_time") or ""),
        "report_url": str(raw.get("report_url") or ""),
        # 让前端知道这行能不能重考 / 还剩几次（不额外开页面）
        "retake": bool(raw.get("retake")),
        "retake_exam_id": str(raw.get("retake_exam_id") or ""),
        "retake_relation_id": str(raw.get("retake_relation_id") or ""),
        "answer_id": str(raw.get("relation_id") or ""),
        "attempts_text": str(raw.get("attempts_text") or ""),
    }


def _assignments_table(
    *,
    name: str,
    rows: list[dict[str, Any]],
    courses: int,
    failures: list[str],
    only: str,
    with_state: bool,
    note_hint: str = "",
) -> dict[str, Any]:
    """作业表格的统一构造（标题、说明、列定义都只写一份）。"""
    scope = f"（课程 {only}）" if only else "（全部课程）"
    return table(
        platform=name,
        action="assignments",
        label="作业",
        title=f"作业 / 任务{scope} —— {len(rows)} 项",
        note=(
            "只读数据，不会提交任何内容。"
            + (
                "学习通的作业/测验/考试来自课程页「考试」tab，"
                "状态与分数是平台自己回的（不需要回读）。"
                if name == "chaoxing" else
                (
                    "状态列按逐组回读的 progress/v2 判定（已完成 = 平台已记账）。"
                    if with_state else
                    "状态列默认不读：平台目录本身没有完成度，这里显示「—」；"
                    "要看真实状态请传 with_state=1（逐组回读，慢但准）。"
                )
            )
            + (f"{note_hint}" if note_hint else "")
            + (
                "已过截止时间的作业标为「已过期」；部分平台仍允许补交，以平台为准。"
                if any(row.get("state") == "已过期" for row in rows) else ""
            )
            + _skipped_note(failures, courses)
        ),
        columns=[
            column("course", "课程"),
            column("id", "任务号", mono=True),
            column("title", "名称"),
            column("kind", "类型"),
            column("deadline", "截止"),
            column("state", "状态"),
        ]
        + ([column("score", "分数")] if any(row.get("score") for row in rows) else []),
        rows=rows,
        empty_hint="这些课程下没有作业 / 任务。",
        # 前端逐门读取时拿它显示「已读 X/N 门」
        meta={"courses": courses, "failures": len(failures)},
    )


async def _generic_assignments(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    name = getattr(adapter, "name", "?")
    caps = _caps(adapter)
    for capability in ("list_courses", "list_assignments"):
        if caps is not None and not getattr(caps, capability, False):
            raise ActionInputError(f"{name} 不支持读取作业列表")

    # 状态列默认不读：平台目录本身没有完成度，回读要逐组打接口（很慢）。
    # 读不到就显示「—」，绝不默认写成「未完成」—— 那会把已提交的作业报成没做。
    with_state = parse_flag(params, "with_state")

    courses = list(await adapter.list_courses())
    only = str(params.get("course") or "").strip()
    if only:
        # 课程号可能带班级后缀（学习通是 ``courseid:clazzid``），两种写法都认
        courses = [
            c for c in courses
            if c.remote_id == only or c.remote_id.split(":")[0] == only
        ]
        if not courses:
            raise ActionInputError(f"没有找到课程号 {only!r}")

    # 「先数一遍，再逐个读」：前端先要课程清单（这一步只打一次课程接口），
    # 拿到总数后逐门调用 assignments 并显示进度，避免一屏空白等到底。
    if parse_flag(params, "courses_only"):
        return table(
            platform=name,
            action="assignments",
            label="作业",
            title=f"课程清单 —— 共 {len(courses)} 门（尚未读取作业）",
            note=(
                "这一步只读课程列表；接下来前端会逐门读取作业，"
                "每读完一门刷新一次进度与表格。传 courses_only=0 可获得一次性汇总。"
            ),
            columns=[
                column("id", "课程号", mono=True),
                column("name", "名称"),
                column("teacher", "教师"),
            ],
            rows=[
                {
                    "id": course.remote_id,
                    "name": course.name or course.remote_id,
                    "teacher": course.teacher or "—",
                }
                for course in courses
            ],
            meta={
                "courses": len(courses),
                "phase": "courses_only",
                # 有 list_assignments_all 的平台（东软）可以一次性拿到「含未归属课程」
                # 的完整清单；前端读完后用它做一次对账，避免逐门过滤漏掉任务。
                "authoritative_all": hasattr(adapter, "list_assignments_all"),
            },
        )

    # 平台能「一次列出全部任务」时优先走它：按课程逐个过滤会漏掉课程归属
    # 对不上的任务（课程表里没有这门课 / 任务行缺 teachCourseId），
    # 表现就是「作业读少了」。
    if not only and hasattr(adapter, "list_assignments_all"):
        try:
            everything = list(await adapter.list_assignments_all())
        except Exception as error:  # noqa: BLE001 - 退回到逐门读取，不整页失败
            log.warning("list_assignments_all 失败，退回逐门读取：%s", error)
            everything = None
        if everything is not None:
            all_rows = [
                _assignment_row(
                    item,
                    course_name=item.course_name,
                    raw=item.raw or {},
                    with_state=with_state,
                )
                for item in everything
            ]
            return _assignments_table(
                name=name, rows=all_rows, courses=len(courses), failures=[],
                only=only, with_state=with_state,
                note_hint="列表来自「全部学期的学习任务」，包含课程归属对不上的任务"
                          "（按任务行自己的课程名归类）。",
            )

    rows: list[dict[str, Any]] = []
    failures: list[str] = []
    for course in courses:
        try:
            items = (
                await _list_assignments_maybe_with_state(adapter, course)
                if with_state else list(await adapter.list_assignments(course))
            )
        except Exception as error:  # noqa: BLE001 - 只跳平台声明的课程级错误
            if only or not _course_scoped_failure(adapter, error):
                raise
            failures.append(f"{course.name or course.remote_id}（{error}）")
            continue
        for item in items:
            rows.append(
                _assignment_row(
                    item,
                    course_name=course.name or course.remote_id,
                    raw=item.raw or {},
                    with_state=with_state,
                )
            )

    return _assignments_table(
        name=name,
        rows=rows,
        courses=len(courses),
        failures=failures,
        only=only,
        with_state=with_state,
    )




async def _generic_assignment_detail(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """作业详情（双击作业行时调用）。

    只读：把该作业的题目、题型、选项列出来，并把平台原始载荷放进 sections，
    方便排查「为什么这题没答出来」。
    """
    name = getattr(adapter, "name", "?")
    assignment_id = str(params.get("assignment_id") or "").strip()
    if not assignment_id:
        raise ActionInputError("缺少 assignment_id")

    # 先在所有课程里把这个作业找出来
    target = None
    target_course = None
    course_name = ""
    for course in await adapter.list_courses():
        for item in await adapter.list_assignments(course):
            if item.remote_id == assignment_id:
                target, target_course, course_name = item, course, course.name
                break
        if target is not None:
            break
    if target is None:
        raise ActionInputError(f"在 {name} 里找不到作业 {assignment_id!r}")

    questions = list(target.questions)
    if (
        not questions
        and getattr(adapter.capabilities, "fetch_questions", False)
        and not getattr(adapter, "native_submit_flow", False)
    ):
        try:
            questions = await adapter.fetch_questions(target)
        except Exception:  # noqa: BLE001 - 部分平台仅支持原生取题
            questions = []

    raw = dict(target.raw) if isinstance(target.raw, dict) else {}
    sections: list[dict[str, Any]] = []

    # 批改网：已提交作文顺带读取评分详情（总分 / 四维 / 总评），解决未截止或列表缺详情问题
    pigai_detail = None
    if name == "pigai" and raw.get("eid") and hasattr(adapter, "fetch_essay_detail"):
        try:
            pigai_detail = await adapter.fetch_essay_detail(
                target.remote_id, str(raw["eid"])
            )
        except Exception:  # noqa: BLE001 - 详情补查失败不影响基本字段
            pigai_detail = None
        if pigai_detail is not None:
            if pigai_detail.score is not None:
                raw["score"] = pigai_detail.score
                if pigai_detail.full_marks is not None:
                    raw["score_text"] = f"{pigai_detail.score:g} / {pigai_detail.full_marks:g} 分"
                else:
                    raw["score_text"] = f"{pigai_detail.score:g} 分"

    # 学习通：已完成考试顺带补查 exam/test/look 的详细成绩与作答耗时
    chaoxing_look: dict[str, Any] = {}
    if (
        name == "chaoxing"
        and target.finished
        and target_course is not None
        and raw.get("exam_id")
        and raw.get("relation_id")
        and hasattr(adapter, "fetch_exam_look")
    ):
        try:
            chaoxing_look = await adapter.fetch_exam_look(
                target_course, str(raw["exam_id"]), str(raw["relation_id"])
            )
        except Exception:  # noqa: BLE001
            chaoxing_look = {}
        if chaoxing_look:
            if chaoxing_look.get("score") is not None:
                raw["score"] = chaoxing_look["score"]
                raw["score_text"] = str(chaoxing_look.get("score_text") or "")
            elif chaoxing_look.get("score_note") and not raw.get("score_note"):
                raw["score_note"] = str(chaoxing_look["score_note"])
            for k in ("submit_time", "receive_time", "used_time", "submit_way", "attempts_text"):
                if chaoxing_look.get(k) and not raw.get(k):
                    raw[k] = chaoxing_look[k]

    score_display = _assignment_score(raw)
    submitted_at = str(raw.get("submitted_at") or raw.get("submit_time") or "").strip()

    fields = [
        {"label": "任务号", "value": target.remote_id},
        {"label": "名称", "value": target.title or "—"},
        {"label": "课程", "value": course_name or "—"},
        {"label": "类型", "value": _KIND_LABEL.get(target.kind, target.kind.value)},
        {"label": "截止", "value": _fmt_deadline(target.deadline) or "—"},
        # 目录接口没回读完成度时（raw.state_unconfirmed）不能写成「未完成」，
        # 那会把已提交的作业报成没做；显示「未核实」，让用户去勾「读取完成状态」。
        {"label": "状态", "value": (
            "未核实"
            if raw.get("state_unconfirmed")
            else ("已完成" if target.finished else "未完成")
        )},
        {"label": "成绩", "value": score_display or "—"},
        {"label": "进度", "value": f"{target.progress:.0%}"},
        {"label": "题目数", "value": len(questions)},
    ]
    if submitted_at:
        fields.append({"label": "提交时间", "value": submitted_at})
    if raw.get("used_time"):
        fields.append({"label": "考试用时", "value": str(raw["used_time"])})
    if raw.get("submit_count") not in (None, ""):
        fields.append({"label": "提交次数", "value": str(raw["submit_count"])})
    if raw.get("attempts_text"):
        fields.append({"label": "重考次数", "value": str(raw["attempts_text"])})
    if raw.get("report_url"):
        fields.append({"label": "成绩报告", "value": str(raw["report_url"])})
    # 平台自己的题型（目前 U校园提供：听力/词汇/阅读/翻译/写作/单元测验/口语/上传）
    platform_type = raw.get("type_label")
    if platform_type:
        fields.insert(4, {"label": "任务题型", "value": str(platform_type)})

    if pigai_detail is not None:
        if pigai_detail.dimensions:
            sections.append(
                _table_section(
                    "分项评分",
                    [column("name", "维度"), column("ratio", "得分率")],
                    [
                        {"name": d.name, "ratio": f"{d.ratio:.0%}"}
                        for d in pigai_detail.dimensions
                    ],
                )
            )
        if pigai_detail.overall_comment:
            sections.append(text_section("总评", pigai_detail.overall_comment))

    if questions:
        rows = []
        for i, q in enumerate(questions):
            raw_q = q.raw if isinstance(q.raw, dict) else {}
            # 平台题型（U校园有 unipus_type；其它平台回落到核心题型）
            type_text = str(raw_q.get("unipus_type") or q.type.value)
            if raw_q.get("unipus_type") and raw_q.get("reply_type"):
                type_text = f"{raw_q['unipus_type']}（{raw_q['reply_type']}）"
            rows.append({
                "index": i + 1,
                "type": type_text,
                "stem": q.stem or "（平台未提供题干）",
                "options": " / ".join(
                    f"{n}. {o}" for n, o in enumerate(q.options)
                ) or "—",
            })
        sections.append(
            _table_section(
                "题目",
                [
                    column("index", "#"),
                    column("type", "题型"),
                    column("stem", "题干"),
                    column("options", "选项"),
                ],
                rows,
            )
        )

    # 平台原始载荷：排查用，默认收起
    if target.raw:
        sections.append({
            "label": "平台原始数据",
            "kind": "text",
            "text": json.dumps(target.raw, ensure_ascii=False, indent=2)[:4000],
        })

    return detail(
        platform=name,
        action="detail",
        label="作业详情",
        title=f"{target.title or target.remote_id}",
        note="只读数据，不会提交任何内容。" if not questions else "",
        fields=fields,
        sections=sections,
    )


def ensure_generic_actions(platform: str) -> None:
    """给某个平台补上通用动作。

    在 ``actions()`` / ``run_action()`` 里按需调用，而不是在
    ``load_builtin_actions()`` 里一次性遍历 —— 平台是自动发现的，
    注册时机可能晚于本模块的加载。
    """
    if not has_action(platform, "courses"):
        register(
            ActionSpec(
                platform=platform,
                name="courses",
                label="课程列表",
                description="该平台的课程 / 班级列表（只读，会真的访问平台）",
                builtin=True,
            ),
            _generic_courses,
        )
    if not has_action(platform, "detail"):
        register(
            ActionSpec(
                platform=platform,
                name="detail",
                label="作业详情",
                description="查看单个作业的题目与平台原始数据（只读）",
                builtin=True,
                params=(ActionParam("assignment_id", "任务号", required=True),),
            ),
            _generic_assignment_detail,
        )
    if not has_action(platform, "assignments"):
        register(
            ActionSpec(
                platform=platform,
                name="assignments",
                label="作业列表",
                description="各课程下的作业 / 任务（只读，会真的访问平台）",
                builtin=True,
                params=(
                    ActionParam("course", "课程号", hint="留空 = 全部课程"),
                    ActionParam(
                        "with_state", "读取完成状态",
                        hint="1 = 逐组回读 progress/v2（慢，但状态是真实的）；"
                             "0 = 不读，状态列显示 —",
                    ),
                    ActionParam(
                        "courses_only", "只读课程清单",
                        hint="1 = 只返回课程列表与总数（前端先数一遍、再逐门读取用）",
                    ),
                ),
            ),
            _generic_assignments,
        )


# ---------------------------------------------------------------------------
# 超星 / 学习通：任务点、刷课、考试、章节测验
# ---------------------------------------------------------------------------


_STATE_LABELS = {
    "done": "已完成",
    "expired": "已过期",
    "todo": "未完成",
    "quiz": "章节测验",
}


def _assignment_state(item: Any, *, with_state: bool) -> str:
    """作业行的状态文案：能确定就说确定，不能就显示「—」。

    判定顺序（后一步只在前一步判不出来时才用）：

    1. 平台给了**语义化**状态（学习通 ``todo/done/expired/quiz``）→ 直接用；
    2. 已完成（回读确认过）→ 已完成；
    3. **过了截止时间**且未完成 → 已过期（东软这类平台只给数字 status，
       数字含义未经证实，用截止时间反而可靠）；
    4. 平台给了任意状态说明它确实在列「待做」→ 未完成；
    5. 要求回读状态 → 未完成；否则「—」。
    """
    raw = item.raw or {}
    status = str(raw.get("status") or "").strip()
    if status in _STATE_LABELS:
        return _STATE_LABELS[status]
    if item.finished:
        return "已完成"
    deadline = getattr(item, "deadline", None)
    if deadline is not None and deadline < datetime.now():
        return "已过期"
    if status:
        return "未完成"
    if with_state:
        return "未完成"
    return "—"


# --------------------------------------------------------------------------
# 超星学习通（chaoxing）—— 已迁移至 kedaibiao.platforms.chaoxing.actions
# --------------------------------------------------------------------------


def _chaoxing_confirm(params: dict[str, Any]) -> bool:
    from kedaibiao.platforms.chaoxing.actions import _chaoxing_confirm as _impl

    return _impl(params)


def _register_chaoxing() -> None:
    from kedaibiao.platforms.chaoxing.actions import register_actions

    register_actions()
