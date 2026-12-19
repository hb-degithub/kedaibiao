"""问卷星多题型智能作答与人工接管计划器。

设计原则：
1. **按题型严格校验**：模型给出的每一个答案都必须匹配题目结构（合法选项号、多选上下限、
   矩阵逐行覆盖、滑块范围、排序全排列、非空文本），不合法绝不硬填；
2. **无法完成的题目一律交给用户**：
   - 网页端人工题型（文件上传 / 手写签名 / 定位 / 比重 / 未知题型）→ ``page_manual=True``；
   - 涉及个人真实隐私信息的填空题（姓名/学号/手机/邮箱/班级等）→ ``needs_human=True``；
   - 大模型未配置、调用失败、返回非法格式或考试模式置信度不足 → ``needs_human=True``；
3. **支持用户补答合并**：用户在控制台页面修改或补答后，``merge_human_answers`` 立刻校验
   并更新 ``can_submit`` 状态。
"""

from __future__ import annotations

import base64
import ipaddress
import json
import logging
import re
import socket
import urllib.request
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from kedaibiao.platforms.wjx.parser import (
    PAGE_MANUAL_KINDS,
    WjxQuestion,
    WjxSurvey,
    apply_human_policy,
)

log = logging.getLogger(__name__)

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.I)


@dataclass(slots=True)
class WjxAnswerItem:
    qid: str
    topic: int
    kind: str
    kind_label: str
    title: str
    required: bool = False
    #: 规范化后的答案值：
    #: - single / scale / select: int (1-based option index)
    #: - multiple: list[int] (1-based option indices)
    #: - text / textarea: str
    #: - multi_fill: list[str]
    #: - matrix_single: dict[str, int]  (row_index str -> 1-based col index)
    #: - matrix_multi: dict[str, list[int]]
    #: - slider: float
    #: - sort: list[int] (1-based option indices in rank order)
    answer: Any = None
    #: 含「其他」输入框时的补充文字（如单选/多选选中「其他」）
    other_text: str = ""
    display_answer: str = ""
    confidence: float = 0.0
    source: str = "unanswered"  # llm | rule | human | skipped | unanswered
    needs_human: bool = False
    page_manual: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "qid": self.qid,
            "topic": self.topic,
            "kind": self.kind,
            "kind_label": self.kind_label,
            "title": self.title,
            "required": self.required,
            "answer": self.answer,
            "other_text": self.other_text,
            "display_answer": self.display_answer,
            "confidence": round(float(self.confidence or 0.0), 3),
            "source": self.source,
            "needs_human": self.needs_human,
            "page_manual": self.page_manual,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WjxAnswerItem:
        return cls(
            qid=str(data.get("qid") or ""),
            topic=int(data.get("topic") or 0),
            kind=str(data.get("kind") or "unknown"),
            kind_label=str(data.get("kind_label") or ""),
            title=str(data.get("title") or ""),
            required=bool(data.get("required")),
            answer=data.get("answer"),
            other_text=str(data.get("other_text") or ""),
            display_answer=str(data.get("display_answer") or ""),
            confidence=float(data.get("confidence") or 0.0),
            source=str(data.get("source") or "unanswered"),
            needs_human=bool(data.get("needs_human")),
            page_manual=bool(data.get("page_manual")),
            reason=str(data.get("reason") or ""),
        )


@dataclass(slots=True)
class WjxPlan:
    url: str = ""
    title: str = ""
    mode: str = "survey"
    instruction: str = ""
    model: str = ""
    items: list[WjxAnswerItem] = field(default_factory=list)
    note: str = ""

    @property
    def answered_count(self) -> int:
        return sum(1 for it in self.items if not it.needs_human and it.answer is not None)

    @property
    def human_count(self) -> int:
        return sum(1 for it in self.items if it.needs_human)

    @property
    def page_manual_count(self) -> int:
        return sum(1 for it in self.items if it.page_manual)

    @property
    def required_missing_count(self) -> int:
        return sum(
            1 for it in self.items if it.required and it.needs_human and not it.page_manual
        )

    @property
    def can_submit_directly(self) -> bool:
        return self.required_missing_count == 0 and self.page_manual_count == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "title": self.title,
            "mode": self.mode,
            "instruction": self.instruction,
            "model": self.model,
            "total": len(self.items),
            "answered": self.answered_count,
            "needs_human": self.human_count,
            "page_manual": self.page_manual_count,
            "required_missing": self.required_missing_count,
            "can_submit_directly": self.can_submit_directly,
            "note": self.note,
            "items": [it.to_dict() for it in self.items],
        }


