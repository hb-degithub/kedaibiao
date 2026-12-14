"""批改网（pigai）动作声明与处理器。"""

from __future__ import annotations

from typing import Any

from kedaibiao.api.actions import (
    KIND_LABEL,
    ActionParam,
    ActionSpec,
    Handler,
    column,
    detail,
    field,
    fmt_deadline,
    register,
    table,
    table_section,
    text_section,
)
from kedaibiao.core.models import Assignment


async def _pigai_pending(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    rows: list[Assignment] = await adapter.list_pending_assignments()
    data = [
        {
            "rid": a.remote_id,
            "title": a.title,
            "kind": KIND_LABEL.get(a.kind, a.kind.value),
            "deadline": fmt_deadline(a.deadline),
            "url": a.url or "",
        }
        for a in rows
    ]
    return table(
        platform=getattr(adapter, "name", "pigai"),
        action="pending",
        label="待办作业",
        title=f"待办作业（{len(data)} 项）",
        columns=[
            column("rid", "作文号", mono=True),
            column("title", "题目"),
            column("kind", "类型"),
            column("deadline", "截止时间"),
        ],
        rows=data,
        empty_hint="当前没有待办作业。",
    )


async def _pigai_finished(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    rows = await adapter.list_finished_essays()
    data = [
        {
            "rid": r.rid,
            "eid": r.eid,
            "title": r.title,
            "submitted_at": r.submitted_at,
            "deadline": r.deadline,
            "score": r.score_raw,
            "submit_count": r.submit_count,
        }
        for r in rows
    ]
    return table(
        platform=getattr(adapter, "name", "pigai"),
        action="finished",
        label="历史作文",
        title=f"历史作文（{len(data)} 篇）",
        columns=[
            column("rid", "作文号", mono=True),
            column("eid", "稿件号", mono=True),
            column("title", "题目"),
            column("submitted_at", "提交时间"),
            column("deadline", "截止时间"),
            column("score", "分数"),
            column("submit_count", "提交次数"),
        ],
        rows=data,
        empty_hint="还没有已提交的作文。",
    )


async def _pigai_essay(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    rid = str(params["rid"])
    eid = str(params["eid"])
    item = await adapter.fetch_essay_detail(rid, eid)

    score_text = ""
    if item.score is not None:
        score_text = str(item.score)
        if item.full_marks is not None:
            score_text = f"{item.score} / {item.full_marks}"

    fields = [field("总分", score_text or "—")]
    if item.topic:
        fields.append(field("题目", item.topic))
    for key, value in (item.meta or {}).items():
        fields.append(field(str(key), value))

    sections: list[dict[str, Any]] = []
    if item.requirements:
        sections.append(text_section("题目要求", item.requirements))
    if item.dimensions:
        sections.append(
            table_section(
                "分项评分",
                [column("name", "维度"), column("ratio", "得分率"), column("source", "来源")],
                [
                    {"name": d.name, "ratio": f"{d.ratio:.0%}", "source": d.source}
                    for d in item.dimensions
                ],
            )
        )
    if item.essay_text:
        sections.append(text_section("正文", item.essay_text))
    if item.overall_comment:
        sections.append(text_section("总评", item.overall_comment))
    if item.annotations:
        sections.append(
            table_section(
                "逐句批注",
                [
                    column("sentence", "句子"),
                    column("level", "级别"),
                    column("cate", "类型"),
                    column("message", "批注"),
                ],
                [
                    {
                        "sentence": a.sentence,
                        "level": a.level,
                        "cate": a.cate,
                        "message": a.message,
                    }
                    for a in item.annotations
                ],
            )
        )

    return detail(
        platform=getattr(adapter, "name", "pigai"),
        action="essay",
        label="作文详情",
        title=f"作文详情 · {rid} / {eid}",
        note="正文与批注属于个人内容，只在本地查看。",
        fields=fields,
        sections=sections,
    )


async def _pigai_lookup(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    rid = str(params["rid"])
    page = await adapter.fetch_assignment_by_rid(rid)

    fields = [
        field("作文号", page.rid or rid),
        field("稿件号", page.eid or "—"),
        field("标题", page.title or "—"),
        field("字数要求", page.word_range or "—"),
        field("满分", page.full_marks if page.full_marks is not None else "—"),
        field("截止时间", page.deadline or "—"),
        field("服务器时间", page.server_time or "—"),
    ]

    note = ""
    if page.no_paste:
        note = "该写作页在前端禁用了粘贴。本工具不利用这一点绕过限制，只如实展示。"

    sections: list[dict[str, Any]] = []
    if page.requirement:
        sections.append(text_section("题目要求", page.requirement))
    if page.essay_text:
        sections.append(text_section("已有正文", page.essay_text))

    return detail(
        platform=getattr(adapter, "name", "pigai"),
        action="lookup",
        label="按作业号查询",
        title=f"写作页 · {page.rid or rid}",
        note=note,
        fields=fields,
        sections=sections,
    )


def get_actions() -> tuple[tuple[ActionSpec, Handler], ...]:
    return (
        (
            ActionSpec(
                platform="pigai",
                name="pending",
                label="待办作业",
                description="未完成 / 未截止的作文任务",
            ),
            _pigai_pending,
        ),
        (
            ActionSpec(
                platform="pigai",
                name="finished",
                label="历史作文",
                description="已提交的作文列表",
            ),
            _pigai_finished,
        ),
        (
            ActionSpec(
                platform="pigai",
                name="essay",
                label="作文详情",
                description="按作文号 + 稿件号取分数、分项、正文与逐句批注",
                params=(
                    ActionParam("rid", "作文号", required=True, hint="例如 200000001"),
                    ActionParam("eid", "稿件号", required=True, hint="例如 1000002"),
                ),
            ),
            _pigai_essay,
        ),
        (
            ActionSpec(
                platform="pigai",
                name="lookup",
                label="按作业号查询",
                description="用作文号直接打开写作页",
                params=(ActionParam("rid", "作文号", required=True),),
            ),
            _pigai_lookup,
        ),
    )


def register_actions() -> None:
    for spec, handler in get_actions():
        register(spec, handler)


__all__ = ["get_actions", "register_actions"]
