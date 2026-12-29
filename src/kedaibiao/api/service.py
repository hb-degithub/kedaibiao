"""Web 控制台的服务层 —— 与 HTTP 框架无关。

分成两层的理由：本机装不上 FastAPI（没有 pip），所以 HTTP 外壳用标准库写；
但**数据与动作的逻辑不该和 HTTP 绑死**。将来换 FastAPI / 加 CLI 子命令，
这里一行不用改。

本模块位于应用层，可以依赖 ``runtime`` 及以下所有层。
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import contextlib
import hashlib
import json
import logging
import re
import threading
import time
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime
from enum import Enum
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from kedaibiao import __version__, adapters
from kedaibiao.api.actions import (
    PLATFORM_ERROR,
    ActionInputError,
    column,
    ensure_generic_actions,
    get_handler,
    has_action,
    load_builtin_actions,
    register_platform,
    table,
)
from kedaibiao.bank.store import ProgressStore, QuestionBank
from kedaibiao.config.hotplug import HotplugConfig, load_hotplug_config
from kedaibiao.config.overrides import OverrideStore
from kedaibiao.config.settings import (
    ENV_PREFIX,
    Settings,
    load_settings,
    resolve_environ,
)
from kedaibiao.core.models import Answer, AnswerSource, Credentials, TaskKind
from kedaibiao.core.modules import (
    FileWatcher,
    ModuleDisabledError,
    ModuleError,
    ModuleLookupError,
    ModuleManager,
)
from kedaibiao.workers.store import JobBusyError
from kedaibiao.workers.supervisor import JobSupervisor
from kedaibiao.platforms import load_builtin_adapters
from kedaibiao.platforms.base import NotSupportedError
from kedaibiao.runtime import (
    build_runtime,
    persist_http_cookies,
    restore_adapter_session,
    save_adapter_session,
    session_path,
)
from kedaibiao.security.accounts import AccountError, AccountStore, PlatformAccount
from kedaibiao.security.auth import (
    ROLE_USER,
    AuthError,
    AuthStore,
    Session,
    User,
)
from kedaibiao.security.credentials import env_key
from kedaibiao.tasks.llm import LLMConfig
from kedaibiao.tasks.pipeline import PipelineConfig

log = logging.getLogger(__name__)
lifecycle_log = logging.getLogger("kedaibiao.lifecycle")


def _run_coro_sync(coro: Any) -> Any:
    """在同步函数里执行协程：无运行中事件循环时直接 ``asyncio.run``，否则投到独立线程。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()
_ORIG_BUILD_RUNTIME = build_runtime

JOB_HISTORY = 50
MAX_CONCURRENT_JOBS = 16
EVENT_HISTORY = 500
#: 每个平台保留多少行「详细日志」
PLATFORM_LOG_HISTORY = 400
OPTIONAL_DEPS = ("playwright", "fastapi", "uvicorn", "faster_whisper")

#: 品课的适配器名。这条链路是平台专属的（计划里带逐题哈希与人工标记），
#: 通用动作层装不下，所以单独放在服务层。
PINCO = "pinco"


class ConsoleError(Exception):
    """带机器可读 ``kind`` 与 HTTP 状态码的受控错误。"""

    def __init__(self, message: str, *, kind: str = "bad_request", status: int = 400) -> None:
        super().__init__(message)
        self.kind = kind
        self.status = status


@dataclass(frozen=True, slots=True)
class Viewer:
    """当前请求是谁在看。

    ``user_id=None`` 表示**未登录**，只允许内部/测试使用；HTTP 层在进入任何
    数据方法之前就会拦掉未登录请求（见 ``api/server.py`` 的鉴权门），
    所以生产路径上 viewer 一定是真实用户。
    """

    user_id: int | None = None
    is_superadmin: bool = False
    username: str = ""

    @property
    def authenticated(self) -> bool:
        return self.user_id is not None

    def owner_filter(self, requested: int | None = None) -> int | None:
        """把请求里的 ``?owner_id=`` 解析成实际用于过滤的归属。

        - 普通用户：只能是自己。指定别人 → 403（**不是**静默当成自己）；
        - 超级管理员：指定谁就是谁；不指定 = ``None`` = 不过滤（全量视图）；
        - 未登录：不过滤（内部/测试路径）。
        """
        if not self.authenticated:
            return requested
        if self.is_superadmin:
            return requested
        if requested is not None and int(requested) != self.user_id:
            raise ConsoleError(
                "无权查看其他用户的数据", kind="forbidden", status=403
            )
        return self.user_id

    def require_superadmin(self) -> None:
        if self.authenticated and not self.is_superadmin:
            raise ConsoleError("需要超级管理员权限", kind="forbidden", status=403)


def _jsonable(value: Any) -> Any:
    """把领域对象递归转成可 JSON 序列化的结构。

    事件载荷里混着 datetime / Enum / dataclass，``json.dumps`` 会直接炸。
    统一在这里收口，免得每个调用点各写一遍。
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in value]
    if is_dataclass(value) and not isinstance(value, type):
        return _jsonable(asdict(value))
    return str(value)


def _friendly_platform_error(platform: str, exc: BaseException) -> str:
    """把平台异常翻成用户能照做的中文，并指出环境变量那条路已经不存在了。

    背景：适配器里的报错文案还停留在「设置 KEDAIBIAO_<平台>_USER/_PASS」，
    但凭据现在只从控制台账号库来 —— 照那句话做是不会生效的。
    """
    message = str(exc).strip() or type(exc).__name__
    if "KEDAIBIAO_" in message:
        message += (
            "\n注意：`.env` 里的平台账号已不再被读取。"
            "请在控制台「账号」页绑定该平台的账号。"
        )
    if "csrf" in message.lower() or "会话" in message:
        message += (
            "\n该平台的业务接口要求**浏览器会话 cookie**（csrf 与浏览器上下文绑定，"
            "密码登录只解决身份层）。需要用浏览器导出 cookie 的方式接入。"
        )
    # 「code=500 系统异常」是**平台业务模块**在报错，跟登录态无关。
    # 不说清楚的话用户会反复去重新登录 —— 实际重登一百次也没用。
    if "系统异常" in message or "code=500" in message:
        message += (
            "\n这是**平台侧该模块报错**（服务端 500），不是登录失效、也不是本地配置问题。"
            "\n可以先在东软网页版 / App 里点一下同样的功能确认：那边也报错就是平台在修，等一会儿再试；"
            "那边正常说明是接口变了，需要重新抓包对齐。"
        )
    return message


def _clean_essay(text: str) -> str:
    """去掉模型爱加的围栏/引号/标题行/零宽字符，只留正文。"""
    body = (text or "").replace("\u200b", "").replace("\ufeff", "").strip()
    fence = re.search(r"```(?:[a-zA-Z]*)\s*(.+?)\s*```", body, re.S)
    if fence:
        body = fence.group(1).strip()
    lines = [ln for ln in body.splitlines() if not ln.strip().startswith("#")]
    body = "\n".join(lines).strip().strip('"').strip("“”").strip()
    return body


def _truthy(value: Any) -> bool:
    """把界面传来的确认串解释成布尔：``true/1/yes/确认`` 都算真。"""
    return str(value or "").strip().lower() in {
        "1", "true", "yes", "y", "on", "确认", "我确认",
    }


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# -- 品课计划：内容哈希与展示用的常量 --------------------------------------

#: 计划状态 → 给人看的中文。机器用的值（planned / needs_human / ...）另外留一份，
#: 前端要按状态分支，所以两列都得有。
_PINCO_STATE_LABELS = {
    "planned": "可提交",
    "needs_human": "需要人工",
    "skipped": "跳过",
    "failed": "抓取失败",
}


def _pinco_short(digest: str) -> str:
    """内容哈希的短码 —— 表格里只放前 8 位，完整值在信封顶层。"""
    return (digest or "")[:8] or "—"


def _pinco_content_digest(plan: Any) -> str:
    """整份计划的**内容**哈希（不含生成时间）。

    为什么不用 ``plan.digest``：``PincoPlan.compute_digest()`` 把 ``created_at``
    一起哈希了，而「复核 → 提交」中间必然隔了一段时间，重新 plan 出来的时间戳
    一定不同 —— 拿它比对会让每一次提交都报「计划已变化」。复核要锁定的东西是
    **内容**（作业、题目、答案），不是这份计划是哪一秒生成的。所以这里只哈希
    内容部分，算法与仓库其它哈希一致（sha256 + 排序键 + 紧凑分隔符，取前 32 位）。

    计划里的内容字段（作业/题目/答案）都是确定的，不含时间戳 —— 同一份内容
    无论生成几次，这个值都稳定。
    """
    blob = json.dumps(
        {
            "platform": plan.platform,
            "assignments": [item.to_dict() for item in plan.assignments],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def _pinco_submission_payload(item: Any) -> tuple[Any, list[Any]]:
    """从复核过的计划项还原「要提交的作业 + 逐题答案」。

    **为什么不重新跑一遍答题链**：品课的提交守卫比对的是「本次要提交的内容」
    与「复核过的计划」的规范化哈希（``plan.submission_digest()`` 对
    ``PincoAssignmentPlan.content_digest()``）。重新作答会引入题库之外的
    模型/规则差异，哈希必然对不上，守卫会以 ``plan_hash_mismatch`` 拒绝 ——
    用户看到的就是「复核过的计划提交不了」。

    计划项本身就带着逐题的 ``choices`` / ``text`` / ``source`` / ``confidence``
    与平台原始载荷（``question_raw`` / ``answer_raw``），那正是用户刚刚复核过的
    答案。提交前那一步「重新 plan」已经保证了它是最新的，所以答案只能从这里
    还原，不能另起一套。
    """
    from kedaibiao.core.models import Answer, Assignment, Question

    assignment = Assignment(
        remote_id=item.assignment_id,
        title=item.title,
        kind=item.kind,
        course_name=item.course_name,
        progress=item.progress,
    )
    answers: list[Any] = []
    for planned in item.questions:
        question = Question(
            stem=planned.stem,
            type=planned.type,
            options=list(planned.options),
            remote_id=planned.remote_id,
            raw=dict(planned.question_raw),
        )
        answers.append(
            Answer(
                question=question,
                choices=list(planned.choices),
                text=planned.text,
                source=planned.source,
                confidence=planned.confidence,
                raw=dict(planned.answer_raw),
            )
        )
    return assignment, answers


# --------------------------------------------------------------------------
# 提交结果的展示信封
# --------------------------------------------------------------------------
#
# 为什么是「另挂」而不是直接返回信封：``/api/assignments/submit`` 的干跑结果
# 里 ``answers`` / ``can_submit`` / ``note`` 这些**机器字段**同时在被 CLI、
# 流水线与测试消费（契约见 docs/web-console-api.md）。信封键
# （``kind`` / ``fields`` / ``sections``）与机器字段互不冲突，叠加即可 ——
# 与 unipus 适配器里的 ``_plan_envelope`` 是同一套约定。


def _text_or_empty(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _short_text(value: Any, limit: int = 140) -> str:
    text = _text_or_empty(value)
    if not text:
        return "—"
    return text if len(text) <= limit else text[:limit] + "…"


def answer_letters(choices: Any, options: Any = None) -> str:
    """把选项下标翻译成人能读的答案：``[0]`` → ``A. 甲``。

    计划里选择题的答案机器字段必须保留下标（平台写回、题库指纹都靠它），
    但给人看的任何地方都不该出现裸 ``0``：控制台的「计划答案」列、CLI 摘要、
    老控制台都走这里。有选项原文就带上，没有就只给字母。
    """
    if not isinstance(choices, (list, tuple)) or not choices:
        return ""
    texts = list(options) if isinstance(options, (list, tuple)) else []
    parts: list[str] = []
    for choice in choices:
        if isinstance(choice, bool) or not isinstance(choice, int):
            parts.append(str(choice))
            continue
        letter = chr(ord("A") + choice) if 0 <= choice < 26 else str(choice)
        text = str(texts[choice]).strip() if 0 <= choice < len(texts) else ""
        parts.append(f"{letter}. {text}" if text else letter)
    return " / ".join(parts)


def _planned_answer(item: dict[str, Any]) -> str:
    """一行计划里「打算交的答案」：文本答案 → 选项字母（带原文）→ ``—``。"""
    for key in ("text", "answer", "answer_text", "planned_answer", "value"):
        text = _text_or_empty(item.get(key))
        if text:
            return text
    choices = item.get("choices")
    if isinstance(choices, (list, tuple)) and choices:
        return answer_letters(choices, item.get("options")) or "—"
    return "—"


def _confidence_text(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "—"
    return f"{float(value):.3f}"


#: 单题人工答案的文本上限。控制台是手输的，超过这个只可能是粘错东西。
MAX_OVERRIDE_TEXT = 8000


def _cookie_names(header: str) -> list[str]:
    """从 ``a=1; b=2`` 里取名字（只用于回显「存了哪几项」，不返回值）。"""
    names: list[str] = []
    for part in (header or "").split(";"):
        name, sep, _ = part.strip().partition("=")
        if sep and name:
            names.append(name.strip())
    return names


def _normalise_answer_overrides(raw: Any) -> list[dict[str, Any]] | None:
    """校验控制台传来的人工答案覆盖，形状不对直接 400。

    为什么在入口就把形状定死：等提交到一半才发现 payload 有问题，平台侧
    可能已经进考场、扣次数了。这里只做纯数据校验，不碰平台。
    """
    if raw is None or raw == []:
        return None
    if not isinstance(raw, list):
        raise ConsoleError("answers 必须是数组", kind="bad_request", status=400)
    cleaned: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ConsoleError("answers 的每一项必须是对象", kind="bad_request", status=400)
        try:
            index = int(item.get("index"))
        except (TypeError, ValueError):
            raise ConsoleError(
                "answers 里每项需要整数 index（题号从 1 开始）", kind="bad_request", status=400
            ) from None
        entry: dict[str, Any] = {"index": index}
        if "choices" in item:
            raw_choices = item.get("choices")
            if raw_choices is None:
                raw_choices = []
            if not isinstance(raw_choices, list):
                raise ConsoleError(
                    f"answers 第 {index} 项的 choices 必须是数组", kind="bad_request", status=400
                )
            try:
                choices = [int(choice) for choice in raw_choices]
            except (TypeError, ValueError):
                raise ConsoleError(
                    f"answers 第 {index} 项的 choices 必须是整数下标",
                    kind="bad_request",
                    status=400,
                ) from None
            if any(choice < 0 for choice in choices):
                raise ConsoleError(
                    f"answers 第 {index} 项的 choices 不能是负数", kind="bad_request", status=400
                )
            entry["choices"] = choices
        if "text" in item:
            text = item.get("text")
            if not isinstance(text, str):
                raise ConsoleError(
                    f"answers 第 {index} 项的 text 必须是字符串", kind="bad_request", status=400
                )
            if len(text) > MAX_OVERRIDE_TEXT:
                raise ConsoleError(
                    f"answers 第 {index} 项的 text 太长（上限 {MAX_OVERRIDE_TEXT} 字）",
                    kind="bad_request",
                    status=400,
                )
            entry["text"] = text
        if "choices" not in entry and "text" not in entry:
            raise ConsoleError(
                f"answers 第 {index} 项既没有 choices 也没有 text", kind="bad_request", status=400
            )
        cleaned.append(entry)
    return cleaned or None


async def _ask_for_review(answerer: Any, questions: list[Any]) -> list[Any]:
    """控制台的作答：保留低于阈值的候选答案，供人复核。

    ``ChainAnswerer`` 默认把低于 ``min_confidence`` 的答案丢掉（自动批跑要的
    是「不确定就别交」）。控制台正相反 —— 人要看模型到底猜了什么才能改，
    所以这里显式要 ``keep_weak=True``。其它答题器原样调用。
    """
    from kedaibiao.tasks.answerer import ChainAnswerer  # noqa: PLC0415 - 避免顶层耦合

    if isinstance(answerer, ChainAnswerer):
        return await answerer.answer(questions, keep_weak=True)
    return await answerer.answer(questions)


def _session_expired_error(exc: BaseException) -> ConsoleError | None:
    """把「平台说没登录」翻成一句用户能照做的话。

    为什么单独认这一类：有的平台 ``is_logged_in`` 的探测接口对过期 token
    仍然回正常，真正报 401 是在后面拉数据时 —— 那时已经不是「登录失败」那句
    文案覆盖的路径了，会漏成 500 内部错误。
    """
    name = type(exc).__name__.lower()
    text = str(exc)
    lowered = text.lower()
    if not (
        "notloggedin" in name
        or "未登录" in text
        or "no accesstoken" in lowered
        or "没有 accesstoken" in lowered
    ):
        return None
    return ConsoleError(
        f"平台登录态已失效（{text}）。请到「账号」页重新登录这个账号，再回来提交。",
        kind=PLATFORM_ERROR,
        status=502,
    )


def _apply_answer_overrides(
    answers: list[Any], overrides: list[dict[str, Any]]
) -> None:
    """把人工作答写回本次作答列表（原地改）。

    改过的题标记 ``manual``、置信度按是否仍为空记 1.0 / 0.0：人已经确认过，
    不应再被 ``min_confidence`` 阈值拦；清空的题仍然算「没答」，两条硬门槛
    继续生效。
    """
    total = len(answers)
    for entry in overrides:
        index = entry["index"]
        if not 1 <= index <= total:
            raise ConsoleError(
                f"answers 的 index {index} 超出范围（本次共 {total} 题）",
                kind="bad_request",
                status=400,
            )
        answer = answers[index - 1]
        if "choices" in entry:
            limit = len(answer.question.options)
            bad = [choice for choice in entry["choices"] if limit and choice >= limit]
            if bad:
                raise ConsoleError(
                    f"第 {index} 题的选项下标 {bad} 超出范围（共 {limit} 个选项）",
                    kind="bad_request",
                    status=400,
                )
            answer.choices = list(entry["choices"])
        if "text" in entry:
            answer.text = entry["text"].strip()
        answer.source = AnswerSource.MANUAL
        answer.confidence = 0.0 if answer.is_empty() else 1.0


#: 复核过的计划能复用多久。太短会把「看了十分钟才点提交」判成过期，
#: 太长又可能撞上平台改了题 —— 30 分钟够人慢慢核对 50 道题。
SUBMIT_PLAN_TTL_SECONDS = 1800
#: 比对计划与当前试卷时的题干前缀长度（防串题，不需要整段比对）。
_PLAN_STEM_KEY = 60


def _plan_stem_key(stem: Any) -> str:
    return _text_or_empty(stem)[:_PLAN_STEM_KEY]


def _answer_rows_from_plan(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把缓存的答案单压成「可重建 Answer」的最小结构。"""
    rows: list[dict[str, Any]] = []
    for entry in entries:
        rows.append(
            {
                "index": entry.get("index"),
                "choices": list(entry.get("choices") or []),
                "text": str(entry.get("text") or ""),
                "source": str(entry.get("source") or "unknown"),
                "confidence": float(entry.get("confidence") or 0.0),
                "stem_key": _plan_stem_key(entry.get("stem")),
            }
        )
    return rows


def _submit_plan_envelope(
    plan: dict[str, Any], assignment_id: str
) -> dict[str, Any]:
    """干跑计划的展示信封：结论字段 + 逐题「打算怎么答」。

    兼容两种计划形状：通用链路（``stem`` / ``text`` / ``choices``）与原生
    链路（iTEST：``stem`` / ``answer`` / ``reason``）—— 逐题列表都叫
    ``answers``，所以这里只按字段名兜底，不认平台。
    """
    items = [
        item
        for item in (plan.get("answers") or plan.get("questions") or [])
        if isinstance(item, dict)
    ]
    threshold = plan.get("threshold")
    rows: list[dict[str, Any]] = []
    humans = 0
    for index, item in enumerate(items, start=1):
        confidence = item.get("confidence")
        needs_human = item.get("needs_human") is True
        too_low = (
            isinstance(threshold, (int, float))
            and not isinstance(threshold, bool)
            and isinstance(confidence, (int, float))
            and not isinstance(confidence, bool)
            and confidence < threshold
        )
        if needs_human:
            humans += 1
        mark = _text_or_empty(item.get("reason"))
        if not mark:
            mark = "需人工确认" if needs_human else ("低于阈值" if too_low else "—")
        rows.append(
            {
                "index": item.get("index") or item.get("no") or index,
                "kind": _text_or_empty(item.get("kind")) or "—",
                "stem": _short_text(
                    item.get("stem") or item.get("question") or item.get("title")
                ),
                "answer": _planned_answer(item),
                "confidence": _confidence_text(confidence),
                "source": _text_or_empty(item.get("source")) or "—",
                "mark": mark,
            }
        )

    count = plan.get("question_count")
    answered = plan.get("answered")
    fields: list[dict[str, Any]] = [
        {"label": "任务号", "value": assignment_id},
        {"label": "题目数", "value": count if count is not None else len(items)},
        {"label": "已答", "value": answered if answered is not None else "—"},
        {"label": "需人工", "value": humans},
        {"label": "最低置信度", "value": _confidence_text(plan.get("min_confidence"))},
        {"label": "阈值 min_confidence", "value": _confidence_text(threshold)},
    ]
    if plan.get("can_submit") is not None:
        fields.append(
            {
                "label": "可交卷",
                "value": "是" if plan.get("can_submit") else "否（还有题没答案）",
            }
        )
    missing = plan.get("missing")
    if isinstance(missing, (list, tuple)) and missing:
        fields.append({"label": "缺答案", "value": f"{len(missing)} 题"})

    if rows:
        section: dict[str, Any] = {
            "label": f"逐题计划（{len(rows)} 题）",
            "kind": "table",
            "columns": [
                column("index", "#"),
                column("kind", "题型"),
                column("stem", "题干"),
                column("answer", "计划答案"),
                column("confidence", "置信度", mono=True),
                column("source", "来源"),
                column("mark", "标记"),
            ],
            "rows": rows,
        }
    else:
        section = {
            "label": "逐题计划",
            "kind": "text",
            "text": "这份计划没有逐题内容（后端只返回了结论字段）。",
        }
    return {
        "kind": "detail",
        "action": "submit",
        "label": "干跑",
        "fields": fields,
        "sections": [section],
    }


def _submit_result_envelope(
    result: dict[str, Any], assignment_id: str
) -> dict[str, Any]:
    """提交结果的展示信封。

    三个链路的结果形状不一样：原生链路（iTEST）给交卷步骤与页面回显、U校园给
    ``server_finish`` 与回读、通用链路给 ``ok``/``message``。信封统一收口，
    免得没有 ``message`` 的平台又掉回「这个动作没有返回结构化内容」。
    """
    submitted = bool(result.get("submitted"))
    accepted = result.get("ok")
    fields: list[dict[str, Any]] = [
        {"label": "任务号", "value": assignment_id},
        {"label": "已交卷", "value": "是" if submitted else "否"},
    ]
    if accepted is not None:
        fields.append({"label": "平台受理", "value": "是" if accepted else "否"})
    finish = result.get("server_finish")
    fields.append(
        {
            "label": "平台回读 finish",
            "value": "—" if finish is None else ("是" if finish else "否"),
        }
    )
    if result.get("score") is not None:
        fields.append({"label": "得分", "value": result.get("score")})
    screenshot = result.get("screenshot")
    if screenshot:
        fields.append({"label": "交卷截图", "value": str(screenshot)})

    sections: list[dict[str, Any]] = []
    message = _text_or_empty(result.get("message"))
    if message:
        sections.append({"label": "平台回执", "kind": "text", "text": message})
    page_text = _text_or_empty(result.get("page_text"))
    if page_text:
        sections.append({"label": "交卷页面回显", "kind": "text", "text": page_text})
    steps = result.get("steps") or []
    step_rows: list[dict[str, Any]] = []
    for step in steps:
        if isinstance(step, dict):
            step_rows.append(
                {
                    "name": _text_or_empty(step.get("name")) or "—",
                    "ok": "是" if step.get("ok") else "否",
                    "detail": _text_or_empty(step.get("detail")) or "—",
                }
            )
        else:
            step_rows.append({"name": _short_text(step), "ok": "—", "detail": "—"})
    if step_rows:
        sections.append(
            {
                "label": f"交卷步骤（{len(step_rows)} 步）",
                "kind": "table",
                "columns": [
                    column("name", "步骤"),
                    column("ok", "成功"),
                    column("detail", "细节"),
                ],
                "rows": step_rows,
            }
        )
    # 标签只用来说明「到底交没交」—— 这是用户最容易被误导的一处。
    label = "已交卷" if submitted and accepted is not False else "未交卷"
    return {
        "kind": "detail",
        "action": "submit",
        "label": label,
        "fields": fields,
        "sections": sections,
    }


class ConsoleService:
    """控制台的全部数据与动作。线程安全（Web 服务是多线程的）。"""

    def __init__(
        self, *, root: str | Path = ".", settings: Settings | None = None,
        environ: dict[str, str] | None = None,
    ) -> None:
        self.root = Path(root)
        self._settings = settings  # 懒加载；每次跑批都会重新读配置
        #: 显式注入的环境变量（测试用）。``None`` 表示每次从 .env + os.environ 现算。
        self._environ: dict[str, str] | None = dict(environ) if environ is not None else None
        self._lock = threading.RLock()
        self._jobs: list[dict[str, Any]] = []
        self._jobs_by_id: dict[str, dict[str, Any]] = {}
        self._events: list[dict[str, Any]] = []
        #: 按平台分开的执行日志（终端式面板用）。每个平台独立一份，互不串味。
        self._platform_logs: dict[str, list[dict[str, Any]]] = {}
        self._seq = 0
        #: 多账号并发任务锁表：slot_key（平台+账号）→ job_id；不同账号/不同平台可并行跑
        self._active_jobs_by_key: dict[str, str] = {}
        self._job_slot_key: dict[str, str] = {}
        #: 用户点了「停止」的任务 id（后台线程每个循环点检查一次）
        self._cancel_requested: set[str] = set()
        #: 学习通任务的前台画面：job_id → {page, loop, frame, at}
        self._chaoxing_live: dict[str, dict[str, Any]] = {}
        #: 等人工过滑块/人脸时的事件：job_id → threading.Event
        self._human_events: dict[str, threading.Event] = {}
        #: 前台截图失败计数（只用来限日志，不影响任务）
        self._live_errors: dict[str, int] = {}
        #: 前台截图任务（持有引用）
        self._live_tasks: dict[str, Any] = {}
        #: 复核过的提交计划：``owner|platform|assignment`` → 那次干跑算出的答案单。
        #: 为什么要缓存：干跑和真提交是两次独立请求，中间隔着人看计划的时间。
        #: 每次都重跑答题链的话，模型可能给出**另一套**答案 —— 人确认过的东西
        #: 就作废了，而且低置信度题的集合还可能变，门槛会莫名其妙地又亮一次。
        self._submit_plans: dict[str, dict[str, Any]] = {}
        #: 滑块自动登录会话（unipus / itest）
        self._auto_logins: dict[str, dict[str, Any]] = {}
        #: 定时跑批器（``tasks/schedule.py``）。只有 web 进程里才会启动，
        #: 其它入口（CLI/测试）保持为 None，``schedule_status`` 也能照常读配置。
        self._schedule_runner: Any = None
        #: 作业/课程智能提醒轮询器与飞书远程控制器（``tasks/monitor.py``）
        self._monitor: Any = None
        #: 东软教务系统（teach.neusoft.edu.cn）企业微信扫码会话管理器
        self._neusoft_jw_qr: Any = None
        #: 东软选课系统（xk.neusoft.edu.cn）会话与抢课/监控任务管理器
        self._neusoft_xk: Any = None
        # 动作与适配器注册表都是进程级的，重复登记会覆盖，这里调用是幂等的。
        # 必须显式调用：程序化使用 ConsoleService 时不会经过 CLI 的 main()，
        # 否则会出现「平台数 0」这种看起来像坏了的结果。
        load_builtin_adapters()
        load_builtin_actions()

        # 热插拔模块管理器 + 独立后台任务监督器（Phase 1 底座）
        self._hotplug_cfg: HotplugConfig = load_hotplug_config(self.root, self._environ)
        db_path = self._db_path()
        runtime_dir = (
            self.root / "data" / "runtime"
            if str(db_path) == ":memory:"
            else db_path.parent / "runtime"
        )
        self.job_supervisor = JobSupervisor(
            db_path,
            runtime_dir,
            worker_mode=self._hotplug_cfg.worker_mode,
            max_concurrent=MAX_CONCURRENT_JOBS,
            on_job_finished=self._on_worker_job_finished,
        )
        self.job_supervisor.reattach()
        self.module_manager = ModuleManager(
            root=self.root,
            static_dir=Path(__file__).resolve().parent / "static" / "v3",
            active_job_counter=self._active_module_jobs,
        )
        self.module_manager.discover_builtin()
        self.module_manager.load_all(disabled=self._hotplug_cfg.disabled_modules)
        self.file_watcher = FileWatcher(
            self.module_manager,
            interval=self._hotplug_cfg.watch_interval,
            debounce=self._hotplug_cfg.watch_debounce,
        )

    # -- 配置与存储 -------------------------------------------------------

    @property
    def settings(self) -> Settings:
        if self._settings is None:
            self._settings = load_settings(root=self.root, environ=self.environ)
        return self._settings

    @property
    def environ(self) -> dict[str, str]:
        """本次运行认的环境变量（``.env`` + 真实环境变量）。

        凭据与平台扫描都要走这一份，不能各自去读 ``os.environ`` ——
        否则 ``.env`` 里配的凭据在控制台上会显示成「未配置」。

        **每次现算**（除非构造时显式注入过）：用户改了 ``.env`` 之后刷新页面
        就该生效，不该要求重启服务。解析一个几百字节的文件，开销可以忽略。
        """
        if self._environ is not None:
            return self._environ
        return resolve_environ(self.root)

    def _db_path(self) -> Path:
        return self.settings.db_path

    def _check_platform(self, platform: str | None) -> str | None:
        """校验 ``?platform=`` 参数，返回规范化后的作用域。

        ``None`` / 空串 = 全部平台。传了没注册的名字**必须报错**，不能静默
        当成空结果 —— 否则用户会以为「这个平台没数据」。
        """
        if platform is None or not str(platform).strip():
            return None
        name = str(platform).strip()
        if name not in adapters:
            known = ", ".join(adapters.names()) or "<未注册任何适配器>"
            raise ConsoleError(
                f"未注册的平台: {name!r}；已注册: {known}",
                kind="unknown_platform", status=404,
            )
        return name

    def _read(self, fn: Any) -> Any:
        """开一个只读用的连接跑 ``fn``，用完即关。

        sqlite 连接不能跨线程共享，而 Web 服务是多线程的 —— 每次调用开一个
        最省心，本地文件开销可以忽略。
        """

        class _Both:
            """同时持有题库与留痕，共用一个数据库文件。"""

            def __init__(self, path: Path) -> None:
                self.bank = QuestionBank(path)
                try:
                    self.store = ProgressStore(path)
                except Exception:
                    self.bank.close()
                    raise

            def close(self) -> None:
                self.bank.close()
                self.store.close()

        handle = _Both(self._db_path())
        try:
            return fn(handle)
        finally:
            handle.close()

    # -- 大模型状态 -------------------------------------------------------

    #: 大模型字段 → 环境变量名（控制台覆盖值与 .env 走同一套键）
    LLM_FIELDS: dict[str, str] = {
        "base_url": "KEDAIBIAO_LLM_BASE_URL",
        "api_key": "KEDAIBIAO_LLM_API_KEY",
        "model": "KEDAIBIAO_LLM_MODEL",
        "timeout": "KEDAIBIAO_LLM_TIMEOUT",
        "temperature": "KEDAIBIAO_LLM_TEMPERATURE",
        "user_agent": "KEDAIBIAO_LLM_USER_AGENT",
        # 读图（OCR）单独一套：模型与网关/密钥都可以和主模型不同
        "ocr_model": "KEDAIBIAO_LLM_OCR_MODEL",
        "ocr_base_url": "KEDAIBIAO_LLM_OCR_BASE_URL",
        "ocr_api_key": "KEDAIBIAO_LLM_OCR_API_KEY",
        # 低置信度升级：低于阈值改问第二个模型
        "escalate_threshold": "KEDAIBIAO_LLM_ESCALATE_THRESHOLD",
        "fallback_model": "KEDAIBIAO_LLM_FALLBACK_MODEL",
        "fallback_base_url": "KEDAIBIAO_LLM_FALLBACK_BASE_URL",
        "fallback_api_key": "KEDAIBIAO_LLM_FALLBACK_API_KEY",
    }

    def _llm_overrides(self) -> dict[str, str]:
        """控制台里保存的大模型覆盖值（键形如 ``llm.model``）。"""
        try:
            return OverrideStore(self._db_path()).all("llm.")
        except Exception:  # noqa: BLE001 - 读不到就当没覆盖
            log.debug("读取大模型覆盖配置失败", exc_info=True)
            return {}

    def _llm_environ(self) -> dict[str, str]:
        """把控制台覆盖值叠到环境变量上，得到**本次实际生效**的那一份。"""
        merged = dict(self.environ)
        for name, env_name in self.LLM_FIELDS.items():
            value = self._llm_overrides().get(f"llm.{name}")
            if value is not None and value != "":
                merged[env_name] = value
        return merged

    def llm_status(self) -> dict[str, Any]:
        """大模型答题的配置状态。**绝不返回 api_key 的值**，只说有没有设。"""
        cfg = LLMConfig.from_env(self._llm_environ())
        overrides = self._llm_overrides()
        from_console = sorted(k.split(".", 1)[1] for k in overrides if k.startswith("llm."))
        return {
            "enabled": cfg.enabled,
            "configured": cfg.enabled,
            "provider": "openai-compatible",
            "model": cfg.model,
            "api_base": cfg.base_url,
            # 只报告「有没有设」，不返回内容
            "api_key_set": bool(cfg.api_key),
            "timeout": cfg.timeout,
            "temperature": cfg.temperature,
            # 读图（OCR）配置：模型名可公开，密钥只说有没有设
            "ocr_model": cfg.vision_model,
            "ocr_api_base": cfg.vision_base_url or cfg.base_url,
            "ocr_api_key_set": bool(cfg.vision_api_key or cfg.api_key),
            # 低置信度升级
            "escalate_threshold": cfg.escalate_threshold,
            "escalate_enabled": cfg.escalate_enabled,
            "fallback_model": cfg.fallback_model,
            "fallback_api_base": cfg.fallback_base_url or cfg.base_url,
            "fallback_api_key_set": bool(cfg.fallback_api_key or cfg.api_key),
            # 控制台可改：这些字段被界面覆盖了（其余取 .env）
            "editable": True,
            "override_fields": from_console,
            "source": "console" if from_console else ("env" if cfg.enabled else "none"),
            "configured_via": (
                "控制台「大模型」面板" if from_console
                else ("环境变量 KEDAIBIAO_LLM_*" if cfg.enabled else "")
            ),
        }

    def update_llm_config(self, viewer: Viewer | None, payload: dict[str, Any]) -> dict[str, Any]:
        """保存控制台里改的大模型配置。只有超管能改。

        只写 ``app_settings``，**不回写 .env**；字段留空 = 删掉覆盖项、回落到 .env。
        ``api_key`` 只进不出：界面永远拿不到明文，只看到「已设置 / 未设置」。
        """
        if not (viewer and viewer.is_superadmin):
            raise ConsoleError("只有超级管理员能改大模型配置", kind="forbidden", status=403)
        if not isinstance(payload, dict):
            raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)

        store = OverrideStore(self._db_path())
        updates: dict[str, str] = {}
        removals: list[str] = []

        base_url = str(payload.get("base_url") or "").strip()
        if "base_url" in payload:
            if base_url and not re.match(r"^https?://", base_url):
                raise ConsoleError(
                    "接口地址必须 http:// 或 https:// 开头",
                    kind="bad_request", status=400,
                )
            if base_url:
                updates["llm.base_url"] = base_url.rstrip("/")
            else:
                removals.append("llm.base_url")

        model = str(payload.get("model") or "").strip()
        if "model" in payload:
            if model:
                updates["llm.model"] = model
            else:
                removals.append("llm.model")

        if "api_key" in payload:
            key = str(payload.get("api_key") or "").strip()
            if key:
                updates["llm.api_key"] = key
        if payload.get("clear_api_key"):
            removals.append("llm.api_key")

        for name in ("ocr_model", "fallback_model"):
            if name in payload:
                value = str(payload.get(name) or "").strip()
                if value:
                    updates[f"llm.{name}"] = value
                else:
                    removals.append(f"llm.{name}")

        for name in ("ocr_base_url", "fallback_base_url"):
            if name not in payload:
                continue
            value = str(payload.get(name) or "").strip()
            if value and not re.match(r"^https?://", value):
                raise ConsoleError(
                    f"{name} 必须 http:// 或 https:// 开头", kind="bad_request", status=400
                )
            if value:
                updates[f"llm.{name}"] = value.rstrip("/")
            else:
                removals.append(f"llm.{name}")

        for name in ("ocr_api_key", "fallback_api_key"):
            if name not in payload:
                continue
            value = str(payload.get(name) or "").strip()
            if value:
                updates[f"llm.{name}"] = value
        for flag, name in (
            ("clear_ocr_api_key", "ocr_api_key"),
            ("clear_fallback_api_key", "fallback_api_key"),
        ):
            if payload.get(flag):
                removals.append(f"llm.{name}")

        # 阈值：0 = 关闭升级；上限 1（置信度本身就在 0~1）
        if "escalate_threshold" in payload:
            raw = payload.get("escalate_threshold")
            try:
                threshold = float(raw)
            except (TypeError, ValueError):
                raise ConsoleError(
                    "escalate_threshold 必须是数字", kind="bad_request", status=400
                ) from None
            if not (0.0 <= threshold <= 1.0):
                raise ConsoleError(
                    "escalate_threshold 要在 0~1 之间（0 = 关闭升级）",
                    kind="bad_request", status=400,
                )
            if threshold <= 0:
                removals.append("llm.escalate_threshold")
            else:
                updates["llm.escalate_threshold"] = f"{threshold:g}"

        for name, low, high in (("timeout", 1.0, 600.0), ("temperature", 0.0, 2.0)):
            if name not in payload:
                continue
            raw = payload.get(name)
            try:
                value = float(raw)
            except (TypeError, ValueError):
                raise ConsoleError(f"{name} 必须是数字", kind="bad_request", status=400) from None
            if not (low <= value <= high):
                raise ConsoleError(
                    f"{name} 要在 {low:g}~{high:g} 之间", kind="bad_request", status=400
                )
            updates[f"llm.{name}"] = f"{value:g}"

        if "user_agent" in payload:
            ua = str(payload.get("user_agent") or "").strip()
            if ua:
                updates["llm.user_agent"] = ua
            else:
                removals.append("llm.user_agent")

        try:
            store.put_many(updates)
            store.delete([k for k in removals if k not in updates])
        except Exception as exc:  # noqa: BLE001
            raise ConsoleError(f"保存失败：{exc}", kind="internal", status=500) from exc
        return self.llm_status()

    def test_llm_connection(self, viewer: Viewer | None) -> dict[str, Any]:
        """用当前生效的配置真发一次最小请求，验证 key / 地址 / 模型是否可用。"""
        from kedaibiao.tasks.llm import LLMAnswerer, LLMError

        cfg = LLMConfig.from_env(self._llm_environ())
        if not cfg.enabled:
            raise ConsoleError(
                "大模型还没配好：至少要填接口地址和模型名", kind="bad_request", status=400
            )
        llm = LLMAnswerer(cfg)
        started = time.monotonic()
        try:
            reply = asyncio.run(llm.complete(
                "你是连通性测试助手。", "只回复两个字母：OK", max_tokens=64
            ))
        except LLMError as exc:
            raise ConsoleError(f"调用失败：{exc}", kind="platform_error", status=502) from exc
        except Exception as exc:  # noqa: BLE001
            raise ConsoleError(f"调用失败：{type(exc).__name__}: {exc}",
                               kind="platform_error", status=502) from exc
        return {
            "ok": True,
            "model": cfg.model,
            "api_base": cfg.base_url,
            "reply": (reply or "").strip()[:200],
            "latency_ms": int((time.monotonic() - started) * 1000),
        }

    # -- 只读接口 ---------------------------------------------------------

    def _collect_job_stats(
        self,
        scope: str | None = None,
        owner: int | None = None,
    ) -> tuple[dict[str, int], dict[str, dict[str, int]]]:
        """汇总控制台后台任务统计（SQLite jobs 表 + 进程内非 pipeline 内存任务）。

        排除 ``pipeline.run``（老跑批已在 ``runs`` 表逐作业落库），避免与 ``runs`` 双重计数；
        把 ``done`` 与 ``succeeded`` 统一归入 ``succeeded``，``cancelled``/``stopped`` 归入 ``cancelled``。
        """
        def _empty_bucket() -> dict[str, int]:
            return {
                "total": 0, "succeeded": 0, "failed": 0, "cancelled": 0, "running": 0,
            }

        def _norm_status(raw: Any) -> str:
            s = str(raw or "").strip().lower()
            if s in ("succeeded", "done", "ok"):
                return "succeeded"
            if s in ("failed", "error"):
                return "failed"
            if s in ("cancelled", "canceled", "stopped"):
                return "cancelled"
            if s in ("running", "pending"):
                return "running"
            return "failed"

        rows: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        with self._lock:
            mem_jobs = list(self._jobs)
        for j in mem_jobs:
            jid = str(j.get("job_id") or "")
            jtype = str(j.get("job_type") or "")
            jkind = str(j.get("kind") or "")
            # start_run 产生的传统跑批任务没有 kind（或 job_type == pipeline.run），已在 runs 表计数
            if jtype == "pipeline.run" or (not jtype and not jkind):
                continue
            plat = str(j.get("platform") or "")
            if scope and plat != scope:
                continue
            if owner is not None and j.get("owner_id") != owner:
                continue
            if jid:
                seen_ids.add(jid)
            rows.append({
                "job_id": jid,
                "platform": plat,
                "status": j.get("status"),
            })

        try:
            db_rows = self.job_supervisor.job_stats_rows(
                platform=scope, owner_id=owner, exclude_pipeline=True
            )
        except Exception:  # noqa: BLE001
            db_rows = []
        for r in db_rows:
            jid = str(r.get("job_id") or "")
            if jid and jid in seen_ids:
                continue
            if jid:
                seen_ids.add(jid)
            rows.append(r)

        overall = _empty_bucket()
        by_platform: dict[str, dict[str, int]] = {}
        for r in rows:
            plat = str(r.get("platform") or "")
            st = _norm_status(r.get("status"))
            overall["total"] += 1
            overall[st] += 1
            if plat:
                b = by_platform.setdefault(plat, _empty_bucket())
                b["total"] += 1
                b[st] += 1
        return overall, by_platform

    def overview(
        self, platform: str | None = None, *, owner_id: int | None = None,
        viewer: Viewer | None = None,
    ) -> dict[str, Any]:
        scope = self._check_platform(platform)
        owner = (viewer or Viewer()).owner_filter(owner_id)
        settings = self.settings
        db = self._db_path()
        exists = db.is_file()

        bank_stats: dict[str, Any] = {
            "total": 0, "graded": 0, "correct": 0, "accuracy": None,
            "ungraded": 0, "by_source": {}, "by_platform": {},
        }
        run_counts: dict[str, int] = {
            "total": 0, "succeeded": 0, "failed": 0, "skipped": 0, "running": 0,
        }
        sub_counts: dict[str, int] = {"total": 0, "ok": 0, "failed": 0}

        if exists:
            def collect(handle: Any) -> tuple[dict[str, Any], dict[str, int], dict[str, int]]:
                return (
                    handle.bank.stats(scope, owner_id=owner),
                    handle.store.status_counts(platform=scope, owner_id=owner),
                    handle.store.submission_counts(platform=scope, owner_id=owner),
                )

            bank_stats, run_counts, sub_counts = self._read(collect)
            for key in ("total", "succeeded", "failed", "skipped", "running"):
                run_counts.setdefault(key, 0)

        job_counts, _ = self._collect_job_stats(scope=scope, owner=owner)
        activity = {
            "total": run_counts["total"] + job_counts["total"],
            "succeeded": run_counts["succeeded"] + job_counts["succeeded"],
            "failed": run_counts["failed"] + job_counts["failed"],
            "skipped": run_counts["skipped"],
            "cancelled": job_counts["cancelled"],
            "running": run_counts["running"] + job_counts["running"],
            "runs_total": run_counts["total"],
            "jobs_total": job_counts["total"],
            "submissions": sub_counts["total"],
            "submit_ok": sub_counts["ok"],
        }

        bound = self._with_accounts(
            lambda st: {a.platform for a in st.list_for(owner)}
        )
        credentialed = [name for name in adapters.names() if name in bound]

        return {
            "version": __version__,
            "python": ".".join(str(p) for p in __import__("sys").version_info[:3]),
            "repo_root": str(self.root.resolve()),
            "platform": scope,
            "env": settings.env,
            "dry_run": settings.dry_run,
            "headless": settings.headless,
            "max_concurrency": settings.max_concurrency,
            "min_confidence": settings.min_confidence,
            "db_path": str(db),
            "db_exists": exists,
            "platform_count": len(adapters.names()),
            "credentialed_platforms": credentialed,
            "optional_deps": {name: find_spec(name) is not None for name in OPTIONAL_DEPS},
            "llm": self.llm_status(),
            "bank": bank_stats,
            "runs": run_counts,
            "jobs": job_counts,
            "submissions": sub_counts,
            "activity": activity,
        }

    def platforms(self) -> dict[str, Any]:
        bound = self._with_accounts(lambda st: {a.platform for a in st.list_for()})
        items = []
        for name in adapters.names():
            cls = adapters.get(name)
            caps = getattr(cls, "capabilities", None)
            items.append({
                "name": name,
                "display_name": getattr(cls, "display_name", "") or name,
                "capabilities": _jsonable(caps) if caps is not None else {},
                # 有没有原生批量提交链路（batch-submit 只对有它的平台开放）。
                # 前端据此隐藏「一键全部提交」，避免点了必然 501。
                "native_submit_flow": bool(getattr(cls, "native_submit_flow", False)),
                "has_credentials": name in bound,
            })
        return {"platforms": items}

    def runs(
        self, limit: int = 50, platform: str | None = None, *,
        owner_id: int | None = None, viewer: Viewer | None = None,
    ) -> dict[str, Any]:
        scope = self._check_platform(platform)
        owner = (viewer or Viewer()).owner_filter(owner_id)
        if not self._db_path().is_file():
            return {"platform": scope, "runs": []}
        rows = self._read(
            lambda h: h.store.recent_runs(_clamp(limit, 1, 500), platform=scope, owner_id=owner)
        )
        return {"platform": scope, "runs": [_jsonable(r) for r in rows]}

    def submissions(
        self, limit: int = 50, platform: str | None = None, *,
        owner_id: int | None = None, viewer: Viewer | None = None,
    ) -> dict[str, Any]:
        scope = self._check_platform(platform)
        owner = (viewer or Viewer()).owner_filter(owner_id)
        if not self._db_path().is_file():
            return {"platform": scope, "submissions": []}
        rows = self._read(
            lambda h: h.store.recent_submissions(_clamp(limit, 1, 500), platform=scope, owner_id=owner)
        )
        return {"platform": scope, "submissions": [_jsonable(r) for r in rows]}

    def bank(
        self, platform: str | None = None, *, owner_id: int | None = None,
        viewer: Viewer | None = None,
    ) -> dict[str, Any]:
        scope = self._check_platform(platform)
        owner = (viewer or Viewer()).owner_filter(owner_id)
        empty: dict[str, Any] = {
            "total": 0, "graded": 0, "correct": 0, "accuracy": None,
            "ungraded": 0, "by_source": {}, "by_platform": {},
        }
        if not self._db_path().is_file():
            return {**empty, "platform": scope, "db_path": str(self._db_path())}
        stats = self._read(lambda h: h.bank.stats(scope, owner_id=owner))
        return {**stats, "platform": scope, "db_path": str(self._db_path())}

    def statistics(
        self, *, owner_id: int | None = None, viewer: Viewer | None = None
    ) -> dict[str, Any]:
        """跨平台对比。**刻意不接受 platform 参数** —— 它本身就是横向视图。

        归属仍然隔离：普通用户只统计自己的数据。
        同时合并 runs、submissions、控制台后台 jobs 与题库统计，与工作台 KPI 口径完全一致。
        """
        owner = (viewer or Viewer()).owner_filter(owner_id)
        registered = adapters.names()
        empty_bank: dict[str, Any] = {
            "total": 0, "graded": 0, "correct": 0, "accuracy": None,
            "ungraded": 0, "by_source": {}, "by_platform": {},
        }
        job_overall, job_by_platform = self._collect_job_stats(scope=None, owner=owner)

        if self._db_path().is_file():
            def collect(handle: Any) -> tuple[Any, Any, Any]:
                return (
                    handle.bank.stats(owner_id=owner),
                    handle.bank.platform_stats(owner_id=owner),
                    handle.store.platform_stats(owner_id=owner),
                )

            bank, question_rows, run_rows = self._read(collect)
        else:
            bank, question_rows, run_rows = empty_bank, [], []

        questions = {row["platform"]: row for row in question_rows}
        runs = {row["platform"]: row for row in run_rows}

        # 先按注册顺序铺一遍，保证「没有数据的平台」也出现在对比表里
        order = list(registered)
        for name in list(runs) + list(job_by_platform) + list(questions):
            if name and name not in order:
                order.append(name)

        platforms = []
        summary = {
            "total": 0,
            "succeeded": 0,
            "failed": 0,
            "skipped": 0,
            "cancelled": 0,
            "running": 0,
            "runs_total": 0,
            "jobs_total": 0,
            "submissions": 0,
            "submit_ok": 0,
            "questions": int(bank.get("total") or 0),
        }
        for name in order:
            row = _blank_platform_row(name)
            r = runs.get(name, {})
            j = job_by_platform.get(name, {})
            r_tot = int(r.get("total") or 0)
            r_ok = int(r.get("succeeded") or 0)
            r_fail = int(r.get("failed") or 0)
            r_skip = int(r.get("skipped") or 0)
            r_run = int(r.get("running") or 0)
            j_tot = int(j.get("total") or 0)
            j_ok = int(j.get("succeeded") or 0)
            j_fail = int(j.get("failed") or 0)
            j_can = int(j.get("cancelled") or 0)
            j_run = int(j.get("running") or 0)
            subs = int(r.get("submissions") or 0)
            sub_ok = int(r.get("submit_ok") or 0)

            row.update({
                "runs_total": r_tot,
                "runs_succeeded": r_ok,
                "runs_failed": r_fail,
                "runs_skipped": r_skip,
                "jobs_total": j_tot,
                "jobs_succeeded": j_ok,
                "jobs_failed": j_fail,
                "jobs_cancelled": j_can,
                "jobs_running": j_run,
                "total": r_tot + j_tot,
                "succeeded": r_ok + j_ok,
                "failed": r_fail + j_fail,
                "skipped": r_skip,
                "cancelled": j_can,
                "running": r_run + j_run,
                "submissions": subs,
                "submit_ok": sub_ok,
            })
            q = questions.get(name)
            if q:
                row["questions"] = q["questions"]
                row["accuracy"] = q["accuracy"]
            platforms.append(row)

            summary["total"] += row["total"]
            summary["succeeded"] += row["succeeded"]
            summary["failed"] += row["failed"]
            summary["skipped"] += row["skipped"]
            summary["cancelled"] += row["cancelled"]
            summary["running"] += row["running"]
            summary["runs_total"] += r_tot
            summary["jobs_total"] += j_tot
            summary["submissions"] += subs
            summary["submit_ok"] += sub_ok

        return {
            "bank": bank,
            "jobs": job_overall,
            "summary": summary,
            "platforms": platforms,
        }

    # -- 定时跑批 ---------------------------------------------------------

    def start_schedule(self) -> dict[str, Any]:
        """按配置启动后台跑批线程（配置未启用时什么都不做）。

        返回值给启动脚本用：``{enabled, started, jobs, tick, error}``。
        配置写错不抛 —— 控制台必须能起来，错误放进 ``error`` 让人看见。
        """
        if self.module_manager.has_module("scheduler.core"):
            try:
                api = self.module_manager.get_scheduler_api()
            except ModuleDisabledError:
                return {
                    "enabled": False,
                    "started": False,
                    "jobs": [],
                    "error": "定时跑批调度器模块当前已禁用",
                }
            ScheduleConfigError = api["ScheduleConfigError"]
            ScheduleRunner = api["ScheduleRunner"]
            execute_job = api["execute_job"]
            load_plan = api["load_plan"]
        else:
            from kedaibiao.tasks.schedule import (
                ScheduleConfigError,
                ScheduleRunner,
                execute_job,
                load_plan,
            )

        with self._lock:
            if self._schedule_runner is not None:
                return {**self._schedule_runner.status(), "started": True}
        try:
            plan = load_plan(self.root)
        except ScheduleConfigError as exc:
            self._schedule_error = str(exc)
            return {"enabled": False, "started": False, "jobs": [], "error": str(exc)}

        if not plan.enabled or not plan.jobs:
            return {
                "enabled": plan.enabled,
                "started": False,
                "tick": plan.tick,
                "jobs": [],
                "error": "",
            }

        runner = ScheduleRunner(plan, lambda job: execute_job(self.root, job))
        runner.start()
        with self._lock:
            self._schedule_runner = runner
        return {**runner.status(), "started": True, "error": ""}

    def stop_schedule(self) -> None:
        with self._lock:
            runner = self._schedule_runner
            self._schedule_runner = None
        if runner is not None:
            runner.stop()

    # -- 智能提醒轮询与飞书远程控制 ---------------------------------------

    def _get_monitor(self) -> Any:
        from kedaibiao.tasks.monitor import SmartMonitor

        with self._lock:
            if self._monitor is None:
                self._monitor = SmartMonitor(self, self._db_path())
            return self._monitor

    def start_monitor(self) -> dict[str, Any]:
        mon = self._get_monitor()
        mon.start()
        return mon.status()

    def stop_monitor(self) -> None:
        with self._lock:
            mon = self._monitor
        if mon is not None:
            mon.stop()

    def monitor_status(self, viewer: Viewer | None = None) -> dict[str, Any]:
        return self._get_monitor().status()

    def save_monitor_config(
        self, payload: dict[str, Any], *, viewer: Viewer | None = None
    ) -> dict[str, Any]:
        if viewer is not None and viewer.authenticated and not viewer.is_superadmin:
            raise ConsoleError(
                "仅超级管理员可修改智能提醒与飞书配置", kind="forbidden", status=403
            )
        return self._get_monitor().save_config(payload)

    def run_monitor_scan(
        self, payload: dict[str, Any] | None = None, *, viewer: Viewer | None = None
    ) -> dict[str, Any]:
        body = payload or {}
        return self._get_monitor().scan_once(
            force_notify=bool(body.get("force_notify", False)),
            trigger="manual",
        )

    def test_feishu_monitor(self, *, viewer: Viewer | None = None) -> dict[str, Any]:
        res = self._get_monitor().test_feishu()
        if not res.get("ok"):
            raise ConsoleError(
                str(res.get("error") or "飞书测试消息发送失败"),
                kind="upstream_error",
                status=502,
            )
        return res

    def list_feishu_chats(self, *, viewer: Viewer | None = None) -> dict[str, Any]:
        try:
            chats = self._get_monitor().list_feishu_chats()
        except Exception as exc:  # noqa: BLE001
            raise ConsoleError(str(exc), kind="upstream_error", status=502) from exc
        return {"chats": chats}

    def autodiscover_feishu(
        self, payload: dict[str, Any], *, viewer: Viewer | None = None
    ) -> dict[str, Any]:
        if viewer is not None and viewer.authenticated and not viewer.is_superadmin:
            raise ConsoleError("仅超级管理员可修改智能提醒与飞书配置", kind="forbidden", status=403)
        try:
            return self._get_monitor().autodiscover_feishu(payload)
        except Exception as exc:  # noqa: BLE001
            raise ConsoleError(str(exc), kind="upstream_error", status=400) from exc

    def run_monitor_command(
        self, payload: dict[str, Any], *, viewer: Viewer | None = None
    ) -> dict[str, Any]:
        text = str(payload.get("command") or payload.get("text") or "").strip()
        if not text:
            raise ConsoleError("请输入指令内容", kind="bad_request", status=400)
        return self._get_monitor().execute_command_text(
            text,
            sender_id=(viewer.username if viewer and viewer.username else "console"),
            push_feishu=bool(payload.get("push_feishu", False)),
        )

    def handle_feishu_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._get_monitor().handle_feishu_event(payload)

    def handle_feishu_card(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._get_monitor().handle_feishu_card_action(payload)

    # -- 东软教务系统（teach.neusoft.edu.cn：成绩 / 绩点 / 课表 / 考试） --

    def _neusoft_jw_cookie_file(self, viewer: Viewer | None) -> Path:
        settings = load_settings(root=self.root, environ=self.environ)
        owner_id = viewer.user_id if (viewer and viewer.authenticated) else 0
        return Path(settings.session_dir) / f"neusoft_jw_{owner_id}.cookies.json"

    def _neusoft_jw_qr_mgr(self) -> Any:
        from kedaibiao.platforms.neusoft.jw import WeComQRManager

        with self._lock:
            if self._neusoft_jw_qr is None:
                self._neusoft_jw_qr = WeComQRManager()
            return self._neusoft_jw_qr

    def neusoft_jw_overview(
        self, *, viewer: Viewer | None = None, term_code: str = ""
    ) -> dict[str, Any]:
        from kedaibiao.net.http import HttpClient
        from kedaibiao.platforms.neusoft.jw import (
            NeusoftJwClient,
            NeusoftJwError,
            NeusoftJwNotLoggedIn,
        )

        cookie_file = self._neusoft_jw_cookie_file(viewer)
        if not cookie_file.is_file():
            return {"logged_in": False}
        client = NeusoftJwClient(HttpClient(), cookie_file=cookie_file)
        try:
            return asyncio.run(client.fetch_overview(term_code=term_code))
        except NeusoftJwNotLoggedIn:
            return {"logged_in": False, "expired": True}
        except NeusoftJwError as exc:
            raise ConsoleError(str(exc), kind="upstream_error", status=502) from exc

    def neusoft_jw_login(
        self, payload: dict[str, Any], *, viewer: Viewer | None = None
    ) -> dict[str, Any]:
        from kedaibiao.net.http import HttpClient
        from kedaibiao.platforms.neusoft.jw import NeusoftJwClient, NeusoftJwError

        username = str(payload.get("username") or "").strip()
        password = str(payload.get("password") or "")
        verify_code = str(payload.get("verify_code") or "").strip()
        if not username or not password:
            raise ConsoleError("学号和密码不能为空", kind="bad_request", status=400)
        cookie_file = self._neusoft_jw_cookie_file(viewer)
        client = NeusoftJwClient(HttpClient(), cookie_file=cookie_file)
        try:
            res = asyncio.run(
                client.login_password(username, password, verify_code=verify_code)
            )
        except NeusoftJwError as exc:
            raise ConsoleError(str(exc), kind="upstream_error", status=502) from exc
        if not res.get("ok"):
            return res
        # 登录成功后顺手拉取首屏概览，免去前端再多等一轮
        try:
            overview = asyncio.run(client.fetch_overview())
        except Exception:  # noqa: BLE001
            overview = {"logged_in": True, "profile": res.get("profile")}
        return {"ok": True, "profile": res.get("profile"), "overview": overview}

    def neusoft_jw_qr_start(self, *, viewer: Viewer | None = None) -> dict[str, Any]:
        from kedaibiao.platforms.neusoft.jw import NeusoftJwError

        owner_id = viewer.user_id if (viewer and viewer.authenticated) else 0
        cookie_file = self._neusoft_jw_cookie_file(viewer)
        try:
            return self._neusoft_jw_qr_mgr().start(
                owner_id=owner_id, cookie_file=cookie_file
            )
        except NeusoftJwError as exc:
            raise ConsoleError(str(exc), kind="upstream_error", status=502) from exc

    def neusoft_jw_qr_status(self, sid: str) -> dict[str, Any]:
        snap = self._neusoft_jw_qr_mgr().get(sid)
        if snap is None:
            raise ConsoleError("扫码会话不存在或已过期", kind="not_found", status=404)
        return snap

    def neusoft_jw_qr_cancel(self, sid: str) -> dict[str, Any]:
        return {"ok": self._neusoft_jw_qr_mgr().cancel(sid)}

    def neusoft_jw_logout(self, *, viewer: Viewer | None = None) -> dict[str, Any]:
        cookie_file = self._neusoft_jw_cookie_file(viewer)
        if cookie_file.is_file():
            cookie_file.unlink(missing_ok=True)
        return {"ok": True}

    # -- 东软选课助手（xk.neusoft.edu.cn：人工验证码登录 / 余量监控 / 抢课 / 换课） --

    def _neusoft_xk_mgr(self) -> Any:
        from kedaibiao.notify.feishu import build_result_card
        from kedaibiao.platforms.neusoft.xk import NeusoftXkSessionManager

        def _notify_feishu(title: str, body: str, template: str) -> None:
            try:
                mon = self._get_monitor()
                cfg = mon.config()
                if cfg.feishu.has_any_sender:
                    card = build_result_card(
                        title,
                        body,
                        template=template,
                        console_base_url=cfg.feishu.console_base_url,
                    )
                    mon.feishu_client(cfg).send_card(card)
            except Exception as exc:  # noqa: BLE001
                log.warning("东软选课飞书通知发送失败: %s", exc)

        with self._lock:
            if self._neusoft_xk is None:
                settings = load_settings(root=self.root, environ=self.environ)
                self._neusoft_xk = NeusoftXkSessionManager(
                    Path(settings.session_dir),
                    on_notify=_notify_feishu,
                )
            return self._neusoft_xk

    def _xk_owner(self, viewer: Viewer | None) -> int:
        return viewer.user_id if (viewer and viewer.authenticated) else 0

    def neusoft_xk_status(self, *, viewer: Viewer | None = None) -> dict[str, Any]:
        return self._neusoft_xk_mgr().status(self._xk_owner(viewer))

    def neusoft_xk_captcha(self) -> dict[str, Any]:
        from kedaibiao.platforms.neusoft.xk import NeusoftXkError

        try:
            return self._neusoft_xk_mgr().fetch_captcha()
        except NeusoftXkError as exc:
            raise ConsoleError(str(exc), kind="upstream_error", status=502) from exc

    def neusoft_xk_login(
        self, payload: dict[str, Any], *, viewer: Viewer | None = None
    ) -> dict[str, Any]:
        from kedaibiao.platforms.neusoft.xk import NeusoftXkError

        try:
            return self._neusoft_xk_mgr().login(
                self._xk_owner(viewer),
                str(payload.get("username") or ""),
                str(payload.get("password") or ""),
                str(payload.get("captcha") or ""),
                str(payload.get("uuid") or ""),
            )
        except NeusoftXkError as exc:
            raise ConsoleError(str(exc), kind="bad_request", status=400) from exc

    def neusoft_xk_logout(self, *, viewer: Viewer | None = None) -> dict[str, Any]:
        self._neusoft_xk_mgr().clear_session(self._xk_owner(viewer))
        return {"ok": True}

    def neusoft_xk_select_batch(
        self, payload: dict[str, Any], *, viewer: Viewer | None = None
    ) -> dict[str, Any]:
        from kedaibiao.platforms.neusoft.xk import NeusoftXkError, NeusoftXkSessionExpired

        bid = str(payload.get("batch_id") or "").strip()
        if not bid:
            raise ConsoleError("请选择选课轮次", kind="bad_request", status=400)
        try:
            return self._neusoft_xk_mgr().select_batch(self._xk_owner(viewer), bid)
        except NeusoftXkSessionExpired as exc:
            raise ConsoleError(str(exc), kind="session_expired", status=401) from exc
        except NeusoftXkError as exc:
            raise ConsoleError(str(exc), kind="upstream_error", status=502) from exc

    def neusoft_xk_courses(
        self, payload: dict[str, Any], *, viewer: Viewer | None = None
    ) -> dict[str, Any]:
        from kedaibiao.platforms.neusoft.xk import NeusoftXkError, NeusoftXkSessionExpired

        tct = str(payload.get("teaching_class_type") or "").strip()
        if not tct:
            raise ConsoleError("缺少课程分类 teaching_class_type", kind="bad_request", status=400)
        try:
            rows = self._neusoft_xk_mgr().fetch_courses(
                self._xk_owner(viewer),
                batch_id=str(payload.get("batch_id") or "").strip(),
                teaching_class_type=tct,
                only_available=bool(payload.get("only_available", False)),
            )
            return {"courses": rows, "total": len(rows)}
        except NeusoftXkSessionExpired as exc:
            raise ConsoleError(str(exc), kind="session_expired", status=401) from exc
        except NeusoftXkError as exc:
            raise ConsoleError(str(exc), kind="upstream_error", status=502) from exc

    def neusoft_xk_enrolled(
        self, payload: dict[str, Any], *, viewer: Viewer | None = None
    ) -> dict[str, Any]:
        from kedaibiao.platforms.neusoft.xk import NeusoftXkError, NeusoftXkSessionExpired

        bid = str(payload.get("batch_id") or "").strip()
        all_batches = bool(payload.get("all_batches", not bid))
        try:
            rows = self._neusoft_xk_mgr().fetch_enrolled(
                self._xk_owner(viewer),
                batch_id=bid,
                all_batches=all_batches,
            )
            return {"enrolled": rows, "total": len(rows), "all_batches": all_batches}
        except NeusoftXkSessionExpired as exc:
            raise ConsoleError(str(exc), kind="session_expired", status=401) from exc
        except NeusoftXkError as exc:
            raise ConsoleError(str(exc), kind="upstream_error", status=502) from exc

    def neusoft_xk_batch_courses(
        self, payload: dict[str, Any], *, viewer: Viewer | None = None
    ) -> dict[str, Any]:
        from kedaibiao.platforms.neusoft.xk import NeusoftXkError, NeusoftXkSessionExpired

        try:
            return self._neusoft_xk_mgr().fetch_courses_for_batch(
                self._xk_owner(viewer),
                batch_id=str(payload.get("batch_id") or "").strip(),
                teaching_class_type=str(payload.get("teaching_class_type") or "").strip(),
                only_available=bool(payload.get("only_available", False)),
            )
        except NeusoftXkSessionExpired as exc:
            raise ConsoleError(str(exc), kind="session_expired", status=401) from exc
        except NeusoftXkError as exc:
            raise ConsoleError(str(exc), kind="upstream_error", status=502) from exc

    def neusoft_xk_select_one(
        self, payload: dict[str, Any], *, viewer: Viewer | None = None
    ) -> dict[str, Any]:
        from kedaibiao.platforms.neusoft.xk import NeusoftXkError, NeusoftXkSessionExpired

        try:
            return self._neusoft_xk_mgr().select_one(
                self._xk_owner(viewer),
                batch_id=str(payload.get("batch_id") or "").strip(),
                teaching_class_type=str(payload.get("teaching_class_type") or "").strip(),
                clazz_id=str(payload.get("clazz_id") or "").strip(),
                secret_val=str(payload.get("secret_val") or "").strip(),
            )
        except NeusoftXkSessionExpired as exc:
            raise ConsoleError(str(exc), kind="session_expired", status=401) from exc
        except NeusoftXkError as exc:
            raise ConsoleError(str(exc), kind="bad_request", status=400) from exc

    def neusoft_xk_drop_one(
        self, payload: dict[str, Any], *, viewer: Viewer | None = None
    ) -> dict[str, Any]:
        from kedaibiao.platforms.neusoft.xk import NeusoftXkError, NeusoftXkSessionExpired

        try:
            return self._neusoft_xk_mgr().drop_one(
                self._xk_owner(viewer),
                batch_id=str(payload.get("batch_id") or "").strip(),
                teaching_class_type=str(payload.get("teaching_class_type") or "").strip(),
                clazz_id=str(payload.get("clazz_id") or "").strip(),
                secret_val=str(payload.get("secret_val") or "").strip(),
            )
        except NeusoftXkSessionExpired as exc:
            raise ConsoleError(str(exc), kind="session_expired", status=401) from exc
        except NeusoftXkError as exc:
            raise ConsoleError(str(exc), kind="bad_request", status=400) from exc

    def neusoft_xk_save_plan(
        self, payload: dict[str, Any], *, viewer: Viewer | None = None
    ) -> dict[str, Any]:
        mgr = self._neusoft_xk_mgr()
        owner = self._xk_owner(viewer)
        silent = bool(payload.get("_silent", False))
        plan_body = {k: v for k, v in payload.items() if k != "_silent"}
        saved = mgr.save_plan(owner, plan_body, silent=silent)
        return {"ok": True, "plan": saved}

    def neusoft_xk_task_action(
        self, op: str, payload: dict[str, Any], *, viewer: Viewer | None = None
    ) -> dict[str, Any]:
        from kedaibiao.platforms.neusoft.xk import NeusoftXkError, NeusoftXkSessionExpired

        mgr = self._neusoft_xk_mgr()
        owner = self._xk_owner(viewer)
        try:
            if op == "start":
                return mgr.start_task(owner, payload)
            if op == "pause":
                return mgr.pause_task(owner)
            if op == "resume":
                return mgr.resume_task(owner)
            if op == "stop":
                return mgr.stop_task(owner)
            raise ConsoleError(f"未知选课任务操作：{op}", kind="bad_request", status=400)
        except NeusoftXkSessionExpired as exc:
            raise ConsoleError(str(exc), kind="session_expired", status=401) from exc
        except NeusoftXkError as exc:
            raise ConsoleError(str(exc), kind="bad_request", status=400) from exc

    def schedule_status(self) -> dict[str, Any]:
        """定时跑批的只读快照。没启动时也返回配置本身（``running=False``）。"""
        with self._lock:
            runner = self._schedule_runner
        if runner is not None:
            return runner.status()

        if self.module_manager.has_module("scheduler.core"):
            try:
                api = self.module_manager.get_scheduler_api()
            except ModuleDisabledError:
                return {
                    "enabled": False,
                    "running": False,
                    "tick": 0.0,
                    "triggered": 0,
                    "jobs": [],
                    "error": "定时跑批调度器模块当前已禁用",
                }
            ScheduleConfigError = api["ScheduleConfigError"]
            load_plan = api["load_plan"]
        else:
            from kedaibiao.tasks.schedule import ScheduleConfigError, load_plan

        try:
            plan = load_plan(self.root)
        except ScheduleConfigError as exc:
            return {
                "enabled": False, "running": False, "tick": 0.0, "triggered": 0,
                "jobs": [], "error": str(exc),
            }
        return {
            "enabled": plan.enabled,
            "running": False,
            "tick": plan.tick,
            "triggered": 0,
            "jobs": [
                {
                    "name": job.name,
                    "platform": job.platform,
                    "every_seconds": job.every_seconds,
                    "live": job.live,
                    "limit": job.limit,
                    "kinds": sorted(k.value for k in job.kinds),
                    "enabled": job.enabled,
                    "last_run_at": None,
                    "last_error": "",
                }
                for job in plan.jobs
            ],
            "error": "",
        }

    def settings_view(self) -> dict[str, Any]:
        """设置页数据。**只列环境变量的键名，绝不返回值。**"""
        settings = self.settings
        db = self._db_path()
        platforms = []
        for name in adapters.names():
            cls = adapters.get(name)
            caps = getattr(cls, "capabilities", None)
            platforms.append({
                "name": name,
                "display_name": getattr(cls, "display_name", "") or name,
                "has_credentials": self._with_accounts(
                    lambda st, n=name: len(st.list_for(None, n)) > 0
                ),
                "credentials_hint": (
                    f"{env_key(name, 'user')} / {env_key(name, 'pass')}"
                    f"（或 {env_key(name, 'token')}）"
                ),
                "capabilities": _jsonable(caps) if caps is not None else {},
            })

        return {
            "env": settings.env,
            "dry_run": settings.dry_run,
            "headless": settings.headless,
            "max_concurrency": settings.max_concurrency,
            "min_interval": settings.min_interval,
            "max_attempts": settings.max_attempts,
            "min_confidence": settings.min_confidence,
            "notify": settings.notify,
            "db_path": str(db),
            "db_exists": db.is_file(),
            "session_dir": settings.session_dir,
            "dotenv_present": (self.root / ".env").is_file(),
            "env_keys_seen": sorted(k for k in self.environ if k.startswith(ENV_PREFIX)),
            "optional_deps": {name: find_spec(name) is not None for name in OPTIONAL_DEPS},
            "llm": self.llm_status(),
            "platforms": platforms,
        }

    def _plog(self, platform: str, level: str, text: str) -> None:
        """追加一行「某平台的执行日志」。

        和 job 的 logs 分开存：job 属于**一次**任务，这里属于**一个平台**的历史。
        控制台的「详细日志」面板看的是这一份（切平台就换一份，互不干扰）。
        """
        name = str(platform or "")
        if not name:
            return
        with self._lock:
            lines = self._platform_logs.setdefault(name, [])
            lines.append({"at": _now(), "level": str(level), "text": str(text)[:600]})
            del lines[:-PLATFORM_LOG_HISTORY]

    def _plog_long(self, platform: str, level: str, text: str, *, max_chars: int = 6000) -> None:
        """把可能很长的内容（提示词 / 作文正文 / 批注）分行写进平台日志。

        终端面板里要能直接读到「我让它怎么改」「它改成了什么」，
        所以这里按行切、每行限长，而不是整段截断成一行。
        """
        body = str(text or "")[:max_chars]
        for raw in body.splitlines() or [""]:
            line = raw.rstrip()
            while len(line) > 300:
                self._plog(platform, level, line[:300])
                line = "    " + line[300:]
            self._plog(platform, level, line)

    def platform_logs(self, platform: str, limit: int = 200) -> dict[str, Any]:
        scope = self._check_platform(platform)
        with self._lock:
            lines = list(self._platform_logs.get(scope or "", []))
        return {
            "platform": scope,
            "logs": lines[-_clamp(limit, 1, 400):],
            "total": len(lines),
        }

    def events(self, limit: int = 100) -> dict[str, Any]:
        with self._lock:
            return {"events": list(self._events[-_clamp(limit, 1, EVENT_HISTORY):])}

    def jobs(
        self,
        platform: str | None = None,
        *,
        owner_id: int | None = None,
        viewer: Viewer | None = None,
    ) -> dict[str, Any]:
        scope = self._check_platform(platform)
        viewer = viewer or Viewer()
        owner = viewer.owner_filter(owner_id)
        with self._lock:
            items = [_jsonable(j) for j in reversed(self._jobs)]
        worker_items = self.job_supervisor.list_jobs(platform=scope, owner_id=owner, limit=JOB_HISTORY)
        seen_ids = {str(j.get("job_id") or "") for j in items}
        for wj in worker_items:
            if str(wj.get("job_id") or "") not in seen_ids:
                items.append(wj)
        if scope:
            items = [j for j in items if j.get("platform") == scope]
        if owner is not None:
            items = [j for j in items if j.get("owner_id") == owner]
        items.sort(key=lambda j: str(j.get("started_at") or ""), reverse=True)
        running_ids = [j["job_id"] for j in items if j.get("status") == "running"]
        return {
            "platform": scope,
            "jobs": items,
            "active_count": len(running_ids),
            "running_job_ids": running_ids,
        }

    def job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            found = self._jobs_by_id.get(job_id)
        if found is not None:
            return _jsonable(found)
        worker_job = self.job_supervisor.get_job(job_id)
        if worker_job is not None:
            return worker_job
        raise ConsoleError(f"没有这个任务: {job_id}", kind="not_found", status=404)

    # -- 模块热插拔管理 ---------------------------------------------------

    def _on_worker_job_finished(self, module_id: str) -> None:
        if module_id and self.module_manager.has_module(module_id):
            self.module_manager.notify_job_finished(module_id)

    def _active_module_jobs(self) -> dict[str, dict[int, int]]:
        counts = self.job_supervisor.active_counts_by_module()
        with self._lock:
            for jid in self._job_slot_key:
                job = self._jobs_by_id.get(jid)
                if job and job.get("status") == "running":
                    mid = str(job.get("platform") or "")
                    if mid:
                        gen = int(job.get("module_generation") or 1)
                        counts.setdefault(mid, {})[gen] = counts.get(mid, {}).get(gen, 0) + 1
        return counts

    def _make_runtime(self, **kwargs: Any) -> Any:
        if build_runtime is _ORIG_BUILD_RUNTIME:
            return build_runtime(**kwargs, module_manager=self.module_manager)
        return build_runtime(**kwargs)

    def _module_gen_info(self, module_id: str) -> tuple[int, str]:
        if not self.module_manager.has_module(module_id):
            return (1, "")
        st = self.module_manager.get_status(module_id)
        return (int(st.get("generation") or 1), str(st.get("version_hash") or ""))

    def _should_use_isolated_worker(self, platform: str) -> bool:
        if self._hotplug_cfg.worker_mode != "subprocess":
            return False
        if not self.module_manager.has_module(platform):
            return False
        if platform not in adapters:
            return False
        try:
            with self.module_manager.acquire(platform) as gen:
                mod_cls = gen.bundle.adapter_cls
        except ModuleError:
            return False
        if mod_cls is None or adapters.get(platform) is not mod_cls:
            return False
        # 单测里如果 mock 了 build_runtime / _essay_http / 后台执行函数，走进程内分支让 mock 生效
        for fn in (
            build_runtime,
            getattr(self, "_essay_http", None),
            getattr(self, "_run_itest_auto", None),
            getattr(self, "_run_chaoxing_job", None),
            type(self)._run_itest_auto,
            type(self)._run_chaoxing_job,
        ):
            if fn is not None and (
                type(fn).__module__.startswith("unittest.mock")
                or hasattr(fn, "assert_called")
            ):
                return False
        return True

    @contextlib.contextmanager
    def _acquire_platform_module(self, platform: str):
        if not self.module_manager.has_module(platform):
            yield None
            return
        try:
            with self.module_manager.acquire(platform) as gen:
                yield gen
        except ModuleDisabledError as exc:
            raise ConsoleError(str(exc), kind="module_disabled", status=503) from exc
        except ModuleError as exc:
            raise ConsoleError(str(exc), kind="module_error", status=503) from exc

    def modules(self, viewer: Viewer | None = None) -> dict[str, Any]:
        return {
            "modules": self.module_manager.list_status(),
            "watcher": self.file_watcher.status(),
            "hotplug": self._hotplug_cfg.to_dict(),
            "running_worker_count": len(self.job_supervisor.running_jobs()),
        }

    def reload_module(self, viewer: Viewer, module_id: str) -> dict[str, Any]:
        viewer.require_superadmin()
        try:
            res = self.module_manager.reload(module_id)
        except ModuleLookupError as exc:
            raise ConsoleError(str(exc), kind="not_found", status=404) from exc
        if module_id == "scheduler.core" and res.ok:
            with self._lock:
                was_running = self._schedule_runner is not None
            if was_running:
                self.stop_schedule()
                self.start_schedule()
        status = self.module_manager.get_status(module_id)
        return {**res.to_dict(), "module": status}

    def enable_module(self, viewer: Viewer, module_id: str) -> dict[str, Any]:
        viewer.require_superadmin()
        try:
            status = self.module_manager.enable(module_id)
        except ModuleLookupError as exc:
            raise ConsoleError(str(exc), kind="not_found", status=404) from exc
        except ModuleError as exc:
            raise ConsoleError(str(exc), kind="module_error", status=500) from exc
        return {"ok": True, "module": status}

    def disable_module(self, viewer: Viewer, module_id: str) -> dict[str, Any]:
        viewer.require_superadmin()
        if module_id == "scheduler.core":
            self.stop_schedule()
        try:
            status = self.module_manager.disable(module_id)
        except ModuleLookupError as exc:
            raise ConsoleError(str(exc), kind="not_found", status=404) from exc
        return {"ok": True, "module": status}

    def configure_watcher(
        self,
        viewer: Viewer,
        *,
        enabled: bool | None = None,
        debounce_ms: int | None = None,
    ) -> dict[str, Any]:
        viewer.require_superadmin()
        return {"ok": True, "watcher": self.file_watcher.configure(enabled=enabled, debounce_ms=debounce_ms)}

    def start_file_watcher(self) -> dict[str, Any]:
        return self.file_watcher.start()

    def stop_file_watcher(self) -> None:
        self.file_watcher.stop()

    # -- 平台只读动作 -----------------------------------------------------

    def actions(self, platform: str) -> dict[str, Any]:
        scope = self._check_platform(platform)
        assert scope is not None
        with self._acquire_platform_module(scope):
            ensure_generic_actions(scope)  # 课程/作业是所有平台都有的通用动作
            return {
                "platform": scope,
                "actions": [spec.to_dict() for spec in register_platform(scope)],
            }

    def run_action(
        self, platform: str, action: str, params: dict[str, Any] | None = None,
        *, viewer: Viewer | None = None,
    ) -> dict[str, Any]:
        scope = self._check_platform(platform)
        assert scope is not None
        with self._acquire_platform_module(scope):
            ensure_generic_actions(scope)
            if not has_action(scope, action):
                available = ", ".join(s.name for s in register_platform(scope)) or "<无>"
                raise ConsoleError(
                    f"{scope} 没有这个动作: {action!r}；可用: {available}",
                    kind="unknown_action", status=404,
                )
            spec = next(s for s in register_platform(scope) if s.name == action)
            cleaned = self._validate_params(spec, params or {})
            detail = json.dumps(cleaned, ensure_ascii=False) if cleaned else ""
            self._plog(scope, "info", f"$ 动作 {action} {detail}".rstrip())
            try:
                result = asyncio.run(self._execute_action(scope, action, cleaned, viewer))
            except ConsoleError as exc:
                self._plog(scope, "error", f"✗ {action}：{exc}")
                raise
            except Exception as exc:  # noqa: BLE001
                self._plog(scope, "error", f"✗ {action}：{type(exc).__name__}: {exc}")
                raise
            envelope_kind = (result or {}).get("kind")
            title = (result or {}).get("title") or (result or {}).get("label") or ""
            self._plog(scope, "ok", f"→ {action} {envelope_kind or ''} {title}".rstrip())
            return result

    @staticmethod
    def _validate_params(spec: Any, params: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ConsoleError("参数必须是 JSON 对象", kind="bad_request", status=400)
        out: dict[str, Any] = {}
        for param in spec.params:
            raw = params.get(param.name)
            blank = raw is None or (isinstance(raw, str) and not raw.strip())
            if blank:
                if param.required:
                    raise ConsoleError(
                        f"缺少必填参数：{param.label}（{param.name}）",
                        kind="bad_request", status=400,
                    )
                continue
            if param.type == "int":
                try:
                    out[param.name] = int(raw)
                except (TypeError, ValueError):
                    raise ConsoleError(
                        f"参数 {param.label} 必须是整数",
                        kind="bad_request", status=400,
                    ) from None
            else:
                out[param.name] = str(raw).strip()
        return out

    async def _execute_action(
        self, platform: str, action: str, params: dict[str, Any],
        viewer: Viewer | None = None,
    ) -> dict[str, Any]:
        """跑一个动作。每次都新建 Runtime —— 它们各自持有 sqlite 连接。

        ``local`` 动作（只读本地缓存 / 调外部模型）不连平台，跳过登录；
        其余动作登录用「当前账号」的 cookie 文件。
        """
        spec = next((s for s in register_platform(platform) if s.name == action), None)
        local = bool(getattr(spec, "local", False))
        creds, cookie_file = (None, None) if local else self._resolve_login(platform, viewer)

        runtime = self._make_runtime(
            # 大模型这类「控制台可改」的配置要叠进来，动作层才能看到界面上的值
            root=self.root, environ=self._llm_environ(), cookie_file=cookie_file,
            owner_id=viewer.user_id if (viewer and viewer.authenticated) else 0,
        )
        adapter: Any = None
        try:
            adapter = runtime.make_adapter(platform)

            if not local:
                # 有落盘的会话就先恢复：账号库不存密码，没有会话就只能要求重新登录
                restore_adapter_session(adapter, cookie_file)
                try:
                    logged_in = await adapter.refresh_session(creds)
                except Exception as exc:  # noqa: BLE001 - 平台异常一律翻成 502
                    raise ConsoleError(
                        f"{platform} 登录失败：{_friendly_platform_error(platform, exc)}",
                        kind=PLATFORM_ERROR, status=502,
                    ) from exc
                if not logged_in:
                    # 会话失效：如果用户勾了「记住密码」，先用它自动重登一次
                    account = self._with_accounts(
                        lambda st: st.active_for(
                            viewer.user_id if (viewer and viewer.authenticated) else 0,
                            platform,
                        )
                    )
                    if (
                        account is not None
                        and await asyncio.to_thread(self._auto_login, account)
                        and await adapter.refresh_session(creds)
                    ):
                        logged_in = True
                if not logged_in:
                    # 平台自己知道为什么失效（例如东软：刷新令牌也过期）——
                    # 带上原因，用户才知道该去「账号」页重登，而不是去改密码。
                    note = str(getattr(adapter, "last_session_error", "") or "").strip()
                    raise ConsoleError(
                        f"{platform} 登录失败"
                        + (f"：{note}" if note else "（凭据可能不对，或会话已失效）")
                        + "；请到「账号」页给这个平台重新登录一次",
                        kind=PLATFORM_ERROR, status=502,
                    )

            try:
                return await get_handler(platform, action)(adapter, params)
            except ConsoleError:
                raise
            except ActionInputError as exc:
                # 参数不合法是 400，不是 502 —— 别把用户的输入错误说成平台故障
                raise ConsoleError(str(exc), kind="bad_request", status=400) from exc
            except NotSupportedError as exc:
                # 平台明确说「这个能力我没有」→ 501，不是 502。
                # 502 会让用户以为是平台故障/网络问题，实际是入口不该存在：
                # 例如 iTEST 的通用 detail 要进考场取卷（会开始计时），它自己就拒绝了。
                raise ConsoleError(
                    f"{platform} 不支持这个操作：{exc}"
                    f"（这是平台能力限制，不是故障；换用该平台自己的动作）",
                    kind="not_supported", status=501,
                ) from exc
            except Exception as exc:  # noqa: BLE001
                log.exception("平台动作失败: %s/%s", platform, action)
                raise ConsoleError(
                    f"{platform} 接口调用失败：{_friendly_platform_error(platform, exc)}",
                    kind=PLATFORM_ERROR, status=502,
                ) from exc
        finally:
            if adapter is not None and not local:
                # 落盘 cookie：下次点「课程/作业」时 refresh_session 能直接跳过登录，
                # 不必每次都重新登录（对平台礼貌，也快得多）
                try:
                    persist_http_cookies(adapter, runtime.settings)
                except Exception:  # noqa: BLE001 - 落盘失败不该影响已拿到的结果
                    log.debug("cookie 落盘失败", exc_info=True)
                await adapter.close()
            runtime.close()

    # -- 认证与用户 -------------------------------------------------------

    def _with_auth(self, fn: Any) -> Any:
        store = AuthStore(self._db_path())
        try:
            return fn(store)
        finally:
            store.close()

    def _with_accounts(self, fn: Any) -> Any:
        store = AccountStore(self._db_path())
        try:
            return fn(store)
        finally:
            store.close()

    def bootstrap_admin(self) -> tuple[dict[str, Any] | None, str | None]:
        """首次启动创建超级管理员，并把「无归属」的历史数据认领给它。

        认领这一步很关键：升级前所有数据 ``owner_id=0``，如果不认领，
        登录后就"什么都看不见"，用户会以为数据丢了。
        """
        user, generated = self._with_auth(
            lambda st: st.ensure_bootstrap_admin()
        )
        if user is None:
            return None, None
        # 历史数据认领给首个超管
        def claim(handle: Any) -> None:
            handle.bank.claim_ownerless(user.id)

        if self._db_path().is_file():
            self._read(claim)
        return user.public(), generated

    def login(self, username: str, password: str) -> tuple[dict[str, Any], Session]:
        user = self._with_auth(lambda st: st.verify_login(username, password))
        if user is None:
            raise ConsoleError("账号或密码不正确", kind="unauthorized", status=401)
        if user.disabled:
            raise ConsoleError("该账号已被停用", kind="unauthorized", status=401)
        session = self._with_auth(lambda st: st.create_session(user.id))
        return user.public(), session

    def logout(self, token: str) -> None:
        if token:
            self._with_auth(lambda st: st.delete_session(token))

    def user_for_token(self, token: str) -> dict[str, Any] | None:
        session = self._with_auth(lambda st: st.get_session(token))
        if session is None:
            return None
        user = self._with_auth(lambda st: st.get_user_by_id(session.user_id))
        if user is None or user.disabled:
            return None
        return user.public()

    # -- 用户管理（仅超管）------------------------------------------------

    def users(self, viewer: Viewer) -> dict[str, Any]:
        viewer.require_superadmin()

        users = self._with_auth(lambda st: st.list_users())
        counts = self._with_accounts(lambda st: st.counts_by_owner())
        out = []
        for user in users:
            row = user.public()
            row["account_count"] = counts.get(user.id, 0)
            out.append(row)
        return {"users": out, "account_counts": counts}

    def create_user(
        self, viewer: Viewer, username: str, password: str, *,
        role: str = ROLE_USER, note: str = "",
    ) -> dict[str, Any]:
        viewer.require_superadmin()
        try:
            user = self._with_auth(
                lambda st: st.create_user(username, password, role=role, note=note)
            )
        except AuthError as exc:
            raise ConsoleError(str(exc), kind=exc.kind, status=exc.status) from exc
        return user.public()

    def update_user(self, viewer: Viewer, user_id: int, **fields: Any) -> dict[str, Any]:
        viewer.require_superadmin()

        def apply(st: AuthStore) -> User:
            if st.get_user_by_id(user_id) is None:
                raise ConsoleError("用户不存在", kind="not_found", status=404)
            if fields.get("password"):
                st.set_password(user_id, fields["password"])
            if fields.get("username"):
                st.rename_user(user_id, fields["username"])
            if fields.get("role"):
                st.set_role(user_id, fields["role"])
            if fields.get("disabled") is not None:
                # 不允许把自己停用（会把管理入口锁死）
                if int(user_id) == viewer.user_id and fields["disabled"]:
                    raise ConsoleError(
                        "不能停用当前登录的账号", kind="bad_request", status=400
                    )
                st.set_disabled(user_id, bool(fields["disabled"]))
            user = st.get_user_by_id(user_id)
            assert user is not None
            return user

        try:
            user = self._with_auth(apply)
        except AuthError as exc:
            raise ConsoleError(str(exc), kind=exc.kind, status=exc.status) from exc
        return user.public()

    def delete_user(self, viewer: Viewer, user_id: int) -> None:
        viewer.require_superadmin()
        if int(user_id) == viewer.user_id:
            raise ConsoleError("不能删除当前登录的账号", kind="bad_request", status=400)

        def apply(st: AuthStore) -> None:
            if st.get_user_by_id(user_id) is None:
                raise ConsoleError("用户不存在", kind="not_found", status=404)
            st.delete_user(user_id)

        try:
            self._with_auth(apply)
        except AuthError as exc:
            raise ConsoleError(str(exc), kind=exc.kind, status=exc.status) from exc
        # 连带清掉他的平台账号（数据行本身留着，便于超管追溯）
        self._with_accounts(lambda st: st.delete_for_owner(user_id))

    # -- 平台账号（多号切换）----------------------------------------------

    def _require_account(self, viewer: Viewer, account_id: int) -> PlatformAccount:
        account = self._with_accounts(lambda st: st.get(account_id))
        if account is None:
            raise ConsoleError("账号不存在", kind="not_found", status=404)
        if (
            viewer.authenticated
            and not viewer.is_superadmin
            and account.owner_id != viewer.user_id
        ):
            raise ConsoleError("无权操作其他用户的账号", kind="forbidden", status=403)
        return account

    def accounts(
        self, viewer: Viewer, *, platform: str | None = None,
        owner_id: int | None = None,
    ) -> dict[str, Any]:
        """账号列表。普通用户只看自己；超管可用 ``owner_id`` 指定某人。"""
        if platform:
            self._check_platform(platform)
        if not viewer.authenticated or viewer.is_superadmin:
            target = owner_id
        else:
            if owner_id is not None and int(owner_id) != viewer.user_id:
                raise ConsoleError("无权查看其他用户的账号", kind="forbidden", status=403)
            target = viewer.user_id
        rows = self._with_accounts(lambda st: st.list_for(target, platform))
        return {
            "platform": platform,
            "owner_id": target,
            "accounts": [a.public() for a in rows],
        }

    # -- 交互式登录（验证码先自动过，不行再人工） -------------------------

    def _login_sessions(self) -> Any:
        """懒建登录会话管理器：只用一次的过程，不必绑在服务构造里。"""
        with self._lock:
            manager = getattr(self, "_interactive_logins", None)
            if manager is None:
                from kedaibiao.browser.login_session import LoginSessionManager

                manager = LoginSessionManager(
                    environ=self.environ, ttl=300.0, max_sessions=2
                )
                self._interactive_logins = manager
            return manager

    #: 登录验证码是**极验滑块**、且已内置自动求解的平台。
    #: 复用 ``unipus/geetest``（U校园与 iTEST 共用，已实测可用），不需要人工看图。
    AUTO_SLIDER_PLATFORMS = ("unipus", "itest")

    def auto_captcha_platforms(self) -> list[dict[str, Any]]:
        """告诉前端：哪些平台支持「滑块 / 验证码 / 短信码」登录及各自机制。"""
        from kedaibiao.browser.login_session import SPECS

        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for p in self.AUTO_SLIDER_PLATFORMS:
            spec = SPECS.get(p)
            items.append({
                "platform": p,
                "kind": "slider",
                "label": "极验滑块（自动求解，复用 geetest v3 求解器）",
                "sms": bool(spec and spec.sms_supported),
                "sms_note": spec.sms_note if spec else "",
            })
            seen.add(p)

        for name, spec in SPECS.items():
            if name in seen:
                continue
            items.append({
                "platform": name,
                "kind": "image",
                "label": "图片验证码（先自动识别，失败转人工输入）+ 短信码",
                "sms": bool(spec.sms_supported),
                "sms_note": spec.sms_note,
            })
            seen.add(name)
        return items

    def sms_login_platforms(self) -> list[dict[str, Any]]:
        """返回所有已注册平台的短信验证码登录能力清单（支持与否 + 原因说明）。"""
        from kedaibiao.browser.login_session import sms_platform_catalog

        names = [p["name"] for p in self.platforms().get("platforms", [])]
        return sms_platform_catalog(names)

    def start_auto_login(
        self, viewer: Viewer, platform: str, *, username: str, password: str, label: str = ""
    ) -> dict[str, Any]:
        """滑块类平台：直接走平台既有的「浏览器 + 极验求解」登录，后台跑、可轮询。"""
        self._check_platform(platform)
        if not viewer.authenticated:
            raise ConsoleError("未登录", kind="unauthorized", status=401)
        if platform not in self.AUTO_SLIDER_PLATFORMS:
            raise ConsoleError(
                f"{platform} 不是滑块自动求解平台；请用「验证码登录」（图片/短信）"
                "或普通密码登录",
                kind="not_supported", status=501,
            )
        if not username.strip() or not password:
            raise ConsoleError("账号和密码都要填", kind="bad_request", status=400)

        clean_label = (label or "").strip()
        account = self._with_accounts(
            lambda st: st.find(viewer.user_id, platform, username.strip())
        )
        if account is None:
            account = self._with_accounts(
                lambda st: st.add(
                    viewer.user_id, platform, label=clean_label, username=username.strip()
                )
            )
        elif clean_label and clean_label != account.label:
            account = self._with_accounts(
                lambda st: st.update(account.id, label=clean_label)
            )

        with self._lock:
            self._seq += 1
            sid = f"al-{self._seq}"
            entry: dict[str, Any] = {
                "session_id": sid,
                "platform": platform,
                "state": "running",
                "message": "正在打开登录页并自动求解滑块…",
                "account_id": account.id,
                "started_at": _now(),
            }
            self._auto_logins[sid] = entry

        def run() -> None:
            try:
                ok, note = self._login_account(account, password)
            except Exception as exc:  # noqa: BLE001 - 线程边界：异常翻成失败状态
                ok, note = False, f"{type(exc).__name__}: {exc}"
            try:
                self._with_accounts(
                    lambda st: st.record_login(account.id, ok=ok, note=note)
                )
            except Exception:  # noqa: BLE001
                log.debug("记录登录结果失败", exc_info=True)
            with self._lock:
                entry["state"] = "done" if ok else "failed"
                entry["message"] = (
                    f"登录成功（{note}）" if ok else f"登录失败：{note}"
                )
                entry["finished_at"] = _now()

        threading.Thread(
            target=run, name=f"kedaibiao-auto-login-{sid}", daemon=True
        ).start()
        return dict(entry)

    def auto_login_state(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            entry = self._auto_logins.get(session_id)
        if entry is None:
            raise ConsoleError(
                f"没有这个自动登录会话：{session_id}", kind="not_found", status=404
            )
        return dict(entry)

    def start_interactive_login(
        self,
        viewer: Viewer,
        platform: str,
        *,
        username: str,
        password: str = "",
        mode: str = "password",
    ) -> dict[str, Any]:
        """开一个交互登录会话：支持密码+验证码（``password``）与免密短信验证码（``sms``）。"""
        self._check_platform(platform)
        if not viewer.authenticated:
            raise ConsoleError("未登录", kind="unauthorized", status=401)
        from kedaibiao.browser.login_session import LoginSessionError

        try:
            return self._login_sessions().start(
                platform, username=username, password=password, mode=mode
            )
        except LoginSessionError as exc:
            kind = "not_supported" if exc.kind == "not_supported" else "bad_request"
            status = 501 if exc.kind == "not_supported" else 400
            if exc.kind == "busy":
                status = 409
            raise ConsoleError(str(exc), kind=kind, status=status) from exc

    def login_session_state(self, session_id: str, *, refresh: bool = False) -> dict[str, Any]:
        from kedaibiao.browser.login_session import LoginSessionError

        try:
            return self._login_sessions().snapshot(session_id, refresh=refresh)
        except LoginSessionError as exc:
            raise ConsoleError(str(exc), kind="not_found", status=404) from exc

    def login_session_frame(self, session_id: str) -> bytes | None:
        from kedaibiao.browser.login_session import LoginSessionError

        try:
            return self._login_sessions().live_frame(session_id)
        except LoginSessionError:
            return None

    def login_session_pointer(
        self,
        session_id: str,
        kind: str,
        nx: float = 0.0,
        ny: float = 0.0,
        *,
        points: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        from kedaibiao.browser.login_session import LoginSessionError

        try:
            if (kind or "").strip().lower() == "drag":
                return self._login_sessions().replay_drag(session_id, points or [])
            return self._login_sessions().pointer_event(session_id, kind, nx, ny)
        except LoginSessionError as exc:
            status = 404 if exc.kind == "not_found" else 400
            raise ConsoleError(str(exc), kind=exc.kind, status=status) from exc

    def login_session_code(self, session_id: str, code: str) -> dict[str, Any]:
        from kedaibiao.browser.login_session import LoginSessionError

        try:
            return self._login_sessions().submit_code(session_id, code)
        except LoginSessionError as exc:
            raise ConsoleError(str(exc), kind="bad_request", status=400) from exc

    def login_session_sms(
        self, session_id: str, *, action: str = "send", code: str = ""
    ) -> dict[str, Any]:
        from kedaibiao.browser.login_session import LoginSessionError

        manager = self._login_sessions()
        try:
            if action == "code":
                return manager.submit_sms(session_id, code)
            return manager.send_sms(session_id)
        except LoginSessionError as exc:
            raise ConsoleError(str(exc), kind="bad_request", status=400) from exc

    def _persist_interactive_session(
        self,
        platform: str,
        account: PlatformAccount,
        target: Path,
        extracted: dict[str, Any],
    ) -> tuple[bool, bool]:
        """把交互登录提取的浏览器会话落盘成适配器可直接复用的 cookie + session 文件。

        返回 ``(saved, verified)``。
        """
        cookies = list(extracted.get("cookies") or [])
        local_storage = extracted.get("local_storage") or {}
        if platform == "unipus" and not any(c.get("name") == "jwt" for c in cookies):
            # 兜底：若 U校园把门户 JWT 放在 localStorage 而非 cookie，补写一条 .unipus.cn jwt cookie
            for key, val in local_storage.items():
                text = str(val or "").strip().strip('"')
                if text.startswith("eyJ") and text.count(".") == 2 and (
                    "jwt" in key.lower() or "token" in key.lower()
                ):
                    cookies.append({
                        "domain": ".unipus.cn",
                        "path": "/",
                        "name": "jwt",
                        "value": text,
                        "secure": True,
                        "expires": None,
                    })
                    break
        if not cookies:
            return False, False

        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(cookies, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        try:
            target.chmod(0o600)
        except OSError:
            pass

        # 用目标 cookie 文件起一次适配器：补齐 .session.json（如 U校园 open_id/school、超星 cookie_header）
        verified = False
        settings = self.settings
        runtime = build_runtime(
            root=self.root, environ=self.environ, cookie_file=str(target)
        )
        adapter: Any = None
        try:
            adapter = runtime.make_adapter(platform)
            if platform == "chaoxing":
                pairs = {
                    str(c.get("name") or ""): str(c.get("value") or "")
                    for c in cookies
                    if c.get("name")
                }
                header = "; ".join(f"{k}={v}" for k, v in pairs.items())
                if header:
                    adapter.adopt_cookies(header, username=account.username)
                    save_adapter_session(adapter, target)
            try:
                verified = bool(asyncio.run(adapter.is_logged_in()))
            except Exception as exc:  # noqa: BLE001 - 离线/网络抖动时不丢掉刚拿到的 cookie
                log.debug("校验 %s 交互登录态失败: %s", platform, exc)
                verified = False
            if verified or platform in ("unipus", "chaoxing"):
                save_adapter_session(adapter, target)
                persist_http_cookies(adapter, settings)
        finally:
            if adapter is not None:
                try:
                    asyncio.run(adapter.close())
                except Exception:  # noqa: BLE001
                    log.debug("关闭适配器失败", exc_info=True)
            runtime.close()
        return True, verified

    def finish_interactive_login(
        self,
        viewer: Viewer,
        session_id: str,
        *,
        account_id: int | None = None,
        label: str = "",
        username: str = "",
    ) -> dict[str, Any]:
        """登录成功后把浏览器登录态落到该账号的会话文件，并记一次成功。"""
        from kedaibiao.browser.login_session import LoginSessionError

        manager = self._login_sessions()
        try:
            state = manager.snapshot(session_id)
        except LoginSessionError as exc:
            raise ConsoleError(str(exc), kind="not_found", status=404) from exc
        if state.get("state") != "done":
            raise ConsoleError(
                f"登录还没完成（当前 {state.get('state')}）", kind="bad_request", status=400
            )
        platform = str(state.get("platform") or "")
        clean_user = (username or str(state.get("username") or "")).strip()
        clean_label = (label or "").strip()

        if account_id:
            account = self._require_account(viewer, int(account_id))
            if platform and account.platform != platform:
                raise ConsoleError(
                    f"账号平台（{account.platform}）与登录会话平台（{platform}）不一致",
                    kind="bad_request", status=400,
                )
        elif clean_user and viewer.authenticated:
            account = self._with_accounts(
                lambda st: st.add(
                    viewer.user_id, platform, label=clean_label, username=clean_user
                )
            )
        else:
            account = self._with_accounts(
                lambda st: st.active_for(
                    viewer.user_id if viewer.authenticated else 0, platform
                )
            )
        if account is None:
            raise ConsoleError(
                "这个平台还没有绑定账号：先在账号页添加一个（登录态才能落到它名下）",
                kind="no_credentials", status=400,
            )
        settings = self.settings
        target = account.cookie_path(settings.session_dir)

        verified = False
        extracted = (
            manager.extract_session(session_id)
            if hasattr(manager, "extract_session")
            else None
        )
        if extracted is not None:
            ok, verified = self._persist_interactive_session(
                platform or account.platform, account, target, extracted
            )
        else:
            ok = bool(manager.save_state(session_id, str(target)))

        mode = str(state.get("mode") or "password")
        note = (
            "短信验证码登录"
            if mode == "sms"
            else "浏览器交互登录（自动过验证码 / 人工输入）"
        )
        self._with_accounts(
            lambda st: st.record_login(
                account.id, ok=bool(ok),
                note=note if ok else "保存登录态失败",
            )
        )
        manager.close(session_id)
        fresh = self._with_accounts(lambda st: st.get(account.id)) or account
        return {
            "ok": bool(ok),
            "verified": verified,
            "account": fresh.public(),
            "path": str(target),
        }

    def cancel_interactive_login(self, session_id: str) -> dict[str, Any]:
        try:
            self._login_sessions().close(session_id)
        except Exception:  # noqa: BLE001 - 取消失败不算错
            log.debug("关闭登录会话失败", exc_info=True)
        return {"ok": True}

    def add_account(
        self, viewer: Viewer, platform: str, *,
        label: str = "", username: str = "", password: str = "",
        login_now: bool = True, owner_id: int | None = None,
    ) -> dict[str, Any]:
        self._check_platform(platform)
        if not viewer.authenticated:
            raise ConsoleError("未登录", kind="unauthorized", status=401)
        if owner_id is not None and not viewer.is_superadmin and int(owner_id) != viewer.user_id:
            raise ConsoleError("无权操作其他用户的账号", kind="forbidden", status=403)
        target = owner_id if (viewer.is_superadmin and owner_id is not None) else viewer.user_id
        if not username.strip():
            raise ConsoleError("请填写平台用户名", kind="bad_request", status=400)

        account = self._with_accounts(
            lambda st: st.add(target, platform, label=label, username=username)
        )
        if login_now and password:
            ok, note = self._login_account(account, password)
            self._with_accounts(lambda st: st.record_login(account.id, ok=ok, note=note))
            if not ok:
                raise ConsoleError(
                    f"{platform} 登录失败：{note}", kind=PLATFORM_ERROR, status=502
                )
        fresh = self._with_accounts(lambda st: st.get(account.id))
        return (fresh or account).public()

    def activate_account(self, viewer: Viewer, account_id: int) -> dict[str, Any]:
        account = self._require_account(viewer, account_id)
        self._with_accounts(
            lambda st: st.set_active(account.owner_id, account.platform, account.id)
        )
        fresh = self._with_accounts(lambda st: st.get(account.id))
        return (fresh or account).public()

    def login_account(self, viewer: Viewer, account_id: int, password: str) -> dict[str, Any]:
        account = self._require_account(viewer, account_id)
        ok, note = self._login_account(account, password)
        self._with_accounts(lambda st: st.record_login(account.id, ok=ok, note=note))
        if not ok:
            raise ConsoleError(
                f"{account.platform} 登录失败：{note}", kind=PLATFORM_ERROR, status=502
            )
        fresh = self._with_accounts(lambda st: st.get(account.id))
        return (fresh or account).public()

    # -- 「粘贴会话」登录（用户自己登，我们只存会话）---------------------

    def session_login_info(self, platform: str) -> dict[str, Any]:
        """告诉前端：这个平台该去哪儿登录、粘贴什么、缺什么算没登好。"""
        from kedaibiao.browser.capture import (
            LOGIN_URLS,
            REQUIRED_COOKIES,
            TOKEN_COOKIE_NAMES,
        )

        scope = self._check_platform(platform)
        return {
            "platform": scope,
            "login_url": LOGIN_URLS.get(scope, ""),
            "token_cookie": TOKEN_COOKIE_NAMES.get(scope, ""),
            "required": list(REQUIRED_COOKIES.get(scope, ())),
            "steps": [
                "点上面的「打开平台登录」——在**你自己的浏览器**里登录（验证码/滑块/短信都在你那边过）",
                "登录成功后按 F12 打开开发者工具 → Network",
                "随便点一个请求，复制请求头里的 `Cookie:` 整行",
                "粘到下面，点「验证并保存」——会用这个会话真打一次只读接口，通了才保存",
            ],
        }

    def import_session(
        self,
        viewer: Viewer,
        platform: str = "",
        cookie_text: str = "",
        *,
        account_id: int | None = None,
    ) -> dict[str, Any]:
        """把用户粘贴的会话存成该账号的登录态，并**真打一次接口**验证。

        为什么要验证：未登录的登录页也会下发匿名 cookie（例如 pinco 的
        ``csrfToken``），只看「有没有关键项」会把匿名会话当成登录成功，
        用户以为成了，一读数据就 403。所以存盘之后必须真调一个受保护接口。
        """
        from kedaibiao.browser.capture import (
            CaptureError,
            missing_required,
            normalize_session_input,
            save_session_cookie,
        )

        if not viewer.authenticated:
            raise ConsoleError("未登录", kind="unauthorized", status=401)
        # 账号维度调用时可以不传平台：从账号上取，省得前端两处对不上
        if not platform and account_id:
            account0 = self._require_account(viewer, account_id)
            platform = account0.platform
        scope = self._check_platform(platform)
        try:
            header = normalize_session_input(scope, cookie_text)
        except CaptureError as exc:
            raise ConsoleError(str(exc), kind="bad_request", status=400) from exc

        missing = missing_required(scope, header)
        if missing:
            raise ConsoleError(
                f"缺少关键 cookie：{', '.join(missing)}。"
                "请确认复制的是**已登录**状态下的整行 Cookie，而不是登录页的。",
                kind="bad_request",
                status=400,
            )

        account = (
            self._require_account(viewer, account_id)
            if account_id
            else self._with_accounts(
                lambda st: st.active_for(viewer.user_id, scope)
            )
        )
        if account is None:
            raise ConsoleError(
                f"这个平台还没有绑定账号：先在账号页新增一个 {scope} 账号"
                "（用户名随便填，反正登录态靠粘贴），再回来粘会话",
                kind="no_credentials",
                status=400,
            )
        settings = load_settings(root=self.root, environ=self.environ)
        cookie_file = account.cookie_path(settings.session_dir)
        save_session_cookie(str(cookie_file), header)

        ok, note = self._verify_session(scope, str(cookie_file))
        self._with_accounts(lambda st: st.record_login(account.id, ok=ok, note=note or "粘贴会话"))
        if not ok:
            raise ConsoleError(
                f"会话验证没过：{note}。"
                "常见原因：粘的是登录页的匿名 cookie、复制的不是整行、或者令牌已过期。",
                kind="platform_error",
                status=502,
            )
        fresh = self._with_accounts(lambda st: st.get(account.id)) or account
        return {
            "ok": True,
            "account": fresh.public(),
            "cookie_file": str(cookie_file),
            "cookies": sorted(set(_cookie_names(header))),
        }

    @staticmethod
    def _verify_session(platform: str, cookie_file: str) -> tuple[bool, str]:
        """用落盘后的会话真打一次只读接口。返回 ``(ok, 失败原因)``。"""
        runtime = build_runtime(root=".", cookie_file=cookie_file)
        adapter: Any = None
        try:
            adapter = runtime.make_adapter(platform)
            restore_adapter_session(adapter, cookie_file)
            if not asyncio.run(adapter.is_logged_in()):
                return False, "会话未被识别为已登录"
            asyncio.run(adapter.list_courses())
            return True, ""
        except Exception as exc:  # noqa: BLE001 - 验证失败要原样告诉用户
            if isinstance(exc, (TypeError, KeyError, AttributeError, ValueError)):
                return False, "接口返回了非预期内容（很可能未登录，拿到的是登录页）"
            return False, f"{type(exc).__name__}: {exc}"
        finally:
            if adapter is not None:
                try:
                    asyncio.run(adapter.close())
                except Exception:  # noqa: BLE001
                    log.debug("关闭适配器失败", exc_info=True)
            runtime.close()

    # -- 记住密码（本机混淆保存）：会话过期时自动重登 ----------------------

    def _vault_key(self) -> bytes:
        from kedaibiao.security.vault import load_or_create_key

        return load_or_create_key(Path(self.root) / "data")

    def set_auto_login(
        self, viewer: Viewer, account_id: int, *,
        enabled: bool, password: str = "",
    ) -> dict[str, Any]:
        """打开/关闭「记住密码」。

        打开时**必须当场登录一次成功**才保存 —— 否则等于存了一个错密码，
        下次会话过期时会静默失败，用户还以为自己开着自动重登。

        保存的是**本机混淆后的密文**（见 :mod:`kedaibiao.security.vault`）：
        能防误传数据库/截图，防不住有本机读权限的人。控制台默认关闭。
        """
        from kedaibiao.security.vault import VaultError, decrypt, encrypt

        account = self._require_account(viewer, account_id)
        if not enabled:
            self._with_accounts(
                lambda st: st.set_auto_login(account.id, secret=None, enabled=False)
            )
            return {"auto_login": False, "note": "已关闭记住密码，密文已清除"}

        secret = password
        if not secret:
            stored = self._with_accounts(lambda st: st.login_secret(account.id))
            if stored:
                try:
                    secret = decrypt(self._vault_key(), stored)
                except VaultError:
                    secret = ""
        if not secret:
            raise ConsoleError(
                "打开自动重登需要输入一次平台密码", kind="bad_request", status=400
            )

        ok, note = self._login_account(account, secret)
        self._with_accounts(lambda st: st.record_login(account.id, ok=ok, note=note))
        if not ok:
            raise ConsoleError(
                f"登录没过，密码没保存：{note or '平台拒绝'}",
                kind=PLATFORM_ERROR, status=502,
            )
        token = encrypt(self._vault_key(), secret)
        self._with_accounts(
            lambda st: st.set_auto_login(account.id, secret=token, enabled=True)
        )
        return {
            "auto_login": True,
            "note": "已记住（本机混淆保存），会话过期会自动重登",
        }

    def _auto_login(self, account: PlatformAccount) -> bool:
        """用记住的密码重登一次；没开自动重登或解不开就返回 False。"""
        from kedaibiao.security.vault import VaultError, decrypt

        if not account.auto_login:
            return False
        stored = self._with_accounts(lambda st: st.login_secret(account.id))
        if not stored:
            return False
        try:
            secret = decrypt(self._vault_key(), stored)
        except VaultError as exc:
            log.warning("自动重登失败：记住的密码解不开（%s）", exc)
            return False
        ok, note = self._login_account(account, secret)
        self._with_accounts(
            lambda st: st.record_login(account.id, ok=ok, note=note or "会话过期后自动重登")
        )
        return ok

    def update_account(
        self, viewer: Viewer, account_id: int, *,
        label: str | None = None, username: str | None = None,
    ) -> dict[str, Any]:
        account = self._require_account(viewer, account_id)
        try:
            updated = self._with_accounts(
                lambda st: st.update(account.id, label=label, username=username)
            )
        except AccountError as exc:
            raise ConsoleError(str(exc), kind=exc.kind, status=exc.status) from exc
        return updated.public()

    def delete_account(self, viewer: Viewer, account_id: int) -> None:
        account = self._require_account(viewer, account_id)
        running = self._running_job_for_account(account.id)
        if running is not None:
            raise ConsoleError(
                f"账号「{account.display}」有后台任务正在运行（{running['job_id']}），请先停止任务再删除",
                kind="busy",
                status=409,
            )
        self._with_accounts(lambda st: st.delete(account.id))
        try:
            settings = load_settings(root=self.root, environ=self.environ)
            cookie = account.cookie_path(settings.session_dir)
            cookie.unlink(missing_ok=True)
            # 会话快照也是凭据，一并删掉
            session_path(cookie).unlink(missing_ok=True)
        except OSError:
            log.debug("删除会话文件失败", exc_info=True)

    def _active_account_meta(
        self,
        platform: str,
        viewer: Viewer | None,
        *,
        account_id: int | None = None,
    ) -> dict[str, Any]:
        """取目标/当前生效账号的展示元信息（挂在后台任务上，方便多账号并发区分归属）。"""
        if not platform:
            return {}
        owner = viewer.user_id if (viewer and viewer.authenticated) else None
        try:
            if account_id is not None:
                acct = self._require_account(viewer or Viewer(), int(account_id))
                if acct.platform != platform:
                    raise ConsoleError(
                        f"账号 {acct.display} 不属于平台 {platform}",
                        kind="bad_request",
                        status=400,
                    )
            else:
                acct = self._with_accounts(lambda st: st.active_any(platform, owner))
                if acct is None and viewer and viewer.is_superadmin:
                    acct = self._with_accounts(lambda st: st.active_any(platform, None))
        except ConsoleError:
            if account_id is not None:
                raise
            acct = None
        except Exception:  # noqa: BLE001 - 不影响主流程
            if account_id is not None:
                raise
            acct = None
        if acct is None:
            return {}
        return {
            "account_id": acct.id,
            "account_label": acct.display,
            "account_username": acct.username,
        }

    @staticmethod
    def _format_hms(seconds: int) -> str:
        s = max(0, int(seconds))
        h, rem = divmod(s, 3600)
        m, sec = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{sec:02d}"

    @staticmethod
    def _record_console_submission(
        store: Any,
        platform: str,
        *,
        assignment_id: str,
        ok: bool,
        score: float | None = None,
        message: str = "",
        raw: dict[str, Any] | None = None,
        owner_id: int = 0,
    ) -> None:
        """统一控制台写操作提交留痕（失败不影响真实提交结果）。"""
        if store is None or not assignment_id:
            return
        try:
            store.record_submission(
                platform,
                SubmissionResult(
                    assignment_id=str(assignment_id),
                    ok=bool(ok),
                    score=float(score) if isinstance(score, (int, float)) else None,
                    message=str(message or "")[:2000],
                    raw=dict(raw or {}),
                ),
                owner_id=int(owner_id or 0),
            )
        except Exception:  # noqa: BLE001 - 留痕失败绝不能把已提交变成异常
            log.debug("记录控制台提交留痕失败: %s/%s", platform, assignment_id, exc_info=True)

    @staticmethod
    def _record_console_bank(
        bank: Any,
        platform: str,
        answers: Sequence[Any],
        *,
        owner_id: int = 0,
    ) -> None:
        """控制台真提交成功后把已作答题目沉淀进题库（失败不影响提交结果）。"""
        if bank is None or not answers:
            return
        for ans in answers:
            question = getattr(ans, "question", None)
            if question is None:
                continue
            try:
                if hasattr(ans, "is_empty") and ans.is_empty():
                    continue
                bank.upsert(
                    question,
                    ans,
                    correct=None,
                    platform=platform,
                    owner_id=int(owner_id or 0),
                )
            except Exception:  # noqa: BLE001
                log.debug("控制台题库回填失败: %s", platform, exc_info=True)

    def _persist_unipus_progress_from_summary(
        self, account_id: int | None, summary: dict[str, Any]
    ) -> None:
        """把 U校园「一键统计」拿到的最新任务点与近实时时长同步写回账号进度快照。"""
        if not account_id or not isinstance(summary, dict):
            return
        rows = summary.get("courses")
        if not isinstance(rows, list):
            return
        points_done = 0
        points_total = 0
        total_study_seconds = 0
        has_study_duration = False
        course_rows: list[dict[str, Any]] = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            c_done = int(r.get("finish_points") or 0)
            c_tot = int(r.get("total_points") or 0)
            points_done += c_done
            points_total += c_tot
            c_sec_raw = r.get("current_seconds")
            c_sec = int(c_sec_raw) if isinstance(c_sec_raw, (int, float)) else None
            c_dur = self._format_hms(c_sec) if c_sec is not None else ""
            if c_sec is not None:
                has_study_duration = True
                total_study_seconds += c_sec
            course_rows.append({
                "id": str(r.get("course_id") or ""),
                "name": str(r.get("name") or r.get("course_id") or ""),
                "progress_pct": round(c_done / c_tot * 100) if c_tot > 0 else 0,
                "progress_text": f"{c_done}/{c_tot}",
                "done": c_done,
                "total": c_tot,
                "activated": r.get("activated"),
                "study_duration": c_dur,
                "study_seconds": c_sec,
            })
        payload = {
            "ok": True,
            "synced_at": str(summary.get("scanned_at") or _now()),
            "error": "",
            "course_count": len(course_rows),
            "assignment_total": 0,
            "assignment_done": 0,
            "assignment_pending": 0,
            "assignment_overdue": 0,
            "points_done": points_done,
            "points_total": points_total,
            "points_label": "任务点",
            "progress_pct": round(points_done / points_total * 100) if points_total > 0 else None,
            "study_seconds": total_study_seconds if has_study_duration else None,
            "courses": course_rows,
        }
        try:
            self._with_accounts(
                lambda st: st.save_progress(int(account_id), payload)
            )
        except Exception:  # noqa: BLE001
            log.debug("回写 U校园账号进度快照失败: account=%s", account_id, exc_info=True)

    @staticmethod
    def _parse_hms_seconds(text: Any) -> int | None:
        raw = str(text or "").strip()
        m = re.match(r"^(\d+):(\d{1,2}):(\d{1,2})$", raw)
        if not m:
            return None
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))

    def sync_account_progress(
        self, viewer: Viewer, account_id: int
    ) -> dict[str, Any]:
        """拉取并持久化**单个账号**的独立学习/作业进度（纯只读，不切换当前号）。

        直接加载该账号专属的 cookie 文件执行只读查询，因此同平台绑了多个号时
        可以互不干扰地逐个刷新、并排展示各自进度。
        """
        account = self._require_account(viewer, account_id)
        scope = self._check_platform(account.platform)
        assert scope is not None
        settings = load_settings(root=self.root, environ=self.environ)
        cookie_file = str(account.cookie_path(settings.session_dir))
        creds = Credentials(username=account.username or "", password="")
        owner_id = account.owner_id

        async def _collect() -> dict[str, Any]:
            runtime = build_runtime(
                root=self.root,
                environ=self._llm_environ(),
                cookie_file=cookie_file,
                owner_id=owner_id,
            )
            adapter: Any = None
            try:
                adapter = runtime.make_adapter(scope)
                restore_adapter_session(adapter, cookie_file)
                try:
                    logged_in = await adapter.refresh_session(creds)
                except Exception as exc:  # noqa: BLE001
                    return {
                        "ok": False,
                        "synced_at": _now(),
                        "error": f"会话校验失败：{_friendly_platform_error(scope, exc)}",
                        "expired": True,
                    }
                if not logged_in and account.auto_login:
                    if await asyncio.to_thread(self._auto_login, account):
                        restore_adapter_session(adapter, cookie_file)
                        try:
                            logged_in = await adapter.refresh_session(creds)
                        except Exception:  # noqa: BLE001
                            logged_in = False
                if not logged_in:
                    note = str(getattr(adapter, "last_session_error", "") or "").strip()
                    return {
                        "ok": False,
                        "synced_at": _now(),
                        "error": note or "会话已失效，请重新登录该账号",
                        "expired": True,
                    }

                with contextlib.suppress(Exception):
                    persist_http_cookies(adapter, runtime.settings)

                courses: list[Any] = []
                try:
                    courses = list(await adapter.list_courses())
                except NotSupportedError:
                    courses = []

                course_rows: list[dict[str, Any]] = []
                points_done = 0
                points_total = 0
                points_label = ""
                total_study_seconds = 0
                has_study_duration = False

                # 1. U校园：课程本身带 finish_point_num / total_point_num，
                #    同时读取成绩账本 + 近实时 studyRecord 并取较大值，与「一键统计」保持同口径。
                if scope == "unipus":
                    points_label = "任务点"
                    dur_by_class_book: dict[str, dict[str, tuple[str, int]]] = {}
                    sr_sec_by_cid: dict[str, int] = {}
                    seen_classes: set[str] = set()
                    for c in courses:
                        raw = c.raw if isinstance(c.raw, dict) else {}
                        cls_key = str(
                            raw.get("class_numeric_id")
                            or raw.get("class_id")
                            or raw.get("course_resource_id")
                            or ""
                        )
                        if cls_key and cls_key in seen_classes:
                            continue
                        if cls_key:
                            seen_classes.add(cls_key)
                        if hasattr(adapter, "native_grade_ledger"):
                            try:
                                ledger = await adapter.native_grade_ledger(c)
                                bucket = dur_by_class_book.setdefault(cls_key, {})
                                for item in ledger.get("items") or []:
                                    if "时长" not in str(item.get("name") or ""):
                                        continue
                                    for b in item.get("books") or []:
                                        bname = str(b.get("name") or "").strip()
                                        bdur = str(b.get("duration") or "").strip()
                                        bsec = self._parse_hms_seconds(bdur)
                                        if bname and bsec is not None:
                                            bucket[bname] = (bdur, bsec)
                            except Exception:  # noqa: BLE001
                                log.debug("读取 U校园成绩账本失败（跳过时长）", exc_info=True)

                    if hasattr(adapter, "native_study_record"):
                        for c in courses:
                            try:
                                sr = await adapter.native_study_record(c)
                                if isinstance(sr, dict) and isinstance(sr.get("summary_seconds"), (int, float)):
                                    sr_sec_by_cid[str(c.remote_id)] = int(round(float(sr["summary_seconds"])))
                            except Exception:  # noqa: BLE001
                                pass

                    for c in courses:
                        raw = c.raw if isinstance(c.raw, dict) else {}
                        cls_key = str(
                            raw.get("class_numeric_id")
                            or raw.get("class_id")
                            or raw.get("course_resource_id")
                            or ""
                        )
                        fin = raw.get("finish_point_num")
                        tot = raw.get("total_point_num")
                        c_done = int(fin) if isinstance(fin, (int, float)) else None
                        c_tot = int(tot) if isinstance(tot, (int, float)) else None
                        c_pct: int | None = None
                        c_text = ""
                        if c_done is not None and c_tot is not None:
                            c_text = f"{c_done}/{c_tot}"
                            c_pct = round(c_done / c_tot * 100) if c_tot > 0 else 0
                            points_done += c_done
                            points_total += c_tot
                        book_title = c.name.rsplit("·", 1)[-1].strip() if "·" in c.name else c.name.strip()
                        study_text = ""
                        study_sec: int | None = None
                        class_books = dur_by_class_book.get(cls_key, {})
                        if book_title in class_books:
                            study_text, study_sec = class_books[book_title]
                        else:
                            for bname, pair in class_books.items():
                                if bname and book_title and (bname in book_title or book_title in bname):
                                    study_text, study_sec = pair
                                    break
                        sr_sec = sr_sec_by_cid.get(str(c.remote_id))
                        if sr_sec is not None and (study_sec is None or sr_sec > study_sec):
                            study_sec = sr_sec
                            study_text = self._format_hms(study_sec)
                        if study_sec is not None:
                            has_study_duration = True
                            total_study_seconds += study_sec
                        course_rows.append({
                            "id": str(c.remote_id),
                            "name": c.name or str(c.remote_id),
                            "progress_pct": c_pct,
                            "progress_text": c_text,
                            "done": c_done,
                            "total": c_tot,
                            "activated": raw.get("activated"),
                            "study_duration": study_text,
                            "study_seconds": study_sec,
                        })
                    overall_pct = (
                        round(points_done / points_total * 100)
                        if points_total > 0
                        else None
                    )
                    return {
                        "ok": True,
                        "synced_at": _now(),
                        "error": "",
                        "course_count": len(course_rows),
                        "assignment_total": 0,
                        "assignment_done": 0,
                        "assignment_pending": 0,
                        "assignment_overdue": 0,
                        "points_done": points_done,
                        "points_total": points_total,
                        "points_label": points_label,
                        "progress_pct": overall_pct,
                        "study_seconds": total_study_seconds if has_study_duration else None,
                        "courses": course_rows,
                    }

                # 2. 其余平台：读取作业/考试列表统计待办与已完成，东软顺带读课程资源完成度
                assignments: list[Any] = []
                by_course: dict[str, list[Any]] = {}
                if hasattr(adapter, "list_assignments_all"):
                    try:
                        assignments = list(await adapter.list_assignments_all())
                    except Exception:  # noqa: BLE001
                        assignments = []
                    for item in assignments:
                        key = str(item.course_name or "其他").strip() or "其他"
                        by_course.setdefault(key, []).append(item)
                elif courses:
                    sem = asyncio.Semaphore(4)

                    async def _fetch_course_assignments(c: Any) -> tuple[Any, list[Any]]:
                        async with sem:
                            try:
                                return c, list(await adapter.list_assignments(c))
                            except Exception:  # noqa: BLE001
                                return c, []

                    results = await asyncio.gather(
                        *(_fetch_course_assignments(c) for c in courses)
                    )
                    for c, items in results:
                        assignments.extend(items)
                        by_course[c.name or str(c.remote_id)] = items

                # 东软补充每门课视频/文档资源进度
                res_by_course: dict[str, tuple[int, int, int]] = {}
                if scope == "neusoft" and hasattr(adapter, "list_course_resources") and courses:
                    points_label = "学习资源"
                    sem_r = asyncio.Semaphore(6)

                    async def _fetch_res(c: Any) -> tuple[str, int, int, int]:
                        async with sem_r:
                            try:
                                items = list(await adapter.list_course_resources(c))
                                comp = [r for r in items if getattr(r, "is_completable", True)]
                                done_r = sum(1 for r in comp if getattr(r, "is_completed", False))
                                sup_pend = sum(
                                    1
                                    for r in comp
                                    if not getattr(r, "is_completed", False)
                                    and getattr(r, "is_study_supported", True)
                                )
                                return str(c.remote_id), done_r, len(comp), sup_pend
                            except Exception:  # noqa: BLE001
                                return str(c.remote_id), 0, 0, 0

                    for cid, r_done, r_tot, r_sup_pend in await asyncio.gather(
                        *(_fetch_res(c) for c in courses)
                    ):
                        if r_tot > 0:
                            res_by_course[cid] = (r_done, r_tot, r_sup_pend)
                            points_done += r_done
                            points_total += r_tot

                assignment_total = len(assignments)
                assignment_done = sum(1 for a in assignments if getattr(a, "finished", False))
                assignment_overdue = sum(
                    1
                    for a in assignments
                    if not getattr(a, "finished", False) and getattr(a, "is_overdue", False)
                )
                assignment_pending = max(0, assignment_total - assignment_done - assignment_overdue)
                pending_assignments: list[dict[str, Any]] = []
                for a in assignments:
                    if getattr(a, "finished", False) or getattr(a, "is_overdue", False):
                        continue
                    dl_val = getattr(a, "deadline", None)
                    dl_str = dl_val.isoformat(timespec="minutes") if hasattr(dl_val, "isoformat") else str(dl_val or "")
                    kind_val = getattr(a, "kind", None)
                    kind_str = kind_val.value if hasattr(kind_val, "value") else str(kind_val or "homework")
                    pending_assignments.append(
                        {
                            "id": str(getattr(a, "remote_id", "") or ""),
                            "title": str(getattr(a, "title", "") or getattr(a, "remote_id", "") or ""),
                            "course_name": str(getattr(a, "course_name", "") or ""),
                            "course_id": str(getattr(a, "course_id", "") or ""),
                            "kind": kind_str,
                            "deadline": dl_str,
                        }
                    )

                matched_names: set[str] = set()
                for c in courses:
                    cname = c.name or str(c.remote_id)
                    c_items = by_course.get(cname)
                    if c_items is None:
                        c_items = []
                        for k, v in by_course.items():
                            if k and cname and (k == cname or cname in k or k in cname):
                                c_items.extend(v)
                                matched_names.add(k)
                    else:
                        matched_names.add(cname)

                    r_triple = res_by_course.get(str(c.remote_id))
                    c_a_tot = len(c_items)
                    c_a_done = sum(1 for a in c_items if getattr(a, "finished", False))
                    c_a_pend = sum(
                        1
                        for a in c_items
                        if not getattr(a, "finished", False) and not getattr(a, "is_overdue", False)
                    )
                    c_sup_pend: int | None = None
                    if r_triple:
                        c_done, c_tot, c_sup_pend = r_triple
                        c_pct = round(c_done / c_tot * 100) if c_tot > 0 else 0
                        c_text = f"资源 {c_done}/{c_tot}" + (f" · 作业 {c_a_done}/{c_a_tot}" if c_a_tot else "")
                    elif c_a_tot > 0:
                        c_done, c_tot = c_a_done, c_a_tot
                        c_pct = round(c_done / c_tot * 100)
                        c_text = f"{c_done}/{c_tot}"
                    else:
                        c_done, c_tot, c_pct, c_text = None, None, None, ""
                    row_entry: dict[str, Any] = {
                        "id": str(c.remote_id),
                        "name": cname,
                        "progress_pct": c_pct,
                        "progress_text": c_text,
                        "done": c_done,
                        "total": c_tot,
                        "pending": c_a_pend,
                    }
                    if c_sup_pend is not None:
                        row_entry["supported_pending"] = c_sup_pend
                    course_rows.append(row_entry)

                for k, v in by_course.items():
                    if k in matched_names or not v:
                        continue
                    c_a_tot = len(v)
                    c_a_done = sum(1 for a in v if getattr(a, "finished", False))
                    c_a_pend = sum(
                        1
                        for a in v
                        if not getattr(a, "finished", False) and not getattr(a, "is_overdue", False)
                    )
                    course_rows.append({
                        "id": k,
                        "name": k,
                        "progress_pct": round(c_a_done / c_a_tot * 100) if c_a_tot else None,
                        "progress_text": f"{c_a_done}/{c_a_tot}",
                        "done": c_a_done,
                        "total": c_a_tot,
                        "pending": c_a_pend,
                    })

                if points_total > 0:
                    overall_pct = round(points_done / points_total * 100)
                elif assignment_total > 0:
                    overall_pct = round(assignment_done / assignment_total * 100)
                else:
                    overall_pct = None

                return {
                    "ok": True,
                    "synced_at": _now(),
                    "error": "",
                    "course_count": len(course_rows),
                    "assignment_total": assignment_total,
                    "assignment_done": assignment_done,
                    "assignment_pending": assignment_pending,
                    "assignment_overdue": assignment_overdue,
                    "points_done": points_done,
                    "points_total": points_total,
                    "points_label": points_label,
                    "progress_pct": overall_pct,
                    "study_seconds": None,
                    "courses": course_rows,
                    "pending_assignments": pending_assignments,
                }
            except Exception as exc:  # noqa: BLE001
                log.warning("账号 %s 同步进度失败: %s", account.id, exc)
                return {
                    "ok": False,
                    "synced_at": _now(),
                    "error": _friendly_platform_error(scope, exc),
                    "expired": False,
                }
            finally:
                if adapter is not None:
                    with contextlib.suppress(Exception):
                        await adapter.close()
                runtime.close()

        snapshot = asyncio.run(_collect())
        if snapshot.get("expired"):
            self._with_accounts(
                lambda st: st.record_login(
                    account.id, ok=False, note=str(snapshot.get("error") or "会话已失效")
                )
            )
        elif snapshot.get("ok") and account.last_login_ok is not True:
            self._with_accounts(
                lambda st: st.record_login(
                    account.id, ok=True, note=account.last_login_note or "会话有效"
                )
            )
        snapshot.pop("expired", None)
        fresh = self._with_accounts(
            lambda st: st.save_progress(account.id, snapshot)
        )
        return {
            "ok": bool(snapshot.get("ok")),
            "account": (fresh or account).public(),
            "progress": snapshot,
            "error": str(snapshot.get("error") or ""),
        }

    def _login_account(self, account: PlatformAccount, password: str) -> tuple[bool, str]:
        """用给定密码登录该账号，成功则把 cookie 落到**它自己的文件**里。

        密码只在这里用一次，不落盘。
        """
        settings = load_settings(root=self.root, environ=self.environ)
        cookie_file = account.cookie_path(settings.session_dir)
        runtime = build_runtime(
            root=self.root, environ=self.environ, cookie_file=str(cookie_file)
        )
        adapter: Any = None
        try:
            adapter = runtime.make_adapter(account.platform)
            creds = Credentials(username=account.username, password=password)
            ok = _run_coro_sync(adapter.login(creds))
            if ok:
                persist_http_cookies(adapter, settings)
                # 有些平台的会话不只在 cookie 里（bearer token 等），
                # 不把会话本身存下来，下次调用就只剩空密码 → 报「需要账号密码」
                save_adapter_session(adapter, cookie_file)
                return True, ""
            reason = str(getattr(adapter, "last_session_error", "") or "").strip()
            return False, reason or "平台拒绝了这次登录（账号或密码不对？）"
        except Exception as exc:  # noqa: BLE001 - 平台异常统一成失败原因
            log.warning("账号 %s 登录异常: %s", account.id, exc)
            return False, f"{type(exc).__name__}: {exc}"
        finally:
            if adapter is not None:
                try:
                    _run_coro_sync(adapter.close())
                except Exception:  # noqa: BLE001
                    log.debug("关闭适配器失败", exc_info=True)
            runtime.close()

    def _resolve_login(
        self,
        platform: str,
        viewer: Viewer | None,
        *,
        account_id: int | None = None,
    ) -> tuple[Credentials, str]:
        """这次请求用哪个号、哪个 cookie 文件。

        支持通过 ``account_id`` 显式锁定指定账号（多账号并发执行时不受页面切换活跃号影响）；
        **只认账号库里绑定过的账号**，不再回退到 ``.env``。
        """
        settings = load_settings(root=self.root, environ=self.environ)
        owner = viewer.user_id if (viewer and viewer.authenticated) else None
        try:
            if account_id is not None:
                acct = self._require_account(viewer or Viewer(), int(account_id))
                if acct.platform != platform:
                    raise ConsoleError(
                        f"账号 {acct.display} 不属于平台 {platform}",
                        kind="bad_request",
                        status=400,
                    )
                return (
                    Credentials(username=acct.username or "", password=""),
                    str(acct.cookie_path(settings.session_dir)),
                )
            try:
                return self._with_accounts(
                    lambda st: st.resolve_credentials(
                        platform, owner_id=owner, session_dir=settings.session_dir
                    )
                )
            except AccountError:
                # 超级管理员没给自己绑号时，退回「全量视角」：命令行/早期绑定过的
                # 账号 owner_id=0，管理员在控制台里也应该能用（否则页面上看得到
                # 账号，点动作却报「还没有绑定账号」）。
                if not (viewer and viewer.is_superadmin):
                    raise
                return self._with_accounts(
                    lambda st: st.resolve_credentials(
                        platform, owner_id=None, session_dir=settings.session_dir
                    )
                )
        except AccountError as exc:
            raise ConsoleError(str(exc), kind=exc.kind, status=exc.status) from exc

    # -- 作文：评分循环 / 手动取分 / 历史 ---------------------------------

    @staticmethod
    def _normalize_essay_rid(raw: Any) -> str:
        """清洗批改网作文号：兼容纯数字、``rid=3475878`` 或完整链接粘贴。"""
        text = str(raw or "").strip()
        if not text:
            return ""
        m = re.search(r"[?&]rid=(\d+)", text, re.IGNORECASE)
        if m:
            return m.group(1)
        m2 = re.match(r"^(?:rid\s*[:=]\s*|#)?(\d+)$", text, re.IGNORECASE)
        if m2:
            return m2.group(1)
        return text

    def _essay_http(
        self,
        platform: str,
        viewer: Viewer | None,
        *,
        account_id: int | None = None,
    ) -> tuple[Any, Any, Any]:
        """返回 (adapter, runtime, cookie_file)，并已恢复/刷新会话且注入控制台大模型配置。"""
        creds, cookie_file = self._resolve_login(platform, viewer, account_id=account_id)
        owner_id = viewer.user_id if (viewer and viewer.authenticated) else 0
        runtime = build_runtime(
            root=self.root, environ=self._llm_environ(),
            cookie_file=cookie_file, owner_id=owner_id,
        )
        adapter: Any = None
        try:
            adapter = runtime.make_adapter(platform)
            restore_adapter_session(adapter, cookie_file)
            if hasattr(adapter, "refresh_session"):
                if not asyncio.run(adapter.refresh_session(creds)):
                    raise ConsoleError(
                        f"{platform} 登录失败（会话可能已失效，请到「账号」页重新登录）",
                        kind=PLATFORM_ERROR, status=502,
                    )
            return adapter, runtime, cookie_file
        except Exception:
            if adapter is not None:
                with contextlib.suppress(Exception):
                    asyncio.run(adapter.close())
            runtime.close()
            raise

    def lookup_essay(
        self,
        rid: str,
        *,
        platform: str = "pigai",
        viewer: Viewer | None = None,
        account_id: int | None = None,
    ) -> dict[str, Any]:
        """只读：按作文号搜索批改网作文（支持尚未添加到待办/历史列表的新作文号）。"""
        from kedaibiao.platforms.pigai import protocol as pigai_protocol
        from kedaibiao.platforms.pigai.adapter import SessionExpiredError
        from kedaibiao.platforms.pigai.parse import EssayNotFoundError, PageShapeError

        scope = self._check_platform(platform)
        assert scope is not None
        if scope != "pigai":
            raise ConsoleError(
                "按作文号搜索目前只支持批改网（pigai）",
                kind="not_supported", status=501,
            )
        with self._acquire_platform_module(scope):
            return self._lookup_essay_impl(
                scope, rid, viewer=viewer, account_id=account_id
            )

    def _lookup_essay_impl(
        self,
        scope: str,
        rid: str,
        *,
        viewer: Viewer | None = None,
        account_id: int | None = None,
    ) -> dict[str, Any]:
        from kedaibiao.platforms.pigai import protocol as pigai_protocol
        from kedaibiao.platforms.pigai.adapter import SessionExpiredError
        from kedaibiao.platforms.pigai.parse import EssayNotFoundError, PageShapeError

        clean_rid = self._normalize_essay_rid(rid)
        if not clean_rid:
            raise ConsoleError("请输入作文号（rid）", kind="bad_request", status=400)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", clean_rid):
            raise ConsoleError(
                f"作文号格式不正确：{clean_rid!r}（请输入数字作文号或粘贴批改网链接）",
                kind="bad_request", status=400,
            )

        acct_meta = self._active_account_meta(scope, viewer, account_id=account_id)
        adapter, runtime, _ = self._essay_http(scope, viewer, account_id=account_id)
        try:
            try:
                page = asyncio.run(adapter.fetch_assignment_by_rid(clean_rid))
            except EssayNotFoundError as exc:
                raise ConsoleError(
                    f"未找到作文号 {clean_rid}（{exc}）",
                    kind="not_found", status=404,
                ) from exc
            except SessionExpiredError as exc:
                raise ConsoleError(
                    f"批改网会话已失效，请到「账号」页重新登录：{exc}",
                    kind=PLATFORM_ERROR, status=502,
                ) from exc
            except PageShapeError as exc:
                raise ConsoleError(
                    f"未能识别作文号 {clean_rid} 的写作页（请核对作文号是否正确）：{exc}",
                    kind="not_found", status=404,
                ) from exc

            resolved_rid = str(page.rid or clean_rid).strip() or clean_rid
            eid = str(page.eid or "").strip()
            in_list = "unadded"
            score_raw = ""
            submit_count = 0
            done = False
            try:
                for row in asyncio.run(adapter.list_finished_essays()):
                    if str(getattr(row, "rid", "")) == resolved_rid:
                        in_list = "finished"
                        score_raw = str(getattr(row, "score_raw", "") or "")
                        submit_count = int(getattr(row, "submit_count", 0) or 0)
                        if not eid and getattr(row, "eid", ""):
                            eid = str(row.eid)
                        done = True
                        break
                if in_list == "unadded":
                    for item in asyncio.run(adapter.list_pending_assignments()):
                        if str(getattr(item, "remote_id", "")) == resolved_rid:
                            in_list = "pending"
                            break
            except Exception:  # noqa: BLE001 - 列表核对失败不影响主查询结果
                log.debug("批改网核对作文号所属列表失败", exc_info=True)

            self._plog(
                scope, "ok",
                f"· 按作文号搜出 {resolved_rid}：《{page.title or '未命名作文'}》"
                f"（{'未在列表' if in_list == 'unadded' else ('待办' if in_list == 'pending' else f'已交 {submit_count} 次')}）",
            )
            return _jsonable({
                "platform": scope,
                **acct_meta,
                "rid": resolved_rid,
                "id": resolved_rid,
                "eid": eid,
                "title": page.title or f"作文 {resolved_rid}",
                "requirement": page.requirement or "",
                "word_range": page.word_range or "",
                "full_marks": page.full_marks,
                "deadline": page.deadline or "",
                "server_time": page.server_time or "",
                "essay_text": page.essay_text or "",
                "has_draft": bool(page.has_draft),
                "no_paste": bool(page.no_paste),
                "in_list": in_list,
                "score": score_raw,
                "submit_count": submit_count,
                "done": done,
                "url": pigai_protocol.BASE_URL + pigai_protocol.Endpoints.lookup_by_rid(resolved_rid),
            })
        finally:
            with contextlib.suppress(Exception):
                asyncio.run(adapter.close())
            runtime.close()

    def start_grade_loop(
        self,
        platform: str,
        rid: str,
        *,
        target_score: float,
        max_attempts: int = 3,
        initial_essay: str = "",
        viewer: Viewer | None = None,
        analysis_timeout: float = 180.0,
        resubmit_without_score: bool = False,
        account_id: int | None = None,
    ) -> dict[str, Any]:
        """启动「写→交→看批注→改写→再交」的后台任务。

        ``analysis_timeout`` 是**等批改出分**的上限（秒）。超时不算失败：稿子已经交了，
        任务会以 ``stop_reason=timeout`` 停下，前端提供「继续等待 N 秒 / 手动获取」。
        """
        scope = self._check_platform(platform)
        assert scope is not None
        if scope != "pigai":
            raise ConsoleError(
                "评分循环目前只实现了 pigai（其他平台的提交还没落地）",
                kind="not_supported", status=501,
            )
        with self._acquire_platform_module(scope):
            clean_rid = self._normalize_essay_rid(rid)
            if not clean_rid:
                raise ConsoleError("缺少作业号 rid", kind="bad_request", status=400)
            if not (0 < float(target_score) <= 100):
                raise ConsoleError("目标分数要在 0~100 之间", kind="bad_request", status=400)
            if int(max_attempts) < 1:
                raise ConsoleError("轮次至少 1 轮", kind="bad_request", status=400)
            analysis_timeout = float(analysis_timeout or 180.0)
            if not (20.0 <= analysis_timeout <= 1800.0):
                raise ConsoleError("等分上限要在 20~1800 秒之间", kind="bad_request", status=400)

            acct_meta = self._active_account_meta(scope, viewer, account_id=account_id)
            owner_id = viewer.user_id if (viewer and viewer.authenticated) else 0
            title = f"批改网作文 {clean_rid} 提分循环"

            if self._should_use_isolated_worker(scope):
                gen, ver = self._module_gen_info(scope)
                try:
                    wjob = self.job_supervisor.spawn(
                        job_type="pigai.grade_loop",
                        entrypoint="kedaibiao.platforms.pigai.jobs:run_grade_loop_worker",
                        module_id=scope,
                        module_generation=gen,
                        module_version=ver,
                        platform=scope,
                        owner_id=owner_id,
                        account_id=acct_meta.get("account_id"),
                        slot_key="",
                        title=title,
                        params={
                            "rid": clean_rid,
                            "target_score": float(target_score),
                            "max_attempts": int(max_attempts),
                            "initial_essay": initial_essay,
                            "analysis_timeout": analysis_timeout,
                            "resubmit_without_score": bool(resubmit_without_score),
                            "is_superadmin": bool(viewer and viewer.is_superadmin),
                            "username": viewer.username if viewer else "",
                            "title": title,
                            **acct_meta,
                        },
                        meta={
                            "rid": clean_rid,
                            "target_score": float(target_score),
                            "max_attempts": int(max_attempts),
                            "analysis_timeout": analysis_timeout,
                            "resubmit_without_score": bool(resubmit_without_score),
                            "events": [],
                            "attempts": [],
                            "stop_reason": "",
                            "message": "",
                            "best_score": None,
                            **acct_meta,
                        },
                        root=self.root,
                    )
                except JobBusyError as exc:
                    raise ConsoleError(str(exc), kind="busy", status=409) from exc
                self._lifecycle(
                    "[START] job=%s platform=%s account=%s title=%s (isolated gen=v%d)",
                    wjob["job_id"], scope, acct_meta.get("account_id"), title, gen,
                )
                return _jsonable(wjob)

            with self._lock:
                self._seq += 1
                job_id = f"g-{self._seq}"
                job: dict[str, Any] = {
                    "job_id": job_id, "platform": scope, "rid": clean_rid,
                    "title": title,
                    "target_score": float(target_score), "max_attempts": int(max_attempts),
                    "analysis_timeout": analysis_timeout,
                    "resubmit_without_score": bool(resubmit_without_score),
                    "status": "running", "started_at": _now(), "finished_at": None,
                    "events": [], "attempts": [], "stop_reason": "", "message": "",
                    "best_score": None, "initial_essay": initial_essay,
                    "owner_id": owner_id,
                    **acct_meta,
                }
                self._jobs.append(job)
                self._jobs_by_id[job_id] = job
                del self._jobs[:-JOB_HISTORY]
                for stale in list(self._jobs_by_id):
                    if stale not in {j["job_id"] for j in self._jobs}:
                        del self._jobs_by_id[stale]

            self._lifecycle(
                "[START] job=%s platform=%s account=%s title=%s",
                job_id, scope, acct_meta.get("account_id"), job["title"],
            )
            threading.Thread(
                target=self._run_grade_loop, args=(job_id, scope, clean_rid,
                                                   float(target_score), int(max_attempts),
                                                   initial_essay, viewer, analysis_timeout,
                                                   bool(resubmit_without_score), account_id),
                name=f"kedaibiao-grade-{job_id}", daemon=True,
            ).start()
            return _jsonable(job)

    # -- 学习通：作业页里就地跑「做考试 / 章节测验 / 刷课」的后台任务 ----------

    def chaoxing_meta(
        self, params: dict[str, Any], *, viewer: Viewer | None = None
    ) -> dict[str, Any]:
        """考试 / 测验的元信息（时间窗口、时长、剩余提交次数）—— 只读，不进答题页。"""
        with self._acquire_platform_module("chaoxing"):
            action = str(params.get("action") or "").strip().lower()
            if action not in {"exam", "quiz"}:
                raise ConsoleError("action 只能是 exam / quiz", kind="bad_request", status=400)
            course_ref = str(params.get("course") or "").strip()
            if not course_ref:
                raise ConsoleError("缺少课程（course）", kind="bad_request", status=400)
            runtime: Any = None
            adapter: Any = None
            try:
                creds, cookie_file = self._resolve_login("chaoxing", viewer)
                runtime = build_runtime(
                    root=self.root,
                    environ=self._llm_environ(),
                    cookie_file=cookie_file,
                    owner_id=viewer.user_id if (viewer and viewer.authenticated) else 0,
                )
                adapter = runtime.make_adapter("chaoxing")
                restore_adapter_session(adapter, cookie_file)
                if not asyncio.run(adapter.refresh_session(creds)):
                    raise RuntimeError("学习通登录失败（会话可能已失效，请重新登录）")
                course = self._chaoxing_pick_course(
                    asyncio.run(adapter.list_courses()), course_ref
                )
                if course is None:
                    raise RuntimeError(f"没有找到课程 {course_ref!r}")
                result = asyncio.run(
                    adapter.automation.meta(
                        course,
                        action=action,
                        exam_id=str(params.get("exam_id") or ""),
                        chapter=str(params.get("chapter") or ""),
                        relation_id=str(params.get("relation_id") or ""),
                    )
                )
                result["course"] = course.name
                return _jsonable(result)
            except ConsoleError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.exception("读取学习通考试元信息失败")
                raise ConsoleError(
                    f"读取考试信息失败：{type(exc).__name__}: {exc}",
                    kind=PLATFORM_ERROR,
                    status=502,
                ) from exc
            finally:
                if adapter is not None:
                    with contextlib.suppress(Exception):
                        asyncio.run(adapter.close())
                if runtime is not None:
                    with contextlib.suppress(Exception):
                        runtime.close()

    def chaoxing_meta_batch(
        self, params: dict[str, Any], *, viewer: Viewer | None = None
    ) -> dict[str, Any]:
        """批量取考试/测验元信息（作业列表「补齐信息」按钮）—— 只读。"""
        with self._acquire_platform_module("chaoxing"):
            course_ref = str(params.get("course") or "").strip()
            items = params.get("items")
            if not course_ref:
                raise ConsoleError("缺少课程（course）", kind="bad_request", status=400)
            if not isinstance(items, list) or not items:
                raise ConsoleError("items 不能为空", kind="bad_request", status=400)
            if len(items) > 40:
                raise ConsoleError("一次最多补 40 项", kind="bad_request", status=400)
            runtime: Any = None
            adapter: Any = None
            try:
                creds, cookie_file = self._resolve_login("chaoxing", viewer)
                runtime = build_runtime(
                    root=self.root,
                    environ=self._llm_environ(),
                    cookie_file=cookie_file,
                    owner_id=viewer.user_id if (viewer and viewer.authenticated) else 0,
                )
                adapter = runtime.make_adapter("chaoxing")
                restore_adapter_session(adapter, cookie_file)
                if not asyncio.run(adapter.refresh_session(creds)):
                    raise RuntimeError("学习通登录失败（会话可能已失效，请重新登录）")
                course = self._chaoxing_pick_course(
                    asyncio.run(adapter.list_courses()), course_ref
                )
                if course is None:
                    raise RuntimeError(f"没有找到课程 {course_ref!r}")
                metas = asyncio.run(adapter.automation.meta_batch(course, items))
                return {"course": course.name, "metas": _jsonable(metas)}
            except ConsoleError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.exception("批量读取学习通考试信息失败")
                raise ConsoleError(
                    f"批量读取考试信息失败：{type(exc).__name__}: {exc}",
                    kind=PLATFORM_ERROR,
                    status=502,
                ) from exc
            finally:
                if adapter is not None:
                    with contextlib.suppress(Exception):
                        asyncio.run(adapter.close())
                if runtime is not None:
                    with contextlib.suppress(Exception):
                        runtime.close()

    def start_chaoxing_job(
        self,
        action: str,
        params: dict[str, Any],
        *,
        viewer: Viewer | None = None,
        account_id: int | None = None,
    ) -> dict[str, Any]:
        """启一个学习通后台任务，返回 job（logs/items 供控制台实时渲染）。

        支持按账号并发：不同学习通账号可同时作答，同一账号防重复并发。
        """
        scope = self._check_platform("chaoxing")
        assert scope is not None
        with self._acquire_platform_module(scope):
            action = str(action or "").strip().lower()
            if action not in {"exam", "quiz", "study"}:
                raise ConsoleError("action 只能是 exam / quiz / study", kind="bad_request", status=400)
            course = str(params.get("course") or "").strip()
            if not course:
                raise ConsoleError("缺少课程（course）", kind="bad_request", status=400)
            if action == "exam" and not str(params.get("exam_id") or "").strip():
                if not str(params.get("assignment_id") or "").strip():
                    raise ConsoleError("缺少考试号（exam_id）", kind="bad_request", status=400)
            if action == "quiz" and not str(params.get("chapter") or "").strip():
                raise ConsoleError("缺少小节 id（chapter）", kind="bad_request", status=400)

            owner_id = viewer.user_id if (viewer and viewer.authenticated) else 0
            raw_acct_id = account_id if account_id is not None else params.get("account_id")
            resolved_acct_id = int(raw_acct_id) if raw_acct_id not in (None, "") else None
            acct_meta = self._active_account_meta(scope, viewer, account_id=resolved_acct_id)
            slot_key = self._job_slot_for(scope, acct_meta, None, owner_id)

            if self._should_use_isolated_worker(scope):
                gen, ver = self._module_gen_info(scope)
                title = str(params.get("title") or f"学习通 {action} · {course}")
                try:
                    wjob = self.job_supervisor.spawn(
                        job_type=f"chaoxing.{action}",
                        entrypoint="kedaibiao.platforms.chaoxing.jobs:run_chaoxing_worker",
                        module_id=scope,
                        module_generation=gen,
                        module_version=ver,
                        platform=scope,
                        owner_id=owner_id,
                        account_id=acct_meta.get("account_id"),
                        slot_key=slot_key,
                        title=title,
                        params={
                            "action": action,
                            "job_params": dict(params),
                            "title": title,
                            "is_superadmin": bool(viewer and viewer.is_superadmin),
                            "username": viewer.username if viewer else "",
                            **acct_meta,
                        },
                        meta={
                            "kind": f"chaoxing-{action}",
                            "action": action,
                            "params": dict(params),
                            "items": [],
                            "steps": [],
                            "score": None,
                            "score_text": "",
                            "submitted": False,
                            "submit_note": "",
                            "has_live": False,
                            "human": "",
                            **acct_meta,
                        },
                        root=self.root,
                    )
                except JobBusyError as exc:
                    raise ConsoleError(str(exc), kind="busy", status=409) from exc
                self._plog(
                    scope,
                    "info",
                    f"$ 学习通任务 {wjob['job_id']}（{action}，course={course}，gen=v{gen}）",
                )
                return _jsonable(wjob)

            with self._lock:
                self._seq += 1
                job_id = f"x-{self._seq}"
                job: dict[str, Any] = {
                    "job_id": job_id,
                    "kind": f"chaoxing-{action}",
                    "platform": scope,
                    "action": action,
                    "params": dict(params),
                    "status": "running",
                    "started_at": _now(),
                    "finished_at": None,
                    "logs": [],
                    "items": [],
                    "score": None,
                    "score_text": "",
                    "submitted": False,
                    "summary": "",
                    "error": "",
                    "owner_id": owner_id,
                    **acct_meta,
                }
                self._register_job_locked(
                    job, slot_key, acct_label=str(acct_meta.get("account_label") or "")
                )

            self._plog(scope, "info", f"$ 学习通任务 {job_id}（{action}，course={course}）")
            threading.Thread(
                target=self._run_chaoxing_job,
                args=(job_id, action, dict(params), viewer),
                name=f"kedaibiao-chaoxing-{job_id}",
                daemon=True,
            ).start()
            return _jsonable(job)

    @staticmethod
    def _chaoxing_pick_course(courses: list[Any], ref: str) -> Any:
        ref = str(ref or "").strip()
        for course in courses:
            if course.remote_id == ref:
                return course
        for course in courses:
            if course.remote_id.split(":")[0] == ref or ref in course.remote_id:
                return course
        for course in courses:
            if ref and ref in (course.name or ""):
                return course
        return None

    def _run_chaoxing_job(
        self, job_id: str, action: str, params: dict[str, Any], viewer: Viewer | None
    ) -> None:
        runtime: Any = None
        adapter: Any = None
        try:
            with self._lock:
                locked_acct_id = (self._jobs_by_id.get(job_id) or {}).get("account_id")
            creds, cookie_file = self._resolve_login(
                "chaoxing", viewer, account_id=locked_acct_id
            )
            runtime = build_runtime(
                root=self.root,
                environ=self._llm_environ(),
                cookie_file=cookie_file,
                owner_id=viewer.user_id if (viewer and viewer.authenticated) else 0,
            )
            adapter = runtime.make_adapter("chaoxing")
            restore_adapter_session(adapter, cookie_file)
            if not asyncio.run(adapter.refresh_session(creds)):
                raise RuntimeError(
                    "学习通登录失败（会话可能已失效，请到「账号」页重新登录一次）"
                )
            courses = asyncio.run(adapter.list_courses())
            course = self._chaoxing_pick_course(courses, params.get("course", ""))
            if course is None:
                raise RuntimeError(f"没有找到课程 {params.get('course')!r}")
            self._job_log(job_id, "info", f"课程：{course.name}（{course.remote_id}）")

            def emit(level: str, message: str) -> None:
                self._job_log(job_id, level if level in {"ok", "warn", "error"} else "info", message)

            def on_page(page: Any) -> None:
                """拿到页面后开一个后台截图任务，控制台就能「前台显示」。"""
                loop = asyncio.get_running_loop()
                self._chaoxing_live[job_id] = {
                    "page": page,
                    "loop": loop,
                    "frame": b"",
                    "at": 0.0,
                }
                self._job_update(job_id, has_live=True)
                self._job_log(job_id, "info", "前台显示已开启（可实时看画面）")

            async def human_gate(kind: str, message: str) -> bool:
                """暂停等人在控制台上过滑块/人脸。"""
                return await self._chaoxing_wait_human(job_id, kind, message)

            confirm = _truthy(params.get("confirm"))
            force = _truthy(params.get("force"))
            captcha_mode = str(params.get("captcha_mode") or "").strip().lower()
            if captcha_mode not in {"", "auto", "human"}:
                raise RuntimeError("captcha_mode 只能是 auto / human")
            if action == "study":
                kinds = tuple(
                    item.strip()
                    for item in str(params.get("kinds") or "video,document").split(",")
                    if item.strip()
                )
                result = asyncio.run(
                    adapter.automation.play_course(
                        course,
                        only_pending=True,
                        limit=int(params.get("limit") or 0),
                        kinds=kinds,
                        rate=float(params.get("rate") or 2.0),
                        doc_seconds=float(params.get("doc_seconds") or 0),
                        emit=emit,
                        cancel=lambda: self._cancelled(job_id),
                        on_page=on_page,
                    )
                )
                self._job_update(job_id, steps=result.get("steps") or [], summary=result.get("summary", ""))
                self._job_log(job_id, "ok", f"■ {result.get('summary', '')}")
            elif action == "exam":
                result = asyncio.run(
                    adapter.automation.run_exam(
                        course,
                        exam_id=str(params.get("exam_id") or ""),
                        title=str(params.get("title") or ""),
                        relation_id=str(params.get("relation_id") or ""),
                        confirm=confirm,
                        emit=emit,
                        on_items=lambda items: self._job_update(job_id, items=items),
                        force=force,
                        retake=_truthy(params.get("retake")),
                        captcha_mode=captcha_mode,
                        human_gate=human_gate,
                        on_page=on_page,
                        cancel=lambda: self._cancelled(job_id),
                    )
                )
                self._chaoxing_finish(
                    job_id, result, confirm=confirm,
                    store=getattr(runtime, "store", None),
                    owner_id=viewer.user_id if (viewer and viewer.authenticated) else 0,
                    assignment_id=str(params.get("exam_id") or params.get("relation_id") or params.get("title") or course.remote_id),
                )
            else:
                result = asyncio.run(
                    adapter.automation.run_section_quiz(
                        course,
                        chapter_id=str(params.get("chapter") or ""),
                        confirm=confirm,
                        emit=emit,
                        on_items=lambda items: self._job_update(job_id, items=items),
                        force=force,
                        captcha_mode=captcha_mode,
                        human_gate=human_gate,
                        on_page=on_page,
                    )
                )
                self._chaoxing_finish(
                    job_id, result, confirm=confirm,
                    store=getattr(runtime, "store", None),
                    owner_id=viewer.user_id if (viewer and viewer.authenticated) else 0,
                    assignment_id=str(params.get("chapter") or course.remote_id),
                )
            self._finish_batch_job(job_id, "done", summary=self._chaoxing_summary(job_id))
        except Exception as exc:  # noqa: BLE001 - 失败要落在任务里，而不是吞掉
            message = f"{type(exc).__name__}: {exc}"
            self._job_log(job_id, "error", f"✗ {message}")
            self._plog("chaoxing", "error", f"✗ 学习通任务 {job_id}：{message}")
            log.exception("学习通任务失败: %s", job_id)
            self._finish_batch_job(job_id, "failed", error=message)
        finally:
            self._chaoxing_live.pop(job_id, None)
            self._human_events.pop(job_id, None)
            self._live_tasks.pop(job_id, None)
            self._job_update(job_id, has_live=False, human="")
            if adapter is not None:
                with contextlib.suppress(Exception):
                    persist_http_cookies(adapter, runtime.settings if runtime else None)
                with contextlib.suppress(Exception):
                    asyncio.run(adapter.close())
            if runtime is not None:
                with contextlib.suppress(Exception):
                    runtime.close()
            self._release_job_slot(job_id)

    def _chaoxing_finish(
        self,
        job_id: str,
        result: dict[str, Any],
        *,
        confirm: bool,
        store: Any = None,
        owner_id: int = 0,
        assignment_id: str = "",
    ) -> None:
        """把作答结果写进 job：逐题信息、分数、是否交卷。"""
        items = result.get("items") or []
        self._job_update(
            job_id,
            items=items,
            score=result.get("score"),
            score_text=result.get("score_text") or "",
            submitted=bool(result.get("submitted")),
            summary=result.get("summary", ""),
            submit_note=result.get("submit_note") or "",
        )
        if confirm and store is not None:
            self._record_console_submission(
                store,
                "chaoxing",
                assignment_id=assignment_id or job_id,
                ok=bool(result.get("submitted")),
                score=result.get("score") if isinstance(result.get("score"), (int, float)) else None,
                message=str(result.get("score_text") or result.get("submit_note") or result.get("summary") or ""),
                raw={"submitted": bool(result.get("submitted")), "item_count": len(items)},
                owner_id=owner_id,
            )
        for item in items:
            mark = "ok" if item.get("answer") else "warn"
            self._job_log(
                job_id,
                mark,
                f"第 {item.get('number')} 题 {item.get('type')} → "
                f"{item.get('answer') or '（未答）'}"
                f"（置信度 {item.get('confidence', 0):.2f}，来源 {item.get('source')}）",
            )
        if result.get("submitted"):
            score_text = result.get("score_text") or "平台未回显分数"
            self._job_log(job_id, "ok", f"✓ 已交卷：{score_text}")
        elif confirm:
            self._job_log(job_id, "warn", f"交卷未完成：{result.get('submit_note') or '未知原因'}")
        else:
            self._job_log(job_id, "info", "干跑：已填卷并核验，未交卷")

    async def _chaoxing_live_loop(self, job_id: str, page: Any) -> None:
        """任务运行期间每 1.5 秒截一帧（JPEG），控制台拿来「前台显示」。"""
        self._job_log(job_id, "info", "前台截图任务已启动")
        while True:
            with self._lock:
                job = self._jobs_by_id.get(job_id)
                running = job is not None and job.get("status") == "running"
            if not running:
                return
            try:
                frame = await page.raw.screenshot(
                    type="jpeg", quality=60, timeout=5000
                )
            except Exception as exc:  # noqa: BLE001 - 截图失败不影响任务
                self._live_errors[job_id] = self._live_errors.get(job_id, 0) + 1
                if self._live_errors[job_id] in (1, 5):
                    self._job_log(
                        job_id, "warn", f"前台截图失败（第 {self._live_errors[job_id]} 次）：{exc}"
                    )
                frame = b""
            info = self._chaoxing_live.get(job_id)
            if info is not None:
                info["ticks"] = info.get("ticks", 0) + 1
            if info is not None and frame:
                if not info.get("frame"):
                    log.info("学习通前台首帧已就绪（job=%s，%d 字节）", job_id, len(frame))
                info["frame"] = frame
                info["at"] = time.time()
            await asyncio.sleep(1.5)

    def chaoxing_live(self, job_id: str) -> bytes | None:
        """按需截一帧当前画面（前端每隔一两秒取一次）。

        为什么按需截而不是后台循环：Playwright 的页面属于任务自己的事件循环，
        从监听线程里切一帧最稳；后台任务在 OCR 密集时反而容易饿死。
        """
        info = self._chaoxing_live.get(job_id)
        if not info or info.get("loop") is None:
            worker_job = self.job_supervisor.get_job(job_id)
            if worker_job is not None:
                try:
                    _meta, frame = self.job_supervisor.command(
                        job_id, "chaoxing.live", timeout=10.0
                    )
                    return frame or None
                except (KeyError, RuntimeError, OSError):
                    return None
            return None
        loop = info["loop"]
        page = info["page"]
        try:
            future = asyncio.run_coroutine_threadsafe(
                page.raw.screenshot(type="jpeg", quality=60, timeout=5000), loop
            )
            frame = future.result(timeout=8)
        except Exception as exc:  # noqa: BLE001 - 截图失败就当这次没有
            self._live_errors[job_id] = self._live_errors.get(job_id, 0) + 1
            if self._live_errors[job_id] in (1, 10):
                self._job_log(job_id, "warn", f"前台截图失败：{exc}")
            return None
        if frame:
            info["frame"] = frame
            info["at"] = time.time()
        return frame or None

    def chaoxing_captcha(self, job_id: str) -> dict[str, Any] | None:
        """把当前页面上的滑块验证码「拆出来」：背景图/拼图链接 + 缺口位置。

        验证码可能在主页面，也可能在 iframe 里（超星的 captcha 有时是独立 frame），
        所以逐个 frame 找；找到后用 frame 的位置把坐标换算回整页视图。
        """
        info = self._chaoxing_live.get(job_id)
        if not info or info.get("loop") is None:
            worker_job = self.job_supervisor.get_job(job_id)
            if worker_job is not None:
                try:
                    meta, _ = self.job_supervisor.command(
                        job_id, "chaoxing.captcha", timeout=28.0
                    )
                    return meta.get("captcha") if meta.get("ok") else None
                except (KeyError, RuntimeError, OSError):
                    return None
            return None
        loop = info["loop"]
        page = info["page"]

        async def find_in_frame(frame: Any) -> dict[str, Any] | None:
            return await frame.evaluate(
                """(() => {
                    const bg = document.getElementById('cx_imgBg');
                    const small = document.querySelector('.cx_imgBtn img');
                    const handle = document.querySelector('.cx_rightBtn');
                    if (!bg || !small || !handle) return null;
                    const raw = bg.style.backgroundImage || '';
                    let url = '';
                    if (raw.indexOf('url(') === 0) {
                        url = raw.slice(4);
                        if (url.endsWith(')')) { url = url.slice(0, -1); }
                        url = url.replace(/^["']|["']$/g, '');
                    }
                    const box = (el) => {
                        const b = el.getBoundingClientRect();
                        return {x: b.x, y: b.y, w: b.width, h: b.height};
                    };
                    return {
                        bgUrl: url,
                        smallUrl: small.src || '',
                        bg: box(bg), handle: box(handle),
                    };
                })()"""
            )

        async def collect() -> dict[str, Any] | None:
            from kedaibiao.platforms.chaoxing import captcha as captcha_mod  # noqa: PLC0415

            for _ in range(4):
                data = None
                offset_x = 0.0
                offset_y = 0.0
                frames = [page.raw.main_frame] + [
                    raw for raw in page.raw.frames if raw is not page.raw.main_frame
                ]
                for raw_frame in frames:
                    try:
                        found = await find_in_frame(raw_frame)
                    except Exception:  # noqa: BLE001 - frame 正在跳转
                        continue
                    if not found or not found.get("bgUrl"):
                        continue
                    data = found
                    if raw_frame is not page.raw.main_frame:
                        try:
                            element = await raw_frame.frame_element()
                            box = await element.bounding_box()
                            if box:
                                offset_x = float(box.get("x") or 0.0)
                                offset_y = float(box.get("y") or 0.0)
                        except Exception:  # noqa: BLE001
                            offset_x = offset_y = 0.0
                    break
                if data:
                    break
                await asyncio.sleep(1.0)
            if not data:
                return None
            context = page.raw.context
            big = await (await context.request.get(data["bgUrl"], timeout=20000)).body()
            small = await (await context.request.get(data["smallUrl"], timeout=20000)).body()
            try:
                gap = captcha_mod.find_gap_offset(big, small)
            except Exception:  # noqa: BLE001 - 算不出来就只给图
                gap = 0
            bg_w = float(data["bg"].get("w") or 320) or 320
            viewport = getattr(page.raw, "viewport_size", None) or {
                "width": 1440, "height": 900,
            }
            vw = float(viewport.get("width") or 1440)
            vh = float(viewport.get("height") or 900)
            handle = data["handle"]
            return {
                "bg_url": data["bgUrl"],
                "piece_url": data["smallUrl"],
                "gap_px": gap,
                "bg_width": bg_w,
                "bg_image": "data:image/jpeg;base64," + base64.b64encode(big).decode(),
                "piece_image": "data:image/png;base64," + base64.b64encode(small).decode(),
                "handle_nx": (offset_x + handle["x"] + handle["w"] / 2) / vw,
                "handle_ny": (offset_y + handle["y"] + handle["h"] / 2) / vh,
                "gap_ratio": gap / bg_w,
            }

        try:
            future = asyncio.run_coroutine_threadsafe(collect(), loop)
            return future.result(timeout=25)
        except Exception as exc:  # noqa: BLE001
            log.debug("读取滑块验证码失败: %s", exc)
            return None

    def chaoxing_pointer(
        self, job_id: str, kind: str, nx: float, ny: float
    ) -> dict[str, Any]:
        """把控制台上的拖动/点击映射成页面里的鼠标事件（人工过滑块用）。

        ``nx``/``ny`` 是 0~1 的归一化坐标（前端按图片尺寸算），这里换算成页面
        CSS 像素。所有 Playwright 调用都回到任务自己的事件循环里执行。
        """
        info = self._chaoxing_live.get(job_id)
        if not info or info.get("loop") is None:
            worker_job = self.job_supervisor.get_job(job_id)
            if worker_job is not None:
                try:
                    meta, _ = self.job_supervisor.command(
                        job_id,
                        "chaoxing.pointer",
                        {"kind": kind, "nx": float(nx), "ny": float(ny)},
                        timeout=6.0,
                    )
                    return meta
                except (RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc)}
            return {"ok": False, "error": "这个任务没有可操作的页面"}
        loop = info["loop"]
        page = info["page"]
        viewport = getattr(page.raw, "viewport_size", None) or {
            "width": 1440,
            "height": 900,
        }
        x = max(0.0, min(1.0, float(nx))) * float(viewport.get("width", 1440))
        y = max(0.0, min(1.0, float(ny))) * float(viewport.get("height", 900))
        mouse = page.raw.mouse

        async def _act() -> None:
            if kind == "move":
                await mouse.move(x, y)
            elif kind == "down":
                # 必须先移动到 (x, y) 再按下：单击不会触发 pointermove，
                # 只调 mouse.down() 会一直点在 (0, 0) 而点不中弹窗按钮。
                await mouse.move(x, y)
                await mouse.down()
            elif kind == "up":
                await mouse.move(x, y)
                await mouse.up()
            elif kind == "click":
                await mouse.click(x, y)
            else:
                raise ValueError(f"未知的鼠标动作 {kind!r}")

        if kind not in {"move", "down", "up", "click"}:
            return {"ok": False, "error": f"未知的鼠标动作 {kind!r}"}
        try:
            future = asyncio.run_coroutine_threadsafe(_act(), loop)
            future.result(timeout=5)
        except Exception as exc:  # noqa: BLE001 - 页面可能已关闭
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {"ok": True}

    async def _chaoxing_wait_human(self, job_id: str, kind: str, message: str) -> bool:
        """暂停任务等人工（滑块/人脸），控制台点「继续」后返回 True。"""
        event = threading.Event()
        self._human_events[job_id] = event
        self._job_update(job_id, human=message)
        self._job_log(job_id, "warn", message + "（在画面上操作，完成后点「继续」）")
        handled = False
        try:
            for _ in range(120):
                with self._lock:
                    job = self._jobs_by_id.get(job_id)
                if job is None or job.get("status") != "running" or self._cancelled(job_id):
                    break
                if await asyncio.to_thread(event.wait, 5):
                    handled = True
                    break
        finally:
            self._human_events.pop(job_id, None)
            self._job_update(job_id, human="")
        if handled:
            self._job_log(job_id, "ok", "已收到「完成」，继续执行")
        return handled

    def mark_human(self, job_id: str) -> bool:
        """控制台按钮：告诉正在等待的任务「人已经处理完了」。"""
        event = self._human_events.get(job_id)
        if event is not None:
            event.set()
            return True
        worker_job = self.job_supervisor.get_job(job_id)
        if worker_job is not None:
            try:
                meta, _ = self.job_supervisor.command(job_id, "chaoxing.human", timeout=5.0)
                return bool(meta.get("ok"))
            except (KeyError, RuntimeError, OSError):
                return False
        return False

    # -- 问卷星（wjx）：读取题目结构 / 多题型作答 / 人工接管填表 ---------

    def wjx_inspect(
        self,
        url: str,
        *,
        cookie: str = "",
        prefer_browser: bool = False,
    ) -> dict[str, Any]:
        """读取问卷星链接的完整题目结构（只读，绝不提交）。"""
        from kedaibiao.platforms.wjx.parser import WjxUrlError  # noqa: PLC0415
        from kedaibiao.platforms.wjx.runner import load_survey  # noqa: PLC0415

        try:
            survey = _run_coro_sync(
                load_survey(url, cookie_header=cookie, prefer_browser=prefer_browser)
            )
        except WjxUrlError as exc:
            raise ConsoleError(str(exc), kind="bad_request", status=400) from exc
        except Exception as exc:  # noqa: BLE001
            log.exception("读取问卷星题目失败")
            raise ConsoleError(
                f"读取问卷星失败：{type(exc).__name__}: {exc}",
                kind=PLATFORM_ERROR,
                status=502,
            ) from exc
        return _jsonable(survey.to_dict())

    def wjx_plan(
        self,
        survey_payload: dict[str, Any],
        *,
        mode: str = "survey",
        instruction: str = "",
    ) -> dict[str, Any]:
        """按题型为问卷星生成作答计划；无法完成的题目全部标记 needs_human 交给用户。"""
        from kedaibiao.platforms.wjx.parser import WjxSurvey  # noqa: PLC0415
        from kedaibiao.platforms.wjx.solver import plan_answers  # noqa: PLC0415
        from kedaibiao.tasks.llm import LLMAnswerer, LLMConfig  # noqa: PLC0415

        if not isinstance(survey_payload, dict) or not survey_payload.get("questions"):
            raise ConsoleError("缺少已解析的问卷题目结构（请先读取题目）", kind="bad_request", status=400)
        survey = WjxSurvey.from_dict(survey_payload)
        cfg = LLMConfig.from_env(self._llm_environ())
        llm = LLMAnswerer(cfg) if cfg.enabled else None
        try:
            plan = _run_coro_sync(
                plan_answers(
                    survey,
                    llm=llm,
                    instruction=instruction,
                    mode=mode,
                )
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("生成问卷星作答计划失败")
            raise ConsoleError(
                f"生成问卷作答计划失败：{type(exc).__name__}: {exc}",
                kind=PLATFORM_ERROR,
                status=502,
            ) from exc
        return _jsonable(plan.to_dict())

    def start_wjx_job(
        self,
        payload: dict[str, Any],
        *,
        viewer: Viewer | None = None,
    ) -> dict[str, Any]:
        """启动问卷星填表任务（默认干跑；遇人工题或智能验证暂停交由用户接管）。"""
        from kedaibiao.platforms.wjx.parser import WjxSurvey, WjxUrlError, validate_wjx_url  # noqa: PLC0415
        from kedaibiao.platforms.wjx.solver import merge_human_answers  # noqa: PLC0415

        raw_survey = payload.get("survey")
        if not isinstance(raw_survey, dict) or not raw_survey.get("questions"):
            raise ConsoleError("缺少问卷结构 survey（请先读取题目结构）", kind="bad_request", status=400)
        try:
            clean_url = validate_wjx_url(str(payload.get("url") or raw_survey.get("url") or ""))
        except WjxUrlError as exc:
            raise ConsoleError(str(exc), kind="bad_request", status=400) from exc

        survey = WjxSurvey.from_dict({**raw_survey, "url": clean_url})
        answers = payload.get("answers") if isinstance(payload.get("answers"), dict) else {}
        others = payload.get("other_texts") if isinstance(payload.get("other_texts"), dict) else {}
        confirm = _truthy(payload.get("confirm"))
        cookie = str(payload.get("cookie") or "").strip()

        plan = merge_human_answers(
            survey,
            answers,
            other_by_qid={str(k): str(v) for k, v in others.items()},
        )
        if confirm and plan.required_missing_count > 0:
            missing_nums = "、".join(
                f"第{it.topic}题"
                for it in plan.items
                if it.required and it.needs_human and not it.page_manual
            )
            raise ConsoleError(
                f"还有 {plan.required_missing_count} 道必填题未填写（{missing_nums}），请补齐后再提交。",
                kind="bad_request",
                status=400,
            )

        owner_id = viewer.user_id if (viewer and viewer.authenticated) else 0
        slot_key = f"wjx:{owner_id}"
        with self._lock:
            self._seq += 1
            job_id = f"w-{self._seq}"
            job: dict[str, Any] = {
                "job_id": job_id,
                "kind": "wjx-fill",
                "platform": "wjx",
                "title": f"问卷星 · {(survey.title or '问卷')[:28]}（{'提交' if confirm else '干跑'}）",
                "status": "running",
                "started_at": _now(),
                "finished_at": None,
                "logs": [],
                "has_live": False,
                "human": "",
                "submitted": False,
                "score_text": "",
                "manual": [],
                "failed": [],
                "summary": "正在打开问卷页面…",
                "error": "",
                "owner_id": owner_id,
            }
            self._register_job_locked(job, slot_key, acct_label="问卷星")

        thread = threading.Thread(
            target=self._run_wjx_job,
            args=(job_id, survey, plan, confirm, cookie),
            name=f"wjx-{job_id}",
            daemon=True,
        )
        thread.start()
        return _jsonable(job)

    def _run_wjx_job(
        self,
        job_id: str,
        survey: Any,
        plan: Any,
        confirm: bool,
        cookie: str,
    ) -> None:
        from kedaibiao.platforms.wjx.runner import run_fill_session  # noqa: PLC0415

        loop: asyncio.AbstractEventLoop | None = None
        live_task: asyncio.Task[Any] | None = None

        def emit(level: str, message: str) -> None:
            self._job_log(job_id, level, message)

        def on_page(page: Any) -> None:
            nonlocal live_task
            if loop is None:
                return
            info = self._chaoxing_live.setdefault(
                job_id, {"page": page, "loop": loop, "frame": None, "at": 0.0}
            )
            info["page"] = page
            info["loop"] = loop
            self._job_update(job_id, has_live=True)
            if live_task is None or live_task.done():
                live_task = loop.create_task(self._chaoxing_live_loop(job_id, page))

        async def human_gate(kind: str, message: str) -> bool:
            return await self._chaoxing_wait_human(job_id, kind, message)

        async def runner() -> dict[str, Any]:
            nonlocal loop
            loop = asyncio.get_running_loop()
            try:
                return await run_fill_session(
                    survey,
                    plan,
                    confirm=confirm,
                    cookie_header=cookie,
                    emit=emit,
                    human_gate=human_gate,
                    on_page=on_page,
                    cancel=lambda: self._cancelled(job_id),
                )
            finally:
                if live_task is not None:
                    live_task.cancel()
                    with contextlib.suppress(BaseException):
                        await live_task
                self._chaoxing_live.pop(job_id, None)
                self._job_update(job_id, has_live=False, human="")

        try:
            result = asyncio.run(runner())
            status = (
                "cancelled"
                if self._cancelled(job_id)
                else ("succeeded" if result.get("ok") else "failed")
            )
            self._job_update(
                job_id,
                status=status,
                finished_at=_now(),
                submitted=bool(result.get("submitted")),
                score_text=str(result.get("score_text") or ""),
                manual=result.get("manual") or [],
                failed=result.get("failed") or [],
                summary=str(result.get("summary") or ""),
                error="" if status == "succeeded" else str(result.get("summary") or ""),
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("问卷星填表任务失败: %s", job_id)
            err = f"{type(exc).__name__}: {exc}"
            self._job_log(job_id, "error", f"执行失败：{err}")
            self._job_update(
                job_id,
                status="failed",
                finished_at=_now(),
                summary=err,
                error=err,
            )
        finally:
            self._cancel_requested.discard(job_id)
            self._release_job_slot(job_id)

    def _chaoxing_summary(self, job_id: str) -> str:
        with self._lock:
            job = self._jobs_by_id.get(job_id)
            if job is None:
                return ""
            items = job.get("items") or []
            answered = sum(1 for item in items if item.get("answer"))
            parts = [f"共 {len(items)} 题", f"作答 {answered}"]
            if job.get("submitted"):
                parts.append("已交卷")
                if job.get("score_text"):
                    parts.append(f"分数 {job['score_text']}")
            else:
                parts.append("未交卷")
            if job.get("steps"):
                parts.insert(0, f"任务点 {len(job['steps'])} 个")
            return "，".join(parts)

    def _job_update(self, job_id: str, **fields: Any) -> None:
        with self._lock:
            job = self._jobs_by_id.get(job_id)
            if job is not None:
                job.update(fields)

    # -- iTEST：一键自动化（取卷 → 转写答题 → 填 → 核验 → 复核 → 待人工/交卷）--

    def start_itest_auto(
        self,
        exam_id: str,
        *,
        viewer: Viewer | None = None,
        autosave_wait: float | None = None,
        account_id: int | None = None,
    ) -> dict[str, Any]:
        """启动「一键自动化」后台任务，返回 job（内含 logs 供控制台实时滚动）。"""
        scope = self._check_platform("itest")
        assert scope is not None
        with self._acquire_platform_module(scope):
            exam_id = str(exam_id or "").strip()
            if not exam_id:
                raise ConsoleError("缺少考试号（exam_id）", kind="bad_request", status=400)

            owner_id = viewer.user_id if (viewer and viewer.authenticated) else 0
            acct_meta = self._active_account_meta("itest", viewer, account_id=account_id)
            slot_key = self._job_slot_for("itest", acct_meta, None, owner_id)

            if self._should_use_isolated_worker(scope):
                gen, ver = self._module_gen_info(scope)
                title = f"iTEST 自动作答 · {exam_id}"
                try:
                    wjob = self.job_supervisor.spawn(
                        job_type="itest.auto",
                        entrypoint="kedaibiao.platforms.itest.jobs:run_itest_auto_worker",
                        module_id=scope,
                        module_generation=gen,
                        module_version=ver,
                        platform=scope,
                        owner_id=owner_id,
                        account_id=acct_meta.get("account_id"),
                        slot_key=slot_key,
                        title=title,
                        params={
                            "exam_id": exam_id,
                            "autosave_wait": autosave_wait,
                            "title": title,
                            "is_superadmin": bool(viewer and viewer.is_superadmin),
                            "username": viewer.username if viewer else "",
                            **acct_meta,
                        },
                        meta={
                            "kind": "itest-auto",
                            "exam_id": exam_id,
                            "steps": [],
                            "verify": None,
                            "manual": [],
                            "paper": None,
                            **acct_meta,
                        },
                        root=self.root,
                    )
                except JobBusyError as exc:
                    raise ConsoleError(str(exc), kind="busy", status=409) from exc
                self._lifecycle(
                    "[START] job=%s platform=%s account=%s title=%s (isolated gen=v%d)",
                    wjob["job_id"], scope, acct_meta.get("account_id"), title, gen,
                )
                return _jsonable(wjob)

            with self._lock:
                self._seq += 1
                job_id = f"a-{self._seq}"
                job: dict[str, Any] = {
                    "job_id": job_id, "kind": "itest-auto", "platform": "itest",
                    "exam_id": exam_id, "status": "running",
                    "started_at": _now(), "finished_at": None,
                    "logs": [], "steps": [], "verify": None, "manual": [],
                    "paper": None, "error": "", "owner_id": owner_id,
                    **acct_meta,
                }
                self._register_job_locked(
                    job, slot_key, acct_label=str(acct_meta.get("account_label") or "")
                )

            def _entry() -> None:
                try:
                    self._run_itest_auto(job_id, exam_id, viewer, autosave_wait)
                finally:
                    self._release_job_slot(job_id)

            threading.Thread(
                target=_entry,
                name=f"kedaibiao-itest-auto-{job_id}", daemon=True,
            ).start()
            return _jsonable(job)

    def _job_log(self, job_id: str, level: str, text: str) -> None:
        """追加一行日志（控制台按行滚动显示，格式像命令输出）。"""
        with self._lock:
            job = self._jobs_by_id.get(job_id)
            if job is None:
                return
            job["logs"].append({"at": _now(), "level": level, "text": str(text)})
            del job["logs"][:-800]
            # 同一行也进「平台日志」—— 控制台切到该平台就能翻到这次任务的输出
            name = str(job.get("platform") or "")
            if name:
                lines = self._platform_logs.setdefault(name, [])
                lines.append({"at": _now(), "level": str(level), "text": str(text)[:600]})
                del lines[:-PLATFORM_LOG_HISTORY]

    def _job_step(self, job_id: str, name: str, ok: bool, detail: str = "") -> None:
        with self._lock:
            job = self._jobs_by_id.get(job_id)
            if job is None:
                return
            job["steps"].append({
                "name": name, "ok": bool(ok), "detail": str(detail),
                "at": _now(),
            })

    def _run_itest_auto(
        self, job_id: str, exam_id: str, viewer: Viewer | None,
        autosave_wait: float | None,
    ) -> None:
        import time as _time

        from kedaibiao.platforms.itest import cache as itest_cache
        from kedaibiao.platforms.itest.answer import build_sheet
        from kedaibiao.platforms.itest.exam import ExamRunner, cookies_from_jar
        from kedaibiao.platforms.itest.paper import KIND_RADIO
        from kedaibiao.tasks.llm import LLMAnswerer, LLMConfig

        runtime = None
        adapter = None
        try:
            # 实测：iTEST 的自动保存只认页面里「真实交互」产生的答案模型，
            # 我们用脚本设值 + 派发事件填进去的值**不会**被它缓存（重进页面读回是空）。
            # 所以默认不等自动保存；需要观察持久化的可以显式传 autosave_wait。
            wait = autosave_wait
            if wait is None:
                try:
                    wait = float(self.environ.get("KEDAIBIAO_ITEST_AUTOSAVE_WAIT", "0"))
                except (TypeError, ValueError):
                    wait = 0.0

            self._job_log(job_id, "info", f"$ kedaibiao itest auto --exam {exam_id}")
            with self._lock:
                locked_acct_id = (self._jobs_by_id.get(job_id) or {}).get("account_id")
            creds, cookie_file = self._resolve_login(
                "itest", viewer, account_id=locked_acct_id
            )
            runtime = build_runtime(
                root=self.root, environ=self._llm_environ(), cookie_file=cookie_file,
                owner_id=viewer.user_id if (viewer and viewer.authenticated) else 0,
            )
            adapter = runtime.make_adapter("itest")
            restore_adapter_session(adapter, cookie_file)
            self._job_log(job_id, "info", "[1/6] 登录 iTEST…")
            if not asyncio.run(adapter.refresh_session(creds)):
                raise ConsoleError("登录失败（会话已失效，请到「账号」页重新登录）",
                                   kind=PLATFORM_ERROR, status=502)
            self._job_log(job_id, "ok", "[1/6] 登录成功")
            self._job_step(job_id, "登录", True)

            client = adapter.client()
            jar = getattr(getattr(client, "http", None), "transport", None)
            cookies = cookies_from_jar(getattr(jar, "cookies", None))
            if not cookies:
                raise ConsoleError("没有可用的会话 cookie", kind=PLATFORM_ERROR, status=502)

            entry = asyncio.run(adapter.exam_meta(exam_id))
            ks_id = str(((getattr(entry, "raw", None) or {}).get("ksId")) or "")
            settings = getattr(runtime, "settings", None)
            cache_dir = itest_cache.cache_dir(settings)

            # ① 取卷（会开始/继续计时）
            self._job_log(job_id, "info", "[2/6] 进入考场取卷（★ 计时开始）…")
            # with 里才会启动浏览器并注入 cookie
            with ExamRunner(cookies) as runner:
                entered = runner.enter(exam_id, ks_id=ks_id)
                for step in entered.steps:
                    self._job_log(job_id, "ok" if step.ok else "warn",
                                  f"       · {step.name} {step.detail}".rstrip())
                if not entered.ok:
                    raise ConsoleError(f"没能进入作答页：{entered.message}",
                                       kind=PLATFORM_ERROR, status=502)
                paper = runner.read_paper()
            itest_cache.write_json(
                itest_cache.paper_path(settings, exam_id), paper.to_dict()
            )
            self._job_log(
                job_id, "ok",
                f"[2/6] 取卷完成：{len(paper.sections)} 大题 / {paper.question_count} 题 / "
                f"{paper.blank_count} 槽位",
            )
            self._job_step(job_id, "取卷", True, f"{paper.question_count} 题")

            # ② 转写 + AI 答题
            self._job_log(job_id, "info", "[3/6] 音频转写 + 大模型答题…")
            config = LLMConfig.from_env(self._llm_environ())
            if not config.enabled:
                raise ConsoleError("大模型未配置 —— 先在设置页填接口地址/模型/Key",
                                   kind="bad_request", status=400)
            self._job_log(job_id, "info", f"       模型：{config.model}")
            sheet, transcripts, stt_note = asyncio.run(build_sheet(
                paper, LLMAnswerer(config), cache_dir,
                environ=self._llm_environ(),
            ))
            if stt_note:
                self._job_log(job_id, "info", f"       {stt_note}")
            self._job_log(
                job_id, "ok",
                f"[3/6] 答题完成：{sheet.answered} 题有答案 / 跳过 {len(sheet.skipped)} 题",
            )
            for item in sheet.skipped:
                self._job_log(job_id, "warn",
                              f"       · 跳过 {item.get('qid')}（{item.get('kind')}）："
                              f"{item.get('reason', '')[:60]}")
            itest_cache.write_json(
                itest_cache.answers_path(settings, exam_id),
                {"answers": sheet.answers, "skipped": sheet.skipped,
                 "transcripts": {str(k): v for k, v in transcripts.items()}},
            )
            self._job_step(job_id, "AI 答题", True,
                           f"{sheet.answered} 题，跳过 {len(sheet.skipped)}")

            answers = dict(sheet.answers)

            # ③ 填答 + 同会话核验
            missing = [q.qid for s in paper.sections for q in s.questions
                       if not str(answers.get(q.qid) or "").strip()]
            filled: dict[str, Any] = {}
            checked: dict[str, Any] = {}
            with ExamRunner(cookies) as runner:
                self._job_log(job_id, "info", "[4/6] 进入作答页填答案…")
                entered = runner.enter(exam_id, ks_id=ks_id)
                if not entered.ok:
                    raise ConsoleError(f"没能进入作答页：{entered.message}",
                                       kind=PLATFORM_ERROR, status=502)
                if answers:
                    filled = runner.fill(answers)
                    checked = runner.verify(answers)
                self._job_log(
                    job_id, "ok",
                    f"[4/6] 填表：填空 {filled.get('blank', 0)} / 单选 {filled.get('radio', 0)} / "
                    f"翻译 {filled.get('textarea', 0)}；核验不符 {checked.get('total', 0)} 处",
                )
                self._job_step(
                    job_id, "填答案", True, json.dumps(filled, ensure_ascii=False)
                )
                self._job_step(job_id, "逐项核验", not checked.get("total"),
                               f"不符 {checked.get('total', 0)} 处")
                for bad in (checked.get("bad") or [])[:10]:
                    self._job_log(job_id, "warn", f"       · 核验不符：{bad}")
                if wait > 0:
                    self._job_log(
                        job_id, "info",
                        f"[5/6] 等平台自动保存（{wait:.0f}s，iTEST 每分钟存一次）…",
                    )
                    _time.sleep(wait)

            # ④ 重新抓一遍复核（新会话，验证真的落到服务端）
            self._job_log(job_id, "info", "[5/6] 复核：重新进考场抓一遍页面…")
            with ExamRunner(cookies) as runner:
                entered = runner.enter(exam_id, ks_id=ks_id)
                if not entered.ok:
                    raise ConsoleError(f"复核时进不去作答页：{entered.message}",
                                       kind=PLATFORM_ERROR, status=502)
                current = runner.read_answers()

            matched = sum(
                1 for qid, want in answers.items()
                if str(current.get(qid) or "").strip() == str(want).strip()
            )
            mismatched = [
                {"qid": qid, "want": want, "got": current.get(qid, "")}
                for qid, want in answers.items()
                if str(current.get(qid) or "").strip() != str(want).strip()
            ]
            persisted = matched > 0
            if mismatched and not persisted:
                # 全是空 → 平台没把脚本填的值缓存下来（实测如此），不是填错
                self._job_log(
                    job_id, "info",
                    f"[5/6] 重进考场读回：页面是空的（{matched}/{len(answers)}）—— "
                    "iTEST 的自动保存不认脚本填值；交卷时会重新填写并核验，不影响结果。",
                )
                self._job_step(job_id, "复核", True,
                               "服务端未落库（交卷时重填并核验）")
            else:
                self._job_log(
                    job_id, "ok" if not mismatched else "warn",
                    f"[5/6] 复核完成：{matched}/{len(answers)} 题与答案单一致"
                    + ("" if not mismatched else f"，{len(mismatched)} 题不一致"),
                )
                self._job_step(job_id, "复核", not mismatched,
                               f"{matched}/{len(answers)} 一致")

            # ⑤ 需要人工的题
            manual_rows: list[dict[str, Any]] = []
            for section in paper.sections:
                for question in section.questions:
                    if str(answers.get(question.qid) or "").strip():
                        continue
                    manual_rows.append({
                        "qid": question.qid,
                        "kind": question.kind,
                        "kind_label": {"blank": "填空", "radio": "单选",
                                       "write": "翻译"}.get(question.kind, question.kind),
                        "stem": (question.text or "")[:160],
                        "sentences": question.sentences[:6],
                        "slots": question.slot_count,
                        "options": (
                            [{"letter": c.letter, "text": c.text, "sub": c.sub}
                             for c in question.choices]
                            if question.kind == KIND_RADIO else []
                        ),
                        "answer": "",
                    })
            with self._lock:
                job = self._jobs_by_id.get(job_id)
                if job is not None:
                    job["manual"] = manual_rows
                    job["verify"] = {
                        "total": len(answers), "matched": matched,
                        "mismatched": mismatched, "missing": missing,
                        "filled": filled, "checked": checked,
                        "persisted": persisted,
                    }
                    job["paper"] = {
                        "title": next((s.part1 for s in paper.sections if s.part1), paper.title),
                        "question_count": paper.question_count,
                        "slot_count": paper.blank_count,
                    }
            if manual_rows:
                self._job_log(
                    job_id, "warn",
                    f"[6/6] 还有 {len(manual_rows)} 题没有答案 —— "
                    "请在下方手动选择后点「保存并复核」",
                )
            else:
                self._job_log(job_id, "ok", "[6/6] 全部题目都有答案，可以确认交卷")

            self._job_step(job_id, "完成", True)
            self._job_log(job_id, "ok", "自动化流程结束（未交卷）。")
            with self._lock:
                job = self._jobs_by_id.get(job_id)
                if job is not None:
                    job["status"] = "succeeded"
        except ConsoleError as exc:
            self._job_log(job_id, "error", f"✗ {exc}")
            with self._lock:
                job = self._jobs_by_id.get(job_id)
                if job is not None:
                    job["status"] = "failed"
                    job["error"] = str(exc)
        except Exception as exc:  # noqa: BLE001 - 后台任务必须自己收尾
            log.exception("iTEST 自动化失败")
            self._job_log(job_id, "error", f"✗ {type(exc).__name__}: {exc}")
            with self._lock:
                job = self._jobs_by_id.get(job_id)
                if job is not None:
                    job["status"] = "failed"
                    job["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            if adapter is not None:
                with contextlib.suppress(Exception):
                    asyncio.run(adapter.close())
            if runtime is not None:
                with contextlib.suppress(Exception):
                    runtime.close()
            self._release_job_slot(job_id)
            with self._lock:
                job = self._jobs_by_id.get(job_id)
                if job is not None:
                    job["finished_at"] = _now()

    def save_itest_manual(
        self, exam_id: str, answers: dict[str, str], *, viewer: Viewer | None = None
    ) -> dict[str, Any]:
        """把手动补的答案并进答案单缓存，返回最新的缺项清单。"""
        with self._acquire_platform_module("itest"):
            from kedaibiao.platforms.itest import cache as itest_cache
            from kedaibiao.platforms.itest.paper import Paper

            settings = self.settings
            exam_id = str(exam_id or "").strip()
            if not exam_id:
                raise ConsoleError("缺少考试号（exam_id）", kind="bad_request", status=400)
            if not isinstance(answers, dict) or not answers:
                raise ConsoleError("没有要保存的答案", kind="bad_request", status=400)

            paper_raw = itest_cache.read_json(itest_cache.paper_path(settings, exam_id))
            if paper_raw is None:
                raise ConsoleError("还没有这场考试的试卷缓存，先跑一次「一键自动化」",
                                   kind="bad_request", status=400)
            paper = Paper.from_dict(paper_raw)
            sheet = itest_cache.read_json(itest_cache.answers_path(settings, exam_id)) or {}
            merged = {str(k): str(v) for k, v in (sheet.get("answers") or {}).items()}
            for qid, value in answers.items():
                text = str(value or "").strip()
                if text:
                    merged[str(qid)] = text
            skipped = [s for s in (sheet.get("skipped") or [])
                       if str(s.get("qid")) not in merged]
            itest_cache.write_json(
                itest_cache.answers_path(settings, exam_id),
                {"answers": merged, "skipped": skipped,
                 "transcripts": sheet.get("transcripts") or {}},
            )
            missing = [q.qid for s in paper.sections for q in s.questions
                       if not str(merged.get(q.qid) or "").strip()]
            return {
                "exam_id": exam_id,
                "answered": len(merged),
                "missing": missing,
                "can_submit": not missing,
                "answers": merged,
            }

    def grade_job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            found = self._jobs_by_id.get(job_id)
        if found is not None:
            return _jsonable(found)
        worker_job = self.job_supervisor.get_job(job_id)
        if worker_job is not None:
            return worker_job
        raise ConsoleError(f"没有这个任务: {job_id}", kind="not_found", status=404)

    def _run_grade_loop(self, job_id: str, platform: str, rid: str,
                        target: float, attempts: int, initial_essay: str,
                        viewer: Viewer | None, analysis_timeout: float = 180.0,
                        resubmit_without_score: bool = False,
                        account_id: int | None = None) -> None:
        from kedaibiao.platforms.pigai.grade_loop import GradeLoop
        from kedaibiao.tasks.llm import LLMAnswerer, LLMConfig

        runtime = None
        adapter = None
        try:
            adapter, runtime, cookie_file = self._essay_http(
                platform, viewer, account_id=account_id
            )
            settings = runtime.settings

            page = None
            try:
                page = asyncio.run(adapter.fetch_assignment_by_rid(rid))
            except Exception:  # noqa: BLE001 - 拿不到题目信息也能继续
                page = None
            topic = (page.title if page else "") or ""
            requirement = (page.requirement if page else "") or ""
            word_range = (page.word_range if page else "") or ""
            if topic:
                with self._lock:
                    job_obj = self._jobs_by_id.get(job_id)
                    if job_obj is not None:
                        job_obj["title"] = f"批改网作文 {rid} · {topic}"

            essay = initial_essay.strip()
            if not essay:
                essay = self._write_initial_essay(settings, topic, word_range, page)
            if not essay.strip():
                raise ConsoleError(
                    "没有初始正文，且大模型未配置无法起草。"
                    "请配置 KEDAIBIAO_LLM_* 或在请求里带上 initial_essay。",
                    kind="bad_request", status=400,
                )

            rewrite = None
            cfg = LLMConfig.from_env(runtime.environ)
            if cfg.enabled:
                llm = LLMAnswerer(cfg)
                from kedaibiao.platforms.pigai.grade_loop import (
                    REWRITE_SYSTEM,
                    build_rewrite_prompt,
                )

                async def rewrite(snapshot, current, next_attempt):  # noqa: ANN001
                    prompt = build_rewrite_prompt(
                        topic=topic, word_range=word_range, essay=current,
                        snapshot=snapshot, attempt=next_attempt,
                        requirement=requirement,
                    )
                    # 提示词、改后正文都进日志 —— 用户要能在这里直接看到「让它怎么改」和「改成了什么」
                    self._plog(platform, "info",
                               f"— 第 {next_attempt} 轮改写提示词（{len(prompt)} 字）—")
                    self._plog_long(platform, "info", prompt, max_chars=6000)
                    text = await llm.complete(REWRITE_SYSTEM, prompt)
                    cleaned = _clean_essay(text)
                    self._plog(platform, "ok",
                               f"— 第 {next_attempt} 轮改写完成：{len(cleaned.split())} 词 —")
                    self._plog_long(platform, "ok", cleaned, max_chars=6000)
                    return cleaned

            def on_event(event: dict[str, Any]) -> None:
                with self._lock:
                    job = self._jobs_by_id.get(job_id)
                    if job is None:
                        return
                    ev_eid = str(event.get("eid") or "").strip()
                    if ev_eid:
                        job["final_eid"] = ev_eid
                    rec = event.get("record")
                    if event.get("kind") == "attempt.graded" and isinstance(rec, dict):
                        rec_clean = _jsonable(rec)
                        att_no = rec_clean.get("attempt")
                        attempts_list = job.setdefault("attempts", [])
                        replaced = False
                        for idx, existing_rec in enumerate(attempts_list):
                            if existing_rec.get("attempt") == att_no:
                                attempts_list[idx] = rec_clean
                                replaced = True
                                break
                        if not replaced:
                            attempts_list.append(rec_clean)
                    ev_for_log = {k: v for k, v in event.items() if k != "record"}
                    job["events"].append({"at": _now(), **_jsonable(ev_for_log)})
                    del job["events"][:-400]
                    kind = str(event.get("kind") or "")
                    if kind:
                        extra = ""
                        if event.get("score") is not None:
                            extra = f" {event.get('score')} 分"
                        elif event.get("message"):
                            extra = f" {event.get('message')}"
                        lines = self._platform_logs.setdefault("pigai", [])
                        lines.append({
                            "at": _now(),
                            "level": "error" if "fail" in kind else "info",
                            "text": f"· {kind}{extra}"[:600],
                        })
                        del lines[:-PLATFORM_LOG_HISTORY]
                    if event.get("kind") == "attempt.graded":
                        score = event.get("score")
                        if isinstance(score, (int, float)):
                            current = job.get("best_score")
                            job["best_score"] = (
                                score if not isinstance(current, (int, float))
                                else max(current, score)
                            )

            loop = GradeLoop(
                adapter=adapter,
                http=adapter.ctx.client(),
                base="https://www.pigai.org",
                target_score=target, max_attempts=attempts,
                on_event=on_event, rewrite=rewrite,
                word_range=word_range,
                analysis_timeout=analysis_timeout,
                resubmit_without_score=resubmit_without_score,
            )
            result = asyncio.run(loop.run(rid=rid, topic=topic, initial_essay=essay))

            # 落库每一轮（同时把实际提交轮次记进 submissions，便于跨平台统计对齐）
            if runtime.store is not None:
                owner = viewer.user_id if (viewer and viewer.authenticated) else 0
                for rec in result.attempts:
                    try:
                        runtime.store.record_attempt(
                            owner_id=owner, platform=platform, rid=rid,
                            eid=rec.eid, attempt=rec.attempt, snapshot=rec,
                        )
                    except Exception:  # noqa: BLE001
                        log.debug("记录尝试失败", exc_info=True)
                    if int(getattr(rec, "attempt", 0) or 0) >= 1:
                        self._record_console_submission(
                            runtime.store,
                            platform,
                            assignment_id=f"{rid}#{rec.attempt}",
                            ok=bool(rec.eid or rec.graded),
                            score=rec.score,
                            message=f"批改网第 {rec.attempt} 轮交稿（{rec.raw_state or '已提交'}）",
                            raw={"rid": rid, "eid": rec.eid, "attempt": rec.attempt},
                            owner_id=owner,
                        )

            with self._lock:
                job = self._jobs_by_id[job_id]
                job["status"] = "succeeded" if result.stop_reason == "reached" else "failed"
                job["stop_reason"] = result.stop_reason
                job["message"] = result.message
                job["final_eid"] = result.final_eid or job.get("final_eid") or ""
                job["attempts"] = [a.to_dict() for a in result.attempts]
                job["best_score"] = result.best_score
        except Exception as exc:  # noqa: BLE001
            log.exception("评分循环异常")
            with self._lock:
                job = self._jobs_by_id.get(job_id)
                if job is not None:
                    job["status"] = "failed"
                    job["message"] = f"{type(exc).__name__}: {exc}"
        finally:
            if adapter is not None:
                try:
                    asyncio.run(adapter.close())
                except Exception:  # noqa: BLE001
                    pass
            if runtime is not None:
                runtime.close()
            with self._lock:
                job = self._jobs_by_id.get(job_id)
                if job is not None:
                    job["finished_at"] = _now()

    def _write_initial_essay(self, settings: Any, topic: str, word_range: str,
                             page: Any) -> str:
        """没给初始正文时，用大模型按题目要求起草。"""
        from kedaibiao.tasks.llm import LLMAnswerer, LLMConfig

        cfg = LLMConfig.from_env(self._llm_environ())
        if not cfg.enabled:
            return ""
        requirement = getattr(page, "requirement", "") or topic
        prompt = (
            f"作文标题：{topic or '—'}\n"
            f"题目要求：{requirement}\n"
            f"写作页字数区间：{word_range or '120~150'}\n"
            "请写一篇紧扣题目要求、包含题干核心关键词的英语作文：\n"
            "- 严格遵守题目要求中的具体字数区间与分段结构；\n"
            "- 段落衔接自然，使用恰当的逻辑连接词与多样句式；\n"
            "- 只输出英文正文，不要标题、Markdown 或任何解释。"
        )
        try:
            return _clean_essay(asyncio.run(LLMAnswerer(cfg).complete(
                "你是英语写作助手，只输出英文正文，不要标题与解释。", prompt)))
        except Exception:  # noqa: BLE001
            log.warning("起草失败", exc_info=True)
            return ""

    @staticmethod
    def _latest_eid(adapter: Any, rid: str) -> str:
        """按作业号找最新一篇的稿件号。

        控制台「只取分」按钮只知道 rid（作业号），不知道 eid（稿件号）；
        拿空 eid 去请求会得到「没找到作文」。所以缺 eid 时就地查一次列表，
        列表（只含首页）找不到时再回落读写作页的 ``_eid``。
        """
        import asyncio

        try:
            rows = asyncio.run(adapter.list_finished_essays())
        except Exception:  # noqa: BLE001 - 查不到就继续尝试写作页
            rows = []
        for row in rows:
            if str(getattr(row, "rid", "")) == str(rid):
                eid = str(getattr(row, "eid", "") or "")
                if eid:
                    return eid
        if hasattr(adapter, "fetch_assignment_by_rid"):
            try:
                page = asyncio.run(adapter.fetch_assignment_by_rid(rid))
                return str(getattr(page, "eid", "") or "")
            except Exception:  # noqa: BLE001 - 查不到就交给调用方处理
                return ""
        return ""

    def _log_snapshot(self, platform: str, rid: str, eid: str, snap: Any) -> None:
        """把「分数 + 四维 + 总评 + 逐条批注 + 正文」写进平台日志。

        控制台的执行日志面板要能直接看到平台给了什么评价、作文长什么样 ——
        这是判断「按什么改写」的依据，不该只留在界面卡片里。
        """
        data = snap.to_dict() if hasattr(snap, "to_dict") else dict(snap or {})
        score = data.get("score")
        if score is None:
            self._plog(platform, "warn",
                       f"· 取分 {rid}/{eid}：暂无分数（{data.get('raw_state') or '待分析'}）")
            return
        self._plog(platform, "ok",
                   f"· 取分 {rid}/{eid}：{score} / {data.get('full_marks') or '—'} 分"
                   f"（{data.get('raw_state') or '—'}）")
        dims = data.get("dimensions") or []
        if dims:
            self._plog(platform, "info", "  维度：" + "，".join(
                f"{d.get('name')} {round(float(d.get('ratio') or 0) * 100)}%"
                for d in dims
            ))
        overall = str(data.get("overall_comment") or "").strip()
        if overall:
            self._plog_long(platform, "info", "  总评：" + overall)
        feedback = data.get("feedback_lines") or []
        if feedback:
            self._plog(platform, "info", f"  批注 {len(feedback)} 条：")
            for item in feedback[:20]:
                self._plog_long(platform, "info", "    - " + str(item), max_chars=600)
        essay = str(data.get("essay_text") or "").strip()
        if essay:
            self._plog(platform, "info",
                       f"  作文正文（{len(essay.split())} 词）：")
            self._plog_long(platform, "info", essay, max_chars=4000)

    def fetch_essay_grade(self, platform: str, rid: str, eid: str, *,
                          viewer: Viewer | None = None,
                          trigger_analysis: bool = True,
                          account_id: int | None = None) -> dict[str, Any]:
        """手动取一次分数与评价（不提交任何东西）。"""
        scope = self._check_platform(platform)
        assert scope is not None
        if scope != "pigai":
            raise ConsoleError("取分目前只实现了 pigai", kind="not_supported", status=501)
        with self._acquire_platform_module(scope):
            rid = self._normalize_essay_rid(rid)
            adapter, runtime, _ = self._essay_http(scope, viewer, account_id=account_id)
            try:
                from kedaibiao.platforms.pigai import grading

                eid = str(eid or "").strip()
                if not eid:
                    eid = self._latest_eid(adapter, rid)
                    if eid:
                        self._plog(scope, "info", f"· 未给稿件号，自动取最新：{eid}")
                http = adapter.ctx.client()
                if trigger_analysis:
                    snap = asyncio.run(grading.wait_for_grade(
                        adapter, http, base="https://www.pigai.org", rid=rid, eid=eid))
                else:
                    snap = asyncio.run(grading.fetch_snapshot(adapter, rid=rid, eid=eid))
                self._log_snapshot(scope, rid, eid, snap)
                return snap.to_dict()
            finally:
                asyncio.run(adapter.close())
                runtime.close()

    def wait_essay_grade(
        self, rid: str, eid: str = "", *, platform: str = "pigai",
        timeout: float = 180.0, viewer: Viewer | None = None,
        account_id: int | None = None,
    ) -> dict[str, Any]:
        """**再等一段时间的批改结果**（不重新提交）。

        评分循环以 ``stop_reason=timeout`` 停下后，用户可以带着稿件号再等 N 秒，
        或者直接取一次分。超时**不抛 502** —— 返回 ``timed_out=True`` 让前端继续问用户。
        """
        scope = self._check_platform(platform)
        assert scope is not None
        if scope != "pigai":
            raise ConsoleError("等分目前只实现了 pigai", kind="not_supported", status=501)
        with self._acquire_platform_module(scope):
            rid = self._normalize_essay_rid(rid)
            if not rid:
                raise ConsoleError("缺少作业号 rid", kind="bad_request", status=400)
            timeout = float(timeout or 180.0)
            if not (5.0 <= timeout <= 1800.0):
                raise ConsoleError("等待时长要在 5~1800 秒之间", kind="bad_request", status=400)

            from kedaibiao.platforms.pigai import grading

            adapter, runtime, _ = self._essay_http(scope, viewer, account_id=account_id)
            try:
                eid = str(eid or "").strip()
                if not eid:
                    eid = self._latest_eid(adapter, rid)
                http = adapter.ctx.client()
                self._plog(scope, "info", f"$ 等批改 {rid}/{eid or '—'} 最多 {timeout:.0f}s")
                try:
                    snap = asyncio.run(grading.wait_for_grade(
                        adapter, http, base="https://www.pigai.org",
                        rid=rid, eid=eid, timeout=timeout,
                    ))
                except grading.AnalysisTimeout as exc:
                    self._plog(scope, "warn", f"· 仍未出分（{exc}），可以继续等或手动获取")
                    return {
                        "rid": rid, "eid": eid, "graded": False, "timed_out": True,
                        "message": f"{exc}。稿子已经交了，只是还没批完；可以再等一段或稍后手动获取。",
                    }
                out = snap.to_dict()
                out.update({"timed_out": False})
                self._log_snapshot(scope, rid, eid, snap)
                self._plog(scope, "ok",
                           f"→ 出分 {out.get('score') if out.get('graded') else '未出分'}"
                           f"（{out.get('raw_state') or '—'}）")
                return out
            finally:
                with contextlib.suppress(Exception):
                    asyncio.run(adapter.close())
                runtime.close()

    def essay_history(self, rid: str, *, platform: str = "pigai",
                      viewer: Viewer | None = None) -> dict[str, Any]:
        """某作业的历史提交记录（每一轮的分数与批注）。"""
        rid = self._normalize_essay_rid(rid)
        owner = (viewer or Viewer()).owner_filter(None)
        if not self._db_path().is_file():
            return {"rid": rid, "attempts": []}
        rows = self._read(lambda h: h.store.attempts_for(
            rid, owner_id=owner, platform=platform))
        return {"rid": rid, "platform": platform, "attempts": rows}

    # -- 单个作业：详情与提交 ---------------------------------------------

    def assignment_detail(
        self, platform: str, assignment_id: str, *, viewer: Viewer | None = None
    ) -> dict[str, Any]:
        """作业详情（控制台双击作业行时调用）。走通用动作，返回展示信封。"""
        if not str(assignment_id or "").strip():
            raise ConsoleError("缺少任务号", kind="bad_request", status=400)
        return self.run_action(
            platform, "detail", {"assignment_id": str(assignment_id).strip()}, viewer=viewer
        )

    def submit_assignment(
        self,
        platform: str,
        assignment_id: str,
        *,
        viewer: Viewer | None = None,
        confirm: bool = False,
        overrides: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """针对**单个作业**作答并提交。

        ``confirm=False``（默认）= 只规划不提交，返回「打算交什么」。
        ``confirm=True`` 才会真的调平台的写接口。

        ``overrides`` 是人工在控制台上改过的答案（只对 ``confirm=True`` 生效）：
        ``[{"index": 1, "choices": [2]}, {"index": 3, "text": "……"}]``，
        ``index`` 是干跑计划里的题号（1 起）。改过的题按 ``manual`` 处理、
        置信度记 1.0 —— 人已经亲眼看过了，不再由阈值拦；没改的题照旧受
        两条硬门槛约束。

        平台没实现提交时**明确拒绝**（501 not_supported），而不是假装成功 ——
        现在 pigai 仍是 ``capabilities.submit = False``；unipus 已实现但不能真交
        （默认干跑，真发要 ``submit_live``）。
        """
        scope = self._check_platform(platform)
        assert scope is not None
        overrides = _normalise_answer_overrides(overrides)
        cls: Any = adapters.get(scope)
        caps = getattr(cls, "capabilities", None)
        display = getattr(cls, "display_name", None) or scope
        if caps is not None and not getattr(caps, "submit", False):
            raise ConsoleError(
                f"{display} 尚未实现提交（capabilities.submit = False）。"
                f"当前平台只能读数据；提交需要先按真实抓包实现该平台的写接口。",
                kind="not_supported", status=501,
            )

        assignment_id = str(assignment_id or "").strip()
        if not assignment_id:
            raise ConsoleError("缺少任务号", kind="bad_request", status=400)

        edited = f"，人工改过 {len(overrides)} 题" if overrides else ""
        self._plog(
            scope,
            "info",
            f"$ 提交 {assignment_id}（{'真交，不可逆' if confirm else '干跑，不提交'}{edited}）",
        )
        try:
            result = asyncio.run(
                self._submit_one(
                    scope, assignment_id, viewer=viewer, confirm=confirm, overrides=overrides
                )
            )
        except ConsoleError as exc:
            self._plog(scope, "error", f"✗ 提交 {assignment_id}：{exc}")
            raise
        except Exception as exc:  # noqa: BLE001
            self._plog(scope, "error",
                       f"✗ 提交 {assignment_id}：{type(exc).__name__}: {exc}")
            expired = _session_expired_error(exc)
            if expired is not None:
                raise expired from exc
            raise
        if isinstance(result, dict):
            if result.get("dry_run", True) is False or result.get("submitted") is not None:
                self._plog(scope, "ok",
                           f"→ 提交完成 submitted={result.get('submitted')} "
                           f"finish={result.get('server_finish')}")
            else:
                self._plog(scope, "ok",
                           f"→ 干跑 {result.get('question_count', '?')} 题，"
                           f"有答案 {result.get('answered', '?')} 题")
        return result

    # -- 复核过的提交计划 -------------------------------------------------

    @staticmethod
    def _plan_key(owner_id: int, platform: str, assignment_id: str) -> str:
        return f"{owner_id}|{platform}|{assignment_id}"

    def _remember_submit_plan(self, key: str, plan: dict[str, Any]) -> None:
        """把干跑算出的答案单存下来，供随后的「确认真提交」原样复用。"""
        rows = _answer_rows_from_plan(list(plan.get("answers") or []))
        with self._lock:
            self._submit_plans[key] = {"at": time.time(), "rows": rows}

    def _cached_answers(
        self, key: str, questions: list[Any]
    ) -> list[Answer] | None:
        """取回人看过的那份答案单；题目对不上就作废。

        为什么要校验题干前缀：计划是按**题序**匹配的，如果这中间平台换了题
        （或者用户切了作业），按下标硬套就是「把答案填到别的题上」。宁可重算。
        """
        with self._lock:
            entry = self._submit_plans.get(key)
            if entry is None:
                return None
            if time.time() - float(entry.get("at") or 0.0) > SUBMIT_PLAN_TTL_SECONDS:
                self._submit_plans.pop(key, None)
                return None
            rows = list(entry.get("rows") or [])
        if len(rows) != len(questions):
            return None
        answers: list[Answer] = []
        for index, (row, question) in enumerate(zip(rows, questions, strict=True), start=1):
            if row.get("index") != index:
                return None
            stem_key = str(row.get("stem_key") or "")
            if stem_key and _plan_stem_key(question.stem) != stem_key:
                return None
            try:
                source = AnswerSource(str(row.get("source") or "unknown"))
            except ValueError:
                source = AnswerSource.UNKNOWN
            answers.append(
                Answer(
                    question=question,
                    choices=list(row.get("choices") or []),
                    text=str(row.get("text") or ""),
                    source=source,
                    confidence=float(row.get("confidence") or 0.0),
                )
            )
        return answers

    async def _missing_assignment_hint(
        self,
        adapter: Any,
        platform: str,
        assignment_id: str,
        skipped_courses: list[str],
    ) -> str:
        """作业在列表里定位不到时，尽量说清「为什么」。

        典型场景（品课实测 2026-10-26）：作业所属课程已结束/归档，列表接口对
        那门课回 6569，作业本身却是**过期**状态 —— 用户看到「找不到作业」会
        以为是程序问题。这里再探一次详情，把过期/已提交讲清楚。
        """
        probe = getattr(adapter, "fetch_submission_state", None)
        if probe is not None:
            try:
                from kedaibiao.core.models import Assignment as _A

                state = await probe(_A(remote_id=assignment_id, title=""))
                if getattr(state, "expired", False):
                    return (
                        f"作业 {assignment_id} 已过期（平台 expired=true），交不上去。"
                        "过期的作业仍在列表里显示，但平台不再接受作答。"
                    )
                if getattr(state, "submitted", False):
                    return f"作业 {assignment_id} 平台显示已提交（submitted=true），不需要再交。"
            except Exception:  # noqa: BLE001 - 探测失败就退回通用文案
                log.debug("探测作业状态失败", exc_info=True)
        if skipped_courses:
            return (
                f"在 {platform} 里找不到作业 {assignment_id!r}；"
                f"有 {len(skipped_courses)} 门课程读取失败（例：{skipped_courses[0]}），"
                "作业可能属于已结束/归档的课程。"
            )
        return ""

    async def _submit_one(
        self,
        platform: str,
        assignment_id: str,
        *,
        viewer: Viewer | None,
        confirm: bool,
        overrides: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        creds, cookie_file = self._resolve_login(platform, viewer)
        settings = load_settings(root=self.root, environ=self.environ)
        owner_id = viewer.user_id if (viewer and viewer.authenticated) else 0
        runtime = build_runtime(
            # 大模型这类「控制台可改」的配置要叠进来，动作层才能看到界面上的值
            root=self.root, environ=self._llm_environ(), cookie_file=cookie_file,
            owner_id=owner_id,
        )
        adapter: Any = None
        try:
            adapter = runtime.make_adapter(platform)
            restore_adapter_session(adapter, cookie_file)
            if not await adapter.refresh_session(creds):
                detail = _text_or_empty(getattr(adapter, "last_session_error", ""))
                raise ConsoleError(
                    f"{platform} 登录失败（会话可能已失效，请到「账号」页重新登录）"
                    + (f"：{detail}" if detail else ""),
                    kind=PLATFORM_ERROR, status=502,
                )

            target = None
            skipped_courses: list[str] = []
            for course in await adapter.list_courses():
                try:
                    items = await adapter.list_assignments(course)
                except Exception as exc:  # noqa: BLE001 - 单门课失败不该让整次定位失败
                    allowed = getattr(adapter, "skippable_course_errors", ())
                    if allowed and isinstance(exc, allowed):
                        # 品课 6569「课程不存在」就属于这种：课程已归档/换班，
                        # 其它课程里的作业仍要能定位到。
                        skipped_courses.append(f"{course.name or course.remote_id}（{exc}）")
                        self._plog(platform, "warn",
                                   f"! 课程读取失败已跳过：{course.name or course.remote_id}")
                        continue
                    raise
                for item in items:
                    if item.remote_id == assignment_id:
                        target = item
                        break
                if target is not None:
                    break
            if target is None:
                hint = await self._missing_assignment_hint(
                    adapter, platform, assignment_id, skipped_courses
                )
                raise ConsoleError(
                    hint or f"在 {platform} 里找不到作业 {assignment_id!r}",
                    kind="not_found", status=404,
                )

            # 平台侧已过期就别再花时间出计划：过期作业在列表里仍会显示，
            # 但平台不接受作答（品课实测：expired=true 与 submitted 独立）。
            state_probe = getattr(adapter, "fetch_submission_state", None)
            if state_probe is not None and target is not None:
                try:
                    state = await state_probe(target)
                except Exception:  # noqa: BLE001 - 探测失败不拦（提交时还有守卫）
                    state = None
                if getattr(state, "expired", False):
                    deadline_text = _text_or_empty(str(getattr(target, "deadline", "") or ""))
                    raise ConsoleError(
                        f"作业 {assignment_id!r} 已过期，平台不再接受作答"
                        + (f"（截止 {deadline_text}）" if deadline_text else "")
                        + "。它仍会出现在列表里，但已经交不上去。",
                        kind="bad_request", status=400,
                    )

            # 原生作答链路的平台（U校园 / iTEST）：取题/交卷都在原生链路里做，
            # 不走通用的 fetch_questions → answerer → submit 三段式。
            if getattr(adapter, "native_submit_flow", False):
                if overrides:
                    raise ConsoleError(
                        "这个平台走原生提交链路（取题/交卷都在平台页面里完成），"
                        "不支持在控制台逐题改答案；请到平台页面里改。",
                        kind="bad_request",
                        status=400,
                    )
                if not confirm:
                    plan = await adapter.native_plan(assignment_id)
                    plan.setdefault("title", target.title)
                    # 原生链路里 unipus 自己挂了信封；iTEST 没有，这里补齐。
                    if "kind" not in plan:
                        plan.update(_submit_plan_envelope(plan, assignment_id))
                    return plan
                answer_overrides: dict[str, list[str]] = {}
                if self.llm_status().get("enabled") and hasattr(adapter, "native_plan"):
                    try:
                        plan = await adapter.native_plan(assignment_id)
                        if self._missing_subjective_rows(plan):
                            answer_overrides = await self._llm_fill_group(
                                "",
                                adapter,
                                {"assignment_id": assignment_id, "name": target.title, "type_label": ""},
                                plan=plan,
                                platform=platform,
                            )
                    except Exception as exc:  # noqa: BLE001 - 单题提交大模型失败时记录日志并由后续提交决定
                        self._plog(
                            platform, "warn",
                            f"· 单题大模型补答失败（{type(exc).__name__}: {exc}）",
                        )
                if answer_overrides:
                    result = await adapter.native_submit(
                        assignment_id, answer_overrides=answer_overrides
                    )
                else:
                    result = await adapter.native_submit(assignment_id)
                result.setdefault("title", target.title)
                self._record_console_submission(
                    runtime.store,
                    platform,
                    assignment_id=assignment_id,
                    ok=bool(result.get("ok", result.get("accepted", True))),
                    score=result.get("score") if isinstance(result.get("score"), (int, float)) else None,
                    message=str(result.get("message") or target.title or ""),
                    raw={"code": result.get("code"), "score_pct": result.get("score_pct"), "server_finish": result.get("server_finish")},
                    owner_id=owner_id,
                )
                if "kind" not in result:
                    result.update(_submit_result_envelope(result, assignment_id))
                return result

            questions = list(target.questions)
            if not questions and getattr(adapter.capabilities, "fetch_questions", False):
                questions = await adapter.fetch_questions(target)
            if not questions:
                raise ConsoleError(
                    (
                        "批改网没有取题目接口（fetch_questions=False），通用提交拿不到题。"
                        "它的提交走「作业页 → 该行『评分循环』」：读稿件 / 交正文 /"
                        " 等批改 / 改写重交。"
                        if platform == "pigai"
                        else "没有取到题目，无法作答"
                    ), kind="bad_request", status=400
                )

            # 控制台是**人工复核**，不是自动批跑：低于阈值的候选答案不能丢，
            # 否则人看到的是「没答出来」，实际模型可能给了 0.7 的猜测。
            plan_key = self._plan_key(owner_id, platform, assignment_id)
            answers: list[Any] | None = None
            if confirm:
                # 真提交优先复用「人刚才看过的那份计划」：重跑答题链会让答案
                # 换一套，甚至冒出新的低置信度题，门槛看起来像在随机闪。
                answers = self._cached_answers(plan_key, questions)
                if answers is not None:
                    self._plog(platform, "info", "复用复核时的那份计划（答案未被重新生成）")
            if answers is None:
                answers = await _ask_for_review(runtime.pipeline.answerer, questions)
            if confirm and overrides:
                # 人工在控制台上改过答案：写回这份作答列表，再走同一套硬门槛。
                _apply_answer_overrides(answers, overrides)
            answerable = [a for a in answers if not a.is_empty()]
            weakest = min((a.confidence for a in answerable), default=0.0)
            plan = {
                "platform": platform,
                "assignment_id": assignment_id,
                "title": target.title,
                "question_count": len(questions),
                "answered": len(answerable),
                "min_confidence": round(weakest, 4),
                "threshold": runtime.settings.min_confidence,
                "dry_run": not confirm,
                # 控制台据此把干跑计划渲染成「可以逐题改答案」的编辑器。
                # 原生链路（iTEST / U校园）的计划形状不同，不置这个标志。
                "editable": True,
                "answers": [
                    {
                        "index": i + 1,
                        "stem": (a.question.stem or "")[:120],
                        "type": a.question.type.value,
                        "options": list(a.question.options),
                        "choices": a.choices,
                        "text": a.text,
                        # 给人看的答案（"A. 甲" / "A. 甲 / C. 丙"）：机器字段
                        # choices 仍是下标，但 CLI、日志、回退表格都不该出现裸 0。
                        "answer_text": answer_letters(
                            a.choices, a.question.options
                        ) or a.text.strip(),
                        "source": a.source.value,
                        "confidence": a.confidence,
                        "needs_human": a.confidence < runtime.settings.min_confidence,
                    }
                    for i, a in enumerate(answers)
                ],
            }

            if not confirm:
                plan["submitted"] = False
                note = "这是干跑结果，没有向平台提交任何内容。确认无误后带 confirm=true 再调用。"
                gate = ""
                if getattr(adapter, "allow_submit", True) is False:
                    # 只有这个平台「真的会被闸门拦住」时才提示，否则说明是错的。
                    gate = _text_or_empty(getattr(adapter, "submit_gate_hint", ""))
                if gate:
                    # 这个平台「真提交」只会存草稿：必须在点击之前说清楚，
                    # 否则用户会以为按钮没生效。
                    note += f"\n注意：{gate}"
                    plan["submit_gate"] = gate
                plan["note"] = note
                # 存下这份答案单：下一步「确认真提交」原样复用它。
                self._remember_submit_plan(plan_key, plan)
                plan.update(_submit_plan_envelope(plan, assignment_id))
                return plan

            if not answerable:
                raise ConsoleError("一题都没答出来，拒绝提交", kind="bad_request", status=400)
            if weakest < runtime.settings.min_confidence:
                raise ConsoleError(
                    f"最低置信度 {weakest:.2f} 低于阈值 {runtime.settings.min_confidence:.2f}，"
                    f"拒绝提交（宁可交白卷也不交错答案）。"
                    f"回到「提交计划」里把标了「需人工确认」的题核对一遍 —— "
                    f"改过或勾了「我确认这题」的题会以人工答案提交，不受这条门槛约束。",
                    kind="bad_request", status=400,
                )

            result = await adapter.submit(target, answers)
            if runtime.store is not None:
                runtime.store.record_submission(
                    platform, result, owner_id=owner_id
                )
            if result.ok:
                self._record_console_bank(
                    getattr(runtime, "bank", None), platform, answers, owner_id=owner_id
                )
            plan["submitted"] = True
            plan["ok"] = result.ok
            plan["score"] = result.score
            plan["message"] = result.message
            # 顶层也带一份：前端据此把列表里的行标成「已完成」。
            plan["server_finish"] = (result.raw or {}).get("server_finish")
            # 结果也走展示信封：没有 message 的平台、或只交了草稿的情况，
            # 用户都要能在抽屉里一眼看清「到底交没交」。
            plan.update(
                _submit_result_envelope(
                    {
                        "submitted": result.ok,
                        "ok": result.ok,
                        "score": result.score,
                        "message": result.message,
                        "server_finish": (result.raw or {}).get("server_finish"),
                    },
                    assignment_id,
                )
            )
            return plan
        finally:
            if adapter is not None:
                try:
                    persist_http_cookies(adapter, settings)
                    save_adapter_session(adapter, cookie_file)
                except Exception:  # noqa: BLE001
                    log.debug("保存会话失败", exc_info=True)
                await adapter.close()
            runtime.close()

    # -- 品课：计划 → 人工复核 → 提交 -------------------------------------

    def pinco_plan(
        self, viewer: Viewer | None = None, *, course: str = "", limit: int = 0
    ) -> dict[str, Any]:
        """把品课「要交什么」整理成一份可复核的计划（**全程只读**）。

        返回 ``kind=table`` 的信封，一行一个作业/学习任务（状态、阻断原因、
        题目数、该作业的内容哈希短码）；信封顶层的 ``digest`` 是整份计划的
        **内容哈希**，人工复核无误后必须原样带回 :meth:`pinco_submit_reviewed`。

        为什么分成「计划」与「提交」两步：品课的 ``submit()`` 里钉着一条守卫 ——
        没有登记过人工复核的计划一律拒绝执行。这条链路就是那条守卫要求的
        正确用法：先看计划，再确认，最后才发写请求。
        """
        with self._acquire_platform_module(PINCO):
            try:
                return asyncio.run(
                    self._pinco_plan_async(viewer=viewer, course=course, limit=limit)
                )
            except ConsoleError as exc:
                self._plog(PINCO, "error", f"✗ 生成品课提交计划：{exc}")
                raise

    async def _pinco_plan_async(
        self, *, viewer: Viewer | None, course: str, limit: int
    ) -> dict[str, Any]:
        self._plog(
            PINCO, "info", f"$ 生成品课提交计划（course={course!r}，limit={limit}）"
        )
        adapter, runtime, cookie_file, _owner_id, settings = await self._pinco_open(
            viewer, "生成计划"
        )
        try:
            plan = await self._pinco_replan(adapter, course=course, limit=limit)
        finally:
            await self._pinco_close(adapter, runtime, cookie_file, settings)
        out = self._pinco_envelope(plan, course=course, limit=limit)
        self._plog(PINCO, "ok", f"→ {plan.summary()}（digest={out['digest']}）")
        return out

    def pinco_submit_reviewed(
        self,
        viewer: Viewer | None = None,
        assignment_id: str = "",
        plan_digest: str = "",
        *,
        course: str = "",
        limit: int = 0,
    ) -> dict[str, Any]:
        """提交**人工复核过**的那个作业。

        ``plan_digest`` 必须是 :meth:`pinco_plan` 信封里那个完整 ``digest``。
        这里会重新抓一遍计划、比对内容哈希：

        - 一致 → ``confirm_plan(plan)`` 登记复核凭证，再从计划里还原答案并提交；
        - 不一致 → 400「计划已变化，请重新生成并复核」，**不会**按新内容偷偷交。

        提交协议已于 2026-10-28 由学生端调用点 + 一次真实提交确认：
        「逐题保存答案 → 回读校验 → 提交（请求体只有 studentHomeworkId）」。
        ``submit_payload_confirmed`` 仍是可关闭的闸门（测试/保守场景用）。
        """
        with self._acquire_platform_module(PINCO):
            assignment_id = str(assignment_id or "").strip()
            plan_digest = str(plan_digest or "").strip()
            if not assignment_id:
                raise ConsoleError("缺少任务号", kind="bad_request", status=400)
            if not plan_digest:
                raise ConsoleError(
                    "缺少计划 digest：先调 /api/platforms/pinco/plan 生成计划并复核，"
                    "再把它信封里的 digest 原样带回。",
                    kind="bad_request",
                    status=400,
                )
            self._plog(
                PINCO,
                "info",
                f"$ 提交 {assignment_id}（已复核计划 digest={plan_digest}）",
            )
            try:
                out = asyncio.run(
                    self._pinco_submit_reviewed_async(
                        viewer=viewer,
                        assignment_id=assignment_id,
                        plan_digest=plan_digest,
                        course=course,
                        limit=limit,
                    )
                )
            except ConsoleError as exc:
                self._plog(PINCO, "error", f"✗ 提交 {assignment_id}：{exc}")
                raise
            if out.get("ok"):
                self._plog(PINCO, "ok", f"→ 提交 {assignment_id} 完成 score={out.get('score')}")
            else:
                self._plog(
                    PINCO, "error", f"✗ 提交 {assignment_id} 结果不明：{out.get('message')}"
                )
            return out

    async def _pinco_submit_reviewed_async(
        self,
        *,
        viewer: Viewer | None,
        assignment_id: str,
        plan_digest: str,
        course: str,
        limit: int,
    ) -> dict[str, Any]:
        """复核 → 提交的异步主体（同步入口用 ``asyncio.run`` 包一层）。"""
        from kedaibiao.platforms.pinco.guard import SubmissionRefused
        from kedaibiao.platforms.pinco.models import PlanState

        adapter, runtime, cookie_file, owner_id, settings = await self._pinco_open(
            viewer, "提交前重新生成计划"
        )
        try:
            # 1) 重新 plan：这一遍既是「取最新内容」，也是 digest 的比对基准。
            plan = await self._pinco_replan(adapter, course=course, limit=limit)
            current = _pinco_content_digest(plan)
            if current != plan_digest:
                raise ConsoleError(
                    "计划已变化，请重新生成并复核"
                    f"（复核时 digest={plan_digest}，现在 digest={current}）。"
                    "复核之后题目或答案变过，旧的那份不能再用来提交。",
                    kind="bad_request",
                    status=400,
                )

            # 2) 登记复核凭证 —— 不登记的话 adapter.submit() 里第一道守卫就会拒绝。
            try:
                adapter.confirm_plan(plan)
            except SubmissionRefused as exc:
                raise self._pinco_error(exc, "登记复核计划") from exc

            item = plan.find(assignment_id)
            if item is None:
                raise ConsoleError(
                    f"作业 {assignment_id!r} 不在复核过的计划里，请重新生成计划并复核",
                    kind="bad_request",
                    status=400,
                )
            if item.state is PlanState.NEEDS_HUMAN:
                detail = "；".join(
                    f"{(q.stem.strip() or q.remote_id or '<无题干>')[:30]}（{q.reason}）"
                    for q in item.human_questions[:5]
                )
                raise ConsoleError(
                    f"作业 {assignment_id!r} 里有需要人工处理的题，整份作业不能自动提交："
                    f"{detail or item.reason or '有题目需要人工'}",
                    kind="bad_request",
                    status=400,
                )
            if item.state is not PlanState.PLANNED:
                raise ConsoleError(
                    f"作业 {assignment_id!r} 在计划里的状态是 {item.state.value}"
                    f"（{item.reason or '没有说明'}），只有 planned 的作业才允许提交",
                    kind="bad_request",
                    status=400,
                )

            # 3) 从复核过的计划项还原「作业 + 答案」，再交给平台适配器。
            assignment, answers = _pinco_submission_payload(item)
            try:
                result = await adapter.submit(assignment, answers)
            except SubmissionRefused as exc:
                raise self._pinco_error(exc, "提交") from exc
            except ConsoleError:
                raise
            except Exception as exc:  # noqa: BLE001 - 全部翻成受控错误再上抛
                raise self._pinco_submit_error(adapter, exc) from exc

            store = getattr(runtime, "store", None)
            if store is not None:
                try:
                    store.record_submission(PINCO, result, owner_id=owner_id)
                except Exception:  # noqa: BLE001 - 留痕失败不该把「已提交」变成 500
                    log.warning("品课提交留痕失败：%s", assignment_id, exc_info=True)
            if result.ok:
                self._record_console_bank(
                    getattr(runtime, "bank", None), PINCO, answers, owner_id=owner_id
                )
            answered = sum(1 for answer in answers if not answer.is_empty())
            return {
                "platform": PINCO,
                "action": "pinco-submit-reviewed",
                "assignment_id": assignment_id,
                "title": item.title,
                "course": item.course_name,
                "digest": plan_digest,
                "state": item.state.value,
                "submitted": True,
                "ok": bool(result.ok),
                "score": result.score,
                "message": result.message,
                "question_count": len(answers),
                "answered": answered,
            }
        finally:
            await self._pinco_close(adapter, runtime, cookie_file, settings)

    # -- 品课：内部辅助 ---------------------------------------------------

    async def _pinco_open(
        self, viewer: Viewer | None, what: str
    ) -> tuple[Any, Any, str, int, Any]:
        """建一个**已登录**的品课适配器，返回 (adapter, runtime, cookie_file,
        owner_id, settings)。

        每次都新建：品课的复核凭证 ``ReviewedPlan`` 只活在适配器实例里 ——
        「计划」和「提交」必须是两次独立调用、各自重新 plan，这样「复核之后
        计划变了」才可能被 digest 比对发现。共用一个长生命周期适配器反而
        会把两次请求之间的变化藏起来。
        """
        if PINCO not in adapters:
            raise ConsoleError(
                "品课（pinco）适配器没有加载：无法生成提交计划。",
                kind="not_supported",
                status=501,
            )
        cls: Any = adapters.get(PINCO)
        if not hasattr(cls, "plan") or not hasattr(cls, "confirm_plan"):
            raise ConsoleError(
                "当前品课适配器没有实现 plan()/confirm_plan()，这条链路不可用。",
                kind="not_supported",
                status=501,
            )
        creds, cookie_file = self._resolve_login(PINCO, viewer)
        settings = load_settings(root=self.root, environ=self.environ)
        owner_id = viewer.user_id if (viewer and viewer.authenticated) else 0
        runtime = self._make_runtime(
            root=self.root,
            environ=self._llm_environ(),
            cookie_file=cookie_file,
            owner_id=owner_id,
        )
        adapter: Any = None
        try:
            adapter = runtime.make_adapter(PINCO)
            restore_adapter_session(adapter, cookie_file)
            if not await adapter.refresh_session(creds):
                raise ConsoleError(
                    f"品课登录失败：{what}前需要先到「账号」页重新登录一次"
                    "（会话可能已失效，密码登录只解决身份层，业务接口还要求浏览器会话）。",
                    kind=PLATFORM_ERROR,
                    status=502,
                )
            return adapter, runtime, cookie_file, owner_id, settings
        except BaseException:
            if adapter is not None:
                with contextlib.suppress(Exception):
                    await adapter.close()
            with contextlib.suppress(Exception):
                runtime.close()
            raise

    async def _pinco_close(
        self, adapter: Any, runtime: Any, cookie_file: str, settings: Any
    ) -> None:
        """收尾：先落盘会话，再关适配器与运行时。落盘失败不影响本次结果。"""
        if adapter is not None:
            try:
                persist_http_cookies(adapter, settings)
                save_adapter_session(adapter, cookie_file)
            except Exception:  # noqa: BLE001
                log.debug("保存品课会话失败", exc_info=True)
            with contextlib.suppress(Exception):
                await adapter.close()
        if runtime is not None:
            with contextlib.suppress(Exception):
                runtime.close()

    async def _pinco_replan(self, adapter: Any, *, course: str, limit: int) -> Any:
        """抓一遍并产出计划（只读），再按课程过滤。两次入口共用这一段。

        ``limit`` 是**任务数上限**（0 = 不限制），直接交给平台的 ``plan()`` ——
        过滤必须发生在抓取阶段，否则「只看前 5 个」在复核时看到的和在提交时
        抓到的会是两份不同的东西。
        """
        try:
            plan = await adapter.plan(max_assignments=max(0, int(limit or 0)))
        except ConsoleError:
            raise
        except Exception as exc:  # noqa: BLE001 - 平台异常统一翻成受控错误
            raise self._pinco_error(exc, "生成计划") from exc
        return self._pinco_filter_plan(plan, course)

    @staticmethod
    def _pinco_filter_plan(plan: Any, course: str) -> Any:
        """按课程过滤计划，并**重新盖章**。

        为什么要重新 ``seal()``：计划的 digest 描述的是「用户复核过的那部分
        内容」。过滤掉别的课程之后还带着旧哈希，提交端的 digest 比对就会
        对不上 —— 那不是安全，只是把用户卡死。
        """
        needle = (course or "").strip().lower()
        if not needle:
            return plan
        from kedaibiao.platforms.pinco.models import PlanState

        def matches(item: Any) -> bool:
            fields = [item.course_name or "", item.assignment_id or ""]
            if item.state is PlanState.FAILED:
                # 整门课都没抓下来时 course_name 就是课名，title 也是课名
                fields.append(item.title or "")
            return any(needle in str(value).lower() for value in fields)

        plan.assignments = [item for item in plan.assignments if matches(item)]
        if not plan.assignments:
            raise ConsoleError(
                f"没有匹配的课程（course={course!r}）", kind="bad_request", status=400
            )
        return plan.seal()

    @staticmethod
    def _pinco_error(exc: BaseException, action: str) -> ConsoleError:
        """把品课异常翻成控制台错误（守住守卫的原因码）。"""
        from kedaibiao.platforms.pinco.guard import SubmissionRefused

        if isinstance(exc, SubmissionRefused):
            return ConsoleError(
                f"{action}被提交守卫拦下：[{exc.reason}] {exc.message}",
                kind="submission_refused",
                status=409,
            )
        if isinstance(exc, ConsoleError):
            return exc
        return ConsoleError(
            f"{action}失败：{_friendly_platform_error(PINCO, exc)}",
            kind=PLATFORM_ERROR,
            status=502,
        )

    @staticmethod
    def _pinco_submit_error(adapter: Any, exc: BaseException) -> ConsoleError:
        """提交阶段的异常 → 控制台错误。

        「提交报文结构还没被真实样本确认」是**已知且故意的**闸门，不是故障：
        它必须变 ``not_supported`` 的清楚中文，而不是一个 ``pinco error``。
        """
        if not getattr(adapter, "submit_payload_confirmed", True):
            return ConsoleError(
                "品课提交未执行：submit_payload_confirmed 被显式关闭"
                "（保守模式下拒绝发出写请求）。协议本身已确认："
                "逐题保存答案 → 回读校验 → 提交。"
                f"（原始信息：{exc}）",
                kind="not_supported",
                status=501,
            )
        return ConsoleService._pinco_error(exc, "提交")

    @staticmethod
    def _pinco_envelope(plan: Any, *, course: str, limit: int) -> dict[str, Any]:
        """把计划渲染成控制台表格信封。

        行里放「能扫一眼做判断」的东西：状态、阻断原因、题目数、该作业的
        内容哈希短码；完整 digest 放顶层（提交时要原样带回）。
        """
        rows: list[dict[str, Any]] = []
        for item in plan.assignments:
            digest = item.content_digest() if item.state.value == "planned" else ""
            rows.append(
                {
                    "state": item.state.value,
                    "state_label": _PINCO_STATE_LABELS.get(
                        item.state.value, item.state.value
                    ),
                    "title": item.title,
                    "assignment_id": item.assignment_id,
                    "course": item.course_name or "—",
                    "kind": item.kind.value,
                    "question_count": len(item.questions),
                    "human_count": len(item.human_questions),
                    "digest": _pinco_short(digest),
                    "reason": item.reason or "—",
                }
            )
        digest = _pinco_content_digest(plan)
        out = table(
            platform=PINCO,
            action="pinco-plan",
            label="品课提交计划",
            title=f"品课提交计划（{len(rows)} 项，可提交 {len(plan.planned)}）",
            columns=[
                column("state_label", "状态"),
                column("title", "作业名"),
                column("assignment_id", "任务号", mono=True),
                column("course", "课程"),
                column("question_count", "题目数"),
                column("human_count", "待人工"),
                column("digest", "内容哈希", mono=True),
                column("reason", "说明"),
            ],
            rows=rows,
            note=(
                "本接口只读，没有向平台发出任何写请求。复核这张表无误后，"
                "带下面这个 digest 调 POST /api/platforms/pinco/submit-reviewed "
                "才会提交；提交前会重新抓一遍计划，内容对不上就整份拒绝。"
            ),
            empty_hint="没有抓到需要处理的作业或学习任务。",
        )
        out.update(
            {
                # 前端要原样带回的那个值（内容哈希，不含生成时间）
                "digest": digest,
                # 计划自身的盖章哈希：含 created_at，只用于排查，别拿来做比对
                "sealed_digest": plan.digest,
                "summary": plan.summary(),
                "counts": {
                    "total": len(plan.assignments),
                    "planned": len(plan.planned),
                    "needs_human": len(plan.needs_human),
                    "skipped": len(plan.skipped),
                    "failed": len(plan.failed),
                },
                "human_reasons": plan.human_reason_counts(),
                "created_at": plan.created_at.isoformat(timespec="seconds"),
                "course": course,
                "limit": limit,
            }
        )
        return out

    # -- 触发跑批 ---------------------------------------------------------

    def start_run(
        self,
        platform: str,
        *,
        live: bool = False,
        limit: int = 0,
        kinds: list[str] | None = None,
        viewer: Viewer | None = None,
        account_id: int | None = None,
    ) -> dict[str, Any]:
        """校验并启动一次跑批。校验全部前置，支持多账号并发（按平台+账号隔离锁）。"""
        if platform not in adapters:
            known = ", ".join(adapters.names()) or "<未注册任何适配器>"
            raise ConsoleError(
                f"未注册的平台: {platform!r}；已注册: {known}",
                kind="unknown_platform", status=404,
            )

        with self._acquire_platform_module(platform):
            cls: Any = adapters.get(platform)
            caps = getattr(cls, "capabilities", None)

            if live:
                if caps is not None and not getattr(caps, "submit", False):
                    raise ConsoleError(
                        f"{getattr(cls, 'display_name', platform)} 本阶段不支持提交"
                        f"（capabilities.submit = False），不能以 live 模式运行。",
                        kind="bad_request", status=400,
                    )

            # 干跑也要登录（要拉课程才能规划），所以凭据一律前置校验 ——
            # 放在这里比让后台线程抛异常再标 failed 更容易排查。
            creds, cookie_file = self._resolve_login(platform, viewer, account_id=account_id)
            acct_meta = self._active_account_meta(platform, viewer, account_id=account_id)
            owner_id = viewer.user_id if (viewer and viewer.authenticated) else 0
            slot_key = self._job_slot_for(platform, acct_meta, cookie_file, owner_id)

            parsed_kinds = _parse_kinds(kinds or [])
            limit = _clamp(int(limit), 0, 10_000)

            with self._lock:
                self._seq += 1
                job_id = f"j-{self._seq}"
                job: dict[str, Any] = {
                    "job_id": job_id,
                    "platform": platform,
                    "live": bool(live),
                    "status": "running",
                    "started_at": _now(),
                    "finished_at": None,
                    "summary": "",
                    "error": "",
                    "records": [],
                    "live_requested": bool(live),
                    "limit": limit,
                    "kinds": sorted(k.value for k in parsed_kinds),
                    "owner_id": owner_id,
                    **acct_meta,
                }
                self._register_job_locked(
                    job, slot_key, acct_label=str(acct_meta.get("account_label") or "")
                )

            self._plog(platform, "info",
                       f"$ 跑批 {job_id}（{'live 真跑' if live else '干跑'}，"
                       f"kinds={sorted(k.value for k in parsed_kinds) or '全部'}，"
                       f"limit={limit or '不限'}）")
            thread = threading.Thread(
                target=self._execute,
                args=(job_id, platform, bool(live), limit, parsed_kinds, owner_id,
                      cookie_file, creds),
                name=f"kedaibiao-job-{job_id}",
                daemon=True,
            )
            thread.start()
            return _jsonable(job)

    # -- 刷课（按教材组织 + 任务模式时长 + 未完成任务提交）------------------

    def course_tree(
        self, platform: str, course_remote_id: str, *, viewer: Viewer | None = None,
        with_state: bool = True, state_scope: str = "required",
    ) -> dict[str, Any]:
        """一本书的单元/任务树（只读）。控制台「刷课」页点进教材时调用。"""
        scope = self._check_platform(platform)
        assert scope is not None
        with self._acquire_platform_module(scope):
            course_remote_id = str(course_remote_id or "").strip()
            if not course_remote_id:
                raise ConsoleError("缺少课程号（course）", kind="bad_request", status=400)
            creds, cookie_file = self._resolve_login(scope, viewer)
            runtime = build_runtime(
                root=self.root, environ=self._llm_environ(), cookie_file=cookie_file,
                owner_id=viewer.user_id if (viewer and viewer.authenticated) else 0,
            )
            adapter: Any = None
            try:
                adapter = runtime.make_adapter(scope)
                restore_adapter_session(adapter, cookie_file)
                if not asyncio.run(adapter.refresh_session(creds)):
                    raise ConsoleError(
                        f"{scope} 登录失败（会话可能已失效，请到「账号」页重新登录）",
                        kind=PLATFORM_ERROR, status=502,
                    )
                if not hasattr(adapter, "native_course_tree"):
                    raise ConsoleError(
                        f"{scope} 没有教材树能力（native_course_tree）",
                        kind="not_supported", status=501,
                    )
                target = None
                for course in asyncio.run(adapter.list_courses()):
                    if str(course.remote_id) == course_remote_id:
                        target = course
                        break
                if target is None:
                    raise ConsoleError(
                        f"在 {scope} 里找不到课程 {course_remote_id!r}",
                        kind="not_found", status=404,
                    )
                tree = asyncio.run(
                    adapter.native_course_tree(
                        target, with_state=bool(with_state), state_scope=state_scope
                    )
                )
                return _jsonable(tree)
            finally:
                if adapter is not None:
                    with contextlib.suppress(Exception):
                        asyncio.run(adapter.close())
                runtime.close()

    def start_brush(
        self,
        platform: str,
        *,
        course: str,
        minutes: float = 10.0,
        confirm: bool = False,
        submit_pending: bool = False,
        only_required: bool = True,
        interval: float = 20.0,
        max_groups: int = 60,
        subjective_placeholder: str = "",
        llm_subjective: bool | None = None,
        resubmit_incomplete: bool = False,
        rooms: int = 6,
        mode: str = "",
        duration_strategy: str = "task",
        until_target: bool = False,
        target_hours: float | None = None,
        round_minutes: float | None = None,
        viewer: Viewer | None = None,
        account_id: int | None = None,
    ) -> dict[str, Any]:
        """刷课：一本书 →（可选）提交未完成任务 + 真实任务模式挂时长。

        ``duration_strategy``：
        - ``"task"``（默认）：真实任务模式（``/unipusio/`` + ``start/stop`` + 真实 ``micro``），
          1× 实时**真正计入本教材必修时长**，结束后自动回读门户核验入账；
        - ``"pool"``：旧版房间池（``/unipusiopoint/`` + ``kick-v2``），账号级打点，不计入单本教材必修时长。

        ``until_target=True``（自动刷满目标模式）：
        - 自动读取门户考核方案中本教材（或班级）的目标小时数（亦可通过 ``target_hours`` 手动指定），
          不受单次 240 分钟限制，按 ``round_minutes``（默认 60 分钟）分轮串行挂真实任务时长，
          每轮结束回读门户学习记录并校验登录态，刷满目标自动停止，随时可人工中断。

        支持多账号并发：按 ``(平台, 账号)`` 隔离互斥锁，不同账号可同时挂时长/刷课；
        ``account_id`` 可显式指定目标账号，留空则使用当前活跃账号。
        """
        scope = self._check_platform(platform)
        assert scope is not None
        with self._acquire_platform_module(scope):
            return self._start_brush_impl(
                scope,
                course=course, minutes=minutes, confirm=confirm,
                submit_pending=submit_pending, only_required=only_required,
                interval=interval, max_groups=max_groups,
                subjective_placeholder=subjective_placeholder,
                llm_subjective=llm_subjective,
                resubmit_incomplete=resubmit_incomplete, rooms=rooms,
                mode=mode, duration_strategy=duration_strategy,
                until_target=until_target, target_hours=target_hours,
                round_minutes=round_minutes, viewer=viewer, account_id=account_id,
            )

    def _start_brush_impl(
        self,
        scope: str,
        *,
        course: str,
        minutes: float = 10.0,
        confirm: bool = False,
        submit_pending: bool = False,
        only_required: bool = True,
        interval: float = 20.0,
        max_groups: int = 60,
        subjective_placeholder: str = "",
        llm_subjective: bool | None = None,
        resubmit_incomplete: bool = False,
        rooms: int = 6,
        mode: str = "",
        duration_strategy: str = "task",
        until_target: bool = False,
        target_hours: float | None = None,
        round_minutes: float | None = None,
        viewer: Viewer | None = None,
        account_id: int | None = None,
    ) -> dict[str, Any]:
        course = str(course or "").strip()
        if not course:
            raise ConsoleError("缺少课程号（course）", kind="bad_request", status=400)
        cls: Any = adapters.get(scope)
        if not getattr(cls, "native_submit_flow", False):
            raise ConsoleError(
                f"{getattr(cls, 'display_name', scope)} 没有原生刷课链路",
                kind="not_supported", status=501,
            )
        mode = str(mode or "").strip().lower()
        if mode and mode not in ("submit", "duration", "both"):
            raise ConsoleError("mode 只能是 submit / duration / both", kind="bad_request", status=400)
        if not mode:
            mode = "both" if submit_pending else "duration"
        duration_strategy = str(duration_strategy or "task").strip().lower()
        if duration_strategy not in ("task", "pool"):
            raise ConsoleError(
                "duration_strategy 只能是 task / pool", kind="bad_request", status=400
            )
        submit_pending = mode in ("submit", "both")
        do_duration = mode in ("duration", "both")
        until_target = bool(until_target)
        target_hours_val: float | None = None
        if target_hours is not None and str(target_hours).strip() != "":
            try:
                target_hours_val = float(target_hours)
            except (TypeError, ValueError) as exc:
                raise ConsoleError("target_hours 必须是数字", kind="bad_request", status=400) from exc
            if not (0.05 <= target_hours_val <= 48.0):
                raise ConsoleError("target_hours 要在 0.05~48 小时之间", kind="bad_request", status=400)

        round_min_val = 60.0
        if round_minutes is not None and str(round_minutes).strip() != "":
            try:
                round_min_val = float(round_minutes)
            except (TypeError, ValueError) as exc:
                raise ConsoleError("round_minutes 必须是数字", kind="bad_request", status=400) from exc
        round_min_val = max(0.5, min(round_min_val, 120.0))

        if until_target:
            if not do_duration:
                raise ConsoleError(
                    "自动刷满目标时长仅支持 duration / both 模式",
                    kind="bad_request", status=400,
                )
            if duration_strategy != "task":
                raise ConsoleError(
                    "自动刷到目标时长必须使用真实任务模式（旧版房间池不计入本教材必修时长）",
                    kind="bad_request", status=400,
                )
            minutes = round_min_val
        else:
            try:
                minutes = float(minutes)
            except (TypeError, ValueError) as exc:
                raise ConsoleError("minutes 必须是数字", kind="bad_request", status=400) from exc
            if not (0.5 <= minutes <= 240):
                raise ConsoleError("minutes 要在 0.5~240 之间", kind="bad_request", status=400)
        interval = max(5.0, min(float(interval or 20.0), 120.0))
        try:
            max_groups = int(max_groups or 60)
        except (TypeError, ValueError):
            max_groups = 60
        max_groups = max(1, min(max_groups, 500))
        llm_enabled_now = bool(self.llm_status().get("enabled"))
        use_llm_subjective = (
            llm_enabled_now if llm_subjective is None else bool(llm_subjective)
        )

        creds, cookie_file = self._resolve_login(scope, viewer, account_id=account_id)
        acct_meta = self._active_account_meta(scope, viewer, account_id=account_id)
        owner_id = viewer.user_id if (viewer and viewer.authenticated) else 0
        slot_key = self._job_slot_for(scope, acct_meta, cookie_file, owner_id)

        target_tag = f"（目标 {target_hours_val:g} 小时）" if target_hours_val else ""
        if until_target:
            mode_title = (
                f"U校园刷课并自动刷满目标时长{target_tag}"
                if mode == "both"
                else f"U校园自动刷满目标时长{target_tag}"
            )
        else:
            mode_title = {
                "duration": f"U校园刷时长（{minutes:g} 分钟）",
                "submit": "U校园刷课提交",
                "both": f"U校园刷课与刷时长（{minutes:g} 分钟）",
            }.get(mode, "U校园刷课")
        if not confirm:
            mode_title += " · 预览"
        is_pool = duration_strategy == "pool"
        brush_counts = {
            "submitted": 0, "skipped": 0, "failed": 0,
            "duration_strategy": duration_strategy,
            "until_target": until_target,
            "round": 0, "rounds_total_est": 0,
            "baseline_seconds": 0, "current_seconds": 0,
            "target_seconds": int(round(target_hours_val * 3600)) if target_hours_val else 0,
            "remaining_seconds": 0,
            "targets": int(max(2, min(int(rooms or 6), 60))) if (do_duration and is_pool) else 0,
            "targets_done": 0,
            "rooms": int(max(2, min(int(rooms or 6), 60))) if (do_duration and is_pool) else 0,
            "rooms_connected": 0, "rooms_kicked": 0, "alive_rooms": 0,
            "timed_seconds": 0, "verified_seconds": 0,
            "credited_seconds": 0, "r_set": 0,
            "elapsed_seconds": 0,
            "total_seconds": int(round(minutes * 60)) if (do_duration and not until_target) else 0,
        }
        subj_desc = (
            "大模型作答"
            if use_llm_subjective
            else ("占位文本" if subjective_placeholder else "未开启大模型")
        )
        start_log_line = (
            f"$ {mode_title}（{'真跑' if confirm else '干跑'}；课程 {course}；"
            + (f"主观题={subj_desc}；" if submit_pending else "")
            + (f"自动续跑每轮≤{round_min_val:g}分钟；" if until_target else "")
            + f"计时模式={'真实任务模式' if duration_strategy == 'task' else '旧版房间池'}）"
        )

        if scope == "unipus" and self._should_use_isolated_worker(scope):
            with self._lock:
                if self._active_jobs_by_key.get(slot_key) is not None:
                    who = f"账号「{acct_meta.get('account_label')}」" if acct_meta.get("account_label") else "当前账号"
                    raise ConsoleError(f"{who}已有任务在跑，请等待完成或停止后再启动。", kind="busy", status=409)
            gen, ver = self._module_gen_info(scope)
            try:
                wjob = self.job_supervisor.spawn(
                    job_type="unipus.brush",
                    entrypoint="kedaibiao.platforms.unipus.jobs:run_brush_worker",
                    module_id=scope,
                    module_generation=gen,
                    module_version=ver,
                    platform=scope,
                    owner_id=owner_id,
                    account_id=acct_meta.get("account_id"),
                    slot_key=slot_key,
                    title=mode_title,
                    params={
                        "title": mode_title,
                        "course": course,
                        "minutes": minutes,
                        "confirm": bool(confirm),
                        "submit_pending": bool(submit_pending),
                        "only_required": bool(only_required),
                        "interval": interval,
                        "do_duration": do_duration,
                        "mode": mode,
                        "max_groups": max_groups,
                        "subjective_placeholder": str(subjective_placeholder or ""),
                        "llm_subjective": use_llm_subjective,
                        "resubmit_incomplete": bool(resubmit_incomplete),
                        "rooms": max(2, min(int(rooms or 6), 60)),
                        "duration_strategy": duration_strategy,
                        "until_target": until_target,
                        "target_hours": target_hours_val,
                        "round_minutes": round_min_val,
                        "counts": brush_counts,
                        "_slot_key": slot_key,
                        **acct_meta,
                    },
                    cookie_file=cookie_file,
                    credentials=creds,
                    meta={
                        "kind": "brush",
                        "course": course,
                        "minutes": minutes,
                        "confirm": bool(confirm),
                        "submit_pending": bool(submit_pending),
                        "only_required": bool(only_required),
                        "llm_subjective": use_llm_subjective,
                        "until_target": until_target,
                        "target_hours": target_hours_val,
                        "mode": mode,
                        "duration_strategy": duration_strategy,
                        "max_groups": max_groups,
                        "progress": 0,
                        "counts": brush_counts,
                        **acct_meta,
                    },
                    root=self.root,
                )
            except JobBusyError as exc:
                raise ConsoleError(str(exc), kind="busy", status=409) from exc
            self.job_supervisor.store.append_log(wjob["job_id"], "info", start_log_line)
            self._plog(
                scope, "info",
                f"$ 刷课 {wjob['job_id']}（{'真跑' if confirm else '干跑'}；"
                + (f"自动刷满目标{target_tag}" if until_target else f"{minutes:g} 分钟")
                + f"；course={course}；提交未完成={submit_pending}；"
                f"llm_subjective={use_llm_subjective}；strategy={duration_strategy}）",
            )
            self._lifecycle(
                "[START] job=%s platform=%s account=%s confirm=%s course=%s mode=%s title=%s (isolated gen=v%d)",
                wjob["job_id"], scope, acct_meta.get("account_id"), bool(confirm), course, mode, mode_title, gen,
            )
            return _jsonable(wjob)

        with self._lock:
            self._seq += 1
            job_id = f"r-{self._seq}"
            job: dict[str, Any] = {
                "job_id": job_id, "kind": "brush", "platform": scope,
                "title": mode_title,
                "course": course, "minutes": minutes, "confirm": bool(confirm),
                "submit_pending": bool(submit_pending), "only_required": bool(only_required),
                "llm_subjective": use_llm_subjective,
                "until_target": until_target,
                "target_hours": target_hours_val,
                "mode": mode, "duration_strategy": duration_strategy,
                "max_groups": max_groups,
                "status": "running", "progress": 0, "started_at": _now(), "finished_at": None,
                "summary": "任务已创建，正在准备登录会话…", "error": "", "logs": [],
                "counts": brush_counts,
                "owner_id": owner_id,
                **acct_meta,
            }
            self._register_job_locked(
                job, slot_key, acct_label=str(acct_meta.get("account_label") or "")
            )

        self._job_log(job_id, "info", start_log_line)
        self._plog(
            scope, "info",
            f"$ 刷课 {job_id}（{'真跑' if confirm else '干跑'}；"
            + (f"自动刷满目标{target_tag}" if until_target else f"{minutes:g} 分钟")
            + f"；course={course}；提交未完成={submit_pending}；"
            f"llm_subjective={use_llm_subjective}；strategy={duration_strategy}）",
        )
        self._lifecycle(
            "[START] job=%s platform=%s account=%s confirm=%s course=%s mode=%s title=%s",
            job_id, scope, acct_meta.get("account_id"), bool(confirm), course, mode, mode_title,
        )
        threading.Thread(
            target=self._run_brush,
            args=(job_id, scope, course, minutes, bool(confirm), bool(submit_pending),
                  bool(only_required), interval, owner_id, cookie_file, creds,
                  do_duration, mode, max_groups, str(subjective_placeholder or ""),
                  use_llm_subjective, bool(resubmit_incomplete),
                  max(2, min(int(rooms or 6), 60)), duration_strategy,
                  until_target, target_hours_val, round_min_val),
            name=f"kedaibiao-brush-{job_id}", daemon=True,
        ).start()
        return _jsonable(job)

    @classmethod
    def _extract_unipus_duration_goal(
        cls,
        tree: dict[str, Any] | None,
        *,
        course_name: str = "",
        target_hours_override: float | None = None,
    ) -> dict[str, Any]:
        """从教材树（``study_record`` + ``grade``）解析当前已累计必修时长与目标时长。

        与前端 ``extractUnipusDuration`` 保持同一套口径：
        - 当前时长优先取近实时 ``study_record.required_seconds`` → ``summary_seconds``
          → 成绩账本 ``grade.items`` 匹配到的本教材时长 → 班级总时长；
        - 目标时长优先取调用方显式 ``target_hours_override`` → 考核方案 ``detailConfig``
          中本教材的 ``maxHours``（按完整 ``instance_id`` 或 ``+<slug>+<ver>`` 后缀匹配）
          → 考核方案班级总 ``maxHours``。
        """
        tree = tree if isinstance(tree, dict) else {}
        full_name = str(tree.get("course") or course_name or "").strip()
        dot_idx = full_name.rfind("·")
        book_title = (full_name[dot_idx + 1 :] if dot_idx >= 0 else full_name).strip()

        grade = tree.get("grade") if isinstance(tree.get("grade"), dict) else {}
        dur_item: dict[str, Any] | None = None
        for item in grade.get("items") or []:
            if isinstance(item, dict) and "时长" in str(item.get("name") or ""):
                dur_item = item
                break

        class_total_sec: float | None = None
        book_ledger_sec: float | None = None
        if dur_item is not None:
            parsed_cls = cls._parse_hms_seconds(dur_item.get("finish_process"))
            if parsed_cls is not None:
                class_total_sec = float(parsed_cls)
            books = [b for b in (dur_item.get("books") or []) if isinstance(b, dict)]
            matched = None
            for b in books:
                bname = str(b.get("name") or "").strip()
                if bname and book_title and bname == book_title:
                    matched = b
                    break
            if matched is None:
                for b in books:
                    bname = str(b.get("name") or "").strip()
                    if bname and book_title and (book_title in bname or bname in book_title):
                        matched = b
                        break
            if matched is None and len(books) == 1:
                matched = books[0]
            if matched is not None:
                parsed_book = cls._parse_hms_seconds(matched.get("duration"))
                if parsed_book is not None:
                    book_ledger_sec = float(parsed_book)

        def _find_plan_cfg(node: Any) -> dict[str, Any] | None:
            if not isinstance(node, dict):
                return None
            name = str(node.get("name") or "")
            if ("时长" in name or node.get("item") == 30) and isinstance(node.get("config"), dict):
                return node["config"]
            for child in node.get("children") or []:
                found = _find_plan_cfg(child)
                if found is not None:
                    return found
            return None

        plan_cfg = _find_plan_cfg(grade.get("plan"))
        class_max_hours: float | None = None
        book_max_hours: float | None = None
        if isinstance(plan_cfg, dict):
            try:
                cm = float(plan_cfg.get("maxHours") or 0)
                if cm > 0:
                    class_max_hours = cm
            except (TypeError, ValueError):
                pass
            detail_cfg = plan_cfg.get("detailConfig")
            inst = str(tree.get("instance_id") or "").strip()
            if isinstance(detail_cfg, dict) and inst:
                entry = detail_cfg.get(inst)
                if entry is None and "+" in inst:
                    suffix = inst[inst.index("+") :]
                    for key, val in detail_cfg.items():
                        if str(key).endswith(suffix):
                            entry = val
                            break
                if isinstance(entry, dict):
                    try:
                        bm = float(entry.get("maxHours") or 0)
                        if bm > 0:
                            book_max_hours = bm
                    except (TypeError, ValueError):
                        pass

        sr = tree.get("study_record") if isinstance(tree.get("study_record"), dict) else {}
        current_sec = 0.0
        source_label = "初始基线"
        realtime = bool(sr.get("realtime"))
        if isinstance(sr.get("required_seconds"), (int, float)):
            current_sec = max(0.0, float(sr["required_seconds"]))
            source_label = "学习记录（近实时）" if realtime else "学习记录汇总"
        elif isinstance(sr.get("summary_seconds"), (int, float)):
            current_sec = max(0.0, float(sr["summary_seconds"]))
            source_label = "学习记录汇总"
        elif book_ledger_sec is not None:
            current_sec = max(0.0, book_ledger_sec)
            source_label = "成绩账本"
        elif class_total_sec is not None:
            current_sec = max(0.0, class_total_sec)
            source_label = "班级成绩账本"

        target_hours: float | None = None
        scope = ""
        if target_hours_override is not None and target_hours_override > 0:
            target_hours = float(target_hours_override)
            scope = "custom"
        elif book_max_hours is not None:
            target_hours = book_max_hours
            scope = "book"
        elif class_max_hours is not None:
            target_hours = class_max_hours
            scope = "class"
            if book_ledger_sec is None and not isinstance(sr.get("required_seconds"), (int, float)) and class_total_sec is not None:
                current_sec = max(0.0, class_total_sec)

        target_sec = float(target_hours * 3600.0) if target_hours is not None else None
        remaining_sec = max(0.0, target_sec - current_sec) if target_sec is not None else None
        return {
            "current_seconds": current_sec,
            "target_hours": target_hours,
            "target_seconds": target_sec,
            "remaining_seconds": remaining_sec,
            "scope": scope,
            "source_label": source_label,
            "realtime": realtime,
        }

    @staticmethod
    def _missing_subjective_rows(plan: dict[str, Any] | None) -> list[dict[str, Any]]:
        """从真实 ``native_plan`` 中筛出「服务端没有标准答案、且需要自拟文本」的题行。

        用真实 plan 而非目录静态标签判定的原因：
        - 许多「翻译」组服务端其实自带标准答案（``has_standard_answer=True``），
          直接转发即可，无需调用大模型也不该误拦截；
        - 许多「讨论（Before you read）」组在内容接口中是 ``kind="study"``
          （0 计分点、``submitType=2``），不需要也不接受作答文本，直接提交即可。
        """
        if not isinstance(plan, dict):
            return []
        rows = plan.get("questions") or []
        return [
            row for row in rows
            if isinstance(row, dict)
            and not row.get("has_standard_answer")
            and (row.get("needs_answer") or row.get("wants_text"))
        ]

    async def _llm_fill_group(
        self,
        job_id: str,
        adapter: Any,
        group: dict[str, Any],
        *,
        plan: dict[str, Any] | None = None,
        platform: str = "",
    ) -> dict[str, list[str]]:
        """对「服务端没有标准答案」的题组用大模型生成内容。

        只处理真正缺标准答案的主观题行（``_missing_subjective_rows``），返回
        ``{instanceId: [子题文本...]}`` 供提交时覆盖。
        生成内容会写进日志（截断）便于人工复查。
        """
        from kedaibiao.tasks.llm import LLMAnswerer, LLMConfig

        def _log(level: str, msg: str) -> None:
            if job_id:
                self._job_log(job_id, level, msg)
            elif platform:
                self._plog(platform, level, msg)

        if plan is None:
            plan = await adapter.native_plan(group["assignment_id"])
        missing_rows = self._missing_subjective_rows(plan)
        if not missing_rows:
            return {}

        config = LLMConfig.from_env(self._llm_environ())
        if not config.enabled:
            raise ConsoleError(
                "大模型未配置（控制台「设置」页填 BASE_URL 与 MODEL 后再试）",
                kind="bad_request", status=400,
            )
        answerer = LLMAnswerer(config)
        overrides: dict[str, list[str]] = {}
        for row in missing_rows:
            instance_id = str(row.get("instanceId") or "")
            stem = str(row.get("full_stem") or row.get("stem") or "").strip()
            if not instance_id or not stem:
                continue
            kind = str(row.get("kind") or "")
            children = max(int(row.get("child_count") or 1), 1)
            # 判断题面语言：含中文才走「翻译」，英文题（阅读理解/简答）走「作答」。
            # 之前按题型标签一律当翻译，英文题会被喂「翻译助手」的提示，
            # 网关对此常返回空内容（实测）。
            has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in stem)
            if (kind == "translation" or "翻译" in str(group.get("type_label") or "")) and has_cjk:
                system = (
                    "你是英语翻译助手。把用户给的汉语逐句翻译成自然、准确的英语；"
                    "只输出译文，不要解释。"
                )
                if children > 1:
                    user = (
                        f"下面共有 {children} 句中文。请逐句翻译，**每句一行、共 {children} 行**，"
                        f"行首不要加编号或符号：\n{stem}"
                    )
                else:
                    user = f"请把下面的内容翻译成英语：\n{stem}"
            elif kind == "writing" or "写作" in str(group.get("type_label") or ""):
                system = (
                    "你是大学英语写作助手。按题目要求写一篇结构完整、"
                    "语言自然的英语短文，只输出正文。"
                )
                user = f"题目要求：\n{stem}"
            else:
                if children > 1:
                    system = (
                        "你是大学英语答题助手。请用简洁自然的英语逐题作答；"
                        "严格按每题一行输出，只输出答案正文，不要加题号、解释或空行。"
                    )
                    user = (
                        f"下面共有 {children} 道小题。请逐题用英语简明作答，"
                        f"**每题占一行、严格共 {children} 行**，行首不要加编号或符号：\n{stem}"
                    )
                else:
                    system = (
                        "你是大学英语答题助手。用英语简明作答，只输出答案正文。"
                    )
                    user = f"题目：\n{stem}"
            text = ""
            last_error = ""
            for attempt in range(1, 4):     # 网关会偶发返回空串/超时，重试 2 次
                try:
                    text = (await answerer.complete(system, user, max_tokens=1500) or "").strip()
                except Exception as exc:  # noqa: BLE001
                    last_error = f"{type(exc).__name__}: {exc}"
                    text = ""
                if text:
                    break
                last_error = last_error or "网关返回空内容"
                _log(
                    "warn",
                    f"  · 生成失败第 {attempt}/3 次（{last_error[:60]}）：{stem[:36]}…",
                )
                await asyncio.sleep(2.0 * attempt)
            if not text:
                _log(
                    "error",
                    f"  ✗ 大模型未生成内容，该题跳过（原因：{last_error or '空响应'}）",
                )
                continue
            import re as _re

            parts = [
                _re.sub(r"^\s*(?:\d+[.、)\]]|[-*•])\s*", "", part).strip()
                for part in text.split("\n")
                if part.strip()
            ]
            if children == 1:
                values = [text]
            elif len(parts) >= children:
                values = parts[:children]
            else:
                values = parts + [""] * (children - len(parts))
            overrides[instance_id] = values
            _log(
                "info",
                f"  · 大模型作答（{instance_id}，{children} 项）：{text[:80].replace(chr(10), ' ')}…",
            )
        return overrides

    def _run_brush(
        self, job_id: str, platform: str, course_id: str, minutes: float,
        confirm: bool, submit_pending: bool, only_required: bool, interval: float,
        owner_id: int, cookie_file: str | None, credentials: Any,
        do_duration: bool = True, mode: str = "both", max_groups: int = 60,
        subjective_placeholder: str = "",
        llm_subjective: bool = False,
        resubmit_incomplete: bool = False,
        rooms: int = 6,
        duration_strategy: str = "task",
        until_target: bool = False,
        target_hours: float | None = None,
        round_minutes: float = 60.0,
    ) -> None:
        import math
        from kedaibiao.platforms.unipus import duration as duration_mod

        runtime = None
        adapter: Any = None
        is_pool = duration_strategy == "pool"
        counts: dict[str, Any] = {
            "submitted": 0, "skipped": 0, "failed": 0,
            "duration_strategy": duration_strategy,
            "until_target": bool(until_target),
            "round": 0, "rounds_total_est": 0,
            "baseline_seconds": 0, "current_seconds": 0,
            "target_seconds": int(round(target_hours * 3600)) if target_hours else 0,
            "remaining_seconds": 0,
            "targets": int(rooms) if (do_duration and is_pool) else 0,
            "targets_done": 0,
            "rooms": int(rooms) if (do_duration and is_pool) else 0,
            "rooms_connected": 0, "rooms_kicked": 0, "alive_rooms": 0,
            "timed_seconds": 0, "verified_seconds": 0,
            "credited_seconds": 0, "r_set": 0,
            "elapsed_seconds": 0,
            "total_seconds": int(round(minutes * 60)) if (do_duration and not until_target) else 0,
        }

        def _fmt_mmss(sec: float) -> str:
            s = max(0, int(round(sec)))
            m, rem = divmod(s, 60)
            return f"{m:02d}:{rem:02d}"

        def _fmt_hms(sec: float) -> str:
            s = max(0, int(round(sec)))
            h, rem = divmod(s, 3600)
            m, rem_s = divmod(rem, 60)
            return f"{h:02d}:{m:02d}:{rem_s:02d}"

        try:
            self._job_update(job_id, progress=3, summary="正在恢复登录会话…")
            runtime = build_runtime(
                root=self.root, environ=self._llm_environ(),
                cookie_file=cookie_file, owner_id=owner_id,
            )
            adapter = runtime.make_adapter(platform)
            if subjective_placeholder and hasattr(adapter, "subjective_placeholder"):
                adapter.subjective_placeholder = str(subjective_placeholder)
                self._job_log(
                    job_id, "warn",
                    f"· 翻译/写作将用占位文本「{subjective_placeholder}」提交"
                    f"（服务端没有标准答案；能得完成分但内容不是人写的）",
                )
            restore_adapter_session(adapter, cookie_file)
            self._restore_session(job_id, adapter, credentials)
            self._job_update(job_id, progress=6, summary="会话就绪，正在获取课程信息…")

            course = None
            for item in asyncio.run(adapter.list_courses()):
                if str(item.remote_id) == course_id:
                    course = item
                    break
            if course is None:
                raise RuntimeError(f"找不到课程 {course_id}")
            if until_target:
                t_tag = f"（目标 {target_hours:g} 小时）" if target_hours else ""
                mode_prefix = (
                    f"U校园刷课并自动刷满目标时长{t_tag}"
                    if mode == "both"
                    else f"U校园自动刷满目标时长{t_tag}"
                )
            else:
                mode_prefix = {
                    "duration": f"U校园刷时长（{minutes:g} 分钟）",
                    "submit": "U校园刷课提交",
                    "both": f"U校园刷课与刷时长（{minutes:g} 分钟）",
                }.get(mode, "U校园刷课")
            if not confirm:
                mode_prefix += " · 预览"
            self._job_update(job_id, title=f"{mode_prefix} · {course.name}")
            self._job_log(job_id, "info", f"→ {course.name}")

            stopped_any = False
            tree: dict[str, Any] | None = None
            if submit_pending:
                self._job_update(job_id, progress=10, summary="正在读取教材树与任务完成状态…")
                self._job_log(job_id, "info", "· 正在读取教材树与各任务组完成状态…")
                tree = asyncio.run(adapter.native_course_tree(course, with_state=True))
                groups = [g for unit in tree["units"] for g in unit["groups"]]
                scope_groups = [
                    g for g in groups if (g["required"] or not only_required)
                ]
                done = [g for g in scope_groups if g.get("finished")]
                full = [g for g in done if g.get("full_marks")]
                incomplete = [g for g in done if not g.get("full_marks")]
                pending = [g for g in scope_groups if not g.get("finished")]
                if resubmit_incomplete:
                    pending = incomplete + pending
                self._job_log(
                    job_id, "info",
                    f"  {tree['group_count']} 个任务组，必修 {tree['required_count']}；"
                    f"范围（{'仅必修' if only_required else '全部'}）{len(scope_groups)} 组："
                    f"未做 {len(scope_groups) - len(done)}，已完成 {len(done)}"
                    f"（其中满分 {len(full)}、未满分 {len(incomplete)}）；本次待提交 {len(pending)}",
                )
                history_only_n = int(tree.get("history_only_count") or 0)
                if history_only_n > 0:
                    self._job_log(
                        job_id, "warn",
                        f"⚠️ 检测到 {history_only_n} 个必修组存在跨学期历史记录但本班门户未计入完成"
                        f"（多见于不同学期共用同一本教材），本轮按本班门户未完成口径处理。",
                    )
                if resubmit_incomplete and incomplete:
                    self._job_log(
                        job_id, "warn",
                        f"· 已开启「已完成未满分也重交」：{len(incomplete)} 组会再交一次。"
                        f"注意：平台留存首条记录，实测重交**不改分**，只为排查",
                    )
                if len(pending) > max_groups:
                    self._job_log(
                        job_id, "warn",
                        f"· 本轮最多提交 {max_groups} 组（剩余 {len(pending) - max_groups} 组未处理，"
                        f"可再跑一次；勾选「只处理必修」能少交很多）",
                    )
                    pending = pending[:max_groups]
                if not only_required:
                    non_required = [g for g in pending if not g.get("required")]
                    if non_required:
                        self._job_log(
                            job_id, "warn",
                            f"· 未勾选「只处理必修」：这 {len(non_required)} 组不在班级必修里，"
                            f"提交不会计入门户进度",
                        )
                rate_limited = 0
                permission_denied = 0
                aborted = False
                stopped = False
                estimated_minutes = (len(pending) * (interval + 1.5)) / 60 if confirm else 0
                if confirm and pending:
                    self._job_log(
                        job_id, "info",
                        f"· 预计耗时约 {estimated_minutes:.0f} 分钟"
                        f"（{len(pending)} 组 × 约 {interval + 1.5:.0f}s）；"
                        f"随时可点「停止任务」",
                    )
                total_pending = max(1, len(pending))
                submit_span = 40 if do_duration else 85
                for index, group in enumerate(pending):
                    if self._cancelled(job_id):
                        stopped = True
                        stopped_any = True
                    if stopped or aborted:
                        counts["skipped"] += 1
                        continue
                    if not confirm:
                        counts["skipped"] += 1
                        self._job_log(
                            job_id, "info",
                            f"· 干跑：将提交 {group['name']}（{group['unit_name']}）",
                        )
                        continue
                    overrides: dict[str, list[str]] = {}
                    plan_for_group: dict[str, Any] | None = None
                    missing_rows: list[dict[str, Any]] = []
                    need_plan_check = bool(
                        group.get("needs_answer")
                        or str(group.get("type") or "") == "basic-scoop-content"
                    )
                    if need_plan_check and hasattr(adapter, "native_plan"):
                        try:
                            plan_for_group = asyncio.run(
                                adapter.native_plan(group["assignment_id"])
                            )
                            missing_rows = self._missing_subjective_rows(plan_for_group)
                        except Exception as exc:  # noqa: BLE001 - 计划读取失败交由后续提交或报错处理
                            self._job_log(
                                job_id, "warn",
                                f"  · 读取 {group['name']} 题目详情失败（{type(exc).__name__}: {exc}）",
                            )
                            if group.get("needs_answer"):
                                missing_rows = [{"needs_answer": True}]
                    elif group.get("needs_answer"):
                        missing_rows = [{"needs_answer": True}]

                    if missing_rows and llm_subjective:
                        try:
                            overrides = asyncio.run(
                                self._llm_fill_group(
                                    job_id, adapter, group, plan=plan_for_group
                                )
                            )
                        except Exception as exc:  # noqa: BLE001 - 生成失败就退回无覆盖
                            self._job_log(
                                job_id, "warn",
                                f"  · 大模型作答失败（{type(exc).__name__}: {exc}），"
                                f"该组退回占位/空答案",
                            )
                    if missing_rows and not overrides and not subjective_placeholder:
                        counts["failed"] += 1
                        if not llm_subjective:
                            llm_ready = bool(self.llm_status().get("enabled"))
                            reason = (
                                "本次未开启「主观题用大模型作答」开关（已检测到已配置大模型，勾选后重跑即可自动作答）"
                                if llm_ready
                                else "未开启大模型作答（请先在「账号与设置 → 大模型」配置后勾选，或开启占位文本）"
                            )
                        else:
                            reason = "大模型未生成有效内容（空提交会记 0 分，而平台留存首条记录、之后改不了）"
                        self._job_log(
                            job_id, "error",
                            f"✗ {group['name']} 跳过提交：服务端无标准答案，且{reason}",
                        )
                        self._job_update(job_id, counts=dict(counts))
                        continue
                    try:
                        if overrides:
                            result = asyncio.run(
                                adapter.native_submit(
                                    group["assignment_id"], answer_overrides=overrides
                                )
                            )
                        else:
                            result = asyncio.run(
                                adapter.native_submit(group["assignment_id"])
                            )
                        counts["submitted"] += 1
                        rate_limited = 0
                        self._record_console_submission(
                            getattr(runtime, "store", None),
                            platform,
                            assignment_id=str(group.get("assignment_id") or ""),
                            ok=bool(result.get("ok", result.get("accepted", True))),
                            score=result.get("score") if isinstance(result.get("score"), (int, float)) else None,
                            message=f"刷课提交：{group.get('name') or ''}",
                            raw={"code": result.get("code"), "score_pct": result.get("score_pct")},
                            owner_id=owner_id,
                        )
                        self._job_log(
                            job_id, "ok",
                            f"✓ 已提交 {group['name']}：code={result.get('code')!r}",
                        )
                        pct_now = 10 + int(round(((index + 1) / total_pending) * submit_span))
                        self._job_update(
                            job_id,
                            progress=min(95, pct_now),
                            counts=dict(counts),
                            summary=f"刷课提交中：{index + 1}/{len(pending)} 组（成功 {counts['submitted']} / 失败 {counts['failed']}）",
                        )
                        if index < len(pending) - 1:
                            if self._sleep_interruptible(job_id, interval):
                                stopped = True
                                stopped_any = True
                    except Exception as exc:  # noqa: BLE001
                        counts["failed"] += 1
                        code = getattr(exc, "code", None)
                        is_limit = type(exc).__name__ == "UnipusRateLimited"
                        if is_limit:
                            rate_limited += 1
                        elif code == 100002:
                            permission_denied += 1
                        hint = ""
                        if code == 100002:
                            activated = tree.get("activated")
                            state_text = {True: "已激活", False: "**未激活**"}.get(
                                activated, "激活状态未知"
                            )
                            hint = (
                                f"（没有权限；教材{state_text}：未激活的教材无法提交，"
                                "需要先在网页端输入激活码；也可能是任务在本班还没打开过）"
                            )
                        self._job_log(
                            job_id, "error",
                            f"✗ {group['name']} 提交失败：{type(exc).__name__}: {exc}{hint}",
                        )
                        self._job_update(job_id, counts=dict(counts))
                        if is_limit:
                            wait = float(getattr(exc, "retry_after", 0) or 0)
                            self._job_log(
                                job_id, "warn",
                                f"  ⚠️ 平台限流（{code}）：停止本轮提交，剩余 "
                                f"{len(pending) - index - 1} 个未尝试。建议等 "
                                f"{max(wait, 180):.0f} 秒以上再跑。",
                            )
                            aborted = True
                        elif permission_denied >= 2:
                            self._job_log(
                                job_id, "warn",
                                "  ⚠️ 连续 2 个任务「没有权限」（100002）：停止本轮提交。"
                                "常见原因是这本教材还没激活（网页端需输入激活码）"
                                "或任务在本班还没打开过。",
                            )
                            aborted = True
                        elif rate_limited >= 2:
                            aborted = True
            else:
                if until_target:
                    self._job_log(
                        job_id, "info",
                        f"· 自动刷满目标模式（真实任务模式）：正在读取门户考核目标与当前已累计时长，每轮≤{round_minutes:g} 分钟自动续跑直至达标",
                    )
                elif duration_strategy == "task":
                    self._job_log(
                        job_id, "info",
                        "· 纯刷时长（真实任务模式）：快速读取教材必修目录与 micro，将按 1× 实时计入本教材必修时长",
                    )
                else:
                    self._job_log(job_id, "info", "· 纯刷时长（旧版房间池）：跳过教材树扫描，直接建立账号级房间池")

            if not do_duration:
                counts["targets"] = 0
                summary = (
                    f"完成：提交 {counts['submitted']}，跳过 {counts['skipped']}，"
                    f"失败 {counts['failed']}（未刷时长）"
                )
                self._job_update(job_id, counts=dict(counts), progress=100)
                self._finish_batch_job(job_id, "done", summary=summary)
                self._job_log(job_id, "ok", f"■ {summary}")
                self._plog(platform, "ok", f"■ 刷课 {job_id} {summary}")
                return

            from kedaibiao.platforms.unipus import endpoints as unipus_endpoints

            unipus_client = adapter.client()
            session = unipus_client.session
            token = unipus_client.auth_headers(
                unipus_endpoints.UnipusApp.UCONTENT
            )[unipus_endpoints.UCONTENT_AUTH_HEADER]
            total_sec = float(minutes) * 60.0
            base_pct = 50 if submit_pending else 0
            span_pct = 46 if submit_pending else 96

            if duration_strategy == "task" and until_target:
                # 自动刷满目标时长模式：按真实门户目标时长分轮挂真实任务计时，
                # 每轮回读门户 study_record 校准真实累计秒数，自动续跑直至达标。
                from kedaibiao.api import actions as api_actions

                self._job_update(
                    job_id,
                    progress=max(base_pct + 4, 6),
                    summary="正在读取门户考核目标时长与当前已累计必修时长…",
                )
                if tree is None or not (tree.get("study_record") or tree.get("grade")):
                    try:
                        tree = asyncio.run(
                            adapter.native_course_tree(
                                course, with_state=False, with_study_record=True
                            )
                        )
                    except TypeError:
                        tree = asyncio.run(adapter.native_course_tree(course, with_state=False))

                instance_id = str((tree or {}).get("instance_id") or "")
                page_base = str((tree or {}).get("page_base") or "")
                if not instance_id or not page_base:
                    raise RuntimeError(
                        "读不到本教材真实任务页地址（缺 instance_id / page_base），"
                        "无法启动自动刷满目标时长；请确认教材已激活"
                    )

                goal = self._extract_unipus_duration_goal(
                    tree, course_name=course.name, target_hours_override=target_hours
                )
                if goal["target_seconds"] is None or goal["target_seconds"] <= 0:
                    raise RuntimeError(
                        "未从门户考核方案读到该教材的目标时长，请在刷时长面板手动填写「目标总时长（小时）」后再启动"
                    )

                target_sec = float(goal["target_seconds"])
                target_h_disp = float(goal["target_hours"])
                baseline_sec = float(goal["current_seconds"])
                current_sec = baseline_sec
                remaining_sec = max(0.0, target_sec - current_sec)
                scope_zh = {
                    "custom": "自定义目标",
                    "book": "本教材考核要求",
                    "class": "班级考核要求",
                }.get(goal["scope"], "考核目标")

                round_cap_sec = max(30.0, float(round_minutes) * 60.0)
                est_rounds = int(math.ceil(remaining_sec / round_cap_sec)) if remaining_sec > 0 else 0
                counts["until_target"] = True
                counts["baseline_seconds"] = int(round(baseline_sec))
                counts["current_seconds"] = int(round(current_sec))
                counts["target_seconds"] = int(round(target_sec))
                counts["remaining_seconds"] = int(round(remaining_sec))
                counts["rounds_total_est"] = est_rounds
                counts["total_seconds"] = int(round(remaining_sec))

                self._job_update(
                    job_id,
                    title=(
                        f"{'U校园刷课并自动刷满目标时长' if mode == 'both' else 'U校园自动刷满目标时长'}"
                        f"（目标 {target_h_disp:g} 小时）"
                        + (" · 预览" if not confirm else "")
                        + f" · {course.name}"
                    ),
                    counts=dict(counts),
                )
                self._job_log(
                    job_id, "info",
                    f"· 目标时长：{target_h_disp:g} 小时（{scope_zh}）；"
                    f"当前已累计 {_fmt_hms(current_sec)}（来源：{goal['source_label']}），"
                    f"还差 {_fmt_hms(remaining_sec)}（约 {int(math.ceil(remaining_sec / 60.0))} 分钟）",
                )

                if remaining_sec <= 0:
                    summary = (
                        f"已达到目标时长（已累计 {_fmt_hms(current_sec)} / 目标 {_fmt_hms(target_sec)}），无需继续刷取"
                    )
                    self._job_update(job_id, progress=100, counts=dict(counts))
                    self._finish_batch_job(job_id, "done", summary=summary)
                    self._job_log(job_id, "ok", f"✓ {summary}")
                    self._plog(platform, "ok", f"■ 刷课 {job_id} {summary}")
                    return

                picked_groups, pick_warnings = api_actions._unipus_study_pick_groups(tree)
                for line in pick_warnings:
                    self._job_log(job_id, "info", f"· {line}")
                if not picked_groups:
                    raise RuntimeError("这门课没有可用的必修学习任务组，无法启动任务模式计时")

                need_unique = min(12, len(picked_groups))

                async def _resolve_goal_targets() -> tuple[list[Any], list[str]]:
                    cache: dict[str, list[str]] = {}
                    warns: list[str] = []
                    resolved: list[Any] = []
                    for grp in picked_groups:
                        uid = str(grp.get("unit_id") or "")
                        if not uid:
                            continue
                        micros = await api_actions._unipus_unit_micros(
                            unipus_client, instance_id, uid, session.open_id, cache, warns
                        )
                        if not micros:
                            continue
                        resolved.append(
                            duration_mod.TaskTarget(
                                instance=instance_id,
                                unit=uid,
                                group=str(grp.get("id") or ""),
                                micro=micros[0],
                                name=str(grp.get("name") or ""),
                            )
                        )
                        if len(resolved) >= need_unique:
                            break
                    return resolved, warns

                base_targets, micro_warns = asyncio.run(_resolve_goal_targets())
                for line in micro_warns[:4]:
                    self._job_log(job_id, "warn", f"⚠️ {line}")
                if not base_targets:
                    raise RuntimeError(
                        "本教材必修单元均未读到真实 micro（tag2 必须为真实 micro id），无法任务模式计时"
                    )

                if not confirm:
                    first_run_sec = min(round_cap_sec, remaining_sec)
                    first_segs = 1 if first_run_sec <= 360.0 else max(1, min(24, int(round(first_run_sec / 300.0))))
                    first_per_seg = max(30.0, first_run_sec / first_segs)
                    first_targets = [base_targets[i % len(base_targets)] for i in range(first_segs)]
                    plan_preview = duration_mod.plan_task_duration(
                        session.open_id,
                        token,
                        first_targets,
                        seconds=first_per_seg,
                        page_base=page_base,
                    )
                    counts["targets"] = len(first_targets)
                    self._job_log(
                        job_id, "info",
                        f"· 预览计划：共需补刷约 {int(math.ceil(remaining_sec / 60.0))} 分钟，"
                        f"预计分 {est_rounds} 轮（每轮最多 {round_minutes:g} 分钟，每轮结束后回读门户核验，达标即停）",
                    )
                    self._job_log(job_id, "info", f"· 首轮示例：{plan_preview.summary()}")
                    summary = (
                        f"预览完成：目标 {target_h_disp:g} 小时，当前 {_fmt_hms(current_sec)}，"
                        f"还差约 {int(math.ceil(remaining_sec / 60.0))} 分钟（预计分 {est_rounds} 轮自动刷满）"
                    )
                else:
                    def _read_fresh_required_seconds() -> float | None:
                        try:
                            if hasattr(adapter, "_fetch_study_record") and tree and tree.get("units"):
                                sr_now = asyncio.run(adapter._fetch_study_record(course, tree["units"]))
                                if isinstance(sr_now, dict):
                                    if isinstance(sr_now.get("required_seconds"), (int, float)):
                                        return max(0.0, float(sr_now["required_seconds"]))
                                    if isinstance(sr_now.get("summary_seconds"), (int, float)):
                                        return max(0.0, float(sr_now["summary_seconds"]))
                            try:
                                fresh_tree = asyncio.run(
                                    adapter.native_course_tree(
                                        course, with_state=False, with_study_record=True
                                    )
                                )
                            except TypeError:
                                fresh_tree = asyncio.run(
                                    adapter.native_course_tree(course, with_state=False)
                                )
                            fresh_goal = self._extract_unipus_duration_goal(
                                fresh_tree, course_name=course.name, target_hours_override=target_hours
                            )
                            return float(fresh_goal["current_seconds"])
                        except Exception as exc:  # noqa: BLE001
                            self._job_log(
                                job_id, "warn",
                                f"  · 回读门户学习记录失败（{type(exc).__name__}: {exc}），暂按已确认结算时长推算",
                            )
                            return None

                    max_rounds = max(60, int(math.ceil((target_sec / max(30.0, round_cap_sec)) * 2)) + 5)
                    consecutive_stalls = 0
                    cumulative_timed = 0
                    cumulative_elapsed = 0.0
                    round_idx = 0
                    prev_portal_sec: float | None = baseline_sec

                    while current_sec < target_sec and round_idx < max_rounds:
                        if self._cancelled(job_id):
                            stopped_any = True
                            break
                        round_idx += 1
                        if round_idx > 1:
                            self._job_log(
                                job_id, "info",
                                f"· 准备第 {round_idx} 轮：校验登录会话并刷新计时令牌…",
                            )
                            self._restore_session(job_id, adapter, credentials)
                            unipus_client = adapter.client()
                            session = unipus_client.session
                            token = unipus_client.auth_headers(
                                unipus_endpoints.UnipusApp.UCONTENT
                            )[unipus_endpoints.UCONTENT_AUTH_HEADER]

                        rem_now = max(0.0, target_sec - current_sec)
                        if rem_now <= 0:
                            break
                        cushion = 30.0 if (rem_now <= round_cap_sec and round_cap_sec >= 120.0) else 0.0
                        run_sec = min(round_cap_sec, rem_now + cushion)
                        if round_cap_sec >= 30.0:
                            run_sec = max(30.0, run_sec)
                        seg_count = 1 if run_sec <= 360.0 else max(1, min(24, int(round(run_sec / 300.0))))
                        per_seg = run_sec / seg_count
                        offset = (round_idx - 1) * seg_count
                        round_targets = [
                            base_targets[(offset + i) % len(base_targets)]
                            for i in range(seg_count)
                        ]
                        rounds_left_est = int(math.ceil(rem_now / round_cap_sec))
                        counts["round"] = round_idx
                        counts["rounds_total_est"] = max(round_idx, round_idx - 1 + rounds_left_est)
                        counts["targets"] = len(round_targets)
                        counts["targets_done"] = 0
                        counts["current_seconds"] = int(round(current_sec))
                        counts["remaining_seconds"] = int(round(rem_now))

                        self._job_log(
                            job_id, "info",
                            f"▶ 第 {round_idx} 轮（预计共 {counts['rounds_total_est']} 轮）：本轮计划 {run_sec / 60.0:.1f} 分钟"
                            f"（{len(round_targets)} 段 × {per_seg:.0f}s），当前总进度 {_fmt_hms(current_sec)} / {_fmt_hms(target_sec)}",
                        )
                        round_tracker = {"last_hb_elapsed": 0.0, "round_timed": 0}
                        round_start_current = current_sec

                        def _goal_event(kind: str, payload: dict[str, Any]) -> None:
                            elapsed_r = float(payload.get("elapsed") or 0.0)
                            live_cur = min(target_sec, round_start_current + elapsed_r)
                            live_rem = max(0.0, target_sec - live_cur)
                            overall_ratio = max(0.0, min(1.0, live_cur / max(1.0, target_sec)))
                            pct = min(99, max(base_pct + 2, int(round(overall_ratio * 100))))
                            counts["elapsed_seconds"] = int(round(cumulative_elapsed + elapsed_r))
                            counts["current_seconds"] = int(round(live_cur))
                            counts["remaining_seconds"] = int(round(live_rem))
                            if kind == "joined":
                                ok_j = bool(payload.get("joined"))
                                self._job_log(
                                    job_id, "ok" if ok_j else "warn",
                                    f"✓ 第 {round_idx} 轮已连入 U校园任务计时通道（/unipusio/）"
                                    if ok_j
                                    else f"⚠️ 第 {round_idx} 轮未收到入房回执，仍继续尝试计时",
                                )
                                return
                            if kind == "target_start":
                                idx_n = int(payload.get("index", 0)) + 1
                                tot_n = int(payload.get("total", len(round_targets)))
                                name_t = str(payload.get("name") or payload.get("group") or "")
                                if payload.get("skipped"):
                                    self._job_log(
                                        job_id, "warn",
                                        f"⚠️ [第 {round_idx} 轮 {idx_n}/{tot_n}] start 被拒（code={payload.get('code')!r}），跳过 {name_t}",
                                    )
                                else:
                                    ack_note = f"ack={payload.get('code')}" if payload.get("ok") else "未回执"
                                    self._job_log(
                                        job_id, "info",
                                        f"  ▶ [第 {round_idx} 轮 {idx_n}/{tot_n}] {name_t}（{int(round(per_seg))}s，{ack_note}）",
                                    )
                                    self._job_update(
                                        job_id,
                                        progress=pct,
                                        summary=(
                                            f"自动刷满目标 [第 {round_idx} 轮 · {idx_n}/{tot_n}] {name_t}："
                                            f"总进度 {_fmt_hms(live_cur)} / {_fmt_hms(target_sec)}（{pct}%，还差 {_fmt_hms(live_rem)}）"
                                        ),
                                        counts=dict(counts),
                                    )
                                return
                            if kind == "tick":
                                idx_n = int(payload.get("target_index", 0)) + 1
                                tot_n = int(payload.get("targets_total", len(round_targets)))
                                name_t = str(payload.get("target_name") or "")
                                counts["targets_done"] = int(payload.get("completed_targets") or counts["targets_done"])
                                total_settled = cumulative_timed + round_tracker["round_timed"]
                                self._job_update(
                                    job_id,
                                    progress=pct,
                                    summary=(
                                        f"自动刷满目标 [第 {round_idx} 轮 · {idx_n}/{tot_n}] {name_t}："
                                        f"总进度 {_fmt_hms(live_cur)} / {_fmt_hms(target_sec)}（{pct}%，还差 {_fmt_hms(live_rem)}）"
                                        f" · 本次已结算 {total_settled} 秒"
                                    ),
                                    counts=dict(counts),
                                )
                                if elapsed_r - round_tracker["last_hb_elapsed"] >= 30.0:
                                    round_tracker["last_hb_elapsed"] = elapsed_r
                                    self._job_log(
                                        job_id, "info",
                                        f"  …[第 {round_idx} 轮 {idx_n}/{tot_n}] {name_t}："
                                        f"总进度 {_fmt_hms(live_cur)} / {_fmt_hms(target_sec)}（{pct}%，还差 {_fmt_hms(live_rem)}）"
                                        f" · ping {payload.get('pings_sent', 0)}/{payload.get('pongs_received', 0)}",
                                    )
                                return
                            if kind == "target_stop":
                                idx_n = int(payload.get("index", 0)) + 1
                                tot_n = int(payload.get("total", len(round_targets)))
                                name_t = str(payload.get("name") or payload.get("group") or "")
                                held_s = float(payload.get("held_seconds") or 0.0)
                                round_cum = int(round(float(payload.get("cumulative_timed_seconds") or 0.0)))
                                round_tracker["round_timed"] = round_cum
                                counts["targets_done"] = int(payload.get("completed_targets") or idx_n)
                                counts["timed_seconds"] = cumulative_timed + round_cum
                                counts["credited_seconds"] = max(counts["verified_seconds"], counts["timed_seconds"])
                                ack_txt = "stop ack=0" if payload.get("ok") else f"stop ack={payload.get('code')!r}"
                                self._job_log(
                                    job_id, "ok" if payload.get("ok") else "warn",
                                    f"  ✓ [第 {round_idx} 轮 {idx_n}/{tot_n}] {name_t} 结算 {held_s:.0f}s（{ack_txt}；本次累计 {counts['timed_seconds']}s）",
                                )

                        round_report = duration_mod.run_task_duration(
                            session.open_id,
                            token,
                            round_targets,
                            seconds=per_seg,
                            page_base=page_base,
                            confirm=True,
                            should_stop=lambda: self._cancelled(job_id),
                            on_event=_goal_event,
                            tick_interval=2.0,
                        )
                        round_timed = int(round(float(round_report.timed_seconds or 0.0)))
                        cumulative_timed += round_timed
                        cumulative_elapsed += float(sum(r.held_seconds for r in round_report.records) or round_timed)
                        counts["timed_seconds"] = cumulative_timed
                        counts["r_set"] = int(counts.get("r_set") or 0) + int(round_report.r_set_updates or 0)
                        counts["elapsed_seconds"] = int(round(cumulative_elapsed))
                        if round_report.error:
                            self._job_log(job_id, "warn", f"⚠️ 第 {round_idx} 轮计时通道异常：{round_report.error}")

                        if getattr(round_report, "stopped", "") == "cancelled" or self._cancelled(job_id):
                            stopped_any = True
                            current_sec = max(current_sec, baseline_sec + cumulative_timed)
                            counts["current_seconds"] = int(round(current_sec))
                            counts["remaining_seconds"] = int(round(max(0.0, target_sec - current_sec)))
                            self._job_log(
                                job_id, "warn",
                                f"⚠️ 自动刷满目标已手动停止：已先发 stop 结算当前分段（本次累计结算 {cumulative_timed} 秒）",
                            )
                            break

                        # 本轮结束，回读门户最新近实时必修学习记录，作为下一轮剩余时长真源
                        fresh_sec: float | None = None
                        if round_timed > 0:
                            expected_floor = max(5.0, float(round_timed) * 0.5)
                            poll_budget = 45.0 if round_cap_sec >= 120.0 else 0.0
                            poll_step = 8.0
                            waited_rb = 0.0
                            while True:
                                fresh_sec = _read_fresh_required_seconds()
                                if (
                                    fresh_sec is not None
                                    and prev_portal_sec is not None
                                    and (fresh_sec - prev_portal_sec) >= expected_floor
                                ):
                                    break
                                if waited_rb >= poll_budget or self._cancelled(job_id):
                                    break
                                if self._sleep_interruptible(job_id, min(poll_step, poll_budget - waited_rb)):
                                    stopped_any = True
                                    break
                                waited_rb += poll_step
                        if stopped_any:
                            break

                        if fresh_sec is not None and (prev_portal_sec is None or fresh_sec > prev_portal_sec):
                            prev_portal_sec = fresh_sec
                            current_sec = fresh_sec
                            counts["verified_seconds"] = int(round(max(0.0, fresh_sec - baseline_sec)))
                            counts["credited_seconds"] = max(counts["verified_seconds"], cumulative_timed)
                            consecutive_stalls = 0
                        elif round_timed > 0 and (round_report.acks_ok > 0 or not round_report.error):
                            current_sec += float(round_timed)
                            counts["credited_seconds"] = max(counts["verified_seconds"], cumulative_timed)
                            consecutive_stalls = 0
                            self._job_log(
                                job_id, "info",
                                f"  · 第 {round_idx} 轮已确认结算 {round_timed}s（门户账本同步略有延迟，按确认结算推进）",
                            )
                        else:
                            consecutive_stalls += 1
                            self._job_log(
                                job_id, "warn",
                                f"⚠️ 第 {round_idx} 轮未能结算有效时长（连续异常 {consecutive_stalls}/3）",
                            )
                            self._lifecycle(
                                "[STALL] job=%s round=%s consecutive=%s/3 error=%s",
                                job_id, round_idx, consecutive_stalls, round_report.error or "-",
                            )
                            if consecutive_stalls >= 3:
                                raise RuntimeError(
                                    "连续 3 轮未能结算有效时长，已自动停止，请检查网络或重新登录后再试"
                                )
                            if self._sleep_interruptible(job_id, 15.0 * consecutive_stalls):
                                stopped_any = True
                                break
                            continue

                        rem_after = max(0.0, target_sec - current_sec)
                        pct_after = min(100, int(round((current_sec / max(1.0, target_sec)) * 100)))
                        counts["current_seconds"] = int(round(current_sec))
                        counts["remaining_seconds"] = int(round(rem_after))
                        self._lifecycle(
                            "[ROUND] job=%s course=%s round=%s timed=%ss progress=%s/%s (%s%%)",
                            job_id, course.name, round_idx, round_timed,
                            _fmt_hms(current_sec), _fmt_hms(target_sec), pct_after,
                        )
                        self._job_log(
                            job_id, "ok",
                            f"✓ 第 {round_idx} 轮完成：本轮结算 {round_timed}s · "
                            f"当前总进度 {_fmt_hms(current_sec)} / {_fmt_hms(target_sec)}（{pct_after}%，还差 {_fmt_hms(rem_after)}）",
                        )
                        self._job_update(
                            job_id,
                            progress=min(99, pct_after) if rem_after > 0 else 100,
                            counts=dict(counts),
                            summary=(
                                f"已完成第 {round_idx} 轮：总进度 {_fmt_hms(current_sec)} / {_fmt_hms(target_sec)}"
                                f"（{pct_after}%，还差 {_fmt_hms(rem_after)}）"
                            ),
                        )

                    if stopped_any:
                        summary = (
                            f"已停止：共执行 {round_idx} 轮，本次结算 {cumulative_timed} 秒，"
                            f"当前进度 {_fmt_hms(current_sec)} / {_fmt_hms(target_sec)}"
                        )
                    elif current_sec >= target_sec:
                        summary = (
                            f"已刷满目标：共 {round_idx} 轮，累计 {_fmt_hms(current_sec)} / 目标 {_fmt_hms(target_sec)}"
                            f"（本次结算 {cumulative_timed} 秒"
                            + (f"，门户实增 +{counts['verified_seconds']} 秒" if counts["verified_seconds"] > 0 else "")
                            + "）"
                        )
                    else:
                        summary = (
                            f"已达到最大轮次保护（{round_idx} 轮）：当前 {_fmt_hms(current_sec)} / 目标 {_fmt_hms(target_sec)}"
                            f"（本次结算 {cumulative_timed} 秒）"
                        )
                    if submit_pending:
                        summary = (
                            f"提交 {counts['submitted']} / 失败 {counts['failed']}；" + summary
                        )
            elif duration_strategy == "task":
                # 真实任务模式（/unipusio/ + start/stop + 真实 micro）：
                # 2026-12-02 实测 1× 实时真正计入「本教材必修时长」与逐组 duration。
                from kedaibiao.api import actions as api_actions

                self._job_update(
                    job_id,
                    progress=max(base_pct + 4, 8),
                    summary="正在读取本教材必修任务组与真实 micro…",
                )
                if tree is None:
                    tree = asyncio.run(adapter.native_course_tree(course, with_state=False))
                instance_id = str((tree or {}).get("instance_id") or "")
                page_base = str((tree or {}).get("page_base") or "")
                if not instance_id or not page_base:
                    raise RuntimeError(
                        "读不到本教材真实任务页地址（缺 instance_id / page_base），"
                        "无法按教材任务模式计时；请确认教材已激活或在高级选项中切换旧版房间池"
                    )

                picked_groups, pick_warnings = api_actions._unipus_study_pick_groups(tree)
                for line in pick_warnings:
                    self._job_log(job_id, "info", f"· {line}")
                if not picked_groups:
                    raise RuntimeError("这门课没有可用的任务组，无法启动任务模式计时")

                seg_count = 1 if total_sec <= 360.0 else max(1, min(48, int(round(total_sec / 300.0))))
                per_seg = max(30.0, total_sec / seg_count)
                need_unique = min(seg_count, len(picked_groups))

                async def _resolve_targets() -> tuple[list[Any], list[str]]:
                    cache: dict[str, list[str]] = {}
                    warns: list[str] = []
                    resolved: list[Any] = []
                    for grp in picked_groups:
                        uid = str(grp.get("unit_id") or "")
                        if not uid:
                            continue
                        micros = await api_actions._unipus_unit_micros(
                            unipus_client, instance_id, uid, session.open_id, cache, warns
                        )
                        if not micros:
                            continue
                        resolved.append(
                            duration_mod.TaskTarget(
                                instance=instance_id,
                                unit=uid,
                                group=str(grp.get("id") or ""),
                                micro=micros[0],
                                name=str(grp.get("name") or ""),
                            )
                        )
                        if len(resolved) >= need_unique:
                            break
                    return resolved, warns

                base_targets, micro_warns = asyncio.run(_resolve_targets())
                for line in micro_warns[:4]:
                    self._job_log(job_id, "warn", f"⚠️ {line}")
                if not base_targets:
                    raise RuntimeError(
                        "本教材必修单元均未读到真实 micro（tag2 必须为真实 micro id），无法任务模式计时"
                    )
                targets = [base_targets[i % len(base_targets)] for i in range(seg_count)]
                counts["targets"] = len(targets)
                counts["targets_done"] = 0
                counts["rooms"] = 0
                counts["total_seconds"] = int(round(per_seg * len(targets)))

                plan_preview = duration_mod.plan_task_duration(
                    session.open_id,
                    token,
                    targets,
                    seconds=per_seg,
                    page_base=page_base,
                )
                self._job_update(
                    job_id,
                    progress=max(base_pct + 6, 10),
                    counts=dict(counts),
                    summary=f"已选定 {len(targets)} 段必修任务（每段 {int(round(per_seg))}s），正在连入计时通道…",
                )
                self._job_log(
                    job_id, "info",
                    f"· 真实任务模式计划：目标 {minutes:g} 分钟（共 {len(targets)} 段 × {per_seg:.0f}s），"
                    f"1× 实时计入本教材必修时长",
                )
                for idx_t, tgt in enumerate(targets[:8], start=1):
                    self._job_log(job_id, "info", f"    [{idx_t}/{len(targets)}] {tgt.describe()}")
                if len(targets) > 8:
                    self._job_log(job_id, "info", f"    …其余 {len(targets) - 8} 段将依次轮换计时")

                raw_course = course.raw if isinstance(course.raw, dict) else {}
                resource_id = str(raw_course.get("course_resource_id") or "")
                app_user_id = str(getattr(session, "app_user_id", "") or "")
                touched_units = sorted({t.unit for t in targets})
                touched_groups = sorted({t.group for t in targets})
                before_records: dict[str, dict[str, Any]] = {}
                before_sum: float | None = None

                if confirm and resource_id and app_user_id:
                    read_warns: list[str] = []
                    before_records = asyncio.run(
                        api_actions._unipus_study_unit_records(
                            unipus_client,
                            resource_id=resource_id,
                            unit_ids=touched_units,
                            app_user_id=app_user_id,
                            open_id=session.open_id,
                            warnings=read_warns,
                        )
                    )
                    if before_records or not read_warns:
                        before_sum = sum(
                            float((before_records.get(gid) or {}).get("duration") or 0.0)
                            for gid in touched_groups
                        )
                        self._job_log(
                            job_id, "info",
                            f"· 计时前门户基线：涉及 {len(touched_groups)} 个必修组，当前累计 {before_sum:.0f} 秒",
                        )

                task_tracker = {"last_hb_elapsed": 0.0}

                def _task_event(kind: str, payload: dict[str, Any]) -> None:
                    total_s = max(1.0, float(payload.get("total") or payload.get("total_seconds") or counts["total_seconds"] or 1.0))
                    elapsed_s = float(payload.get("elapsed") or counts["elapsed_seconds"] or 0.0)
                    ratio = max(0.0, min(1.0, elapsed_s / total_s))
                    pct = min(96, max(base_pct + 6, base_pct + int(round(ratio * span_pct))))
                    if kind == "joined":
                        ok_j = bool(payload.get("joined"))
                        self._job_log(
                            job_id, "ok" if ok_j else "warn",
                            "✓ 已连入 U校园任务计时通道（/unipusio/），开始逐段计时"
                            if ok_j
                            else "⚠️ 未收到入房回执，仍继续尝试发送 start 计时",
                        )
                        return
                    if kind == "target_start":
                        idx_n = int(payload.get("index", 0)) + 1
                        tot_n = int(payload.get("total", len(targets)))
                        name_t = str(payload.get("name") or payload.get("group") or "")
                        if payload.get("skipped"):
                            self._job_log(
                                job_id, "warn",
                                f"⚠️ [{idx_n}/{tot_n}] start 被拒（code={payload.get('code')!r} {payload.get('msg') or ''}），跳过 {name_t}",
                            )
                        else:
                            ack_note = f"ack={payload.get('code')}" if payload.get("ok") else "未回执"
                            self._job_log(
                                job_id, "info",
                                f"▶ [{idx_n}/{tot_n}] 开始计时：{name_t}（本段 {int(round(per_seg))}s，{ack_note}）",
                            )
                            self._job_update(
                                job_id,
                                progress=pct,
                                summary=(
                                    f"任务模式计时 [{idx_n}/{tot_n}] {name_t}："
                                    f"已挂 {_fmt_mmss(elapsed_s)} / {_fmt_mmss(total_s)} · "
                                    f"已结算 {counts['timed_seconds']} 秒"
                                ),
                                counts=dict(counts),
                            )
                        return
                    if kind == "tick":
                        idx_n = int(payload.get("target_index", 0)) + 1
                        tot_n = int(payload.get("targets_total", len(targets)))
                        name_t = str(payload.get("target_name") or "")
                        counts["elapsed_seconds"] = int(round(elapsed_s))
                        counts["targets_done"] = int(payload.get("completed_targets") or counts["targets_done"])
                        pct_disp = int(round(ratio * 100))
                        live_summary = (
                            f"任务模式计时 [{idx_n}/{tot_n}] {name_t}："
                            f"已挂 {_fmt_mmss(elapsed_s)} / {_fmt_mmss(total_s)}（{pct_disp}%）"
                            f" · 已结算 {counts['timed_seconds']} 秒（1× 实时计入教材必修）"
                        )
                        self._job_update(
                            job_id,
                            progress=pct,
                            summary=live_summary,
                            counts=dict(counts),
                        )
                        if elapsed_s - task_tracker["last_hb_elapsed"] >= 30.0:
                            task_tracker["last_hb_elapsed"] = elapsed_s
                            self._job_log(
                                job_id, "info",
                                f"  …计时中 [{idx_n}/{tot_n}] {name_t}："
                                f"已挂 {_fmt_mmss(elapsed_s)} / {_fmt_mmss(total_s)}（{pct_disp}%）"
                                f" · ping {payload.get('pings_sent', 0)}/{payload.get('pongs_received', 0)}"
                                f" · 已结算 {counts['timed_seconds']}s",
                            )
                        return
                    if kind == "target_stop":
                        idx_n = int(payload.get("index", 0)) + 1
                        tot_n = int(payload.get("total", len(targets)))
                        name_t = str(payload.get("name") or payload.get("group") or "")
                        held_s = float(payload.get("held_seconds") or 0.0)
                        cum_timed = int(round(float(payload.get("cumulative_timed_seconds") or 0.0)))
                        counts["elapsed_seconds"] = int(round(elapsed_s))
                        counts["targets_done"] = int(payload.get("completed_targets") or idx_n)
                        counts["timed_seconds"] = cum_timed
                        counts["credited_seconds"] = max(counts["verified_seconds"], cum_timed)
                        ack_txt = "stop ack=0" if payload.get("ok") else f"stop ack={payload.get('code')!r}"
                        self._job_log(
                            job_id, "ok" if payload.get("ok") else "warn",
                            f"✓ [{idx_n}/{tot_n}] 已结算：{name_t}（保持 {held_s:.0f}s，{ack_txt}；累计已结算 {cum_timed}s）",
                        )
                        self._job_update(
                            job_id,
                            progress=pct,
                            summary=(
                                f"已结算 {counts['targets_done']}/{tot_n} 段："
                                f"累计 {cum_timed} 秒（{_fmt_mmss(elapsed_s)} / {_fmt_mmss(total_s)}）"
                            ),
                            counts=dict(counts),
                        )

                task_report = duration_mod.run_task_duration(
                    session.open_id,
                    token,
                    targets,
                    seconds=per_seg,
                    page_base=page_base,
                    confirm=confirm,
                    should_stop=lambda: self._cancelled(job_id),
                    on_event=_task_event if confirm else None,
                    tick_interval=2.0,
                )
                timed_sec = int(round(float(task_report.timed_seconds or 0.0)))
                counts["timed_seconds"] = timed_sec
                counts["targets_done"] = sum(
                    1 for rec in task_report.records if not rec.skipped and rec.held_seconds > 0
                )
                counts["r_set"] = int(task_report.r_set_updates or 0)
                if not confirm:
                    self._job_log(job_id, "info", f"· 干跑计划：{task_report.plan.summary()}")
                else:
                    if task_report.error:
                        self._job_log(job_id, "warn", f"⚠️ 任务计时通道异常：{task_report.error}")
                    if getattr(task_report, "stopped", "") == "cancelled":
                        stopped_any = True
                        self._job_log(
                            job_id, "warn",
                            f"⚠️ 刷时长已手动停止：已先发 stop 结算当前分段（累计已结算 {timed_sec} 秒）",
                        )
                    else:
                        counts["elapsed_seconds"] = counts["total_seconds"]

                    # 门户学习记录回读核验（服务端落盘通常有 15~60s 传播延迟）
                    verified_delta = 0.0
                    if resource_id and app_user_id and timed_sec > 0 and before_sum is not None:
                        self._job_update(
                            job_id,
                            progress=97 if not stopped_any else min(95, int(round((counts["elapsed_seconds"] / max(1, counts["total_seconds"])) * 100))),
                            summary=f"计时结束（已结算 {timed_sec} 秒），正在回读门户核验本教材必修时长入账…",
                            counts=dict(counts),
                        )
                        self._job_log(
                            job_id, "info",
                            "· 正在回读门户学习记录，核验本教材必修时长入账（服务端同步约需 15~60 秒）…",
                        )
                        expected_floor = max(5.0, float(timed_sec) * 0.5)
                        poll_budget = 12.0 if stopped_any else 65.0
                        poll_step = 8.0
                        waited_rb = 0.0
                        after_sum = before_sum
                        while True:
                            rb_warns: list[str] = []
                            after_records = asyncio.run(
                                api_actions._unipus_study_unit_records(
                                    unipus_client,
                                    resource_id=resource_id,
                                    unit_ids=touched_units,
                                    app_user_id=app_user_id,
                                    open_id=session.open_id,
                                    warnings=rb_warns,
                                )
                            )
                            if after_records:
                                after_sum = sum(
                                    float((after_records.get(gid) or {}).get("duration") or 0.0)
                                    for gid in touched_groups
                                )
                                verified_delta = max(0.0, after_sum - before_sum)
                            if verified_delta >= expected_floor or waited_rb >= poll_budget:
                                break
                            time.sleep(min(poll_step, poll_budget - waited_rb))
                            waited_rb += poll_step

                        counts["verified_seconds"] = int(round(verified_delta))
                        if verified_delta > 0:
                            counts["credited_seconds"] = int(round(verified_delta))
                            self._job_log(
                                job_id, "ok",
                                f"✓ 门户入账核验通过：本教材必修组实增 +{verified_delta:.0f} 秒"
                                f"（{before_sum:.0f}s → {after_sum:.0f}s）",
                            )
                        else:
                            counts["credited_seconds"] = timed_sec
                            self._job_log(
                                job_id, "info",
                                f"· 全部 start/stop 已发送（已结算 {timed_sec} 秒，ack {task_report.acks_ok}/{task_report.acks_seen}）；"
                                f"门户账本落盘略有延迟，请 1 分钟后点「刷新时长」核对最新读数",
                            )
                    else:
                        counts["credited_seconds"] = timed_sec

                prefix = "已停止" if stopped_any else "完成"
                if not submit_pending:
                    if not confirm:
                        summary = f"预览完成：任务模式目标 {minutes:g} 分钟，将分段计时 {len(targets)} 组（计入本教材必修时长）"
                    else:
                        verify_part = (
                            f"，门户实增 +{counts['verified_seconds']} 秒"
                            if counts["verified_seconds"] > 0
                            else "（门户约 1 分钟内同步入账）"
                        )
                        summary = (
                            f"{prefix}：任务模式 {counts['targets_done']}/{len(targets)} 段，"
                            f"已结算 {counts['timed_seconds']} 秒{verify_part}"
                        )
                else:
                    summary = (
                        f"{prefix}：提交 {counts['submitted']}，跳过 {counts['skipped']}，"
                        f"失败 {counts['failed']}，任务计时已结算 {counts['timed_seconds']} 秒"
                        + (f"（门户实增 +{counts['verified_seconds']} 秒）" if counts["verified_seconds"] > 0 else "")
                    )
            else:
                # 旧版多房间刷时长池（账号级打点，不计入单本教材必修时长）
                plan_preview = duration_mod.plan_duration_pool(
                    session.open_id,
                    token,
                    seconds=total_sec,
                    rooms=int(rooms or 6),
                )
                counts["targets"] = len(plan_preview.rooms)
                counts["rooms"] = len(plan_preview.rooms)
                counts["total_seconds"] = int(round(total_sec))
                self._job_update(
                    job_id,
                    progress=50 if submit_pending else 8,
                    counts=dict(counts),
                    summary=f"正在建立 {len(plan_preview.rooms)} 个学习时长房间连接…",
                )
                self._job_log(
                    job_id, "info",
                    f"· 开始刷时长（旧版房间池）：目标 {minutes:g} 分钟（{int(round(total_sec))} 秒），"
                    f"{len(plan_preview.rooms)} 个房间并发"
                    + ("（超过安全区 20，可能握手被拒）" if len(plan_preview.rooms) > 20 else ""),
                )
                for line in plan_preview.warnings:
                    self._job_log(job_id, "warn", f"⚠️ {line}")
                if confirm:
                    self._job_log(
                        job_id, "info",
                        "· 正在并发入房 → kick → 每 20s 心跳；实时更新进度条、在线房间与 r_set 记账",
                    )

                live_tracker = {"announced_ready": False, "last_credited": 0, "last_r_set": 0}

                def _pool_snapshot(snap: dict[str, Any]) -> None:
                    elapsed = float(snap.get("elapsed") or 0.0)
                    total = max(1.0, float(snap.get("total") or total_sec or 1.0))
                    ratio = max(0.0, min(1.0, elapsed / total))
                    pct = min(99, max(base_pct + 2, base_pct + int(round(ratio * span_pct))))
                    connected = int(snap.get("rooms_connected") or 0)
                    kicked = int(snap.get("rooms_kicked") or 0)
                    alive_n = int(snap.get("alive_rooms") or 0)
                    rooms_n = int(snap.get("rooms_total") or len(plan_preview.rooms))
                    credited = int(round(float(snap.get("credited_seconds") or 0.0)))
                    r_set_n = int(snap.get("r_set_updates") or 0)

                    counts["elapsed_seconds"] = int(round(elapsed))
                    counts["total_seconds"] = int(round(total))
                    counts["alive_rooms"] = alive_n
                    counts["rooms_connected"] = connected
                    counts["rooms_kicked"] = kicked
                    counts["credited_seconds"] = credited
                    counts["r_set"] = r_set_n

                    pct_disp = int(round(ratio * 100))
                    credit_part = (
                        f" · 实时记账 {credited} 秒（r_set {r_set_n} 条）"
                        if credited > 0
                        else " · 等待首批 r_set 记账（约每 60s 回报）"
                    )
                    live_summary = (
                        f"已挂 {_fmt_mmss(elapsed)} / {_fmt_mmss(total)}（{pct_disp}%）"
                        f" · {alive_n}/{rooms_n} 房间在线（入房 {kicked}）{credit_part}"
                    )
                    self._job_update(
                        job_id,
                        progress=pct,
                        summary=live_summary,
                        counts=dict(counts),
                    )

                    ev = str(snap.get("event") or "")
                    detail = snap.get("detail") or {}
                    if ev == "kicked" and not live_tracker["announced_ready"] and kicked >= max(1, min(2, rooms_n)):
                        live_tracker["announced_ready"] = True
                        self._job_log(
                            job_id, "ok",
                            f"✓ 房间池已入房并开始计时（当前已连接 {connected}/{rooms_n}，已 kick {kicked}/{rooms_n}）",
                        )
                    elif ev == "r_set":
                        delta = int(round(float(detail.get("delta") or 0.0)))
                        room_name = str(detail.get("room") or "")
                        self._job_log(
                            job_id, "ok",
                            f"✓ 实时记账 +{delta}s（{room_name}；累计记账 {credited}s / r_set {r_set_n} 条）",
                        )
                    elif ev == "error":
                        room_name = str(detail.get("room") or "")
                        err_txt = str(detail.get("error") or "连接异常")
                        self._job_log(job_id, "warn", f"⚠️ 房间异常（{room_name}）：{err_txt}")

                def _pool_progress(elapsed: float, total: float, alive: int) -> None:
                    pct_disp = int(round(min(1.0, elapsed / max(1.0, total)) * 100))
                    self._job_log(
                        job_id, "info",
                        f"  …刷时长进行中：已挂 {_fmt_mmss(elapsed)} / {_fmt_mmss(total)}（{pct_disp}%）"
                        f" · 在线房间 {alive}/{len(plan_preview.rooms)}"
                        f" · 累计记账 {counts['credited_seconds']}s（r_set {counts['r_set']} 条）",
                    )

                pool_report = duration_mod.run_duration_pool(
                    session.open_id,
                    token,
                    seconds=total_sec,
                    rooms=int(rooms or 6),
                    confirm=confirm,
                    on_progress=_pool_progress if confirm else None,
                    on_snapshot=_pool_snapshot if confirm else None,
                    snapshot_interval=2.0,
                    should_stop=lambda: self._cancelled(job_id),
                )
                counts["rooms"] = len(pool_report.plan.rooms)
                counts["rooms_connected"] = pool_report.rooms_connected
                counts["rooms_kicked"] = pool_report.rooms_kicked
                counts["alive_rooms"] = 0
                counts["credited_seconds"] = int(pool_report.credited_seconds)
                counts["r_set"] = pool_report.r_set_updates
                counts["elapsed_seconds"] = int(round(total_sec)) if confirm and not getattr(pool_report, "stopped", "") else counts["elapsed_seconds"]
                if not confirm:
                    self._job_log(job_id, "info", f"· 干跑计划：{pool_report.plan.summary()}")
                    self._job_log(
                        job_id, "info",
                        f"· 将连 {len(pool_report.plan.rooms)} 条连接："
                        + "、".join(f"{m}/{g}" for m, g in pool_report.plan.rooms),
                    )
                else:
                    self._job_log(
                        job_id, "info",
                        f"· 房间池汇总：连接 {pool_report.rooms_connected} 个 / kick {pool_report.rooms_kicked} 个；"
                        f"累计记账 {pool_report.credited_seconds:.0f} 秒（r_set {pool_report.r_set_updates} 条）",
                    )
                    for name, credited in list(pool_report.per_room.items())[:6]:
                        self._job_log(job_id, "info", f"    {name}: {credited:.0f}s")
                    for err in pool_report.errors[:3]:
                        self._job_log(job_id, "warn", f"    {err}")
                counts["targets"] = len(pool_report.plan.rooms)
                if getattr(pool_report, "stopped", "") == "cancelled":
                    stopped_any = True
                    self._job_log(
                        job_id, "warn",
                        "⚠️ 刷时长被手动停止：本次提前结束，记账只算已收到的那部分",
                    )
                prefix = "已停止" if stopped_any else "完成"
                if not submit_pending:
                    if not confirm:
                        summary = f"预览完成：目标 {minutes:g} 分钟，将启用 {counts['targets']} 个并发房间"
                    else:
                        summary = (
                            f"{prefix}：目标 {minutes:g} 分钟（连接 {pool_report.rooms_connected}/{counts['targets']} 房间），"
                            f"累计记账 {counts['credited_seconds']} 秒（r_set {counts['r_set']} 条）"
                        )
                else:
                    summary = (
                        f"{prefix}：提交 {counts['submitted']}，跳过 {counts['skipped']}，"
                        f"失败 {counts['failed']}，时长房间 {counts['targets']} 个，"
                        f"记账 {counts['credited_seconds']} 秒"
                    )

            final_status = "cancelled" if stopped_any else "done"
            if final_status == "done":
                self._job_update(job_id, counts=dict(counts), progress=100)
            else:
                self._job_update(job_id, counts=dict(counts))
            self._finish_batch_job(job_id, final_status, summary=summary)
            self._job_log(job_id, "ok" if final_status == "done" else "warn", f"■ {summary}")
            self._plog(platform, "ok" if final_status == "done" else "warn", f"■ 刷课 {job_id} {summary}")
        except Exception as exc:  # noqa: BLE001
            message = f"{type(exc).__name__}: {exc}"
            self._finish_batch_job(job_id, "failed", error=message)
            self._job_log(job_id, "error", f"✗ {message}")
            self._plog(platform, "error", f"✗ 刷课 {job_id}：{message}")
            log.exception("刷课失败: %s", job_id)
        finally:
            if adapter is not None:
                with contextlib.suppress(Exception):
                    asyncio.run(adapter.close())
            if runtime is not None:
                with contextlib.suppress(Exception):
                    runtime.close()
            self._release_job_slot(job_id)

    # -- U校园全账号未完成汇总 & 一键自动全部完成 --------------------------

    async def _collect_unipus_pending(
        self,
        adapter: Any,
        *,
        include_ended: bool = False,
        include_exams: bool = True,
    ) -> dict[str, Any]:
        """汇总当前 U校园账号下全部课程的未完成任务点、待补学习时长与待办门户考试。

        - ``list_courses()`` 拿全部班级×教材与门户 ``finish_point_num / total_point_num``；
        - 按 ``(class_name, class_id)`` 去重调用 ``native_grade_ledger``（每学期班级 1 次），
          获取 ``archived / cycleEnd`` 与各教材考核 ``maxHours`` / 成绩账本时长；
        - 对未结课教材并发读取近实时 ``read_study_summary``，拿到最新累计学习秒数；
        - 附带 ``list_portal_exams()`` 门户待办考试列表（本体在 iTEST）。
        """
        from kedaibiao.platforms.unipus import duration as duration_mod

        now_ms = int(time.time() * 1000)
        courses = await adapter.list_courses()

        # 按班级去重拉一次成绩方案与账本（同班 4 本教材共用同一份）
        ledger_by_class: dict[tuple[str, str], dict[str, Any]] = {}
        class_reps: list[tuple[tuple[str, str], Any]] = []
        for c in courses:
            raw = c.raw if isinstance(c.raw, dict) else {}
            ckey = (
                str(raw.get("class_name") or ""),
                str(raw.get("class_numeric_id") or raw.get("class_id") or ""),
            )
            if ckey not in ledger_by_class:
                ledger_by_class[ckey] = {}
                class_reps.append((ckey, c))

        async def _load_ledger(ckey: tuple[str, str], course_obj: Any) -> None:
            if not hasattr(adapter, "native_grade_ledger"):
                return
            try:
                res = await adapter.native_grade_ledger(course_obj)
                if isinstance(res, dict):
                    ledger_by_class[ckey] = res
            except Exception as exc:  # noqa: BLE001
                log.debug("汇总读取成绩账本失败(%s): %s", ckey, exc)

        async def _load_exams() -> list[dict[str, Any]]:
            if not include_exams or not hasattr(adapter, "list_portal_exams"):
                return []
            try:
                rows = await adapter.list_portal_exams()
                return list(rows or [])
            except Exception as exc:  # noqa: BLE001
                log.debug("汇总读取门户考试失败: %s", exc)
                return []

        _, portal_exams = await asyncio.gather(
            asyncio.gather(*(_load_ledger(ck, co) for ck, co in class_reps)),
            _load_exams(),
        )

        # 读取未结课教材的近实时学习汇总秒数（每门 1 次轻量 GET）
        client_obj = adapter.client() if hasattr(adapter, "client") else None
        session_obj = getattr(client_obj, "session", None) if client_obj is not None else None
        app_user_id = str(getattr(session_obj, "app_user_id", "") or "")
        open_id = str(getattr(session_obj, "open_id", "") or "")

        summary_sec_by_cid: dict[str, float | None] = {}
        summary_tasks: list[Any] = []

        def _is_class_ended(ledger: dict[str, Any]) -> bool:
            plan = ledger.get("plan") if isinstance(ledger.get("plan"), dict) else {}
            if plan.get("archived") is True:
                return True
            raw_end = plan.get("cycleEnd")
            if raw_end not in (None, ""):
                try:
                    end_ms = int(float(raw_end))
                    if end_ms > 0 and end_ms < now_ms:
                        return True
                except (TypeError, ValueError):
                    pass
            return False

        async def _load_sr_summary(course_obj: Any, rid: str) -> None:
            if not (client_obj and rid and app_user_id):
                return
            try:
                info = await duration_mod.read_study_total(
                    client_obj, rid, app_user_id
                )
                sec = info.get("duration") if isinstance(info, dict) else None
                if isinstance(sec, (int, float)):
                    summary_sec_by_cid[str(course_obj.remote_id)] = max(0.0, float(sec))
            except Exception as exc:  # noqa: BLE001
                log.debug("汇总读取学习记录失败(%s): %s", course_obj.remote_id, exc)

        for c in courses:
            raw = c.raw if isinstance(c.raw, dict) else {}
            ckey = (
                str(raw.get("class_name") or ""),
                str(raw.get("class_numeric_id") or raw.get("class_id") or ""),
            )
            ledger = ledger_by_class.get(ckey) or {}
            ended = _is_class_ended(ledger)
            rid = str(raw.get("course_resource_id") or "").strip()
            if (not ended or include_ended) and rid and app_user_id:
                summary_tasks.append(_load_sr_summary(c, rid))

        if summary_tasks:
            await asyncio.gather(*summary_tasks)

        course_rows: list[dict[str, Any]] = []
        active_courses = 0
        ended_courses = 0
        courses_with_pending_tasks = 0
        courses_with_pending_duration = 0
        total_pending_tasks = 0
        total_done_tasks = 0
        total_all_tasks = 0
        total_current_sec = 0.0
        total_target_sec = 0.0
        total_remaining_sec = 0.0

        for c in courses:
            raw = c.raw if isinstance(c.raw, dict) else {}
            cid = str(c.remote_id)
            ckey = (
                str(raw.get("class_name") or ""),
                str(raw.get("class_numeric_id") or raw.get("class_id") or ""),
            )
            ledger = ledger_by_class.get(ckey) or {}
            ended = _is_class_ended(ledger)
            activated = raw.get("activated") is not False
            finish_pts = max(0, int(raw.get("finish_point_num") or 0))
            total_pts = max(0, int(raw.get("total_point_num") or 0))
            pending_pts = max(0, total_pts - finish_pts)

            instance_id = str(
                raw.get("course_instance_id")
                or raw.get("instance_id")
                or raw.get("course_id_v2")
                or ""
            )
            sr_val = summary_sec_by_cid.get(cid)
            sr_dict = {"summary_seconds": sr_val, "realtime": sr_val is not None} if sr_val is not None else {}
            goal = self._extract_unipus_duration_goal(
                {
                    "course": c.name,
                    "instance_id": instance_id,
                    "grade": ledger,
                    "study_record": sr_dict,
                },
                course_name=c.name,
            )
            # 若账本也有值，取账本与学习记录汇总中较大值，避免短时同步差导致低估已学时长
            ledger_goal = self._extract_unipus_duration_goal(
                {"course": c.name, "instance_id": instance_id, "grade": ledger, "study_record": {}},
                course_name=c.name,
            )
            cur_sec = max(float(goal["current_seconds"] or 0.0), float(ledger_goal["current_seconds"] or 0.0))
            target_sec = goal["target_seconds"]
            target_h = goal["target_hours"]
            rem_sec = max(0.0, float(target_sec) - cur_sec) if target_sec is not None else None

            needs_tasks = pending_pts > 0
            needs_duration = rem_sec is not None and rem_sec > 0
            in_scope = (not ended) or include_ended
            needs_action = bool(in_scope and activated and (needs_tasks or needs_duration))

            if ended:
                ended_courses += 1
            else:
                active_courses += 1

            if in_scope:
                total_done_tasks += finish_pts
                total_all_tasks += total_pts
                total_pending_tasks += pending_pts
                if needs_tasks and activated:
                    courses_with_pending_tasks += 1
                if target_sec is not None:
                    total_current_sec += min(cur_sec, float(target_sec))
                    total_target_sec += float(target_sec)
                    total_remaining_sec += float(rem_sec or 0.0)
                    if needs_duration and activated:
                        courses_with_pending_duration += 1

            course_rows.append({
                "course_id": cid,
                "name": c.name,
                "class_name": str(raw.get("class_name") or ""),
                "instance_id": instance_id,
                "activated": activated,
                "ended": ended,
                "finish_points": finish_pts,
                "total_points": total_pts,
                "pending_tasks": pending_pts,
                "current_seconds": int(round(cur_sec)),
                "target_hours": target_h,
                "target_seconds": int(round(target_sec)) if target_sec is not None else None,
                "remaining_seconds": int(round(rem_sec)) if rem_sec is not None else None,
                "duration_scope": goal["scope"],
                "needs_tasks": needs_tasks,
                "needs_duration": needs_duration,
                "needs_action": needs_action,
            })

        # 按「需处理优先 → 未结课优先」排序
        course_rows.sort(
            key=lambda r: (
                0 if r["needs_action"] else 1,
                0 if not r["ended"] else 1,
                -(r["pending_tasks"] > 0),
                -(r["remaining_seconds"] or 0),
            )
        )

        # 过滤未结束的门户考试（status != 3/已结束，或全部列出便于核对）
        active_exams = [
            ex for ex in portal_exams
            if isinstance(ex, dict) and str(ex.get("status")) not in ("3", "4", "finished", "ended")
        ]

        return {
            "scanned_at": _now(),
            "include_ended": bool(include_ended),
            "totals": {
                "courses_total": len(course_rows),
                "active_courses": active_courses,
                "ended_courses": ended_courses,
                "courses_with_pending_tasks": courses_with_pending_tasks,
                "courses_with_pending_duration": courses_with_pending_duration,
                "pending_tasks": total_pending_tasks,
                "done_tasks": total_done_tasks,
                "total_tasks": total_all_tasks,
                "current_duration_seconds": int(round(total_current_sec)),
                "target_duration_seconds": int(round(total_target_sec)),
                "remaining_duration_seconds": int(round(total_remaining_sec)),
                "pending_exams": len(active_exams),
            },
            "courses": course_rows,
            "exams": active_exams,
        }

    def _find_matching_itest_account(
        self,
        viewer: Viewer | None,
        username: str,
    ) -> Any | None:
        """查找与当前 U校园账号用户名一致的 iTEST 账号；不是同一个账号返回 None。"""
        want = str(username or "").strip().lower()
        if not want:
            return None
        owner = viewer.user_id if (viewer and viewer.authenticated) else None
        try:
            def _pick(st: AccountStore) -> Any | None:
                rows = st.list_for(owner, "itest")
                if not rows and viewer and viewer.is_superadmin:
                    rows = st.list_for(None, "itest")
                matched = [
                    a for a in rows
                    if str(a.username or "").strip().lower() == want
                ]
                if not matched:
                    return None
                for a in matched:
                    if a.is_active:
                        return a
                return matched[0]

            return self._with_accounts(_pick)
        except Exception:  # noqa: BLE001
            return None

    def unipus_pending_summary(
        self,
        platform: str = "unipus",
        *,
        viewer: Viewer | None = None,
        account_id: int | None = None,
        include_ended: bool = False,
    ) -> dict[str, Any]:
        """只读：一键统计该 U校园账号下所有未完成任务（课程任务点 + 考核学习时长 + 同账号门户考试）。"""
        scope = self._check_platform(platform)
        assert scope is not None
        with self._acquire_platform_module(scope):
            cls: Any = adapters.get(scope)
            if not getattr(cls, "native_submit_flow", False):
                raise ConsoleError(
                    f"{getattr(cls, 'display_name', scope)} 暂不支持一键未完成汇总",
                    kind="not_supported", status=501,
                )
            creds, cookie_file = self._resolve_login(scope, viewer, account_id=account_id)
            acct_meta = self._active_account_meta(scope, viewer, account_id=account_id)
            owner_id = viewer.user_id if (viewer and viewer.authenticated) else 0
            unipus_user = str(
                acct_meta.get("account_username") or getattr(creds, "username", "") or ""
            ).strip()
            matched_itest = self._find_matching_itest_account(viewer, unipus_user)

            runtime = build_runtime(
                root=self.root, environ=self._llm_environ(),
                cookie_file=cookie_file, owner_id=owner_id,
            )
            adapter: Any = None
            try:
                adapter = runtime.make_adapter(scope)
                restore_adapter_session(adapter, cookie_file)
                if not asyncio.run(adapter.refresh_session(creds)):
                    raise ConsoleError(
                        f"{scope} 登录失败（会话可能已失效，请到「账号」页重新登录）",
                        kind=PLATFORM_ERROR, status=502,
                    )
                summary = asyncio.run(
                    self._collect_unipus_pending(
                        adapter,
                        include_ended=bool(include_ended),
                        include_exams=bool(matched_itest),
                    )
                )
                self._persist_unipus_progress_from_summary(
                    acct_meta.get("account_id"), summary
                )
                return _jsonable({
                    "platform": scope,
                    **acct_meta,
                    "itest_account_matched": bool(matched_itest),
                    "itest_account_id": matched_itest.id if matched_itest else None,
                    "itest_account_username": matched_itest.username if matched_itest else "",
                    **summary,
                })
            finally:
                if adapter is not None:
                    with contextlib.suppress(Exception):
                        asyncio.run(adapter.close())
                runtime.close()

    def start_unipus_auto_complete_all(
        self,
        platform: str = "unipus",
        *,
        courses: list[str] | None = None,
        do_tasks: bool = True,
        do_duration: bool = True,
        confirm: bool = False,
        only_required: bool = True,
        llm_subjective: bool | None = None,
        subjective_placeholder: str = "",
        interval: float = 20.0,
        max_groups_per_course: int = 200,
        round_minutes: float | None = None,
        include_ended: bool = False,
        viewer: Viewer | None = None,
        account_id: int | None = None,
    ) -> dict[str, Any]:
        """一键完成当前账号下所有未完成教材：先按序清完各教材未完成必修任务点，再逐本刷满考核目标时长。

        同一账号按序排队执行（避免同账号并发触发限流或被服务端平摊 1× 时长）；
        不同账号之间彼此隔离，可同时并发运行各自的「一键全清」队列。
        """
        scope = self._check_platform(platform)
        assert scope is not None
        with self._acquire_platform_module(scope):
            return self._start_unipus_auto_complete_all_impl(
                scope,
                courses=courses, do_tasks=do_tasks, do_duration=do_duration,
                confirm=confirm, only_required=only_required,
                llm_subjective=llm_subjective,
                subjective_placeholder=subjective_placeholder,
                interval=interval, max_groups_per_course=max_groups_per_course,
                round_minutes=round_minutes, include_ended=include_ended,
                viewer=viewer, account_id=account_id,
            )

    def _start_unipus_auto_complete_all_impl(
        self,
        scope: str,
        *,
        courses: list[str] | None = None,
        do_tasks: bool = True,
        do_duration: bool = True,
        confirm: bool = False,
        only_required: bool = True,
        llm_subjective: bool | None = None,
        subjective_placeholder: str = "",
        interval: float = 20.0,
        max_groups_per_course: int = 200,
        round_minutes: float | None = None,
        include_ended: bool = False,
        viewer: Viewer | None = None,
        account_id: int | None = None,
    ) -> dict[str, Any]:
        cls: Any = adapters.get(scope)
        if not getattr(cls, "native_submit_flow", False):
            raise ConsoleError(
                f"{getattr(cls, 'display_name', scope)} 暂不支持一键自动全清",
                kind="not_supported", status=501,
            )
        do_tasks = bool(do_tasks)
        do_duration = bool(do_duration)
        if not (do_tasks or do_duration):
            raise ConsoleError(
                "至少需要勾选「完成课程任务点」或「刷满目标学习时长」之一",
                kind="bad_request", status=400,
            )
        interval = max(5.0, min(float(interval or 20.0), 120.0))
        try:
            max_groups_per_course = int(max_groups_per_course or 200)
        except (TypeError, ValueError):
            max_groups_per_course = 200
        max_groups_per_course = max(1, min(max_groups_per_course, 500))

        round_min_val = 60.0
        if round_minutes is not None and str(round_minutes).strip() != "":
            try:
                round_min_val = float(round_minutes)
            except (TypeError, ValueError) as exc:
                raise ConsoleError("round_minutes 必须是数字", kind="bad_request", status=400) from exc
        round_min_val = max(0.5, min(round_min_val, 120.0))

        selected_ids = [
            str(cid).strip() for cid in (courses or []) if str(cid).strip()
        ]
        use_llm_subjective = (
            bool(self.llm_status().get("enabled"))
            if llm_subjective is None
            else bool(llm_subjective)
        )

        creds, cookie_file = self._resolve_login(scope, viewer, account_id=account_id)
        acct_meta = self._active_account_meta(scope, viewer, account_id=account_id)
        owner_id = viewer.user_id if (viewer and viewer.authenticated) else 0
        slot_key = self._job_slot_for(scope, acct_meta, cookie_file, owner_id)

        parts: list[str] = []
        if do_tasks:
            parts.append("课程任务")
        if do_duration:
            parts.append("目标时长")
        title = f"U校园一键全清（{' + '.join(parts)}）"
        if not confirm:
            title += " · 预览"

        auto_counts = {
            "phase": "scan",
            "submitted": 0, "skipped": 0, "failed": 0,
            "courses_tasks_total": 0, "courses_tasks_done": 0,
            "courses_duration_total": 0, "courses_duration_done": 0,
            "timed_seconds": 0, "verified_seconds": 0,
            "credited_seconds": 0, "elapsed_seconds": 0,
            "remaining_duration_seconds": 0,
        }
        auto_log_line = (
            f"$ {title}（{'真跑' if confirm else '干跑'}；"
            f"范围={'指定 ' + str(len(selected_ids)) + ' 门' if selected_ids else '全部未结课教材'}；"
            f"主观题={'大模型作答' if use_llm_subjective else ('占位文本' if subjective_placeholder else '未开启大模型')}）"
        )
        if scope == "unipus" and self._should_use_isolated_worker(scope):
            with self._lock:
                if self._active_jobs_by_key.get(slot_key) is not None:
                    who = f"账号「{acct_meta.get('account_label')}」" if acct_meta.get("account_label") else "当前账号"
                    raise ConsoleError(f"{who}已有任务在跑，请等待完成或停止后再启动。", kind="busy", status=409)
            gen, ver = self._module_gen_info(scope)
            try:
                wjob = self.job_supervisor.spawn(
                    job_type="unipus.auto_complete_all",
                    entrypoint="kedaibiao.platforms.unipus.jobs:run_auto_complete_all_worker",
                    module_id=scope,
                    module_generation=gen,
                    module_version=ver,
                    platform=scope,
                    owner_id=owner_id,
                    account_id=acct_meta.get("account_id"),
                    slot_key=slot_key,
                    title=title,
                    params={
                        "title": title,
                        "courses": selected_ids,
                        "do_tasks": do_tasks,
                        "do_duration": do_duration,
                        "confirm": bool(confirm),
                        "only_required": bool(only_required),
                        "llm_subjective": use_llm_subjective,
                        "subjective_placeholder": str(subjective_placeholder or ""),
                        "interval": interval,
                        "max_groups_per_course": max_groups_per_course,
                        "round_minutes": round_min_val,
                        "include_ended": bool(include_ended),
                        "counts": auto_counts,
                        "_slot_key": slot_key,
                        **acct_meta,
                    },
                    cookie_file=cookie_file,
                    credentials=creds,
                    meta={
                        "kind": "auto-all",
                        "confirm": bool(confirm),
                        "do_tasks": do_tasks,
                        "do_duration": do_duration,
                        "only_required": bool(only_required),
                        "llm_subjective": use_llm_subjective,
                        "courses": selected_ids,
                        "progress": 0,
                        "counts": auto_counts,
                        **acct_meta,
                    },
                    root=self.root,
                )
            except JobBusyError as exc:
                raise ConsoleError(str(exc), kind="busy", status=409) from exc
            self.job_supervisor.store.append_log(wjob["job_id"], "info", auto_log_line)
            self._plog(
                scope, "info",
                f"$ 一键全清 {wjob['job_id']}（{'真跑' if confirm else '干跑'}；tasks={do_tasks}；duration={do_duration}；"
                f"courses={len(selected_ids) or 'auto'}）",
            )
            self._lifecycle(
                "[START] job=%s platform=%s account=%s confirm=%s tasks=%s duration=%s courses=%s title=%s (isolated gen=v%d)",
                wjob["job_id"], scope, acct_meta.get("account_id"), bool(confirm),
                do_tasks, do_duration, len(selected_ids) or "auto", title, gen,
            )
            return _jsonable(wjob)

        with self._lock:
            self._seq += 1
            job_id = f"a-{self._seq}"
            job: dict[str, Any] = {
                "job_id": job_id,
                "kind": "auto-all",
                "platform": scope,
                "title": title,
                "confirm": bool(confirm),
                "do_tasks": do_tasks,
                "do_duration": do_duration,
                "only_required": bool(only_required),
                "llm_subjective": use_llm_subjective,
                "courses": selected_ids,
                "status": "running",
                "progress": 0,
                "started_at": _now(),
                "finished_at": None,
                "summary": "正在扫描该账号下所有未完成教材与目标时长…",
                "error": "",
                "logs": [],
                "counts": auto_counts,
                "owner_id": owner_id,
                **acct_meta,
            }
            self._register_job_locked(
                job, slot_key, acct_label=str(acct_meta.get("account_label") or "")
            )

        self._job_log(job_id, "info", auto_log_line)
        self._plog(
            scope, "info",
            f"$ 一键全清 {job_id}（{'真跑' if confirm else '干跑'}；tasks={do_tasks}；duration={do_duration}；"
            f"courses={len(selected_ids) or 'auto'}）",
        )
        self._lifecycle(
            "[START] job=%s platform=%s account=%s confirm=%s tasks=%s duration=%s courses=%s title=%s",
            job_id, scope, acct_meta.get("account_id"), bool(confirm),
            do_tasks, do_duration, len(selected_ids) or "auto", title,
        )
        threading.Thread(
            target=self._run_unipus_auto_complete_all,
            args=(
                job_id, scope, selected_ids, do_tasks, do_duration, bool(confirm),
                bool(only_required), use_llm_subjective, str(subjective_placeholder or ""),
                interval, max_groups_per_course, round_min_val, bool(include_ended),
                owner_id, cookie_file, creds,
            ),
            name=f"kedaibiao-auto-all-{job_id}",
            daemon=True,
        ).start()
        return _jsonable(job)

    def _run_unipus_auto_complete_all(
        self,
        job_id: str,
        platform: str,
        selected_ids: list[str],
        do_tasks: bool,
        do_duration: bool,
        confirm: bool,
        only_required: bool,
        llm_subjective: bool,
        subjective_placeholder: str,
        interval: float,
        max_groups_per_course: int,
        round_minutes: float,
        include_ended: bool,
        owner_id: int,
        cookie_file: str | None,
        credentials: Any,
    ) -> None:
        """后台顺序清完当前账号下全部未完成教材的任务点与目标学习时长。"""
        import math
        from kedaibiao.api import actions as api_actions
        from kedaibiao.platforms.unipus import duration as duration_mod
        from kedaibiao.platforms.unipus import endpoints as unipus_endpoints

        def _fmt_hms(sec: float) -> str:
            s = max(0, int(round(sec)))
            h, rem = divmod(s, 3600)
            m, rem_s = divmod(rem, 60)
            return f"{h:02d}:{m:02d}:{rem_s:02d}"

        runtime = None
        adapter: Any = None
        counts: dict[str, Any] = {
            "phase": "scan",
            "submitted": 0, "skipped": 0, "failed": 0,
            "courses_tasks_total": 0, "courses_tasks_done": 0,
            "courses_duration_total": 0, "courses_duration_done": 0,
            "timed_seconds": 0, "verified_seconds": 0,
            "credited_seconds": 0, "elapsed_seconds": 0,
            "remaining_duration_seconds": 0,
        }
        try:
            self._job_update(job_id, progress=3, summary="正在恢复登录会话…")
            runtime = build_runtime(
                root=self.root, environ=self._llm_environ(),
                cookie_file=cookie_file, owner_id=owner_id,
            )
            adapter = runtime.make_adapter(platform)
            if subjective_placeholder and hasattr(adapter, "subjective_placeholder"):
                adapter.subjective_placeholder = str(subjective_placeholder)
            restore_adapter_session(adapter, cookie_file)
            self._restore_session(job_id, adapter, credentials)

            self._job_update(job_id, progress=6, summary="正在汇总该账号下所有未完成教材与目标时长…")
            pending_info = asyncio.run(
                self._collect_unipus_pending(
                    adapter, include_ended=include_ended, include_exams=False
                )
            )
            all_course_objs = {
                str(c.remote_id): c for c in asyncio.run(adapter.list_courses())
            }
            all_rows = pending_info.get("courses") or []
            if selected_ids:
                want_set = set(selected_ids)
                candidate_rows = [r for r in all_rows if str(r["course_id"]) in want_set]
            else:
                candidate_rows = [r for r in all_rows if r.get("needs_action")]

            skipped_unactivated = [r for r in candidate_rows if not r.get("activated")]
            for urow in skipped_unactivated:
                self._job_log(
                    job_id, "warn",
                    f"⚠️ 跳过未激活教材：{urow['name']}（需先在网页端输入激活码）",
                )
            active_rows = [r for r in candidate_rows if r.get("activated")]

            task_queue = [
                r for r in active_rows
                if do_tasks and int(r.get("pending_tasks") or 0) > 0
            ]
            dur_queue = [
                r for r in active_rows
                if do_duration and int(r.get("remaining_seconds") or 0) > 0
            ]
            counts["courses_tasks_total"] = len(task_queue)
            counts["courses_duration_total"] = len(dur_queue)
            total_dur_rem = sum(int(r.get("remaining_seconds") or 0) for r in dur_queue)
            counts["remaining_duration_seconds"] = total_dur_rem

            total_pending_pts = sum(int(r.get("pending_tasks") or 0) for r in task_queue)
            self._job_log(
                job_id, "info",
                f"· 账号扫描完成：待清课程任务 {len(task_queue)} 门（约 {total_pending_pts} 组），"
                f"待刷目标时长 {len(dur_queue)} 门（共缺 {_fmt_hms(total_dur_rem)}）",
            )
            for ex in (pending_info.get("exams") or [])[:5]:
                self._job_log(
                    job_id, "warn",
                    f"· 检测到门户考试《{ex.get('name')}》（截止 {ex.get('end_at') or '—'}）：考试本体在 iTEST，请到 iTEST 单独一键自动化并人工确认交卷",
                )

            if not task_queue and not dur_queue:
                summary = "该账号所选考核教材的任务点与目标学习时长均已完成，无需操作"
                self._job_update(job_id, progress=100, counts=dict(counts))
                self._finish_batch_job(job_id, "done", summary=summary)
                self._job_log(job_id, "ok", f"✓ {summary}")
                self._plog(platform, "ok", f"■ 一键全清 {job_id} {summary}")
                return

            if not confirm:
                if task_queue:
                    self._job_log(job_id, "info", "【阶段 1 · 课程必修任务点（按序执行）】")
                    for idx_q, r in enumerate(task_queue, start=1):
                        self._job_log(
                            job_id, "info",
                            f"  [{idx_q}/{len(task_queue)}] {r['name']}：当前 {r['finish_points']}/{r['total_points']}，待补 {r['pending_tasks']} 组",
                        )
                if dur_queue:
                    self._job_log(job_id, "info", "【阶段 2 · 考核目标学习时长（按序 1× 实时刷满，不平摊）】")
                    for idx_q, r in enumerate(dur_queue, start=1):
                        self._job_log(
                            job_id, "info",
                            f"  [{idx_q}/{len(dur_queue)}] {r['name']}：已学 {_fmt_hms(r['current_seconds'])} / 目标 {r['target_hours']:g}h，还差 {_fmt_hms(r['remaining_seconds'])}",
                        )
                summary = (
                    f"预览完成：待清任务 {len(task_queue)} 门（{total_pending_pts} 组）"
                    f" + 待刷时长 {len(dur_queue)} 门（共 {_fmt_hms(total_dur_rem)}），将自动按序清完"
                )
                self._job_update(job_id, progress=100, counts=dict(counts))
                self._finish_batch_job(job_id, "done", summary=summary)
                self._job_log(job_id, "ok", f"■ {summary}")
                return

            stopped_any = False
            task_weight = 40 if (task_queue and dur_queue) else (90 if task_queue else 0)
            dur_base = 8 + task_weight
            dur_span = max(10, 96 - dur_base)

            # -------- 阶段 1：逐本顺序清完未完成必修任务点 --------
            if task_queue:
                counts["phase"] = "tasks"
                self._job_log(
                    job_id, "info",
                    f"=== 阶段 1：按序提交 {len(task_queue)} 门教材的未完成必修任务点 ===",
                )
                for c_idx, crow in enumerate(task_queue, start=1):
                    if self._cancelled(job_id):
                        stopped_any = True
                        break
                    cid = str(crow["course_id"])
                    cobj = all_course_objs.get(cid)
                    if cobj is None:
                        self._job_log(job_id, "warn", f"⚠️ 找不到课程对象 {cid}，跳过")
                        continue
                    self._job_log(
                        job_id, "info",
                        f"→ [任务 {c_idx}/{len(task_queue)}] {crow['name']}（预计待补 {crow['pending_tasks']} 组）",
                    )
                    self._job_update(
                        job_id,
                        progress=min(dur_base - 1, 8 + int(round(((c_idx - 1) / max(1, len(task_queue))) * task_weight))),
                        counts=dict(counts),
                        summary=f"一键全清 [阶段 1 · 任务 {c_idx}/{len(task_queue)}] 正在读取《{crow['name']}》教材树…",
                    )
                    try:
                        tree = asyncio.run(adapter.native_course_tree(cobj, with_state=True))
                    except Exception as exc:  # noqa: BLE001
                        self._job_log(
                            job_id, "error",
                            f"✗ 读取《{crow['name']}》教材树失败：{type(exc).__name__}: {exc}（跳过该门继续下一门）",
                        )
                        continue
                    groups = [g for unit in tree.get("units") or [] for g in unit.get("groups") or []]
                    scope_groups = [g for g in groups if (g.get("required") or not only_required)]
                    pending = [g for g in scope_groups if not g.get("finished")]
                    if len(pending) > max_groups_per_course:
                        self._job_log(
                            job_id, "warn",
                            f"  · 单门上限 {max_groups_per_course} 组，剩余 {len(pending) - max_groups_per_course} 组可下一轮再补",
                        )
                        pending = pending[:max_groups_per_course]
                    self._job_log(job_id, "info", f"  · 本门实测待提交 {len(pending)} 组")

                    course_aborted = False
                    for g_idx, group in enumerate(pending):
                        if self._cancelled(job_id):
                            stopped_any = True
                            break
                        if course_aborted:
                            counts["skipped"] += 1
                            continue
                        overrides: dict[str, list[str]] = {}
                        plan_for_group: dict[str, Any] | None = None
                        missing_rows: list[dict[str, Any]] = []
                        need_plan_check = bool(
                            group.get("needs_answer")
                            or str(group.get("type") or "") == "basic-scoop-content"
                        )
                        if need_plan_check and hasattr(adapter, "native_plan"):
                            try:
                                plan_for_group = asyncio.run(adapter.native_plan(group["assignment_id"]))
                                missing_rows = self._missing_subjective_rows(plan_for_group)
                            except Exception as exc:  # noqa: BLE001
                                self._job_log(
                                    job_id, "warn",
                                    f"  · 读取 {group['name']} 题目详情失败（{type(exc).__name__}: {exc}）",
                                )
                                if group.get("needs_answer"):
                                    missing_rows = [{"needs_answer": True}]
                        elif group.get("needs_answer"):
                            missing_rows = [{"needs_answer": True}]

                        if missing_rows and llm_subjective:
                            try:
                                overrides = asyncio.run(
                                    self._llm_fill_group(job_id, adapter, group, plan=plan_for_group)
                                )
                            except Exception as exc:  # noqa: BLE001
                                self._job_log(
                                    job_id, "warn",
                                    f"  · 大模型作答失败（{type(exc).__name__}: {exc}）",
                                )
                        if missing_rows and not overrides and not subjective_placeholder:
                            counts["failed"] += 1
                            self._job_log(
                                job_id, "error",
                                f"  ✗ {group['name']} 跳过：服务端无标准答案，且"
                                + ("大模型未生成有效内容" if llm_subjective else "未开启大模型作答"),
                            )
                            self._job_update(job_id, counts=dict(counts))
                            continue
                        try:
                            if overrides:
                                res = asyncio.run(
                                    adapter.native_submit(
                                        group["assignment_id"], answer_overrides=overrides
                                    )
                                )
                            else:
                                res = asyncio.run(adapter.native_submit(group["assignment_id"]))
                            counts["submitted"] += 1
                            self._record_console_submission(
                                getattr(runtime, "store", None),
                                platform,
                                assignment_id=str(group.get("assignment_id") or ""),
                                ok=bool(res.get("ok", res.get("accepted", True))),
                                score=res.get("score") if isinstance(res.get("score"), (int, float)) else None,
                                message=f"一键全清：{crow.get('name') or ''} · {group.get('name') or ''}",
                                raw={"code": res.get("code"), "score_pct": res.get("score_pct")},
                                owner_id=owner_id,
                            )
                            self._job_log(
                                job_id, "ok",
                                f"  ✓ 已提交 {group['name']}：code={res.get('code')!r}",
                            )
                            frac = ((c_idx - 1) + (g_idx + 1) / max(1, len(pending))) / max(1, len(task_queue))
                            self._job_update(
                                job_id,
                                progress=min(dur_base - 1, 8 + int(round(frac * task_weight))),
                                counts=dict(counts),
                                summary=(
                                    f"一键全清 [阶段 1 · 任务 {c_idx}/{len(task_queue)}] {crow['name']}："
                                    f"{g_idx + 1}/{len(pending)} 组（累计提交 {counts['submitted']} / 失败 {counts['failed']}）"
                                ),
                            )
                            if g_idx < len(pending) - 1:
                                if self._sleep_interruptible(job_id, interval):
                                    stopped_any = True
                                    break
                        except Exception as exc:  # noqa: BLE001
                            counts["failed"] += 1
                            self._job_log(
                                job_id, "error",
                                f"  ✗ {group['name']} 提交失败：{type(exc).__name__}: {exc}",
                            )
                            self._job_update(job_id, counts=dict(counts))
                            if type(exc).__name__ == "UnipusRateLimited":
                                wait = max(60.0, min(float(getattr(exc, "retry_after", 0) or 120.0), 180.0))
                                self._job_log(
                                    job_id, "warn",
                                    f"  ⚠️ 触发平台限流，冷却 {wait:.0f}s 后继续下一门教材",
                                )
                                course_aborted = True
                                if self._sleep_interruptible(job_id, wait):
                                    stopped_any = True
                                    break
                    if not stopped_any:
                        counts["courses_tasks_done"] += 1
                        self._job_update(job_id, counts=dict(counts))

            # -------- 阶段 2：逐本顺序刷满各教材目标学习时长 --------
            if dur_queue and not stopped_any:
                counts["phase"] = "duration"
                round_cap_sec = max(30.0, float(round_minutes) * 60.0)
                initial_queue_rem = max(1.0, float(total_dur_rem))
                queue_elapsed_total = 0.0
                self._job_log(
                    job_id, "info",
                    f"=== 阶段 2：按序 1× 实时刷满 {len(dur_queue)} 门教材的目标学习时长（共约 {_fmt_hms(total_dur_rem)}）===",
                )
                for d_idx, drow in enumerate(dur_queue, start=1):
                    if self._cancelled(job_id):
                        stopped_any = True
                        break
                    cid = str(drow["course_id"])
                    cobj = all_course_objs.get(cid)
                    if cobj is None:
                        continue
                    self._restore_session(job_id, adapter, credentials)
                    unipus_client = adapter.client()
                    session = unipus_client.session
                    token = unipus_client.auth_headers(
                        unipus_endpoints.UnipusApp.UCONTENT
                    )[unipus_endpoints.UCONTENT_AUTH_HEADER]

                    try:
                        try:
                            tree = asyncio.run(
                                adapter.native_course_tree(
                                    cobj, with_state=False, with_study_record=True
                                )
                            )
                        except TypeError:
                            tree = asyncio.run(adapter.native_course_tree(cobj, with_state=False))
                    except Exception as exc:  # noqa: BLE001
                        self._job_log(
                            job_id, "error",
                            f"✗ 读取《{drow['name']}》时长目录失败：{type(exc).__name__}: {exc}（跳过该门继续下一门）",
                        )
                        continue

                    instance_id = str((tree or {}).get("instance_id") or "")
                    page_base = str((tree or {}).get("page_base") or "")
                    if not instance_id or not page_base:
                        self._job_log(job_id, "warn", f"⚠️ 《{drow['name']}》缺少任务页地址，跳过时长刷取")
                        continue

                    goal = self._extract_unipus_duration_goal(tree, course_name=cobj.name)
                    if goal["target_seconds"] is None or goal["target_seconds"] <= 0:
                        self._job_log(job_id, "warn", f"⚠️ 《{drow['name']}》未读取到目标时长，跳过")
                        continue

                    target_sec = float(goal["target_seconds"])
                    baseline_sec = float(goal["current_seconds"])
                    current_sec = baseline_sec
                    if current_sec >= target_sec:
                        counts["courses_duration_done"] += 1
                        self._job_log(
                            job_id, "ok",
                            f"✓ [时长 {d_idx}/{len(dur_queue)}]《{drow['name']}》已达标（{_fmt_hms(current_sec)} / {_fmt_hms(target_sec)}），自动切换下一本",
                        )
                        continue

                    picked_groups, _ = api_actions._unipus_study_pick_groups(tree)
                    if not picked_groups:
                        self._job_log(job_id, "warn", f"⚠️ 《{drow['name']}》无可用必修学习组，跳过")
                        continue

                    async def _resolve_book_targets() -> list[Any]:
                        cache: dict[str, list[str]] = {}
                        warns: list[str] = []
                        resolved: list[Any] = []
                        for grp in picked_groups:
                            uid = str(grp.get("unit_id") or "")
                            if not uid:
                                continue
                            micros = await api_actions._unipus_unit_micros(
                                unipus_client, instance_id, uid, session.open_id, cache, warns
                            )
                            if not micros:
                                continue
                            resolved.append(
                                duration_mod.TaskTarget(
                                    instance=instance_id,
                                    unit=uid,
                                    group=str(grp.get("id") or ""),
                                    micro=micros[0],
                                    name=str(grp.get("name") or ""),
                                )
                            )
                            if len(resolved) >= min(12, len(picked_groups)):
                                break
                        return resolved

                    base_targets = asyncio.run(_resolve_book_targets())
                    if not base_targets:
                        self._job_log(job_id, "warn", f"⚠️ 《{drow['name']}》未读到真实 micro，跳过")
                        continue

                    self._job_log(
                        job_id, "info",
                        f"→ [时长 {d_idx}/{len(dur_queue)}]《{drow['name']}》：当前 {_fmt_hms(current_sec)} / 目标 {_fmt_hms(target_sec)}（还差 {_fmt_hms(target_sec - current_sec)}）",
                    )

                    def _read_book_sr() -> float | None:
                        try:
                            if hasattr(adapter, "_fetch_study_record") and tree and tree.get("units"):
                                sr_now = asyncio.run(adapter._fetch_study_record(cobj, tree["units"]))
                                if isinstance(sr_now, dict):
                                    if isinstance(sr_now.get("required_seconds"), (int, float)):
                                        return max(0.0, float(sr_now["required_seconds"]))
                                    if isinstance(sr_now.get("summary_seconds"), (int, float)):
                                        return max(0.0, float(sr_now["summary_seconds"]))
                            try:
                                ft = asyncio.run(
                                    adapter.native_course_tree(
                                        cobj, with_state=False, with_study_record=True
                                    )
                                )
                            except TypeError:
                                ft = asyncio.run(adapter.native_course_tree(cobj, with_state=False))
                            return float(
                                self._extract_unipus_duration_goal(ft, course_name=cobj.name)["current_seconds"]
                            )
                        except Exception:  # noqa: BLE001
                            return None

                    book_round = 0
                    book_stalls = 0
                    prev_portal_sec: float | None = baseline_sec
                    max_book_rounds = max(60, int(math.ceil((target_sec / max(30.0, round_cap_sec)) * 2)) + 5)

                    while current_sec < target_sec and book_round < max_book_rounds:
                        if self._cancelled(job_id):
                            stopped_any = True
                            break
                        book_round += 1
                        if book_round > 1:
                            self._restore_session(job_id, adapter, credentials)
                            unipus_client = adapter.client()
                            session = unipus_client.session
                            token = unipus_client.auth_headers(
                                unipus_endpoints.UnipusApp.UCONTENT
                            )[unipus_endpoints.UCONTENT_AUTH_HEADER]

                        rem_book = max(0.0, target_sec - current_sec)
                        if rem_book <= 0:
                            break
                        cushion = 30.0 if (rem_book <= round_cap_sec and round_cap_sec >= 120.0) else 0.0
                        run_sec = min(round_cap_sec, rem_book + cushion)
                        if round_cap_sec >= 30.0:
                            run_sec = max(30.0, run_sec)
                        seg_count = 1 if run_sec <= 360.0 else max(1, min(24, int(round(run_sec / 300.0))))
                        per_seg = run_sec / seg_count
                        offset = (book_round - 1) * seg_count
                        round_targets = [
                            base_targets[(offset + i) % len(base_targets)]
                            for i in range(seg_count)
                        ]
                        book_round_start = current_sec
                        r_tracker = {"last_hb": 0.0}

                        def _all_dur_event(kind: str, payload: dict[str, Any]) -> None:
                            el_r = float(payload.get("elapsed") or 0.0)
                            live_book_cur = min(target_sec, book_round_start + el_r)
                            live_book_pct = int(round((live_book_cur / max(1.0, target_sec)) * 100))
                            live_queue_el = queue_elapsed_total + el_r
                            q_ratio = max(0.0, min(1.0, live_queue_el / initial_queue_rem))
                            overall_pct = min(99, dur_base + int(round(q_ratio * dur_span)))
                            counts["elapsed_seconds"] = int(round(live_queue_el))
                            counts["remaining_duration_seconds"] = int(round(max(0.0, initial_queue_rem - live_queue_el)))
                            if kind == "tick":
                                name_t = str(payload.get("target_name") or "")
                                self._job_update(
                                    job_id,
                                    progress=overall_pct,
                                    counts=dict(counts),
                                    summary=(
                                        f"一键全清 [阶段 2 · 时长 {d_idx}/{len(dur_queue)} · 第 {book_round} 轮] "
                                        f"{drow['name']} ({name_t})：本课 {_fmt_hms(live_book_cur)} / {_fmt_hms(target_sec)}（{live_book_pct}%）"
                                        f" · 已达标 {counts['courses_duration_done']}/{len(dur_queue)} 门"
                                    ),
                                )
                                if el_r - r_tracker["last_hb"] >= 30.0:
                                    r_tracker["last_hb"] = el_r
                                    self._job_log(
                                        job_id, "info",
                                        f"  …[时长 {d_idx}/{len(dur_queue)} 第 {book_round} 轮] {name_t}："
                                        f"本课 {_fmt_hms(live_book_cur)} / {_fmt_hms(target_sec)}（{live_book_pct}%）",
                                    )
                            elif kind == "target_stop":
                                held_s = float(payload.get("held_seconds") or 0.0)
                                name_t = str(payload.get("name") or payload.get("group") or "")
                                self._job_log(
                                    job_id, "ok" if payload.get("ok") else "warn",
                                    f"  ✓ [时长 {d_idx}/{len(dur_queue)} 第 {book_round} 轮] {name_t} 结算 {held_s:.0f}s",
                                )

                        rep = duration_mod.run_task_duration(
                            session.open_id,
                            token,
                            round_targets,
                            seconds=per_seg,
                            page_base=page_base,
                            confirm=True,
                            should_stop=lambda: self._cancelled(job_id),
                            on_event=_all_dur_event,
                            tick_interval=2.0,
                        )
                        r_timed = int(round(float(rep.timed_seconds or 0.0)))
                        counts["timed_seconds"] += r_timed
                        queue_elapsed_total += float(sum(r.held_seconds for r in rep.records) or r_timed)
                        counts["elapsed_seconds"] = int(round(queue_elapsed_total))

                        if getattr(rep, "stopped", "") == "cancelled" or self._cancelled(job_id):
                            stopped_any = True
                            self._job_log(
                                job_id, "warn",
                                f"⚠️ 一键全清已手动停止（已结算当前分段，本次累计结算 {counts['timed_seconds']} 秒）",
                            )
                            break

                        fresh_sec: float | None = None
                        if r_timed > 0:
                            expected_floor = max(5.0, float(r_timed) * 0.5)
                            poll_budget = 45.0 if round_cap_sec >= 120.0 else 0.0
                            waited_rb = 0.0
                            while True:
                                fresh_sec = _read_book_sr()
                                if (
                                    fresh_sec is not None
                                    and prev_portal_sec is not None
                                    and (fresh_sec - prev_portal_sec) >= expected_floor
                                ):
                                    break
                                if waited_rb >= poll_budget or self._cancelled(job_id):
                                    break
                                if self._sleep_interruptible(job_id, min(8.0, poll_budget - waited_rb)):
                                    stopped_any = True
                                    break
                                waited_rb += 8.0
                        if stopped_any:
                            break

                        if fresh_sec is not None and (prev_portal_sec is None or fresh_sec > prev_portal_sec):
                            delta_v = max(0.0, fresh_sec - (prev_portal_sec or baseline_sec))
                            prev_portal_sec = fresh_sec
                            current_sec = fresh_sec
                            counts["verified_seconds"] += int(round(delta_v))
                            counts["credited_seconds"] = max(counts["verified_seconds"], counts["timed_seconds"])
                            book_stalls = 0
                        elif r_timed > 0 and (rep.acks_ok > 0 or not rep.error):
                            current_sec += float(r_timed)
                            counts["credited_seconds"] = max(counts["verified_seconds"], counts["timed_seconds"])
                            book_stalls = 0
                        else:
                            book_stalls += 1
                            self._job_log(
                                job_id, "warn",
                                f"  ⚠️ 《{drow['name']}》第 {book_round} 轮未能结算有效时长（{book_stalls}/3）",
                            )
                            self._lifecycle(
                                "[STALL] job=%s course=%s round=%s stalls=%s/3 error=%s",
                                job_id, drow["name"], book_round, book_stalls, rep.error or "-",
                            )
                            if book_stalls >= 3:
                                self._job_log(
                                    job_id, "error",
                                    f"  ✗ 《{drow['name']}》连续 3 轮无有效结算，跳过该门继续下一门教材",
                                )
                                break
                            if self._sleep_interruptible(job_id, 15.0 * book_stalls):
                                stopped_any = True
                                break
                            continue

                        self._lifecycle(
                            "[ROUND] job=%s course=%s round=%s timed=%ss progress=%s/%s",
                            job_id, drow["name"], book_round, r_timed,
                            _fmt_hms(current_sec), _fmt_hms(target_sec),
                        )
                        self._job_log(
                            job_id, "ok",
                            f"  ✓ 《{drow['name']}》第 {book_round} 轮完成：本课 {_fmt_hms(current_sec)} / {_fmt_hms(target_sec)}",
                        )

                    if stopped_any:
                        break
                    if current_sec >= target_sec:
                        counts["courses_duration_done"] += 1
                        self._job_update(job_id, counts=dict(counts))
                        self._job_log(
                            job_id, "ok",
                            f"✓ [时长 {d_idx}/{len(dur_queue)}]《{drow['name']}》已刷满目标（{_fmt_hms(current_sec)} / {_fmt_hms(target_sec)}）！",
                        )

            final_status = "cancelled" if stopped_any else "done"
            prefix = "已停止" if stopped_any else "完成"
            parts_sum: list[str] = []
            if task_queue:
                parts_sum.append(
                    f"课程任务 {counts['courses_tasks_done']}/{len(task_queue)} 门（提交 {counts['submitted']} / 失败 {counts['failed']}）"
                )
            if dur_queue:
                parts_sum.append(
                    f"目标时长达标 {counts['courses_duration_done']}/{len(dur_queue)} 门（本次结算 {counts['timed_seconds']} 秒）"
                )
            summary = f"{prefix}：" + "；".join(parts_sum)
            if final_status == "done":
                self._job_update(job_id, counts=dict(counts), progress=100)
            else:
                self._job_update(job_id, counts=dict(counts))
            self._finish_batch_job(job_id, final_status, summary=summary)
            self._job_log(job_id, "ok" if final_status == "done" else "warn", f"■ {summary}")
            self._plog(platform, "ok" if final_status == "done" else "warn", f"■ 一键全清 {job_id} {summary}")
        except Exception as exc:  # noqa: BLE001
            message = f"{type(exc).__name__}: {exc}"
            self._finish_batch_job(job_id, "failed", error=message)
            self._job_log(job_id, "error", f"✗ {message}")
            self._plog(platform, "error", f"✗ 一键全清 {job_id}：{message}")
            log.exception("一键全清失败: %s", job_id)
        finally:
            if adapter is not None:
                with contextlib.suppress(Exception):
                    asyncio.run(adapter.close())
            if runtime is not None:
                with contextlib.suppress(Exception):
                    runtime.close()
            self._release_job_slot(job_id)

    # -- 批量提交（原生提交链路平台，例如 U校园）---------------------------

    def start_batch_submit(
        self,
        platform: str,
        *,
        course: str = "",
        confirm: bool = False,
        limit: int = 0,
        interval: float = 8.0,
        skip_done: bool = True,
        llm_subjective: bool | None = None,
        subjective_placeholder: str = "",
        viewer: Viewer | None = None,
        account_id: int | None = None,
    ) -> dict[str, Any]:
        """一键全部提交：后台任务，逐组「读状态 → 干跑计划 →（确认后）真交」。

        支持多账号并发：按 ``(平台, 账号)`` 隔离互斥锁，不同账号可同时跑批/刷时长。
        """
        scope = self._check_platform(platform)
        assert scope is not None
        with self._acquire_platform_module(scope):
            return self._start_batch_submit_impl(
                scope,
                course=course, confirm=confirm, limit=limit,
                interval=interval, skip_done=skip_done,
                llm_subjective=llm_subjective,
                subjective_placeholder=subjective_placeholder,
                viewer=viewer, account_id=account_id,
            )

    def _start_batch_submit_impl(
        self,
        scope: str,
        *,
        course: str = "",
        confirm: bool = False,
        limit: int = 0,
        interval: float = 8.0,
        skip_done: bool = True,
        llm_subjective: bool | None = None,
        subjective_placeholder: str = "",
        viewer: Viewer | None = None,
        account_id: int | None = None,
    ) -> dict[str, Any]:
        cls: Any = adapters.get(scope)
        caps = getattr(cls, "capabilities", None)
        if caps is not None and not getattr(caps, "submit", False):
            raise ConsoleError(
                f"{getattr(cls, 'display_name', scope)} 尚未实现提交"
                f"（capabilities.submit = False），不能批量提交。",
                kind="not_supported", status=501,
            )
        if not getattr(cls, "native_submit_flow", False):
            raise ConsoleError(
                f"{getattr(cls, 'display_name', scope)} 没有原生提交链路"
                f"（native_plan/native_submit），暂不支持一键批量提交。",
                kind="not_supported", status=501,
            )

        course = str(course or "").strip()
        limit = _clamp(int(limit or 0), 0, 10_000)
        try:
            interval = float(interval)
        except (TypeError, ValueError):
            interval = 8.0
        interval = max(0.5, min(interval, 120.0))
        use_llm_subjective = (
            bool(self.llm_status().get("enabled"))
            if llm_subjective is None
            else bool(llm_subjective)
        )

        # 先校验账号存在（批量任务里再登录），这样 HTTP 层能立刻回 400/404
        creds, cookie_file = self._resolve_login(scope, viewer, account_id=account_id)
        acct_meta = self._active_account_meta(scope, viewer, account_id=account_id)
        owner_id = viewer.user_id if (viewer and viewer.authenticated) else 0
        slot_key = self._job_slot_for(scope, acct_meta, cookie_file, owner_id)

        batch_counts = {
            "planned": 0, "submitted": 0, "skipped": 0,
            "blocked": 0, "failed": 0,
        }
        if scope == "unipus" and self._should_use_isolated_worker(scope):
            with self._lock:
                if self._active_jobs_by_key.get(slot_key) is not None:
                    who = f"账号「{acct_meta.get('account_label')}」" if acct_meta.get("account_label") else "当前账号"
                    raise ConsoleError(f"{who}已有任务在跑，请等待完成或停止后再启动。", kind="busy", status=409)
            gen, ver = self._module_gen_info(scope)
            title = f"U校园批量提交（{course or '全部课程'}）"
            try:
                wjob = self.job_supervisor.spawn(
                    job_type="unipus.batch_submit",
                    entrypoint="kedaibiao.platforms.unipus.jobs:run_batch_submit_worker",
                    module_id=scope,
                    module_generation=gen,
                    module_version=ver,
                    platform=scope,
                    owner_id=owner_id,
                    account_id=acct_meta.get("account_id"),
                    slot_key=slot_key,
                    title=title,
                    params={
                        "course": course,
                        "confirm": bool(confirm),
                        "limit": limit,
                        "interval": interval,
                        "skip_done": bool(skip_done),
                        "llm_subjective": use_llm_subjective,
                        "subjective_placeholder": str(subjective_placeholder or ""),
                        "counts": batch_counts,
                        "_slot_key": slot_key,
                        **acct_meta,
                    },
                    cookie_file=cookie_file,
                    credentials=creds,
                    meta={
                        "kind": "batch-submit",
                        "course": course,
                        "confirm": bool(confirm),
                        "limit": limit,
                        "interval": interval,
                        "skip_done": bool(skip_done),
                        "llm_subjective": use_llm_subjective,
                        "items": [],
                        "counts": batch_counts,
                        **acct_meta,
                    },
                    root=self.root,
                )
            except JobBusyError as exc:
                raise ConsoleError(str(exc), kind="busy", status=409) from exc
            self._plog(
                scope, "info",
                f"$ 批量提交 {wjob['job_id']}（{'真交，不可逆' if confirm else '干跑，不提交'}；"
                f"course={course or '全部课程'}，limit={limit or '不限'}，"
                f"llm_subjective={use_llm_subjective}）",
            )
            return _jsonable(wjob)

        with self._lock:
            self._seq += 1
            job_id = f"b-{self._seq}"
            job: dict[str, Any] = {
                "job_id": job_id,
                "kind": "batch-submit",
                "platform": scope,
                "course": course,
                "confirm": bool(confirm),
                "limit": limit,
                "interval": interval,
                "skip_done": bool(skip_done),
                "llm_subjective": use_llm_subjective,
                "status": "running",
                "started_at": _now(),
                "finished_at": None,
                "summary": "",
                "error": "",
                "logs": [],
                "items": [],
                "counts": batch_counts,
                "owner_id": owner_id,
                **acct_meta,
            }
            self._register_job_locked(
                job, slot_key, acct_label=str(acct_meta.get("account_label") or "")
            )

        self._plog(
            scope, "info",
            f"$ 批量提交 {job_id}（{'真交，不可逆' if confirm else '干跑，不提交'}；"
            f"course={course or '全部课程'}，limit={limit or '不限'}，"
            f"llm_subjective={use_llm_subjective}）",
        )
        threading.Thread(
            target=self._run_batch_submit,
            args=(job_id, scope, course, bool(confirm), limit, interval,
                  bool(skip_done), owner_id, cookie_file, creds,
                  use_llm_subjective, str(subjective_placeholder or "")),
            name=f"kedaibiao-batch-{job_id}",
            daemon=True,
        ).start()
        return _jsonable(job)

    def _run_batch_submit(
        self,
        job_id: str,
        platform: str,
        course: str,
        confirm: bool,
        limit: int,
        interval: float,
        skip_done: bool,
        owner_id: int,
        cookie_file: str | None,
        credentials: Any,
        llm_subjective: bool = False,
        subjective_placeholder: str = "",
    ) -> None:
        """批量提交的后台线程：逐课程 → 逐任务，单组失败不拖垮整批。"""
        runtime = None
        adapter: Any = None
        counts: dict[str, int] = {}
        try:
            runtime = build_runtime(
                root=self.root, environ=self._llm_environ(),
                cookie_file=cookie_file, owner_id=owner_id,
            )
            adapter = runtime.make_adapter(platform)
            if subjective_placeholder and hasattr(adapter, "subjective_placeholder"):
                adapter.subjective_placeholder = str(subjective_placeholder)
            restore_adapter_session(adapter, cookie_file)
            self._restore_session(job_id, adapter, credentials)

            courses = asyncio.run(adapter.list_courses())
            if course:
                needle = course.lower()
                courses = [
                    c for c in courses
                    if str(c.remote_id) == course
                    or needle in (c.name or "").lower()
                    or needle in str(c.remote_id).lower()
                ]
            if not courses:
                raise RuntimeError(f"没有匹配的课程（course={course!r}）")
            self._job_log(job_id, "info", f"· 课程 {len(courses)} 门")

            processed = 0
            for target in courses:
                if limit and processed >= limit:
                    break
                self._job_log(
                    job_id, "info", f"→ {target.name}（{target.remote_id}）"
                )
                assignments = asyncio.run(adapter.list_assignments(target))
                self._job_log(job_id, "info", f"  {len(assignments)} 个任务")
                for assignment in assignments:
                    if limit and processed >= limit:
                        break
                    processed += 1
                    self._batch_one(
                        job_id, adapter, assignment,
                        confirm=confirm, skip_done=skip_done, interval=interval,
                        llm_subjective=llm_subjective,
                        subjective_placeholder=subjective_placeholder,
                        store=getattr(runtime, "store", None),
                        platform=platform,
                        owner_id=owner_id,
                    )
                    if limit and processed >= limit:
                        break
            counts = self._batch_counts(job_id)
            summary = (
                f"完成：可提交 {counts['planned']}，真交 {counts['submitted']}，"
                f"跳过 {counts['skipped']}，被拦 {counts['blocked']}，"
                f"失败 {counts['failed']}"
            )
            self._finish_batch_job(job_id, "done", summary=summary)
            self._job_log(job_id, "ok", f"■ {summary}")
            self._plog(platform, "ok", f"■ 批量提交 {job_id} {summary}")
        except Exception as exc:  # noqa: BLE001 - 后台任务必须落成失败状态
            counts = self._batch_counts(job_id)
            message = f"{type(exc).__name__}: {exc}"
            self._finish_batch_job(job_id, "failed", error=message)
            self._job_log(job_id, "error", f"✗ {message}")
            self._plog(platform, "error", f"✗ 批量提交 {job_id}：{message}")
            log.exception("批量提交失败: %s", job_id)
        finally:
            if adapter is not None:
                with contextlib.suppress(Exception):
                    asyncio.run(adapter.close())
            if runtime is not None:
                with contextlib.suppress(Exception):
                    runtime.close()
            self._release_job_slot(job_id)

    def _batch_one(
        self,
        job_id: str,
        adapter: Any,
        assignment: Any,
        *,
        confirm: bool,
        skip_done: bool,
        interval: float,
        llm_subjective: bool = False,
        subjective_placeholder: str = "",
        store: Any = None,
        platform: str = "",
        owner_id: int = 0,
    ) -> None:
        """处理一个任务组：读状态 → 干跑计划 →（确认后）真交。"""
        assignment_id = str(getattr(assignment, "remote_id", "") or "")
        title = str(getattr(assignment, "title", "") or assignment_id)
        if assignment_id:
            # 同名的任务很多（每单元都有 Exercise 1），日志里带上分组号便于对照
            title = f"{title}·{assignment_id.rsplit('/', 1)[-1][:8]}"
        if not assignment_id:
            self._bump(job_id, "failed")
            self._job_log(job_id, "warn", "· 跳过：任务号为空")
            return

        state: dict[str, Any] = {}
        if hasattr(adapter, "native_assignment_state"):
            try:
                state = asyncio.run(adapter.native_assignment_state(assignment_id)) or {}
            except Exception as exc:  # noqa: BLE001 - 状态读不到就当作未知，不拦
                self._job_log(job_id, "warn", f"· {title}：状态读取失败（{type(exc).__name__}），按未完成处理")

        # 「要不要跳过」只看**逐项得分**：平台的 score_pct 不是正确率
        # （实测：score=[1,1,1,1,1,0,0,0,0,0] 也回 score_pct=1）。
        if skip_done and state.get("finished"):
            total_items = int(state.get("total_items") or 0)
            correct_items = int(state.get("correct_items") or 0)
            if not total_items:
                reason = "已完成（无计分点：纯学习/内容组）"
            elif correct_items == total_items:
                reason = f"已满分（{correct_items}/{total_items} 项全对）"
            else:
                # 没全对也跳过：平台留存首条记录，重交不改分（实测）
                reason = (f"已完成但未全对（{correct_items}/{total_items} 项）；"
                          f"平台留存首条记录，重交不改分")
            self._bump(job_id, "skipped")
            self._job_log(job_id, "info", f"· 跳过 {title}（{reason}）")
            return

        try:
            plan = asyncio.run(adapter.native_plan(assignment_id))
        except Exception as exc:  # noqa: BLE001
            self._bump(job_id, "failed")
            self._job_log(job_id, "error", f"✗ {title}：取计划失败 {type(exc).__name__}: {exc}")
            return

        blockers = [str(item) for item in (plan.get("blockers") or [])]
        if not plan.get("can_submit", True):
            self._bump(job_id, "blocked")
            self._job_log(
                job_id, "warn",
                f"· 被拦 {title}：" + ("；".join(blockers) or "本地校验未通过"),
            )
            return

        missing_rows = self._missing_subjective_rows(plan)
        self._bump(job_id, "planned")
        detail = (
            f"题目 {plan.get('question_count')} · 计分点 {plan.get('item_count')}"
            f" · submitType {plan.get('submit_type')}"
        )
        if missing_rows:
            detail += (
                f" · 缺标准答案主观题 {len(missing_rows)} 题"
                + ("（真交将用大模型作答）" if llm_subjective else "（未开启大模型）")
            )
        if not confirm:
            self._job_log(job_id, "ok", f"✓ 可提交 {title}（{detail}）")
            return

        overrides: dict[str, list[str]] = {}
        if missing_rows and llm_subjective:
            try:
                overrides = asyncio.run(
                    self._llm_fill_group(
                        job_id,
                        adapter,
                        {"assignment_id": assignment_id, "name": title, "type_label": ""},
                        plan=plan,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                self._job_log(
                    job_id, "warn",
                    f"  · 大模型作答失败（{type(exc).__name__}: {exc}）",
                )
        if missing_rows and not overrides and not subjective_placeholder:
            self._bump(job_id, "blocked")
            self._job_log(
                job_id, "error",
                f"✗ 被拦 {title}：服务端无标准答案，且"
                + ("大模型未生成有效内容" if llm_subjective else "未开启「主观题用大模型作答」"),
            )
            return

        try:
            if overrides:
                result = asyncio.run(
                    adapter.native_submit(assignment_id, answer_overrides=overrides)
                )
            else:
                result = asyncio.run(adapter.native_submit(assignment_id))
        except Exception as exc:  # noqa: BLE001
            retry_after = getattr(exc, "retry_after", None)
            self._bump(job_id, "failed")
            self._job_log(job_id, "error", f"✗ {title}：提交失败 {type(exc).__name__}: {exc}")
            if isinstance(retry_after, (int, float)) and retry_after > 0:
                wait = min(float(retry_after), 120.0)
                self._job_log(job_id, "warn", f"   撞上限流，等待 {wait:.0f}s 再继续")
                time.sleep(wait)
            return

        self._bump(job_id, "submitted")
        self._record_console_submission(
            store,
            platform or str(getattr(adapter, "name", "") or "unipus"),
            assignment_id=assignment_id,
            ok=bool(result.get("ok", result.get("accepted", True))),
            score=result.get("score") if isinstance(result.get("score"), (int, float)) else None,
            message=f"批量提交：{title}",
            raw={"code": result.get("code"), "score_pct": result.get("score_pct"), "server_finish": result.get("server_finish")},
            owner_id=owner_id,
        )
        self._job_log(
            job_id, "ok",
            f"✓ 已提交 {title}：code={result.get('code')!r} "
            f"得分率={result.get('score_pct')} "
            f"finish={result.get('server_finish')}",
        )
        if interval:
            time.sleep(interval)

    def _batch_counts(self, job_id: str) -> dict[str, int]:
        with self._lock:
            job = self._jobs_by_id.get(job_id)
            return dict(job.get("counts") or {}) if job else {}

    def _bump(self, job_id: str, key: str) -> None:
        with self._lock:
            job = self._jobs_by_id.get(job_id)
            if job is None:
                return
            counts = job.setdefault("counts", {})
            counts[key] = int(counts.get(key) or 0) + 1

    @staticmethod
    def _lifecycle(msg: str, *args: Any) -> None:
        lifecycle_log.info(msg, *args)

    def _finish_batch_job(
        self,
        job_id: str,
        status: str,
        *,
        summary: str = "",
        error: str = "",
    ) -> None:
        platform = ""
        title = ""
        with self._lock:
            job = self._jobs_by_id.get(job_id)
            if job is None:
                return
            job["status"] = status
            job["finished_at"] = _now()
            if status in ("done", "succeeded"):
                job["progress"] = 100
            if summary:
                job["summary"] = summary
            if error:
                job["error"] = error
            platform = str(job.get("platform") or "")
            title = str(job.get("title") or "")
        self._lifecycle(
            "[FINISH] job=%s platform=%s status=%s title=%s summary=%s error=%s",
            job_id, platform, status, title, summary or "-", error or "-",
        )

    def running_jobs(self) -> list[dict[str, Any]]:
        """返回当前仍在运行中的后台任务摘要。"""
        with self._lock:
            items = [
                {
                    "job_id": j.get("job_id"),
                    "platform": j.get("platform"),
                    "title": j.get("title"),
                    "account_id": j.get("account_id"),
                    "started_at": j.get("started_at"),
                    "summary": j.get("summary"),
                }
                for j in self._jobs
                if j.get("status") == "running"
            ]
        seen = {str(x.get("job_id") or "") for x in items}
        for wj in self.job_supervisor.running_jobs():
            if str(wj.get("job_id") or "") not in seen:
                items.append({
                    "job_id": wj.get("job_id"),
                    "platform": wj.get("platform"),
                    "title": wj.get("title"),
                    "account_id": wj.get("account_id"),
                    "started_at": wj.get("started_at"),
                    "summary": wj.get("summary"),
                })
        return items

    def shutdown_jobs(
        self, *, wait_seconds: float = 15.0, detach_workers: bool | None = None
    ) -> dict[str, Any]:
        """优雅关闭：停掉文件监听器；按策略保留或停止隔离 Worker 子进程；结算进程内线程。"""
        self.stop_file_watcher()
        detach = (
            self._hotplug_cfg.detach_jobs_on_exit
            if detach_workers is None
            else bool(detach_workers)
        )
        worker_res = self.job_supervisor.shutdown(
            stop_jobs=not detach, wait_seconds=wait_seconds
        )
        with self._lock:
            active = [j for j in self._jobs if j.get("status") == "running"]
            cancelled_ids: list[str] = []
            for job in active:
                jid = str(job.get("job_id") or "")
                if not jid:
                    continue
                self._cancel_requested.add(jid)
                job["cancel_requested"] = True
                cancelled_ids.append(jid)
        if not cancelled_ids:
            return {
                "cancelled": worker_res.get("cancelled", []),
                "remaining": worker_res.get("remaining", []),
                "detached": detach,
            }
        for jid in cancelled_ids:
            self._job_log(jid, "warn", "· 收到服务关闭信号：正在结算当前分段并安全退出…")
        self._lifecycle(
            "[SHUTDOWN] 已向 %d 个运行中任务发送停止信号：%s（最多等待 %.1fs）",
            len(cancelled_ids), ",".join(cancelled_ids), float(wait_seconds),
        )
        deadline = time.monotonic() + max(0.0, float(wait_seconds))
        while time.monotonic() < deadline:
            with self._lock:
                still = [
                    jid for jid in cancelled_ids
                    if (self._jobs_by_id.get(jid) or {}).get("status") == "running"
                ]
            if not still:
                break
            time.sleep(0.25)
        with self._lock:
            remaining_ids = [
                jid for jid in cancelled_ids
                if (self._jobs_by_id.get(jid) or {}).get("status") == "running"
            ]
        self._lifecycle(
            "[SHUTDOWN] 结算收尾完成：cancelled=%s remaining=%s",
            cancelled_ids, remaining_ids,
        )
        return {
            "cancelled": cancelled_ids + list(worker_res.get("cancelled", [])),
            "remaining": remaining_ids + list(worker_res.get("remaining", [])),
            "detached": detach,
        }

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        """请求停止一个后台任务（刷课 / 批量提交 / 隔离 Worker）。

        只置标记，真正的停在后台线程或 Worker 的下一个检查点生效 —— 正在飞的那一个
        请求会照常完成，不会留下半提交状态。
        """
        job_id = str(job_id or "").strip()
        with self._lock:
            job = self._jobs_by_id.get(job_id)
            if job is not None:
                if job.get("status") != "running":
                    return _jsonable(job)
                self._cancel_requested.add(job_id)
                job["cancel_requested"] = True
        if job is None:
            worker_job = self.job_supervisor.cancel(job_id)
            if worker_job is None:
                raise ConsoleError(
                    f"任务 {job_id!r} 不存在或已被清理", kind="not_found", status=404
                )
            self._lifecycle("[CANCEL] job=%s 收到停止请求（Worker）", job_id)
            return worker_job
        self._job_log(job_id, "warn", "· 收到停止请求：处理完当前这一组就停")
        self._lifecycle("[CANCEL] job=%s 收到停止请求", job_id)
        return _jsonable(self._jobs_by_id.get(job_id) or job)

    #: 会话恢复遇到这些迹象时值得重试 —— 都是**网络层**抖动，与凭据无关。
    _TRANSIENT_MARKERS = (
        "name resolution",
        "temporary failure",
        "getaddrinfo",
        "timed out",
        "timeout",
        "connection reset",
        "connection refused",
        "eof occurred",
        "sslerror",
    )

    def _is_transient_network_error(self, exc: BaseException) -> bool:
        """这个异常是不是「网络抖一下」而不是凭据/协议问题。

        ``TransportError`` 是 ``OSError`` 子类（见 pigai 适配器注释的同一约定），
        DNS 失败、超时、连接重置都落在这一类。2026-11-16 实测：命中
        ``Temporary failure in name resolution`` 时整轮刷课直接失败，
        而几秒后同一域名解析正常 —— 重试一次就能救回来。
        """
        text = f"{type(exc).__name__}: {exc}".lower()
        if isinstance(exc, OSError) and not isinstance(exc, (FileNotFoundError,)):
            return True
        return any(marker in text for marker in self._TRANSIENT_MARKERS)

    def _restore_session(
        self, job_id: str, adapter: Any, credentials: Any, *, what: str = "恢复登录会话"
    ) -> None:
        """恢复会话；网络抖动重试 2 次（共 3 次），失败给可操作的提示。"""
        attempts = 3
        for attempt in range(1, attempts + 1):
            suffix = f"（第 {attempt} 次）" if attempt > 1 else ""
            self._job_log(job_id, "info", f"$ {what}…{suffix}")
            try:
                if asyncio.run(adapter.refresh_session(credentials)):
                    self._job_log(job_id, "ok", "✓ 会话就绪")
                    return
                # 勾了「记住密码」就自动重登一次，成功则继续跑
                platform = str(getattr(adapter, "name", "") or "")
                account = (
                    self._with_accounts(
                        lambda st, _p=platform: st.active_any(_p)
                    ) if platform else None
                )
                if account is not None and self._auto_login(account):
                    self._job_log(job_id, "info", "↻ 会话失效，已用记住的密码自动重登")
                    if asyncio.run(adapter.refresh_session(credentials)):
                        self._job_log(job_id, "ok", "✓ 会话就绪")
                        return
                raise RuntimeError("登录失败：请到「账号」页重新登录一次")
            except Exception as exc:  # noqa: BLE001 - 分类后再决定重试还是上抛
                transient = self._is_transient_network_error(exc)
                if transient and attempt < attempts:
                    wait = 2 * attempt
                    self._job_log(
                        job_id, "warn",
                        f"⚠️ 网络抖动（{type(exc).__name__}: {exc}），{wait} 秒后重试",
                    )
                    if self._sleep_interruptible(job_id, wait):
                        raise RuntimeError("用户已停止任务") from exc
                    continue
                if transient:
                    raise RuntimeError(
                        f"网络异常（连不上平台）：{type(exc).__name__}: {exc}. "
                        "已重试 3 次。请检查本机网络/DNS/代理后重试；这不是账号问题，"
                        "不需要重新登录。"
                    ) from exc
                raise
        raise RuntimeError("会话恢复失败")

    @property
    def _active_job_id(self) -> str | None:
        """向后兼容属性：返回当前任意一个活跃任务 id（无活跃任务时为 None）。"""
        with self._lock:
            return next(iter(self._active_jobs_by_key.values()), None)

    @staticmethod
    def _job_slot_for(
        platform: str,
        acct_meta: dict[str, Any],
        cookie_file: str | None,
        owner_id: int,
    ) -> str:
        """按「平台 + 账号」生成并发槽位键：不同账号可并行，同一账号防冲突。"""
        acct_id = acct_meta.get("account_id")
        if acct_id not in (None, "", 0):
            return f"{platform}:acct:{acct_id}"
        if cookie_file:
            return f"{platform}:cookie:{cookie_file}"
        return f"{platform}:owner:{owner_id}"

    def _register_job_locked(
        self,
        job: dict[str, Any],
        slot_key: str,
        *,
        acct_label: str = "",
    ) -> None:
        """需在持有 ``self._lock`` 时调用：校验按账号互斥并登记后台任务。"""
        existing = self._active_jobs_by_key.get(slot_key)
        if existing is not None:
            who = f"账号「{acct_label}」" if acct_label else "当前账号"
            raise ConsoleError(
                f"{who}已有任务在跑（{existing}），请等待完成或停止后再启动；"
                f"切换到其他账号可并行运行。",
                kind="busy",
                status=409,
            )
        if len(self._active_jobs_by_key) >= MAX_CONCURRENT_JOBS:
            raise ConsoleError(
                f"当前并发后台任务已达上限（{MAX_CONCURRENT_JOBS} 个），"
                f"请等待部分任务完成或手动停止后再启动。",
                kind="busy",
                status=409,
            )
        job_id = job["job_id"]
        self._jobs.append(job)
        self._jobs_by_id[job_id] = job
        self._active_jobs_by_key[slot_key] = job_id
        self._job_slot_key[job_id] = slot_key
        # 只裁剪已结束的旧历史，绝不驱逐仍在运行中的并发任务
        if len(self._jobs) > JOB_HISTORY:
            active_ids = set(self._job_slot_key)
            finished = [j for j in self._jobs if j["job_id"] not in active_ids]
            keep_finished = {j["job_id"] for j in finished[-JOB_HISTORY:]}
            self._jobs = [
                j for j in self._jobs
                if j["job_id"] in active_ids or j["job_id"] in keep_finished
            ]
            alive_ids = {j["job_id"] for j in self._jobs}
            for stale in list(self._jobs_by_id):
                if stale not in alive_ids:
                    del self._jobs_by_id[stale]

    def _release_job_slot(self, job_id: str) -> None:
        platform = ""
        with self._lock:
            slot_key = self._job_slot_key.pop(job_id, None)
            if slot_key and self._active_jobs_by_key.get(slot_key) == job_id:
                del self._active_jobs_by_key[slot_key]
            job = self._jobs_by_id.get(job_id)
            if job is not None:
                platform = str(job.get("platform") or "")
        if platform:
            self._on_worker_job_finished(platform)

    def _running_job_for_account(self, account_id: int) -> dict[str, Any] | None:
        with self._lock:
            for jid in self._job_slot_key:
                job = self._jobs_by_id.get(jid)
                if job and job.get("account_id") == account_id and job.get("status") == "running":
                    return _jsonable(job)
        return None

    def _cancelled(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._cancel_requested

    def _sleep_interruptible(self, job_id: str, seconds: float) -> bool:
        """分片睡；返回 True 表示期间收到了停止请求。"""
        remaining = float(seconds)
        while remaining > 0:
            if self._cancelled(job_id):
                return True
            step = min(1.0, remaining)
            time.sleep(step)
            remaining -= step
        return self._cancelled(job_id)

    def wait_for_idle(self, timeout: float = 30.0) -> bool:
        """等所有并发后台任务结束。给测试与优雅关闭用。"""
        deadline = threading.Event()
        waited = 0.0
        while waited < timeout:
            with self._lock:
                mem_idle = not self._active_jobs_by_key
            if mem_idle and not self.job_supervisor.running_jobs():
                return True
            deadline.wait(0.05)
            waited += 0.05
        return False

    # -- 内部 -------------------------------------------------------------

    def _execute(
        self,
        job_id: str,
        platform: str,
        live: bool,
        limit: int,
        kinds: frozenset[TaskKind],
        owner_id: int = 0,
        cookie_file: str | None = None,
        credentials: Any = None,
    ) -> None:
        """在后台线程里跑一次流水线。

        每个任务单独装配一个 Runtime：它持有自己的 sqlite 连接，而 sqlite
        连接不能跨线程共享。跑完必须 close，否则连接会泄漏。
        """
        runtime = None
        try:
            settings = load_settings(root=self.root).merged({"dry_run": not live})
            runtime = self._make_runtime(
                root=self.root,
                settings=settings,
                config=PipelineConfig(
                    dry_run=not live,
                    min_confidence=settings.min_confidence,
                    kinds=kinds,
                    max_assignments=limit,
                ),
                owner_id=owner_id,
                cookie_file=cookie_file,
            )
            runtime.bus.on("*", self._record_event)
            if cookie_file:
                # 跑批同样使用「恢复会话」这条路，避免明明登录过却报缺凭据
                pass

            report = asyncio.run(runtime.run(platform, credentials=credentials))

            self._plog(platform, "ok" if report.failed == 0 else "warn",
                       f"→ 跑批 {job_id} 结束：{report.summary()}")
            with self._lock:
                job = self._jobs_by_id[job_id]
                job["summary"] = report.summary()
                job["status"] = "succeeded" if report.failed == 0 else "failed"
                job["records"] = [
                    {
                        "assignment_id": r.assignment_id,
                        "status": r.status.value,
                        "note": r.error or str(r.detail.get("reason", "")),
                    }
                    for r in report.records
                ]
        except BaseException as exc:  # noqa: BLE001 - 后台线程里必须兜住，否则静默死掉
            log.exception("跑批任务 %s 异常结束", job_id)
            self._plog(platform, "error", f"✗ 跑批 {job_id}：{type(exc).__name__}: {exc}")
            with self._lock:
                job = self._jobs_by_id[job_id]
                job["status"] = "failed"
                job["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            if runtime is not None:
                runtime.close()
            with self._lock:
                job = self._jobs_by_id.get(job_id)
                if job is not None:
                    job["finished_at"] = _now()
            self._release_job_slot(job_id)

    def _record_event(self, event: Any) -> None:
        entry = {
            "at": _jsonable(getattr(event, "at", datetime.now())),
            "name": getattr(event, "name", "?"),
            "payload": _jsonable(getattr(event, "payload", {})),
        }
        with self._lock:
            self._events.append(entry)
            del self._events[:-EVENT_HISTORY]


def _blank_platform_row(name: str) -> dict[str, Any]:
    """「统计」页对比表的一行空白模板。

    没有数据的平台也要出现 —— 缺行会让人以为那个平台不存在。
    """
    return {
        "platform": name,
        "runs_total": 0,
        "runs_succeeded": 0,
        "runs_failed": 0,
        "runs_skipped": 0,
        "jobs_total": 0,
        "jobs_succeeded": 0,
        "jobs_failed": 0,
        "jobs_cancelled": 0,
        "jobs_running": 0,
        "total": 0,
        "succeeded": 0,
        "failed": 0,
        "skipped": 0,
        "cancelled": 0,
        "running": 0,
        "submissions": 0,
        "submit_ok": 0,
        "questions": 0,
        "accuracy": None,
    }


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def _parse_kinds(kinds: list[str]) -> frozenset[TaskKind]:
    parsed = set()
    for raw in kinds:
        name = str(raw).strip()
        if not name:
            continue
        try:
            parsed.add(TaskKind(name))
        except ValueError as exc:
            valid = ", ".join(k.value for k in TaskKind)
            raise ConsoleError(
                f"未知的任务类型: {name!r}；可选 {valid}", kind="bad_request", status=400
            ) from exc
    return frozenset(parsed)