# ---------------------------------------------------------------------------
# 按题型校验与展示格式化
# ---------------------------------------------------------------------------


def validate_answer_for_question(
    q: WjxQuestion, raw: Any
) -> tuple[bool, Any, str, str]:
    """校验单个答案并返回 ``(是否合法, 规范值, 展示文案, 失败原因)``。"""
    if q.kind in PAGE_MANUAL_KINDS:
        return False, None, "", q.human_reason or "该题型需在页面手动完成"

    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return False, None, "", "未提供答案"

    opt_map = {o.index: o.label for o in q.options}
    max_opt = len(q.options)

    if q.kind in ("single", "scale", "select"):
        idx = _coerce_option_index(raw, q.options)
        if idx is None or not (1 <= idx <= max_opt):
            return False, None, "", f"选项序号不合法（有效 1~{max_opt}）"
        return True, idx, f"{idx}. {opt_map.get(idx, '')}".strip(), ""

    if q.kind == "multiple":
        raw_list = raw if isinstance(raw, list) else re.split(r"[,，、\s]+", str(raw).strip())
        chosen: list[int] = []
        for elem in raw_list:
            idx = _coerce_option_index(elem, q.options)
            if idx is not None and 1 <= idx <= max_opt and idx not in chosen:
                chosen.append(idx)
        chosen.sort()
        if not chosen:
            return False, None, "", "多选题未选中任何合法选项"
        if q.min_choices is not None and len(chosen) < q.min_choices:
            return False, None, "", f"至少需选择 {q.min_choices} 项（当前 {len(chosen)} 项）"
        if q.max_choices is not None and len(chosen) > q.max_choices:
            return False, None, "", f"最多只能选择 {q.max_choices} 项（当前 {len(chosen)} 项）"
        disp = "；".join(f"{i}. {opt_map.get(i, '')}" for i in chosen)
        return True, chosen, disp, ""

    if q.kind in ("text", "textarea"):
        text = str(raw).strip()
        if not text:
            return False, None, "", "填空内容为空"
        return True, text, text[:80] + ("…" if len(text) > 80 else ""), ""

    if q.kind == "multi_fill":
        if isinstance(raw, list):
            vals = [str(v).strip() for v in raw]
        else:
            vals = [part.strip() for part in str(raw).split("|")]
        expected = max(1, len(q.blanks))
        if len(vals) != expected or any(not v for v in vals):
            return False, None, "", f"多项填空需要 {expected} 个非空值（当前 {len(vals)} 个）"
        return True, vals, " | ".join(vals), ""

    if q.kind == "matrix_single":
        if not isinstance(raw, dict):
            return False, None, "", "矩阵单选答案必须是 {行号: 列序号} 对象"
        out_map: dict[str, int] = {}
        parts: list[str] = []
        for row in q.matrix_rows:
            val = raw.get(str(row.index))
            if val is None:
                val = raw.get(row.label)
            idx = _coerce_option_index(val, q.options)
            if idx is None or not (1 <= idx <= max_opt):
                return False, None, "", f"矩阵第 {row.index} 行（{row.label}）缺少合法选项"
            out_map[str(row.index)] = idx
            parts.append(f"{row.label}: {opt_map.get(idx, idx)}")
        return True, out_map, "；".join(parts), ""

    if q.kind == "matrix_multi":
        if not isinstance(raw, dict):
            return False, None, "", "矩阵多选答案必须是 {行号: [列序号]} 对象"
        out_multi: dict[str, list[int]] = {}
        parts = []
        for row in q.matrix_rows:
            val = raw.get(str(row.index))
            if val is None:
                val = raw.get(row.label)
            items = val if isinstance(val, list) else [val]
            cols = sorted(
                {
                    idx
                    for x in items
                    if (idx := _coerce_option_index(x, q.options)) is not None
                    and 1 <= idx <= max_opt
                }
            )
            if not cols:
                return False, None, "", f"矩阵多选第 {row.index} 行（{row.label}）缺少合法选项"
            out_multi[str(row.index)] = cols
            parts.append(f"{row.label}: {','.join(opt_map.get(c, str(c)) for c in cols)}")
        return True, out_multi, "；".join(parts), ""

    if q.kind == "slider":
        try:
            num = float(raw)
        except (TypeError, ValueError):
            return False, None, "", "滑块答案必须是数值"
        lo = q.min_value if q.min_value is not None else 0.0
        hi = q.max_value if q.max_value is not None else 100.0
        if not (lo <= num <= hi):
            return False, None, "", f"滑块值超出范围 [{lo:g}, {hi:g}]"
        return True, num, f"{num:g}", ""

    if q.kind == "sort":
        raw_list = raw if isinstance(raw, list) else re.split(r"[,，、\s]+", str(raw).strip())
        order: list[int] = []
        for elem in raw_list:
            idx = _coerce_option_index(elem, q.options)
            if idx is not None and 1 <= idx <= max_opt and idx not in order:
                order.append(idx)
        if len(order) != max_opt:
            return False, None, "", f"排序题需要给出全部 {max_opt} 项的顺序"
        disp = " → ".join(opt_map.get(i, str(i)) for i in order)
        return True, order, disp, ""

    return False, None, "", "暂不支持该题型校验"


