"""U校园 AI 版（unipus）动作声明与处理器。"""

from __future__ import annotations

import asyncio
import json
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
    parse_flag as _unipus_flag,
    register,
    table,
    table_section,
    text_section,
)
from kedaibiao.platforms.base import NotSupportedError


def _unipus_platform(adapter: Any) -> str:
    return getattr(adapter, "name", "unipus") or "unipus"


def _unipus_require(params: dict[str, Any], key: str, label: str) -> str:
    value = str(params.get(key) or "").strip()
    if not value:
        raise ActionInputError(f"缺少{label}（{key}）")
    return value


def _unipus_short(text: str, limit: int = 120) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _unipus_int(
    params: dict[str, Any], key: str, *, default: int, low: int, high: int, label: str
) -> int:
    """取整数参数并夹在 ``[low, high]``；缺省用 ``default``，越界/非整数 → 400。"""
    raw = params.get(key)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    if isinstance(raw, bool):
        raise ActionInputError(f"{label}（{key}）必须是整数")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ActionInputError(f"{label}（{key}）必须是整数，收到 {raw!r}") from None
    if not low <= value <= high:
        raise ActionInputError(f"{label}（{key}）必须在 {low}~{high} 之间，收到 {value}")
    return value


def _unipus_answers_text(answers: Any) -> str:
    """把标准答案的逐子题答案摊成一行：``1:A 2:B``。"""
    if answers is None or not getattr(answers, "children", ()):
        return "—"
    parts: list[str] = []
    for index, group in enumerate(answers.children, start=1):
        values = [str(item) for item in (group or ()) if str(item)]
        if values:
            parts.append(f"{index}:{'/'.join(values)}")
    return " ".join(parts) or "—"


def _unipus_options_text(question: Any) -> str:
    options = list(getattr(question, "options", ()) or [])
    if not options:
        return "—"
    return " / ".join(_unipus_short(option, 40) for option in options)


