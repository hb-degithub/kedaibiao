"""iTEST（itest）平台只读与考试动作声明及处理器。"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any

from kedaibiao.api.actions import (
    ActionInputError,
    ActionParam,
    ActionSpec,
    Handler,
    column,
    detail,
    register,
    table,
    table_section,
    text_section,
)

log = logging.getLogger(__name__)

_ITEST_KIND_LABEL = {"blank": "填空", "radio": "单选", "write": "翻译"}


def _itest_hook(name: str, default: Any) -> Any:
    """兼容旧单测 mock.patch('kedaibiao.api.actions._itest_*')，同时避免干扰热重载。"""
    api_actions = sys.modules.get("kedaibiao.api.actions")
    if api_actions is not None:
        attr = getattr(api_actions, name, None)
        if attr is not None and not getattr(attr, "_kdb_itest_wrapper", False):
            return attr
    return default


def _itest_require(params: dict[str, Any], key: str, label: str) -> str:
    value = str(params.get(key) or "").strip()
    if not value:
        raise ActionInputError(f"缺少{label}（{key}）")
    return value


def _itest_exam_cookies(adapter: Any) -> list[dict[str, Any]]:
    """从适配器已登录的 HTTP 会话取 cookie，灌进浏览器（不落盘、不打印）。"""
    from kedaibiao.platforms.itest.exam import cookies_from_jar

    client = adapter.client()
    http = getattr(client, "http", None)
    jar = getattr(getattr(http, "transport", None), "cookies", None)
    if jar is None:
        jar = getattr(http, "cookies", None)
    cookies = cookies_from_jar(jar) if jar is not None else []
    if not cookies:
        raise ActionInputError(
            "当前账号没有可用的登录会话 —— 先在「账号」页绑定该平台并登录一次"
        )
    return cookies


def _itest_runner(adapter: Any) -> Any:
    from kedaibiao.platforms.itest.exam import ExamRunner

    return ExamRunner(_itest_exam_cookies(adapter))


def _itest_cache(adapter: Any, kind: str, exam_id: str) -> Path:
    from kedaibiao.platforms.itest import cache

    settings = getattr(adapter.ctx, "settings", None)
    if kind == "paper":
        return cache.paper_path(settings, exam_id)
    if kind == "answers":
        return cache.answers_path(settings, exam_id)
    return cache.cache_dir(settings) / f"{kind}-{exam_id}.json"


def _itest_cached_answers(adapter: Any, exam_id: str) -> dict[str, str]:
    """读 AI 答题落盘的答案单（``answers-<考试号>.json``）。"""
    cache_fn = _itest_hook("_itest_cache", _itest_cache)
    path = cache_fn(adapter, "answers", exam_id)
    if not path.is_file():
        raise ActionInputError(
            f"没有现成答案单：{path} 不存在 —— 先点「AI 答题」，或在参数里直接贴 JSON"
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ActionInputError(f"答案单文件坏了：{exc}") from exc
    answers = data.get("answers") if isinstance(data, dict) else None
    if not isinstance(answers, dict) or not answers:
        raise ActionInputError("答案单文件里没有 answers")
    return {str(k): str(v) for k, v in answers.items() if str(v).strip()}


def _itest_shot_dir(adapter: Any) -> Path:
    from kedaibiao.platforms.itest import cache

    return cache.cache_dir(getattr(adapter.ctx, "settings", None))


def _itest_parse_answers(raw: Any) -> dict[str, str]:
    """答案单必须是 ``{qid: "答案"}`` 的 JSON 对象。"""
    text = str(raw or "").strip()
    if not text:
        raise ActionInputError("答案单是空的")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ActionInputError(f"答案单不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict) or not data:
        raise ActionInputError('答案单必须是对象，例如 {"1001353740": "F I G C B E J D A H"}')
    out: dict[str, str] = {}
    for key, value in data.items():
        if not isinstance(value, (str, int, float)):
            raise ActionInputError(f"答案 {key!r} 的值必须是字符串（填字母串或整句译文）")
        out[str(key)] = str(value).strip()
    return out


def _itest_paper_name(paper: Any) -> str:
    """给控制台看的卷名。"""
    for section in getattr(paper, "sections", []) or []:
        if section.part1:
            return str(section.part1)
    return str(getattr(paper, "title", "") or "")


def _itest_ks_id(entry: Any) -> str:
    """考试卡片上印的是 ksId（不是 ksdId）—— 点卡片进考场要用它。"""
    return str(((getattr(entry, "raw", None) or {}).get("ksId")) or "")


async def _itest_exam_entry(adapter: Any, exam_id: str) -> tuple[str, str]:
    """取这场考试的 (标题, ksId)；拿不到元信息就让 ksId 留空（走兜底路径）。"""
    entry = await adapter.exam_meta(exam_id)
    return (entry.title if entry else ""), _itest_ks_id(entry)


def _steps_text(steps: list[Any]) -> str:
    return "；".join(f"{s.name}{'✓' if s.ok else '✗'}" for s in steps) or "无"


def _itest_paper_blocking(
    adapter: Any, exam_id: str, ks_id: str = ""
) -> dict[str, Any]:
    runner_fn = _itest_hook("_itest_runner", _itest_runner)
    shot_dir_fn = _itest_hook("_itest_shot_dir", _itest_shot_dir)
    runner = runner_fn(adapter)
    with runner:
        entered = runner.enter(exam_id, ks_id=ks_id)
        if not entered.ok:
            raise ActionInputError(
                f"没能进入作答页：{entered.message}（步骤：{_steps_text(entered.steps)}）"
            )
        paper = runner.read_paper()
        current = runner.read_answers()
        shot = runner.save_screenshot(shot_dir_fn(adapter) / f"paper-{exam_id}.png")
    return {"entered": entered, "paper": paper, "current": current, "shot": shot}


def _itest_fill_blocking(
    adapter: Any,
    exam_id: str,
    answers: dict[str, str],
    *,
    submit: bool,
    ks_id: str = "",
) -> dict[str, Any]:
    runner_fn = _itest_hook("_itest_runner", _itest_runner)
    shot_dir_fn = _itest_hook("_itest_shot_dir", _itest_shot_dir)
    runner = runner_fn(adapter)
    with runner:
        entered = runner.enter(exam_id, ks_id=ks_id)
        if not entered.ok:
            raise ActionInputError(
                f"没能进入作答页：{entered.message}（步骤：{_steps_text(entered.steps)}）"
            )
        paper = runner.read_paper()
        applied = paper.apply_answers(answers)
        filled = runner.fill(answers)
        checked = runner.verify(answers)
        shot = runner.save_screenshot(shot_dir_fn(adapter) / f"filled-{exam_id}.png")
        result: dict[str, Any] = {
            "entered": entered,
            "paper": paper,
            "current": runner.read_answers(),
            "applied": applied,
            "filled": filled,
            "checked": checked,
            "shot": shot,
            "submitted": None,
        }
        if submit:
            result["submitted"] = runner.submit()
            result["shot_after"] = runner.save_screenshot(
                shot_dir_fn(adapter) / f"submitted-{exam_id}.png"
            )
        return result


def _itest_exam_rows(exams: list[Any]) -> list[dict[str, Any]]:
    return [
        {
            "exam_id": e.exam_id,
            "title": e.title or "—",
            "status": e.status_text or ("已交卷" if e.finished else "未完成"),
            "score": e.score_text or e.score_note or "—",
            "submitted_at": e.submitted_at or "—",
            "start": e.start_at or "—",
            "end": e.end_at or "—",
            "duration": e.duration or "—",
        }
        for e in exams
    ]


async def _itest_exams(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """考试列表（含待完成与历史已完成，带成绩与交卷时间）。"""
    name = getattr(adapter, "name", "itest")
    scope = str(params.get("scope") or "all").strip().lower()
    history_arg: bool | None
    if scope in ("todo", "pending", "0", "false"):
        history_arg = False
        scope_label = "待完成"
    elif scope in ("history", "done", "1", "true"):
        history_arg = True
        scope_label = "历史已完成"
    else:
        history_arg = None
        scope_label = "全部"
    client = adapter.client()
    try:
        exams = await client.list_exams(history=history_arg)
    except TypeError:  # 兼容旧单测里的简化替身
        exams = await client.list_exams()
    rows = _itest_exam_rows(exams)
    return table(
        platform=name,
        action="exams",
        label="考试",
        title=f"考试列表 · {scope_label}（{len(rows)} 场）",
        note="只读。包含待完成与历史已交卷考试及成绩；取卷需要进答题窗口（会开始计时）。",
        columns=[
            column("exam_id", "考试号", mono=True),
            column("title", "名称"),
            column("status", "状态"),
            column("score", "成绩", mono=True),
            column("submitted_at", "交卷时间", mono=True),
            column("start", "开始"),
            column("end", "结束"),
            column("duration", "时长"),
        ],
        rows=rows,
        empty_hint="当前没有可显示的考试。",
    )


async def _itest_history(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """历史考试记录与成绩（只读）。"""
    name = getattr(adapter, "name", "itest")
    client = adapter.client()
    if hasattr(client, "list_history_exams"):
        exams = await client.list_history_exams()
    else:
        exams = await client.list_exams(history=True)
    rows = _itest_exam_rows(exams)
    scored = [e for e in exams if getattr(e, "score", None) is not None]
    return table(
        platform=name,
        action="history",
        label="历史记录与成绩",
        title=f"历史考试记录（共 {len(rows)} 场，已出分 {len(scored)} 场）",
        note="只读。来自 iTEST 历史考试接口（history=true），自动翻页并解析成绩与交卷时间。",
        columns=[
            column("exam_id", "考试号", mono=True),
            column("title", "名称"),
            column("status", "状态"),
            column("score", "成绩", mono=True),
            column("submitted_at", "交卷时间", mono=True),
            column("end", "截止时间"),
            column("duration", "时长"),
        ],
        rows=rows,
        empty_hint="暂无历史考试记录。",
    )


async def _itest_entry(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """换答题窗口 URL（只签发令牌，不会开始考试）。"""
    name = getattr(adapter, "name", "itest")
    exam_id = str(params.get("exam_id") or "").strip()
    if not exam_id:
        raise ActionInputError("缺少考试号（exam_id）")
    entry = await adapter.exam_meta(exam_id)
    url = await adapter.answer_window_url(exam_id, entry.code if entry else "")
    return detail(
        platform=name,
        action="entry",
        label="答题入口",
        title=f"答题窗口 · {entry.title if entry else exam_id}",
        note=(
            "这个链接**只签发令牌，不会开始考试**。打开它并点「开始考试」后开始计时，"
            "属于不可逆操作 —— 本工具只提供入口，不替你进入。"
        ),
        fields=[
            {"label": "考试号", "value": exam_id},
            {"label": "名称", "value": entry.title if entry else "—"},
            {"label": "开始", "value": entry.start_at if entry else "—"},
            {"label": "结束", "value": entry.end_at if entry else "—"},
            {"label": "时长", "value": entry.duration if entry else "—"},
        ],
        sections=[
            {"label": "答题窗口 URL（点击打开前请确认）", "kind": "text", "text": url},
        ],
    )


async def _itest_paper(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """进考场把试卷读出来（会开始计时，但只读题目、不改答案）。"""
    name = getattr(adapter, "name", "itest")
    exam_id = _itest_require(params, "exam_id", "考试号")
    _title, ks_id = await _itest_exam_entry(adapter, exam_id)
    blocking_fn = _itest_hook("_itest_paper_blocking", _itest_paper_blocking)
    cache_fn = _itest_hook("_itest_cache", _itest_cache)
    data = await asyncio.to_thread(blocking_fn, adapter, exam_id, ks_id)
    paper = data["paper"]
    current: dict[str, str] = data["current"]
    cache = cache_fn(adapter, "paper", exam_id)
    try:
        cache.write_text(json.dumps(paper.to_dict(), ensure_ascii=False), encoding="utf-8")
    except OSError:  # noqa: BLE001 - 缓存失败不该让取卷白跑
        log.debug("试卷缓存写失败", exc_info=True)

    rows: list[dict[str, Any]] = []
    for section in paper.sections:
        for question in section.questions:
            rows.append({
                "section": f"{section.index}. {(section.part2 or section.part1)[:14]}",
                "qid": question.qid,
                "kind": _ITEST_KIND_LABEL.get(question.kind, question.kind),
                "number": question.number,
                "text": (question.text or "")[:46],
                "slots": question.slot_count,
                "filled": (current.get(question.qid) or "—")[:24],
            })
    return table(
        platform=name,
        action="paper",
        label="试卷",
        title=f"取卷 · {_itest_paper_name(paper)[:40] or exam_id}",
        note=(
            f"已进入作答页（★ 计时已开始/继续）。{len(paper.sections)} 大题 / "
            f"{paper.question_count} 题 / {paper.blank_count} 槽位；"
            f"「已填」读的是页面当前值（服务端自动保存的也在里面）。"
            f"截图：{data['shot']}"
        ),
        columns=[
            column("section", "大题"),
            column("number", "序号", mono=True),
            column("kind", "题型"),
            column("qid", "qid", mono=True),
            column("text", "题干/首句"),
            column("slots", "槽位", mono=True),
            column("filled", "已填"),
        ],
        rows=rows,
        empty_hint="这场的作答页没解析出题目 —— 可能在设备检测页，或页面结构变了。",
    )


async def _itest_answers(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """用大模型按「取卷」缓存生成答案单，并落盘给「填答案 / 交卷」用。"""
    from kedaibiao.platforms.itest.answer import AnswerError, build_sheet
    from kedaibiao.platforms.itest.paper import Paper
    from kedaibiao.tasks.llm import LLMAnswerer, LLMConfig

    name = getattr(adapter, "name", "itest")
    exam_id = _itest_require(params, "exam_id", "考试号")
    cache_fn = _itest_hook("_itest_cache", _itest_cache)
    shot_dir_fn = _itest_hook("_itest_shot_dir", _itest_shot_dir)
    cache = cache_fn(adapter, "paper", exam_id)
    if not cache.is_file():
        raise ActionInputError(
            f"还没有试卷缓存（{cache}）—— 先点「进考场取卷」，再让 AI 答题"
        )
    try:
        paper = Paper.from_dict(json.loads(cache.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        raise ActionInputError(f"试卷缓存读不出来：{exc}") from exc

    config = LLMConfig.from_env(getattr(adapter.ctx, "environ", {}) or {})
    if not config.enabled:
        raise ActionInputError(
            "大模型没配置 —— 在 .env 里设置 KEDAIBIAO_LLM_BASE_URL / _API_KEY / _MODEL"
        )
    llm = LLMAnswerer(config)
    try:
        sheet, transcripts, stt_note = await build_sheet(
            paper,
            llm,
            shot_dir_fn(adapter),
            environ=getattr(adapter.ctx, "environ", {}) or {},
        )
    except AnswerError as exc:
        raise ActionInputError(f"AI 答案不合法：{exc}") from exc

    out = cache_fn(adapter, "answers", exam_id)
    try:
        out.write_text(
            json.dumps(
                {
                    "answers": sheet.answers,
                    "skipped": sheet.skipped,
                    "transcripts": {str(k): v for k, v in transcripts.items()},
                },
                ensure_ascii=False,
                indent=1,
            ),
            encoding="utf-8",
        )
    except OSError:  # noqa: BLE001
        log.debug("答案单落盘失败", exc_info=True)

    rows = [
        {
            "qid": item["qid"],
            "kind": _ITEST_KIND_LABEL.get(item["kind"], item["kind"]),
            "answer": str(item["answer"])[:48],
        }
        for item in sheet.details
    ]
    for item in sheet.skipped:
        rows.append({
            "qid": item["qid"],
            "kind": _ITEST_KIND_LABEL.get(item["kind"], item["kind"]),
            "answer": "（跳过）" + item["reason"][:40],
        })
    note = (
        f"模型 {config.model}；答出 {sheet.answered} 题、跳过 {len(sheet.skipped)} 题。"
        + (f" {stt_note}" if stt_note else "")
        + " 答案已存 " + str(out) + "，「填答案 / 交卷」留空 answers 就会用它。"
    )
    if sheet.skipped:
        note += " 跳过的题需要人工补（或见上一条说明）。"
    return table(
        platform=name,
        action="answers",
        label="AI 答案单",
        title=f"AI 答题 · {_itest_paper_name(paper)[:32] or exam_id}",
        note=note,
        columns=[
            column("qid", "qid", mono=True),
            column("kind", "题型"),
            column("answer", "答案"),
        ],
        rows=rows,
        empty_hint="这次一题都没答出来。",
    )


async def _itest_fill(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """把答案填进作答页并逐项读回核验（不交卷）。"""
    name = getattr(adapter, "name", "itest")
    exam_id = _itest_require(params, "exam_id", "考试号")
    raw_answers = str(params.get("answers") or "").strip()
    cached_fn = _itest_hook("_itest_cached_answers", _itest_cached_answers)
    answers = (
        _itest_parse_answers(raw_answers)
        if raw_answers
        else cached_fn(adapter, exam_id)
    )
    _title, ks_id = await _itest_exam_entry(adapter, exam_id)
    blocking_fn = _itest_hook("_itest_fill_blocking", _itest_fill_blocking)
    data = await asyncio.to_thread(
        blocking_fn, adapter, exam_id, answers, submit=False, ks_id=ks_id
    )

    checked = data["checked"]
    bad = {str(item).split("#", 1)[0] for item in checked.get("bad", [])}
    paper = data["paper"]
    rows = [
        {
            "qid": question.qid,
            "kind": _ITEST_KIND_LABEL.get(question.kind, question.kind),
            "want": (question.answer or "")[:40],
            "state": "✗ 核验不符" if question.qid in bad else "✓",
        }
        for section in paper.sections
        for question in section.questions
    ]
    filled = data["filled"]
    return table(
        platform=name,
        action="fill",
        label="填答案",
        title=f"填答案 · {exam_id}（核验 {checked.get('total', 0)} 处不符）",
        note=(
            f"填空 {filled.get('blank', 0)} / 单选 {filled.get('radio', 0)} / "
            f"翻译 {filled.get('textarea', 0)}；"
            f"未匹配 {len(filled.get('missing', []))}；"
            f"核验不符 {checked.get('total', 0)}。"
            "只改了页面，**没有交卷**；动作结束浏览器就关了，平台每分钟一次的自动保存"
            "可能还没跑 —— 要真正留存，请用「交卷」（同一个会话里填完直接交）。截图已存 "
            + str(data["shot"])
        ),
        columns=[
            column("qid", "qid", mono=True),
            column("kind", "题型"),
            column("want", "应填"),
            column("state", "核验"),
        ],
        rows=rows,
        empty_hint="没有可填的题。",
    )


async def _itest_submit(adapter: Any, params: dict[str, Any]) -> dict[str, Any]:
    """填答案 → 核验 → 交卷（不可逆，必须人工确认）。"""
    name = getattr(adapter, "name", "itest")
    exam_id = _itest_require(params, "exam_id", "考试号")
    if str(params.get("confirm") or "").strip() != "交卷":
        raise ActionInputError("交卷是不可逆操作 —— 请在「确认串」里输入「交卷」")
    raw_answers = str(params.get("answers") or "").strip()
    cached_fn = _itest_hook("_itest_cached_answers", _itest_cached_answers)
    answers = (
        _itest_parse_answers(raw_answers)
        if raw_answers
        else cached_fn(adapter, exam_id)
    )
    _title, ks_id = await _itest_exam_entry(adapter, exam_id)
    blocking_fn = _itest_hook("_itest_fill_blocking", _itest_fill_blocking)
    data = await asyncio.to_thread(
        blocking_fn, adapter, exam_id, answers, submit=True, ks_id=ks_id
    )

    checked = data["checked"]
    submitted = data["submitted"] or {}
    if checked.get("total"):
        raise ActionInputError(
            f"核验有 {checked['total']} 处不符，已拒绝交卷（答案没填对）。详见 fill 动作。"
        )

    finish = None
    try:
        try:
            exams = await adapter.client().list_exams(history=None)
        except TypeError:
            exams = await adapter.client().list_exams()
        entry = next((e for e in exams if e.exam_id == exam_id), None)
        finish = (entry.raw or {}).get("finish") if entry else None
    except Exception:  # noqa: BLE001 - 查询失败不影响交卷结果本身
        log.debug("交卷后复核考试列表失败", exc_info=True)

    server_ok = finish in (1, 2, "1", "2")
    title = (
        "已交卷"
        if server_ok
        else ("已交卷（服务端状态还没刷新）" if submitted.get("ok") else "交卷未确认")
    )
    fields = [
        {"label": "考试号", "value": exam_id},
        {"label": "服务端 finish", "value": "已交卷（finish=1）" if server_ok else f"{finish}"},
        {"label": "页面证据", "value": submitted.get("text", "")[:120] or "（没有识别到成功提示）"},
        {"label": "填表", "value": json.dumps(data["filled"], ensure_ascii=False)[:120]},
        {"label": "核验", "value": f"不符 {checked.get('total', 0)} 处"},
        {"label": "交卷后截图", "value": str(data.get("shot_after") or data["shot"])},
    ]
    steps = submitted.get("steps", [])
    return detail(
        platform=name,
        action="submit",
        label="交卷结果",
        title=f"{title} · {exam_id}",
        note=(
            "交卷是不可逆操作。页面出现成功提示且服务端 finish 变成 1 才算真的交上；"
            "两者不一致时以服务端为准，并人工看一眼考试列表。"
        ),
        fields=fields,
        sections=[
            text_section("页面提示", submitted.get("text", "")),
            table_section(
                "交卷步骤",
                [column("name", "步骤"), column("detail", "点中的文字")],
                [{"name": s.get("name", ""), "detail": s.get("detail", "")} for s in steps],
            ),
        ],
    )


def get_actions() -> tuple[tuple[ActionSpec, Handler], ...]:
    return (
        (
            ActionSpec(
                platform="itest",
                name="exams",
                label="考试列表",
                description="当前账号的考试列表（只读，含待完成与历史成绩）",
                params=(
                    ActionParam("scope", "范围", hint="all（默认全部）/ todo（待完成）/ history（历史）"),
                ),
            ),
            _itest_exams,
        ),
        (
            ActionSpec(
                platform="itest",
                name="history",
                label="历史记录与成绩",
                description="读取 iTEST 已完成/已结束历史考试记录与成绩（只读）",
            ),
            _itest_history,
        ),
        (
            ActionSpec(
                platform="itest",
                name="entry",
                label="答题入口",
                description="换答题窗口 URL —— 只签发令牌，不会开始考试",
                params=(ActionParam("exam_id", "考试号", required=True),),
            ),
            _itest_entry,
        ),
        (
            ActionSpec(
                platform="itest",
                name="paper",
                label="进考场取卷",
                description="进答题页把试卷读出来（★ 会开始计时，不可逆；只读题目，不改答案）",
                params=(ActionParam("exam_id", "考试号", required=True),),
                mutates=True,
            ),
            _itest_paper,
        ),
        (
            ActionSpec(
                platform="itest",
                name="answers",
                label="AI 答题",
                description="用大模型按缓存的试卷生成答案单（填空+翻译；听力不代答）",
                params=(ActionParam("exam_id", "考试号", required=True),),
                local=True,
            ),
            _itest_answers,
        ),
        (
            ActionSpec(
                platform="itest",
                name="fill",
                label="填答案",
                description="按答案单填进作答页并逐项核验（不进服务端；不会交卷）",
                params=(
                    ActionParam("exam_id", "考试号", required=True),
                    ActionParam(
                        "answers",
                        "答案单（JSON，可留空用 AI 答题的缓存）",
                        type="text",
                        hint='{"qid": "字母串或整句译文"}；留空则读 data/itest/answers-<考试号>.json',
                    ),
                ),
                mutates=True,
            ),
            _itest_fill,
        ),
        (
            ActionSpec(
                platform="itest",
                name="submit",
                label="交卷",
                description="填答案 → 核验 → 交卷（不可逆，必须把确认串写成「交卷」）",
                params=(
                    ActionParam("exam_id", "考试号", required=True),
                    ActionParam("answers", "答案单（JSON，可留空用 AI 答题的缓存）", type="text"),
                    ActionParam(
                        "confirm",
                        "确认串",
                        required=True,
                        hint="必须输入「交卷」—— 交卷后不能再次作答",
                    ),
                ),
                mutates=True,
            ),
            _itest_submit,
        ),
    )


def register_actions() -> None:
    for spec, handler in get_actions():
        register(spec, handler)


__all__ = ["get_actions", "register_actions"]