def _coerce_option_index(raw: Any, options: list[Any]) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    # 字母 A/B/C → 1/2/3
    if len(text) == 1 and "A" <= text.upper() <= "Z":
        idx = ord(text.upper()) - ord("A") + 1
        if 1 <= idx <= len(options):
            return idx
    # 按选项文案精确匹配
    low = text.lower()
    for opt in options:
        if (opt.label or "").strip().lower() == low:
            return opt.index
    return None


# ---------------------------------------------------------------------------
# LLM 调用与批处理规划
# ---------------------------------------------------------------------------


def _build_batch_prompt(
    survey: WjxSurvey,
    questions: list[WjxQuestion],
    *,
    mode: str,
    instruction: str,
) -> list[dict[str, str]]:
    mode_hint = (
        "这是一份【知识测验/考试类问卷】，请严谨推理，选择唯一最准确的答案；拿不准时把 confidence 标低或返回 null。"
        if mode == "exam"
        else "这是一份【普通调查问卷】，请结合题意与用户偏好给出自然、真实、前后一致的合理作答。"
    )
    user_pref = f"用户补充作答要求：{instruction.strip()}\n" if instruction.strip() else ""

    q_payload: list[dict[str, Any]] = []
    for q in questions:
        entry: dict[str, Any] = {
            "qid": q.qid,
            "topic": q.topic,
            "kind": q.kind,
            "title": q.title,
            "required": q.required,
        }
        if q.options:
            entry["options"] = [{"index": o.index, "label": o.label} for o in q.options]
        if q.matrix_rows:
            entry["matrix_rows"] = [{"index": r.index, "label": r.label} for r in q.matrix_rows]
        if q.blanks:
            entry["blanks"] = q.blanks
        if q.min_choices is not None:
            entry["min_choices"] = q.min_choices
        if q.max_choices is not None:
            entry["max_choices"] = q.max_choices
        if q.kind == "slider":
            entry["range"] = [q.min_value, q.max_value]
        if q.scale_min_label or q.scale_max_label:
            entry["scale_endpoints"] = [q.scale_min_label, q.scale_max_label]
        q_payload.append(entry)

    system_msg = (
        "你是问卷结构化作答助手。严格只输出一个 JSON 对象，不要输出任何额外解释。\n"
        f"{mode_hint}\n"
        f"{user_pref}"
        "输出格式：\n"
        '{"answers": [{"qid": "div1", "answer": ..., "confidence": 0.9, "reason": ""}]}\n'
        "各题型 answer 格式要求：\n"
        "- single / scale / select: 1 开始的整数选项序号（如 2）\n"
        "- multiple: 1 开始的整数数组（如 [1, 3]，必须满足 min_choices / max_choices）\n"
        "- text / textarea: 简明中文字符串；若题目要求个人真实隐私信息（姓名/学号/手机等）请把 answer 设为 null 并在 reason 说明\n"
        "- multi_fill: 与 blanks 长度一致的字符串数组\n"
        "- matrix_single: 对象 {\"1\": 3, \"2\": 4}（键为行号字符串，值为 1 开始的列序号）\n"
        "- matrix_multi: 对象 {\"1\": [1, 2], \"2\": [3]}\n"
        "- slider: range 范围内的数值\n"
        "- sort: 包含全部选项序号的排列数组（如 [2, 1, 3]）\n"
        "如果某题确实无法判断或必须由用户亲自决定，请把 answer 设为 null 并在 reason 写明原因。"
    )
    user_msg = (
        f"问卷标题：{survey.title or '未命名问卷'}\n"
        + (f"问卷说明：{survey.description[:300]}\n" if survey.description else "")
        + "题目列表（JSON）：\n"
        + json.dumps(q_payload, ensure_ascii=False)
    )
    return [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": user_msg},
    ]