async def _unipus_answers(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """列出某道任务的内容题目 + 服务端标准答案（只读）。"""
    from kedaibiao.platforms.unipus import parsing as unipus_parsing

    name = _unipus_platform(adapter)
    assignment_id = _unipus_require(params, "assignment_id", "任务号")
    try:
        course_instance_id, group_id = unipus_parsing.split_assignment_id(assignment_id)
    except Exception as exc:  # noqa: BLE001 - 输入格式错误 → 400
        raise ActionInputError(str(exc)) from exc

    client = adapter.client()
    questions = list(await client.fetch_content(course_instance_id, group_id))
    answers = list(await client.fetch_answers(course_instance_id, group_id))

    rows: list[dict[str, Any]] = []
    for index, item in enumerate(questions):
        answer = answers[index] if index < len(answers) else None
        rows.append(
            {
                "index": index + 1,
                "qid": item.instance_id,
                "type": item.unipus_type or "—",
                "children": item.child_count,
                "stem": _unipus_short(item.stem, 160) or "（无文字题干）",
                "options": _unipus_options_text(item),
                "answers": _unipus_answers_text(answer),
                "points": item.item_count,
            }
        )

    return detail(
        platform=name,
        action="answers",
        label="题目与标准答案",
        title=f"{group_id} · 题目与标准答案",
        note=(
            "只读：内容与答案都来自平台（答案由服务端下发，适配器原样转发）。"
            "「计分点」= 提交时该题贡献的判分项数量。"
        ),
        fields=[
            field("任务号", assignment_id),
            field("课程实例", course_instance_id),
            field("分组", group_id),
            field("题目数", len(rows)),
            field("计分点合计", sum(int(row["points"] or 0) for row in rows)),
        ],
        sections=[
            table_section(
                "题目",
                [
                    {"key": "index", "label": "#"},
                    {"key": "type", "label": "平台题型"},
                    {"key": "children", "label": "子题"},
                    {"key": "stem", "label": "题干"},
                    {"key": "options", "label": "选项"},
                    {"key": "answers", "label": "标准答案"},
                    {"key": "points", "label": "计分点"},
                ],
                rows,
            )
        ],
    )


async def _unipus_duration(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """学习时长上报：默认干跑，confirm=true 才真的建连接（写操作）。"""
    from kedaibiao.platforms.unipus import duration as duration_mod
    from kedaibiao.platforms.unipus import endpoints as unipus_endpoints

    name = _unipus_platform(adapter)
    seconds = float(params.get("seconds") or 60)
    if seconds <= 0:
        raise ActionInputError("seconds 必须是正数")
    confirm = _unipus_flag(params, "confirm")
    kick = _unipus_flag(params, "kick")
    module = str(params.get("module") or "").strip()
    module_group = str(params.get("module_group") or "").strip()

    client = adapter.client()
    if not client.session.open_id:
        raise ActionInputError("会话里没有 open_id（先到「账号」页登录一次）")
    token = client.auth_headers(unipus_endpoints.UnipusApp.UCONTENT).get(
        unipus_endpoints.UCONTENT_AUTH_HEADER, ""
    )
    if not token:
        raise ActionInputError("取不到 annotator token（会话不完整）")

    report = await asyncio.to_thread(
        duration_mod.report_duration,
        client.session.open_id,
        token,
        seconds,
        confirm=confirm,
        enable_kick=kick,
        module=module,
        module_group=module_group,
    )
    plan = report.plan
    lines = [
        f"干跑：{'否（已真实建立连接）' if confirm else '是（未建立任何连接）'}",
        f"计划时长：{plan.requested_seconds:g} 秒；心跳 {plan.planned_pings} 次"
        f"（间隔 {plan.ping_interval:g}s）",
    ]
    if kick:
        lines.append(f"kick-v2：已启用（module={module or '-'} / group={module_group or '-'}）")
    else:
        lines.append("kick-v2：未启用（源码事实：不 kick 不记账，是否替用户做由你决定）")
    lines.append(
        f"连接={report.connected} 入房={report.namespace_acked} "
        f"ping={report.pings_sent} pong={report.pongs_received} "
        f"观测记账秒数={report.credited_seconds:g}"
    )
    if report.error:
        lines.append(f"错误：{report.error}")
    for warning in report.warnings:
        lines.append(f"⚠️ {warning}")
    return message(
        platform=name,
        action="duration",
        label="学习时长上报",
        title="学习时长上报（写操作）",
        message="\n".join(lines),
    )


def _unipus_seconds_text(value: Any) -> str:
    """学习记录里的 ``duration``（秒）→ 可读文本；``null`` = 还没记过。"""
    if value is None:
        return "—（null）"
    try:
        return f"{float(value):g} 秒"
    except (TypeError, ValueError):
        return str(value)


def _unipus_seconds_delta(before: Any, after: Any) -> str:
    """计时前后差值；读不到就说读不到，**不把 null 当 0** 混过去。"""
    if before is None and after is None:
        return "—"
    try:
        before_value = 0.0 if before is None else float(before)
        after_value = 0.0 if after is None else float(after)
    except (TypeError, ValueError):
        return "—"
    delta = after_value - before_value
    if before is None and after is not None:
        return f"新增 +{delta:g} 秒"
    return f"{'+' if delta >= 0 else ''}{delta:g} 秒"


def _unipus_study_pick_groups(
    tree: dict[str, Any], *, unit_id: str = ""
) -> tuple[list[dict[str, Any]], list[str]]:
    """从教材树里挑「要计时的组」：**必修 + 学习类**优先。"""
    from kedaibiao.platforms.unipus import parsing as unipus_parsing

    warnings: list[str] = []
    groups = [
        group
        for unit in (tree.get("units") or [])
        for group in (unit.get("groups") or [])
        if isinstance(group, dict)
    ]
    if unit_id:
        groups = [group for group in groups if str(group.get("unit_id") or "") == unit_id]
        if not groups:
            raise ActionInputError(
                f"课程树里没有单元 {unit_id!r}（先 unipus progress 看单元 ID）"
            )
    required = [group for group in groups if group.get("required")]
    pool = required
    if not pool:
        pool = groups
        warnings.append("读不到按班必修集（策略接口失败？）：退化为整棵树的全部组")
    study = [
        group
        for group in pool
        if group.get("is_study")
        or str(group.get("type") or "") in unipus_parsing.STUDY_TYPES
    ]
    if study:
        others = len(pool) - len(study)
        if others:
            warnings.append(
                f"另有 {others} 个非学习类必修组**不计时**（只挑观看/阅读/听力）"
            )
        return study, warnings
    warnings.append("这门课没有学习类必修组：退化为全部必修组（含测验/写作），只挂时长")
    return pool, warnings


async def _unipus_unit_micros(
    client: Any,
    instance_id: str,
    unit_id: str,
    open_id: str,
    cache: dict[str, list[str]],
    warnings: list[str],
) -> list[str]:
    """读某单元的真实 micro 列表（同单元只请求一次）；失败只记警告。"""
    from kedaibiao.platforms.unipus import duration as duration_mod
    from kedaibiao.platforms.unipus.errors import UnipusError

    if unit_id in cache:
        return cache[unit_id]
    try:
        micros = await duration_mod.fetch_unit_micros(client, instance_id, unit_id, open_id)
    except UnipusError as exc:
        micros = []
        warnings.append(f"单元 {unit_id} 读 micro 失败（{type(exc).__name__}: {exc}）")
    cache[unit_id] = micros
    return micros


async def _unipus_study_unit_records(
    client: Any,
    *,
    resource_id: str,
    unit_ids: list[str],
    app_user_id: str,
    open_id: str,
    warnings: list[str],
) -> dict[str, dict[str, Any]]:
    """逐单元读门户学习记录，拍平成 ``{组 ID: 记录}``。"""
    from kedaibiao.platforms.unipus import duration as duration_mod
    from kedaibiao.platforms.unipus.errors import UnipusError

    out: dict[str, dict[str, Any]] = {}
    for unit_id in unit_ids:
        try:
            records = await duration_mod.read_study_unit(
                client, resource_id, unit_id, app_user_id, open_id
            )
        except UnipusError as exc:
            warnings.append(
                f"读学习记录失败（单元 {unit_id}）：{type(exc).__name__}: {exc}"
            )
            continue
        for item in records:
            out[str(item.get("id") or "")] = item
    return out


async def _unipus_study(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """任务模式学习计时（**写操作**，默认干跑）：逐组 ``start → 保持 → stop``。"""
    from kedaibiao.platforms.unipus import duration as duration_mod
    from kedaibiao.platforms.unipus import endpoints as unipus_endpoints

    name = _unipus_platform(adapter)
    course_id = _unipus_require(params, "course", "课程号")
    seconds = _unipus_int(params, "seconds", default=60, low=10, high=1800, label="每组秒数")
    limit = _unipus_int(params, "limit", default=0, low=0, high=50, label="组数上限")
    unit_id = str(params.get("unit") or "").strip()
    confirm = _unipus_flag(params, "confirm")

    client = adapter.client()
    session = client.session
    if not getattr(session, "open_id", ""):
        raise ActionInputError("会话里没有 open_id（先到「账号」页登录一次）")
    if not getattr(session, "app_user_id", ""):
        raise ActionInputError(
            "会话里没有 app_user_id（学习记录接口要它）：重新登录一次即可补齐"
        )
    token = client.auth_headers(unipus_endpoints.UnipusApp.UCONTENT).get(
        unipus_endpoints.UCONTENT_AUTH_HEADER, ""
    )
    if not token:
        raise ActionInputError("取不到 annotator token（会话不完整）")

    courses = await adapter.list_courses()
    course = next((item for item in courses if str(item.remote_id) == course_id), None)
    if course is None:
        raise ActionInputError(
            f"找不到课程 {course_id!r}；先用 unipus courses 看有哪些课程号"
        )
    raw = course.raw if isinstance(course.raw, dict) else {}
    resource_id = str(raw.get("course_resource_id") or "")
    if not resource_id:
        raise ActionInputError("这门课缺 courseResourceId（班级教材 ID），读不了学习记录")

    tree = await adapter.native_course_tree(course, with_state=False)
    instance_id = str(tree.get("instance_id") or "")
    page_base = str(tree.get("page_base") or "")
    if not instance_id or not page_base:
        raise ActionInputError(
            "拼不出真实任务页前缀（缺 cid / cloudCurriculaId / courseResourceId）："
            "服务端靠这个 URL 认任务归属，编一个只会落进通用桶"
        )

    groups, warnings = _unipus_study_pick_groups(tree, unit_id=unit_id)
    if not groups:
        raise ActionInputError("这门课没有可计时的必修组（先确认课程树能读到必修集）")
    candidates = len(groups)
    if limit:
        groups = groups[:limit]

    micro_cache: dict[str, list[str]] = {}
    targets: list[Any] = []
    skipped: list[str] = []
    for group in groups:
        unit_value = str(group.get("unit_id") or "")
        micros = await _unipus_unit_micros(
            client, instance_id, unit_value, session.open_id, micro_cache, warnings
        )
        if not micros:
            skipped.append(str(group.get("name") or group.get("id") or unit_value))
            continue
        targets.append(
            duration_mod.TaskTarget(
                instance=instance_id,
                unit=unit_value,
                group=str(group.get("id") or ""),
                micro=micros[0],
                name=str(group.get("name") or ""),
            )
        )
    for label in skipped:
        warnings.append(
            f"跳过 {label}：该单元读不到 micro（tag2 必须是真实 micro，"
            "不能用单元 id 顶替）"
        )
    if not targets:
        raise ActionInputError("一个组都拿不到 micro，无法计时：" + "；".join(warnings[-3:]))

    fields = [
        field("课程", course.name),
        field("课程号", course_id),
        field("课程实例", instance_id),
        field("班级教材 ID", resource_id),
        field("任务页前缀", page_base),
        field("计时组", f"{len(targets)} 个（候选 {candidates} 个里挑的）"),
        field("每组秒数", f"{seconds}s"),
        field("预计总耗时", f"{len(targets) * seconds / 60:.1f} 分钟"),
    ]
    columns = [
        column("index", "#"),
        column("unit", "单元"),
        column("group", "分组", mono=True),
        column("name", "名称"),
        column("micro", "micro（tag2）", mono=True),
        column("seconds", "秒数"),
    ]
    planned_rows = [
        {
            "index": index,
            "unit": target.unit,
            "group": target.group,
            "name": target.name or target.group,
            "micro": target.micro,
            "seconds": seconds,
        }
        for index, target in enumerate(targets, start=1)
    ]

    if not confirm:
        return detail(
            platform=name,
            action="study",
            label="任务模式学习计时（干跑）",
            title=f"{course.name} · 学习计时计划",
            note=(
                "干跑：**没有建立任何连接**。加 confirm=true 才会真的逐组计时"
                f"（每组 {seconds} 秒，1× 实时记账，不能加速）。"
                "同一单元的组用的是该单元的第一个 micro —— 单元进度只给 micro 列表，"
                "没有组→micro 映射；micro 为空（读不到）的组会被跳过。"
            ),
            fields=fields + [field("干跑", "是（未建立任何连接）")],
            sections=[
                table_section("将计时的组", columns, planned_rows),
                text_section("提示", "\n".join(warnings) or "无"),
            ],
        )

    unit_ids = sorted({target.unit for target in targets})
    before = await _unipus_study_unit_records(
        client,
        resource_id=resource_id,
        unit_ids=unit_ids,
        app_user_id=session.app_user_id,
        open_id=session.open_id,
        warnings=warnings,
    )

    report = await asyncio.to_thread(
        duration_mod.run_task_duration,
        session.open_id,
        token,
        targets,
        seconds=seconds,
        page_base=page_base,
        confirm=True,
    )

    submitted = [
        target for index, target in enumerate(targets)
        if index < len(report.records) and not report.records[index].skipped
    ]
    expected_floor = max(5.0, float(seconds) * 0.5)
    poll_step, poll_budget, waited = 8.0, 90.0, 0.0
    after: dict[str, dict[str, Any]] = {}
    while True:
        after = await _unipus_study_unit_records(
            client,
            resource_id=resource_id,
            unit_ids=unit_ids,
            app_user_id=session.app_user_id,
            open_id=session.open_id,
            warnings=warnings,
        )
        landed = 0
        for target in submitted:
            before_num = float((before.get(target.group) or {}).get("duration") or 0.0)
            after_num = float((after.get(target.group) or {}).get("duration") or 0.0)
            if after_num - before_num >= expected_floor:
                landed += 1
        if not submitted or landed >= len(submitted) or waited >= poll_budget:
            break
        await asyncio.sleep(poll_step)
        waited += poll_step

    compare_rows: list[dict[str, Any]] = []
    for index, target in enumerate(targets, start=1):
        record = report.records[index - 1] if index - 1 < len(report.records) else None
        before_value = (before.get(target.group) or {}).get("duration")
        after_value = (after.get(target.group) or {}).get("duration")
        ack_text = "—"
        if record is not None:
            ack_text = "ok/ok" if record.ack_ok else ("跳过" if record.skipped else "见警告")
        compare_rows.append(
            {
                "index": index,
                "name": target.name or target.group,
                "group": target.group,
                "micro": target.micro,
                "before": _unipus_seconds_text(before_value),
                "after": _unipus_seconds_text(after_value),
                "delta": _unipus_seconds_delta(before_value, after_value),
                "timer": f"{record.elapsed_seconds:g}" if record is not None else "—",
                "ack": ack_text,
                "waited": f"{waited:.0f}s",
            }
        )

    fields.extend(
        [
            field("确认真跑", "是（已真实计时）"),
            field("连接", "已建立" if report.connected else "未建立"),
            field("ack", f"{report.acks_ok}/{report.acks_seen} 条 code=0"),
            field("timer 差合计", f"{report.timed_seconds:g}s"),
            field("实际耗时", f"{report.elapsed_seconds:g}s"),
            field("学习记录回读", f"等待 {waited:.0f}s 后取样"),
        ]
    )
    if report.error:
        fields.append(field("错误", report.error))
    warnings.extend(report.warnings)

    return detail(
        platform=name,
        action="study",
        label="任务模式学习计时（已执行）",
        title=f"{course.name} · 学习计时结果",
        note=(
            "「计时前 / 计时后」来自门户逐组学习记录（unitTaskSituation，近实时）；"
            "服务端写学习记录有几秒~一分钟的传播延迟，这里已**轮询等待**到时长落账"
            "或超时（见「回读等待」列）。「timer 差」是本次 start/stop 的时间戳差"
            "（客户端视角）。汇总接口 totalAndUnitSituation 有滞后，不拿它下结论。"
        ),
        fields=fields,
        sections=[
            table_section(
                "学习记录前后对比",
                [
                    column("index", "#"),
                    column("name", "名称"),
                    column("group", "分组", mono=True),
                    column("micro", "micro（tag2）", mono=True),
                    column("before", "计时前"),
                    column("after", "计时后"),
                    column("delta", "变化"),
                    column("timer", "timer 差（秒）"),
                    column("ack", "start/stop 回执"),
                    column("waited", "回读等待"),
                ],
                compare_rows,
            ),
            text_section("提示", "\n".join(warnings) or "无"),
        ],
    )


async def _unipus_submit(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """提交一个任务组：``confirm=false`` 只出计划，``true`` 才真发（不可逆）。"""
    name = _unipus_platform(adapter)
    assignment_id = _unipus_require(params, "assignment_id", "任务号")
    confirm = _unipus_flag(params, "confirm")
    if not getattr(adapter, "native_submit_flow", False):
        raise ActionInputError("该适配器没有原生提交链路（native_plan/native_submit）")

    if not confirm:
        plan = await adapter.native_plan(assignment_id)
        rows: list[dict[str, Any]] = []
        for item in plan.get("questions") or []:
            rows.append(
                {
                    "index": int(item.get("index") or 0) + 1,
                    "kind": item.get("kind") or "—",
                    "children": item.get("child_count"),
                    "stem": _unipus_short(item.get("stem") or "", 140) or "（无文字题干）",
                    "answer": item.get("answer") or "—",
                    "points": item.get("item_count"),
                }
            )
        blockers = [str(item) for item in (plan.get("blockers") or [])]
        warnings = [str(item) for item in (plan.get("warnings") or [])]
        return detail(
            platform=name,
            action="submit",
            label="提交计划（干跑）",
            title=f"{plan.get('title') or assignment_id} · 提交计划",
            note=(
                "干跑：只读内容 + 标准答案并做本地校验，**没有向平台提交任何内容**。"
                "确认无误后加 confirm=true 才会真发（不可逆）。"
            ),
            fields=[
                field("任务号", assignment_id),
                field("分组", plan.get("group_id") or "—"),
                field("提交类型", plan.get("submit_type")),
                field("题目数", plan.get("question_count")),
                field("计分点", plan.get("item_count")),
                field("可提交", "是" if plan.get("can_submit") else "否"),
                field("结论", plan.get("verdict") or "—"),
                field("阻塞项", "；".join(blockers) or "无"),
            ],
            sections=[
                table_section(
                    "题目与将要提交的答案",
                    [
                        {"key": "index", "label": "#"},
                        {"key": "kind", "label": "平台题型"},
                        {"key": "children", "label": "子题"},
                        {"key": "stem", "label": "题干"},
                        {"key": "answer", "label": "将提交的答案"},
                        {"key": "points", "label": "计分点"},
                    ],
                    rows,
                ),
                text_section("提示", "\n".join(warnings) or "无"),
            ],
        )

    try:
        result = await adapter.native_submit(assignment_id)
    except NotSupportedError as exc:
        raise ActionInputError(str(exc)) from exc
    readback = result.get("readback") or {}
    lines = [
        f"服务端已接受：{'是' if result.get('ok') else '否'}",
        f"code={result.get('code')!r}（类型 {result.get('code_type')}）",
        f"得分率：{result.get('score_pct')}",
        f"回读 progress/v2：server_finish={result.get('server_finish')} "
        f"first_pass={result.get('first_pass')}",
    ]
    if result.get("readback_error"):
        lines.append(f"回读失败：{result['readback_error']}")
    if readback:
        lines.append(f"回读详情：{json.dumps(readback, ensure_ascii=False)}")
    for warning in result.get("warnings") or []:
        lines.append(f"⚠️ {warning}")
    return message(
        platform=name,
        action="submit",
        label="提交结果",
        title=f"{result.get('assignment_id') or assignment_id} · 提交结果",
        message="\n".join(lines),
    )


async def _unipus_progress(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """某门教材的**完成进度**：门户口径 + 教材必修组 + 学习时长（只读）。"""
    name = _unipus_platform(adapter)
    course_id = _unipus_require(params, "course", "课程号")
    courses = await adapter.list_courses()
    course = next((c for c in courses if str(c.remote_id) == course_id), None)
    if course is None:
        raise ActionInputError(
            f"找不到课程 {course_id!r}；先用 unipus courses 看有哪些课程号"
        )

    tree = await adapter.native_course_tree(course, with_state=True, state_scope="required")
    groups = [g for unit in tree.get("units") or [] for g in (unit.get("groups") or [])]
    required = [g for g in groups if g.get("required")]
    finished = [g for g in required if g.get("finished")]
    full = [g for g in required if g.get("full_marks")]

    raw = course.raw if isinstance(course.raw, dict) else {}
    finish_point = raw.get("finish_point_num")
    total_point = raw.get("total_point_num")

    books: list[dict[str, Any]] = []
    try:
        ledger = await adapter.native_grade_ledger(course)
        for node in ledger.get("items") or []:
            for book in node.get("books") or []:
                books.append({
                    "name": str(book.get("name") or "")[:34],
                    "process": str(book.get("process") or ""),
                    "duration": str(book.get("duration") or ""),
                    "score": str(book.get("score") if book.get("score") is not None else ""),
                    "percent": str(book.get("percent") or ""),
                })
    except Exception as exc:  # noqa: BLE001 - 账本读不到不影响主口径
        books = [{"name": f"（成绩账本读取失败：{type(exc).__name__}）",
                  "process": "", "duration": "", "score": "", "percent": ""}]

    score_v2_text = ""
    plan_v2_name = ""
    try:
        sv2 = await adapter.native_score_v2(course)
        nodes = (sv2.get("value") or {}).get("templateScoreList") or []
        if nodes:
            head = nodes[0]
            plan_v2_name = str(head.get("name") or "")
            score_v2_text = f"{head.get('score')}（方案 {plan_v2_name}，{head.get('percent')}%）"
    except Exception as exc:  # noqa: BLE001 - 新版接口读不到不影响主口径
        score_v2_text = f"读取失败：{type(exc).__name__}"
    try:
        pv2 = await adapter.native_plan_v2(course)
        pname = (pv2.get("value") or {}).get("planName")
        if pname and not plan_v2_name:
            plan_v2_name = str(pname)
    except Exception:  # noqa: BLE001
        pass

    return detail(
        platform=name, action="progress", label="完成进度",
        title=f"{course.name} · 完成进度",
        fields=[
            field("新版总评（user-score）", score_v2_text or "（无数据）"),
            field("考核方案", plan_v2_name or "（无）"),
            field("课程号", course_id),
            field("门户进度（任务点口径）",
                  f"{finish_point if finish_point is not None else '?'}"
                  f"/{total_point if total_point is not None else '?'}"),
            field("教材必修组", f"{len(required)} 组"),
            field("已完成（有首交记录）", f"{len(finished)} 组"),
            field("满分或内容组", f"{len(full)} 组"),
            field("未满分", f"{max(0, len(finished) - len(full))} 组"),
        ],
        sections=[{
            "label": "逐教材任务点 / 学习时长（成绩账本）",
            "kind": "table",
            "columns": [
                column("name", "教材 / 考核项"), column("process", "任务点"),
                column("duration", "学习时长"), column("score", "得分"),
                column("percent", "百分比"),
            ],
            "rows": books,
        }],
        note="门户进度与教材必修组是两套口径；刷时长记的是账号级时长，"
             "不保证推动门户进度条（实测见 docs/verification/unipus-brush.md §10）。",
    )


async def _unipus_exams(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """AI 版「我的考试」—— 门户聚合出来的考试列表（只读）。"""
    name = _unipus_platform(adapter)
    exams = await adapter.list_portal_exams()
    rows = [
        {
            "exam_id": item.get("exam_id", ""),
            "name": str(item.get("name") or "").strip()[:60],
            "status": "" if item.get("status") is None else str(item.get("status")),
            "start_at": item.get("start_at", ""),
            "end_at": item.get("end_at", ""),
            "tags": "、".join(item.get("tags") or []),
            "url": item.get("url", ""),
        }
        for item in exams
    ]
    return table(
        platform=name, action="exams", label="我的考试（AI 版门户）",
        columns=[
            column("exam_id", "考试号", mono=True), column("name", "名称"),
            column("status", "状态"), column("start_at", "开始"),
            column("end_at", "结束"), column("tags", "标签"),
            column("url", "入口", mono=True),
        ],
        rows=rows,
        note="数据来自门户 /api/portal/v1/exam/student-exams；"
             "考试本体在 itestcloud，点「入口」进对应考试页。",
        empty_hint="门户没有返回考试（这个账号当前没有待考/已考的考试）",
    )


async def _unipus_homework(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """AI 版「我的作业」聚合：总数、子系统入口、预登录地址、训练统计（只读）。"""
    name = _unipus_platform(adapter)
    data = await adapter.homework_summary()
    entries = data.get("entry_urls") or {}
    prelogin = data.get("prelogin_urls") or {}
    status = data.get("platform_status") or {}
    training = data.get("training") or {}
    rows = [
        {
            "system": key,
            "entry": str(entries.get(key) or ""),
            "prelogin": str(prelogin.get(key) or ""),
            "available": "是" if status.get(key) else ("否" if key in status else "未知"),
        }
        for key in sorted(set(entries) | set(prelogin) | set(status))
    ]
    works_rows: list[dict[str, Any]] = []
    works_note = ""
    try:
        works = []
        for work_status, label in ((0, "待作答"), (1, "批阅中"), (2, "已批阅")):
            for row in await adapter.list_student_works(work_status, size=20):
                row["status_label"] = label
                works.append(row)
        works_rows = works
        works_note = f"共 {len(works)} 条（0-待作答 / 1-批阅中 / 2-已批阅）"
    except Exception as exc:  # noqa: BLE001 - 清单读不到不影响入口信息
        works_note = f"读取失败：{type(exc).__name__}"

    sections = [
        {
            "label": "作业清单（作业本体）" + (f" · {works_note}" if works_note else ""),
            "kind": "table",
            "columns": [
                column("name", "作业"), column("course", "课程"),
                column("status_label", "状态"), column("end_at", "截止"),
                column("score", "得分"), column("total_points", "满分"),
                column("redo", "可重交"), column("work_id", "作业号", mono=True),
            ],
            "rows": works_rows,
        },
        {
            "label": "训练统计",
            "kind": "fields",
            "fields": [
                field(str(v.get("label") or k), v.get("value"))
                for k, v in (training.items() if isinstance(training, dict) else [])
                if isinstance(v, dict)
            ],
        },
    ]
    return detail(
        platform=name, action="homework", label="我的作业（AI 版门户）",
        fields=[
            field("作业总数", data.get("total")),
            field("直接条数", len(data.get("items") or [])),
            field("说明", "作业本体在 UAI / iWrite / iTranslate 三个子系统，"
                          "门户只给入口与预登录地址"),
        ],
        sections=sections,
        title="我的作业聚合",
        note="进入子系统后仍按各子系统的接口走；这里只做导航。",
    )


def get_actions() -> tuple[tuple[ActionSpec, Handler], ...]:
    return (
        (
            ActionSpec(
                platform="unipus",
                name="progress",
                label="完成进度（门户 + 教材 + 时长）",
                description=(
                    "并排给出三套口径：门户任务点数、教材必修组的完成/满分、"
                    "成绩账本里的逐教材任务点与学习时长（只读）"
                ),
                params=(ActionParam("course", "课程号", required=True),),
            ),
            _unipus_progress,
        ),
        (
            ActionSpec(
                platform="unipus",
                name="exams",
                label="我的考试（AI 版门户）",
                description=(
                    "门户聚合的考试列表：名称 / 状态 / 起止时间 / 入口链接（只读）。"
                    "考试本体在 itestcloud，本动作只负责列出来。"
                ),
            ),
            _unipus_exams,
        ),
        (
            ActionSpec(
                platform="unipus",
                name="homework",
                label="我的作业（AI 版门户）",
                description=(
                    "门户的作业聚合：总数 / 子系统入口（UAI·iWrite·iTranslate）/ "
                    "预登录地址 / 训练统计（只读）"
                ),
            ),
            _unipus_homework,
        ),
        (
            ActionSpec(
                platform="unipus",
                name="answers",
                label="题目与标准答案",
                description=(
                    "按任务号取内容题目与服务端标准答案（只读）。"
                    "U校园的作答是转发服务端答案，这里能看到将要提交什么。"
                ),
                params=(ActionParam("assignment_id", "任务号", required=True),),
            ),
            _unipus_answers,
        ),
        (
            ActionSpec(
                platform="unipus",
                name="submit",
                label="提交任务组（写操作）",
                description=(
                    "U校园的作答 = 转发服务端标准答案。默认干跑（只出计划），"
                    "confirm=true 才真的提交，提交后回读 progress/v2。"
                ),
                params=(
                    ActionParam("assignment_id", "任务号", required=True),
                    ActionParam(
                        "confirm",
                        "确认提交",
                        hint="填 true 才会真的提交（不可逆）；留空 = 干跑（默认）",
                    ),
                ),
                mutates=True,
            ),
            _unipus_submit,
        ),
        (
            ActionSpec(
                platform="unipus",
                name="duration",
                label="学习时长上报（写操作）",
                description=(
                    "按 engine.io v3 协议维持学习时长会话。默认干跑（不建连接），"
                    "confirm=true 才真连；kick 需要平台记账时再显式打开。"
                ),
                params=(
                    ActionParam("seconds", "上报时长（秒）", type="int", hint="默认 60"),
                    ActionParam(
                        "confirm",
                        "确认真连",
                        hint="填 true 才会建立连接；留空 = 干跑（默认）",
                    ),
                    ActionParam(
                        "kick",
                        "发送 kick-v2",
                        hint="填 true 才发；报文形状未实测，且是账号级记账",
                    ),
                    ActionParam("module", "module", hint="仅 kick 需要"),
                    ActionParam("module_group", "moduleGroup", hint="仅 kick 需要"),
                ),
                mutates=True,
            ),
            _unipus_duration,
        ),
        (
            ActionSpec(
                platform="unipus",
                name="study",
                label="任务模式学习计时（写操作）",
                description=(
                    "按实测协议逐组 start→保持→stop（client=pc、两条都带 timer、"
                    "tag2=真实 micro），1× 实时记账。默认干跑（只列将计时的组），"
                    "confirm=true 才真跑；跑完对比门户学习记录的计时前后时长。"
                ),
                params=(
                    ActionParam("course", "课程号", required=True),
                    ActionParam("seconds", "每组秒数", type="int", hint="默认 60，范围 10~1800"),
                    ActionParam(
                        "limit",
                        "组数上限",
                        type="int",
                        hint="默认 0 = 全部学习类必修组；最多 50",
                    ),
                    ActionParam("unit", "只在某单元内计时", hint="填单元 ID；留空 = 整门课"),
                    ActionParam(
                        "confirm",
                        "确认真跑",
                        hint="填 true 才会逐组真实计时；留空 = 干跑（默认）",
                    ),
                ),
                mutates=True,
            ),
            _unipus_study,
        ),
    )


def register_actions() -> None:
    for spec, handler in get_actions():
        register(spec, handler)


__all__ = ["get_actions", "register_actions"]