def _extract_json_object(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        return {}
    m = _JSON_BLOCK_RE.search(text)
    if m:
        text = m.group(1).strip()
    from kedaibiao.tasks.llm import _repair_json_escapes  # noqa: PLC0415

    for candidate in (text, _repair_json_escapes(text)):
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            start = candidate.find("{")
            end = candidate.rfind("}")
            if start >= 0 and end > start:
                try:
                    obj = json.loads(candidate[start : end + 1])
                    if isinstance(obj, dict):
                        return obj
                except json.JSONDecodeError:
                    continue
    return {}


async def _call_llm_json(llm: Any, messages: list[dict[str, str]]) -> dict[str, Any]:
    """调用大模型接口：优先走 ``LLMAnswerer.complete(system, user)``，兼容单测可调用替身。"""
    system_msg = next((m["content"] for m in messages if m.get("role") == "system"), "")
    user_msg = "\n\n".join(m["content"] for m in messages if m.get("role") != "system")
    if hasattr(llm, "complete"):
        cfg_max = getattr(getattr(llm, "config", None), "max_tokens", None) or 0
        max_tokens = max(4000, int(cfg_max))
        raw = await llm.complete(system_msg, user_msg, max_tokens=max_tokens)
        return _extract_json_object(str(raw or ""))
    if hasattr(llm, "_chat"):
        raw = await llm._chat(messages)
        return _extract_json_object(str(raw or ""))
    if callable(llm):
        res = llm(messages)
        if hasattr(res, "__await__"):
            res = await res
        if isinstance(res, dict):
            return res
        return _extract_json_object(str(res or ""))
    return {}


def fetch_wjx_image_bytes(
    url: str, *, timeout: float = 15.0, max_bytes: int = 5 * 1024 * 1024
) -> tuple[str, bytes] | None:
    """安全拉取问卷星题目/选项配图（拒绝内网/回环地址与非图片响应，返回 ``(mime, bytes)``）。"""
    raw = str(url or "").strip()
    if raw.startswith("//"):
        raw = "https:" + raw
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    host = parsed.hostname.lower().strip(".")
    if host in ("localhost",) or host.endswith(".local"):
        return None
    try:
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return None
    except OSError:
        return None

    req = urllib.request.Request(
        raw,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Referer": "https://www.wjx.cn/",
            "Accept": "image/*,*/*;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 已拦截私网与非 http(s)
            data = resp.read(max_bytes + 1)
            if not data or len(data) > max_bytes:
                return None
            ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if not ctype.startswith("image/"):
                # 兜底按魔数识别
                if data.startswith(b"\x89PNG"):
                    ctype = "image/png"
                elif data.startswith(b"\xff\xd8\xff"):
                    ctype = "image/jpeg"
                elif data.startswith((b"GIF87a", b"GIF89a")):
                    ctype = "image/gif"
                elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
                    ctype = "image/webp"
                else:
                    return None
            return ctype, data
    except Exception:  # noqa: BLE001
        log.debug("拉取问卷配图失败: %s", raw, exc_info=True)
        return None


async def _call_llm_multimodal_json(
    llm: Any,
    survey: WjxSurvey,
    question: WjxQuestion,
    *,
    mode: str,
    instruction: str,
) -> dict[str, Any]:
    """带图题专用多模态调用：把题干与选项配图以 base64 data URL 喂给视觉模型。"""
    import asyncio  # noqa: PLC0415

    messages = _build_batch_prompt(survey, [question], mode=mode, instruction=instruction)
    system_msg = messages[0]["content"]
    user_text = messages[1]["content"]

    img_urls: list[tuple[str, str]] = []
    seen_urls: set[str] = set()
    for idx, u in enumerate(question.images, start=1):
        if u and u not in seen_urls:
            seen_urls.add(u)
            img_urls.append((f"题干配图 {idx}", u))
    for opt in question.options:
        for u in opt.images:
            if u and u not in seen_urls:
                seen_urls.add(u)
                img_urls.append((f"选项 {opt.index}（{opt.label}）配图", u))

    content_parts: list[dict[str, Any]] = [{"type": "text", "text": user_text}]
    loaded = 0
    for desc, u in img_urls[:6]:
        fetched = await asyncio.to_thread(fetch_wjx_image_bytes, u)
        if not fetched:
            continue
        mime, body = fetched
        b64 = base64.b64encode(body).decode("ascii")
        content_parts.append({"type": "text", "text": f"[{desc}]"})
        content_parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
        loaded += 1

    if loaded == 0:
        return {}

    cfg = getattr(llm, "config", None)
    if cfg is not None and hasattr(llm, "_http"):
        base_url, api_key = cfg.vision_endpoint()
        model = cfg.vision_model_name() or cfg.model
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": getattr(cfg, "user_agent", "Mozilla/5.0"),
        }
        payload = {
            "model": model,
            "temperature": cfg.temperature,
            "max_tokens": max(4000, int(getattr(cfg, "max_tokens", 0) or 0)),
            "messages": [
                {"role": "system", "content": system_msg},
                {"role": "user", "content": content_parts},
            ],
        }
        resp = await llm._http().post_json(f"{base_url}/chat/completions", payload, headers=headers)
        if not resp.ok:
            raise RuntimeError(f"视觉模型 HTTP {resp.status}: {resp.text()[:200]}")
        data = resp.json()
        choices = data.get("choices") or []
        raw_content = ((choices[0].get("message") or {}).get("content") or "") if choices else ""
        return _extract_json_object(str(raw_content))

    return await _call_llm_json(llm, messages)


async def plan_answers(
    survey: WjxSurvey,
    *,
    llm: Any | None = None,
    instruction: str = "",
    mode: str = "survey",
    batch_size: int = 8,
) -> WjxPlan:
    """为整份问卷生成作答计划；无法完成的题目全部标记 ``needs_human=True`` 交给用户。"""
    clean_mode = "exam" if str(mode or "").strip().lower() == "exam" else "survey"
    model_name = str(getattr(getattr(llm, "config", None), "model", "") or "")
    plan = WjxPlan(
        url=survey.url,
        title=survey.title,
        mode=clean_mode,
        instruction=instruction.strip(),
        model=model_name,
    )

    # 先确保每题的策略标记完整
    questions = [apply_human_policy(q) for q in survey.questions]
    auto_candidates = [q for q in questions if not q.needs_human]
    image_candidates = [
        q for q in auto_candidates
        if q.images or any(o.images for o in q.options)
    ]
    text_candidates = [q for q in auto_candidates if q not in image_candidates]

    llm_results: dict[str, dict[str, Any]] = {}
    llm_error = ""
    if llm is not None and text_candidates:
        for i in range(0, len(text_candidates), max(1, batch_size)):
            chunk = text_candidates[i : i + batch_size]
            messages = _build_batch_prompt(
                survey, chunk, mode=clean_mode, instruction=instruction
            )
            try:
                parsed = await _call_llm_json(llm, messages)
            except Exception as exc:  # noqa: BLE001 - 单批失败交给人工，不拖垮整份问卷
                log.warning("问卷星大模型作答失败：%s", exc)
                llm_error = f"大模型调用失败：{exc}"
                continue
            for row in parsed.get("answers") or []:
                if isinstance(row, dict) and row.get("qid"):
                    llm_results[str(row["qid"])] = row

    if llm is not None and image_candidates:
        for q in image_candidates:
            try:
                parsed = await _call_llm_multimodal_json(
                    llm, survey, q, mode=clean_mode, instruction=instruction
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("问卷星带图题视觉作答失败 %s：%s", q.qid, exc)
                llm_results[q.qid] = {
                    "qid": q.qid,
                    "answer": None,
                    "reason": f"带图题视觉识别失败（{exc}），请查看配图后手动填写",
                }
                continue
            for row in parsed.get("answers") or []:
                if isinstance(row, dict) and row.get("qid"):
                    llm_results[str(row["qid"])] = row

    for q in questions:
        if q.needs_human:
            plan.items.append(
                WjxAnswerItem(
                    qid=q.qid,
                    topic=q.topic,
                    kind=q.kind,
                    kind_label=q.kind_label,
                    title=q.title,
                    required=q.required,
                    source="skipped",
                    needs_human=True,
                    page_manual=q.page_manual,
                    reason=q.human_reason or "需用户手动完成",
                )
            )
            continue

        if llm is None:
            plan.items.append(
                WjxAnswerItem(
                    qid=q.qid,
                    topic=q.topic,
                    kind=q.kind,
                    kind_label=q.kind_label,
                    title=q.title,
                    required=q.required,
                    source="unanswered",
                    needs_human=True,
                    page_manual=False,
                    reason="未配置大模型，请由用户填写（或在「设置 → 大模型」配置后重试）",
                )
            )
            continue

        row = llm_results.get(q.qid)
        if not row or row.get("answer") is None:
            reason = (
                str((row or {}).get("reason") or "").strip()
                or llm_error
                or "模型未能给出确定答案，请用户填写"
            )
            plan.items.append(
                WjxAnswerItem(
                    qid=q.qid,
                    topic=q.topic,
                    kind=q.kind,
                    kind_label=q.kind_label,
                    title=q.title,
                    required=q.required,
                    source="skipped",
                    needs_human=True,
                    page_manual=False,
                    reason=reason,
                )
            )
            continue

        conf = float(row.get("confidence") or 0.75)
        ok, norm_val, display, bad_reason = validate_answer_for_question(q, row.get("answer"))
        if not ok:
            plan.items.append(
                WjxAnswerItem(
                    qid=q.qid,
                    topic=q.topic,
                    kind=q.kind,
                    kind_label=q.kind_label,
                    title=q.title,
                    required=q.required,
                    source="skipped",
                    needs_human=True,
                    page_manual=False,
                    reason=f"模型输出未通过题型校验（{bad_reason}），请用户手动填写",
                )
            )
            continue

        # 考试模式下置信度过低也交给用户复核
        low_conf = clean_mode == "exam" and conf < 0.5
        plan.items.append(
            WjxAnswerItem(
                qid=q.qid,
                topic=q.topic,
                kind=q.kind,
                kind_label=q.kind_label,
                title=q.title,
                required=q.required,
                answer=norm_val,
                other_text=str(row.get("other_text") or "").strip(),
                display_answer=display,
                confidence=conf,
                source="llm",
                needs_human=low_conf,
                page_manual=False,
                reason="考试模式置信度较低，请用户复核确认" if low_conf else "",
            )
        )

    plan.note = (
        f"共 {len(plan.items)} 题：已自动作答 {plan.answered_count} 题，"
        f"需用户处理 {plan.human_count} 题"
        + (f"（含 {plan.page_manual_count} 题需在浏览器页面直接完成）" if plan.page_manual_count else "")
        + "。"
    )
    return plan


def merge_human_answers(
    survey: WjxSurvey,
    answers_by_qid: dict[str, Any],
    *,
    other_by_qid: dict[str, str] | None = None,
) -> WjxPlan:
    """把用户（与 AI）编辑后的最终答案表按题型校验成可执行填表计划。"""
    other_map = other_by_qid or {}
    plan = WjxPlan(url=survey.url, title=survey.title, mode="human")
    for raw_q in survey.questions:
        q = apply_human_policy(raw_q)
        if q.page_manual:
            plan.items.append(
                WjxAnswerItem(
                    qid=q.qid,
                    topic=q.topic,
                    kind=q.kind,
                    kind_label=q.kind_label,
                    title=q.title,
                    required=q.required,
                    source="skipped",
                    needs_human=True,
                    page_manual=True,
                    reason=q.human_reason,
                )
            )
            continue

        raw_val = answers_by_qid.get(q.qid)
        if raw_val is None or raw_val == "" or raw_val == [] or raw_val == {}:
            plan.items.append(
                WjxAnswerItem(
                    qid=q.qid,
                    topic=q.topic,
                    kind=q.kind,
                    kind_label=q.kind_label,
                    title=q.title,
                    required=q.required,
                    source="unanswered",
                    needs_human=q.required,
                    page_manual=False,
                    reason="必填题尚未填写" if q.required else "选填题留空",
                )
            )
            continue

        ok, norm_val, display, bad_reason = validate_answer_for_question(q, raw_val)
        if not ok:
            plan.items.append(
                WjxAnswerItem(
                    qid=q.qid,
                    topic=q.topic,
                    kind=q.kind,
                    kind_label=q.kind_label,
                    title=q.title,
                    required=q.required,
                    source="unanswered",
                    needs_human=True,
                    page_manual=False,
                    reason=bad_reason,
                )
            )
            continue

        plan.items.append(
            WjxAnswerItem(
                qid=q.qid,
                topic=q.topic,
                kind=q.kind,
                kind_label=q.kind_label,
                title=q.title,
                required=q.required,
                answer=norm_val,
                other_text=str(other_map.get(q.qid) or "").strip(),
                display_answer=display,
                confidence=1.0,
                source="human",
                needs_human=False,
                page_manual=False,
                reason="",
            )
        )
    return plan
