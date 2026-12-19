"""问卷星页面结构解析器（纯标准库，可全离线单测）+ 浏览器实时 DOM 提取脚本。

同时兼容：
- 问卷星移动端页面（``/vm/*.aspx``，``div.field`` + ``.ui-radio/.ui-checkbox/.scale-rating``）；
- 问卷星 PC 端页面（``/vj/*.aspx`` / ``/jq/*.aspx``，``div.div_question`` + ``jqradio/jqcheck``）；
- 考试/测评版（``ks.wjx.top`` / ``v.wjx.cn``）。

题型识别采用「DOM 控件结构优先 + ``type`` 属性辅助」的双重策略，避免不同版本
``type`` 编号差异导致误判；同时显式识别文件上传、手写签名、定位、比重及涉及
个人隐私（姓名/学号/手机号等）的题目，标记 ``needs_human=True`` 交由用户处理。
"""

from __future__ import annotations

import html as html_lib
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlparse

#: 允许访问的问卷星域名后缀（防止 SSRF 指向内网或无关站点）
ALLOWED_WJX_HOSTS: tuple[str, ...] = (
    "wjx.cn",
    "wjx.com",
    "wjx.top",
    "wjx.net",
    "sojump.com",
    "sojump.cn",
)

#: 题型可读名称
KIND_LABELS: dict[str, str] = {
    "single": "单选题",
    "multiple": "多选题",
    "scale": "量表题",
    "select": "下拉题",
    "text": "单项填空",
    "textarea": "简答 / 多行填空",
    "multi_fill": "多项填空",
    "matrix_single": "矩阵单选",
    "matrix_multi": "矩阵多选",
    "slider": "滑块题",
    "sort": "排序题",
    "upload": "文件上传",
    "signature": "手写签名",
    "location": "定位 / 地图",
    "weight": "比重分配",
    "unknown": "未知题型",
}

#: 必须在网页端亲自操作、无法靠表单数据自动提交的题型
PAGE_MANUAL_KINDS: frozenset[str] = frozenset(
    {"upload", "signature", "location", "weight", "unknown"}
)

#: 涉及个人真实身份/隐私的关键词（命中后默认交给用户自己填，不让 AI 编造）
_PERSONAL_INFO_KEYWORDS: tuple[str, ...] = (
    "基本信息",
    "个人信息",
    "姓名",
    "真实姓名",
    "您的名字",
    "你的名字",
    "学号",
    "工号",
    "员工编号",
    "手机号",
    "手机号码",
    "联系电话",
    "电话号码",
    "身份证",
    "证件号",
    "微信号",
    "微信账号",
    "qq号",
    "电子邮箱",
    "邮箱地址",
    "email",
    "e-mail",
    "家庭住址",
    "收货地址",
    "联系地址",
    "寝室号",
    "宿舍号",
    "银行卡",
    "班级",
    "所在班级",
    "专业班级",
    "部门",
)

#: 问卷被关闭/限权的常见提示文案
_BLOCKED_MARKERS: tuple[tuple[str, str], ...] = (
    ("该问卷已停止收集", "该问卷已停止收集"),
    ("问卷已结束", "该问卷已结束"),
    ("已暂停收集", "该问卷已暂停收集"),
    ("请在微信客户端打开", "该问卷限制仅在微信客户端打开"),
    ("仅限微信作答", "该问卷限制仅在微信客户端作答"),
    ("请输入访问密码", "该问卷设置了访问密码，请先手动解锁或提供会话 Cookie"),
    ("问卷密码", "该问卷设置了访问密码"),
    ("您已经填写过", "当前会话已填写过该问卷"),
)

_WS_RE = re.compile(r"[\s\u00a0]+")
_TOPIC_NUM_RE = re.compile(r"^\s*\*?\s*(\d+)\s*[.、．]\s*")
_DIGITS_RE = re.compile(r"-?\d+(?:\.\d+)?")
_VOID_TAGS = frozenset(
    {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    }
)


class WjxUrlError(ValueError):
    """非法的问卷星链接。"""


def validate_wjx_url(url: str) -> str:
    """校验并规范化问卷星链接（仅放行 http/https 的问卷星域名）。"""
    raw = str(url or "").strip()
    if not raw:
        raise WjxUrlError("请输入问卷星链接")
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower().strip(".")
    if parsed.scheme not in ("http", "https") or not host:
        raise WjxUrlError(f"不是合法的网页链接：{url!r}")
    if not any(host == dom or host.endswith("." + dom) for dom in ALLOWED_WJX_HOSTS):
        allowed = " / ".join(ALLOWED_WJX_HOSTS)
        raise WjxUrlError(f"当前仅支持问卷星域名（{allowed}），收到：{host}")
    return raw


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class WjxOption:
    index: int
    label: str
    value: str = ""
    has_other_input: bool = False
    images: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "label": self.label,
            "value": self.value,
            "has_other_input": self.has_other_input,
            "images": list(self.images),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WjxOption:
        return cls(
            index=int(data.get("index", 0)),
            label=str(data.get("label") or ""),
            value=str(data.get("value") or ""),
            has_other_input=bool(data.get("has_other_input")),
            images=[str(u) for u in (data.get("images") or [])],
        )


@dataclass(slots=True)
class WjxMatrixRow:
    index: int
    label: str
    row_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "label": self.label,
            "row_id": self.row_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WjxMatrixRow:
        return cls(
            index=int(data.get("index", 0)),
            label=str(data.get("label") or ""),
            row_id=str(data.get("row_id") or ""),
        )


@dataclass(slots=True)
class WjxQuestion:
    qid: str
    topic: int
    kind: str
    title: str
    required: bool = False
    raw_type: str = ""
    options: list[WjxOption] = field(default_factory=list)
    matrix_rows: list[WjxMatrixRow] = field(default_factory=list)
    blanks: list[str] = field(default_factory=list)
    min_choices: int | None = None
    max_choices: int | None = None
    min_value: float | None = None
    max_value: float | None = None
    step: float | None = None
    scale_min_label: str = ""
    scale_max_label: str = ""
    images: list[str] = field(default_factory=list)
    page: int = 1
    needs_human: bool = False
    page_manual: bool = False
    human_reason: str = ""

    @property
    def kind_label(self) -> str:
        return KIND_LABELS.get(self.kind, self.kind)

    def to_dict(self) -> dict[str, Any]:
        return {
            "qid": self.qid,
            "topic": self.topic,
            "kind": self.kind,
            "kind_label": self.kind_label,
            "title": self.title,
            "required": self.required,
            "raw_type": self.raw_type,
            "options": [o.to_dict() for o in self.options],
            "matrix_rows": [r.to_dict() for r in self.matrix_rows],
            "blanks": list(self.blanks),
            "min_choices": self.min_choices,
            "max_choices": self.max_choices,
            "min_value": self.min_value,
            "max_value": self.max_value,
            "step": self.step,
            "scale_min_label": self.scale_min_label,
            "scale_max_label": self.scale_max_label,
            "images": list(self.images),
            "page": self.page,
            "needs_human": self.needs_human,
            "page_manual": self.page_manual,
            "human_reason": self.human_reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WjxQuestion:
        return cls(
            qid=str(data.get("qid") or ""),
            topic=int(data.get("topic") or 0),
            kind=str(data.get("kind") or "unknown"),
            title=str(data.get("title") or ""),
            required=bool(data.get("required")),
            raw_type=str(data.get("raw_type") or ""),
            options=[WjxOption.from_dict(o) for o in (data.get("options") or [])],
            matrix_rows=[WjxMatrixRow.from_dict(r) for r in (data.get("matrix_rows") or [])],
            blanks=[str(b) for b in (data.get("blanks") or [])],
            min_choices=int(data["min_choices"]) if data.get("min_choices") is not None else None,
            max_choices=int(data["max_choices"]) if data.get("max_choices") is not None else None,
            min_value=float(data["min_value"]) if data.get("min_value") is not None else None,
            max_value=float(data["max_value"]) if data.get("max_value") is not None else None,
            step=float(data["step"]) if data.get("step") is not None else None,
            scale_min_label=str(data.get("scale_min_label") or ""),
            scale_max_label=str(data.get("scale_max_label") or ""),
            images=[str(i) for i in (data.get("images") or [])],
            page=int(data.get("page") or 1),
            needs_human=bool(data.get("needs_human")),
            page_manual=bool(data.get("page_manual")),
            human_reason=str(data.get("human_reason") or ""),
        )


@dataclass(slots=True)
class WjxSurvey:
    url: str = ""
    title: str = ""
    description: str = ""
    questions: list[WjxQuestion] = field(default_factory=list)
    page_count: int = 1
    blocked_reason: str = ""
    source: str = "http"

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "title": self.title,
            "description": self.description,
            "question_count": len(self.questions),
            "page_count": self.page_count,
            "blocked_reason": self.blocked_reason,
            "source": self.source,
            "questions": [q.to_dict() for q in self.questions],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WjxSurvey:
        return cls(
            url=str(data.get("url") or ""),
            title=str(data.get("title") or ""),
            description=str(data.get("description") or ""),
            questions=[WjxQuestion.from_dict(q) for q in (data.get("questions") or [])],
            page_count=int(data.get("page_count") or 1),
            blocked_reason=str(data.get("blocked_reason") or ""),
            source=str(data.get("source") or "http"),
        )


# ---------------------------------------------------------------------------
# 极简 HTML DOM 树（零第三方依赖）
# ---------------------------------------------------------------------------


class _Node:
    __slots__ = ("tag", "attrs", "children")

    def __init__(self, tag: str, attrs: dict[str, str]) -> None:
        self.tag = tag
        self.attrs = attrs
        self.children: list[_Node | str] = []


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("#document", {})
        self._stack: list[_Node] = [self.root]
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        node = _Node(t, {k.lower(): (v or "") for k, v in attrs})
        self._stack[-1].children.append(node)
        if t in _VOID_TAGS:
            return
        if t in ("script", "style", "noscript"):
            self._skip += 1
        self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        self._stack[-1].children.append(_Node(t, {k.lower(): (v or "") for k, v in attrs}))

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _VOID_TAGS:
            return
        for idx in range(len(self._stack) - 1, 0, -1):
            if self._stack[idx].tag == t:
                if t in ("script", "style", "noscript") and self._skip:
                    self._skip -= 1
                del self._stack[idx:]
                return

    def handle_data(self, data: str) -> None:
        if not self._skip and data:
            self._stack[-1].children.append(data)


def _parse_html(html: str) -> _Node:
    builder = _TreeBuilder()
    builder.feed(html or "")
    builder.close()
    return builder.root


def _walk(node: _Node):
    for child in node.children:
        if isinstance(child, _Node):
            yield child
            yield from _walk(child)


def _classes(node: _Node) -> set[str]:
    return set((node.attrs.get("class") or "").split())


def _has_class(node: _Node, name: str) -> bool:
    return name in _classes(node)


def _text(node: _Node | None) -> str:
    if node is None:
        return ""
    parts: list[str] = []

    def rec(cur: _Node | str) -> None:
        if isinstance(cur, str):
            parts.append(cur)
            return
        if cur.tag in ("script", "style", "noscript"):
            return
        if cur.tag in ("br", "p", "div", "li", "tr", "td", "th", "option"):
            parts.append(" ")
        for ch in cur.children:
            rec(ch)

    rec(node)
    return _WS_RE.sub(" ", html_lib.unescape("".join(parts))).strip()


def _first_by_id(root: _Node, target_id: str) -> _Node | None:
    for node in _walk(root):
        if node.attrs.get("id") == target_id:
            return node
    return None


def _first_by_class(root: _Node, cls: str, *, tag: str | None = None) -> _Node | None:
    for node in _walk(root):
        if tag is not None and node.tag != tag:
            continue
        if _has_class(node, cls):
            return node
    return None


def _opt_int(val: Any) -> int | None:
    s = str(val or "").strip()
    if not s:
        return None
    m = re.search(r"\d+", s)
    return int(m.group(0)) if m else None


def _opt_float(val: Any) -> float | None:
    s = str(val or "").strip()
    if not s:
        return None
    m = _DIGITS_RE.search(s)
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def looks_like_personal_info(title: str, blanks: list[str] | None = None) -> bool:
    """判断填空/简答题是否索要个人真实隐私信息（姓名/学号/手机/邮箱/住址等）。"""
    haystack = (title or "").lower()
    if blanks:
        haystack += " " + " ".join(blanks).lower()
    return any(kw in haystack for kw in _PERSONAL_INFO_KEYWORDS)


def apply_human_policy(q: WjxQuestion) -> WjxQuestion:
    """统一补齐 ``needs_human`` / ``page_manual`` / ``human_reason`` 标记。"""
    if q.kind in PAGE_MANUAL_KINDS:
        q.needs_human = True
        q.page_manual = True
        if not q.human_reason:
            reasons = {
                "upload": "文件上传题需要用户在页面手动选择并上传文件",
                "signature": "手写签名题需要用户在页面手动绘制签名",
                "location": "定位 / 地图题需要用户在页面手动授权并获取位置",
                "weight": "比重分配题需要按总和约束手动分配，请用户自行填写",
                "unknown": "暂未识别该题型结构，请用户手动完成",
            }
            q.human_reason = reasons.get(q.kind, "该题型暂不支持自动填写，请用户手动完成")
        return q
    if q.kind in ("text", "textarea", "multi_fill") and looks_like_personal_info(q.title, q.blanks):
        q.needs_human = True
        q.page_manual = False
        if not q.human_reason:
            q.human_reason = "涉及个人真实信息（如姓名/学号/联系方式/班级），请由用户自行填写"
    return q


# ---------------------------------------------------------------------------
# HTML 题目解析
# ---------------------------------------------------------------------------


def _detect_blocked(text: str) -> str:
    for marker, msg in _BLOCKED_MARKERS:
        if marker in text:
            return msg
    return ""


def _question_blocks(root: _Node) -> list[tuple[_Node, int]]:
    """找出所有题目容器并记录其所在页码（支持分页 ``fieldset`` / ``div.fieldset``）。"""
    results: list[tuple[_Node, int]] = []
    seen: set[int] = set()

    def is_q_node(node: _Node) -> bool:
        if node.tag != "div":
            return False
        cls = _classes(node)
        if "field" in cls or "div_question" in cls:
            if node.attrs.get("topic") or re.fullmatch(r"div\d+", node.attrs.get("id", "")):
                return True
        return False

    page_index = 1

    def walk_pages(node: _Node, cur_page: int) -> None:
        nonlocal page_index
        for child in node.children:
            if not isinstance(child, _Node):
                continue
            next_page = cur_page
            if child.tag == "fieldset" or (
                child.tag == "div" and _has_class(child, "fieldset")
            ):
                if child.attrs.get("id", "").startswith("fieldset"):
                    m = re.search(r"\d+", child.attrs["id"])
                    next_page = int(m.group(0)) if m else page_index
                    page_index = max(page_index, next_page)
            if is_q_node(child):
                if id(child) not in seen:
                    seen.add(id(child))
                    results.append((child, next_page))
                continue
            walk_pages(child, next_page)

    walk_pages(root, 1)
    return results


def _clean_title(raw: str) -> tuple[str, int | None]:
    t = (raw or "").strip()
    m = _TOPIC_NUM_RE.match(t)
    num = int(m.group(1)) if m else None
    if m:
        t = t[m.end() :].strip()
    t = re.sub(r"^\*\s*", "", t).strip()
    t = re.sub(r"\s*\*$", "", t).strip()
    return t, num


def normalize_image_url(src: str, *, base_url: str = "https://www.wjx.cn/") -> str:
    """规范化问卷星图片地址（兼容 ``//pubnew.paperol.cn/...`` 协议相对链接与站内相对路径）。"""
    raw = (src or "").strip()
    if not raw or raw.startswith("data:"):
        return ""
    if raw.startswith("//"):
        return "https:" + raw
    if raw.startswith(("http://", "https://")):
        return raw
    return urljoin(base_url or "https://www.wjx.cn/", raw)


def _extract_images(block: _Node, *, base_url: str = "https://www.wjx.cn/") -> list[str]:
    imgs: list[str] = []
    for node in _walk(block):
        if node.tag == "img":
            src = (
                node.attrs.get("data-original")
                or node.attrs.get("data-src")
                or node.attrs.get("src")
                or ""
            ).strip()
            norm = normalize_image_url(src, base_url=base_url)
            if norm and norm not in imgs:
                imgs.append(norm)
    return imgs


def _parse_question_block(
    block: _Node, fallback_index: int, page: int, *, base_url: str = "https://www.wjx.cn/"
) -> WjxQuestion | None:
    raw_type = (block.attrs.get("type") or "").strip()
    topic_attr = _opt_int(block.attrs.get("topic"))
    div_id = block.attrs.get("id") or ""
    if topic_attr is None:
        m_id = re.fullmatch(r"div(\d+)", div_id)
        topic_attr = int(m_id.group(1)) if m_id else None

    title_node = (
        _first_by_class(block, "field-label")
        or _first_by_class(block, "div_title_question")
        or _first_by_class(block, "div_title")
        or _first_by_class(block, "topichtml")
    )
    raw_title = _text(title_node)
    title, num_from_title = _clean_title(raw_title)
    topic = topic_attr if topic_attr is not None else (num_from_title or fallback_index)
    qid = div_id or f"div{topic}"

    required = (
        block.attrs.get("req") == "1"
        or _first_by_class(block, "req") is not None
        or (title_node is not None and "*" in _text(title_node)[:4])
    )
    images = _extract_images(block, base_url=base_url)
    block_text = _text(block)

    # 1) 显式不可自动完成的页面手动题型
    has_file = any(
        n.tag == "input" and (n.attrs.get("type") or "").lower() == "file"
        for n in _walk(block)
    )
    if raw_type == "13" or has_file or _first_by_class(block, "upload-box") is not None:
        return apply_human_policy(
            WjxQuestion(
                qid=qid, topic=topic, kind="upload", title=title or f"第 {topic} 题",
                required=required, raw_type=raw_type, images=images, page=page,
            )
        )

    has_canvas = any(n.tag == "canvas" for n in _walk(block))
    if has_canvas or _first_by_class(block, "sig-pad") is not None or "手写签名" in block_text:
        return apply_human_policy(
            WjxQuestion(
                qid=qid, topic=topic, kind="signature", title=title or f"第 {topic} 题",
                required=required, raw_type=raw_type, images=images, page=page,
            )
        )

    if (
        _first_by_class(block, "get_Local") is not None
        or "获取当前位置" in block_text
        or "点击获取位置" in block_text
    ):
        return apply_human_policy(
            WjxQuestion(
                qid=qid, topic=topic, kind="location", title=title or f"第 {topic} 题",
                required=required, raw_type=raw_type, images=images, page=page,
            )
        )

    if raw_type == "12":
        return apply_human_policy(
            WjxQuestion(
                qid=qid, topic=topic, kind="weight", title=title or f"第 {topic} 题",
                required=required, raw_type=raw_type, images=images, page=page,
            )
        )

    # 2) 排序题
    sort_list = (
        _first_by_class(block, "sort-list")
        or _first_by_class(block, "ui-listview")
    )
    if raw_type == "11" or sort_list is not None:
        lis = [n for n in _walk(sort_list or block) if n.tag == "li"]
        options = [
            WjxOption(
                index=idx + 1,
                label=_text(li),
                value=li.attrs.get("itemvalue") or li.attrs.get("value") or str(idx + 1),
            )
            for idx, li in enumerate(lis)
            if _text(li)
        ]
        if options:
            return apply_human_policy(
                WjxQuestion(
                    qid=qid, topic=topic, kind="sort", title=title or f"第 {topic} 题",
                    required=required, raw_type=raw_type, options=options,
                    images=images, page=page,
                )
            )

    # 3) 矩阵题（table 含多行选项）
    table = next((n for n in _walk(block) if n.tag == "table"), None)
    if table is not None:
        matrix = _parse_matrix(table, qid, topic, title, required, raw_type, images, page)
        if matrix is not None:
            return apply_human_policy(matrix)

    # 4) 滑块题
    range_input = next(
        (n for n in _walk(block) if n.tag == "input" and (n.attrs.get("type") or "").lower() == "range"),
        None,
    )
    if raw_type == "8" or range_input is not None or _first_by_class(block, "slider-container") is not None:
        min_v = _opt_float(
            (range_input.attrs.get("min") if range_input else "")
            or block.attrs.get("minvalue")
            or block.attrs.get("datamin")
        )
        max_v = _opt_float(
            (range_input.attrs.get("max") if range_input else "")
            or block.attrs.get("maxvalue")
            or block.attrs.get("datamax")
        )
        step_v = _opt_float(range_input.attrs.get("step") if range_input else "") or 1.0
        return apply_human_policy(
            WjxQuestion(
                qid=qid, topic=topic, kind="slider", title=title or f"第 {topic} 题",
                required=required, raw_type=raw_type,
                min_value=min_v if min_v is not None else 0.0,
                max_value=max_v if max_v is not None else 100.0,
                step=step_v,
                images=images, page=page,
            )
        )

    # 5) 下拉题
    select_node = next((n for n in _walk(block) if n.tag == "select"), None)
    if select_node is not None:
        opts: list[WjxOption] = []
        for opt in (n for n in _walk(select_node) if n.tag == "option"):
            val = (opt.attrs.get("value") or "").strip()
            lbl = _text(opt)
            if not lbl or val in ("", "-1", "-2") or lbl in ("请选择", "--请选择--"):
                continue
            opts.append(WjxOption(index=len(opts) + 1, label=lbl, value=val or str(len(opts) + 1)))
        if opts:
            return apply_human_policy(
                WjxQuestion(
                    qid=qid, topic=topic, kind="select", title=title or f"第 {topic} 题",
                    required=required, raw_type=raw_type, options=opts,
                    images=images, page=page,
                )
            )

    # 6) 量表题（scale-rating / scale-div / a.rate-off）
    scale_holder = _first_by_class(block, "scale-rating") or _first_by_class(block, "scale-div")
    if scale_holder is not None or raw_type == "5":
        scale_q = _parse_scale(block, scale_holder, qid, topic, title, required, raw_type, images, page)
        if scale_q is not None:
            return apply_human_policy(scale_q)

    # 7) 多选 / 单选题
    checkboxes = [
        n for n in _walk(block)
        if (n.tag == "input" and (n.attrs.get("type") or "").lower() == "checkbox")
        or _has_class(n, "ui-checkbox")
    ]
    radios = [
        n for n in _walk(block)
        if (n.tag == "input" and (n.attrs.get("type") or "").lower() == "radio")
        or _has_class(n, "ui-radio")
    ]
    if checkboxes:
        opts = _extract_choice_options(block, multi=True, base_url=base_url)
        if opts:
            return apply_human_policy(
                WjxQuestion(
                    qid=qid, topic=topic, kind="multiple", title=title or f"第 {topic} 题",
                    required=required, raw_type=raw_type, options=opts,
                    min_choices=_opt_int(block.attrs.get("minvalue") or block.attrs.get("datamin")),
                    max_choices=_opt_int(block.attrs.get("maxvalue") or block.attrs.get("datamax")),
                    images=images, page=page,
                )
            )
    if radios:
        opts = _extract_choice_options(block, multi=False, base_url=base_url)
        if opts:
            return apply_human_policy(
                WjxQuestion(
                    qid=qid, topic=topic, kind="single", title=title or f"第 {topic} 题",
                    required=required, raw_type=raw_type, options=opts,
                    images=images, page=page,
                )
            )

    # 8) 填空 / 简答题（可见 input / textarea）
    text_inputs = [
        n for n in _walk(block)
        if n.tag == "textarea"
        or (
            n.tag == "input"
            and (n.attrs.get("type") or "text").lower()
            in ("text", "number", "tel", "email", "url", "search", "")
        )
    ]
    if text_inputs:
        if len(text_inputs) > 1:
            blanks = _extract_multi_fill_labels(block, text_inputs)
            return apply_human_policy(
                WjxQuestion(
                    qid=qid, topic=topic, kind="multi_fill", title=title or f"第 {topic} 题",
                    required=required, raw_type=raw_type, blanks=blanks,
                    images=images, page=page,
                )
            )
        is_area = text_inputs[0].tag == "textarea" or raw_type == "2"
        return apply_human_policy(
            WjxQuestion(
                qid=qid, topic=topic, kind="textarea" if is_area else "text",
                title=title or f"第 {topic} 题",
                required=required, raw_type=raw_type,
                images=images, page=page,
            )
        )

    if not title:
        return None
    return apply_human_policy(
        WjxQuestion(
            qid=qid, topic=topic, kind="unknown", title=title,
            required=required, raw_type=raw_type, images=images, page=page,
        )
    )


def _extract_multi_fill_labels(block: _Node, text_inputs: list[_Node]) -> list[str]:
    """为多项填空（type=9）提取每个空对应的行标签（如 ``<span class="itemTitleSpan">姓名：</span>``）。"""
    tr_labels: list[str] = []
    for node in _walk(block):
        if node.tag != "tr":
            continue
        has_input = any(
            n.tag == "textarea"
            or (
                n.tag == "input"
                and (n.attrs.get("type") or "text").lower()
                in ("text", "number", "tel", "email", "url", "search", "")
            )
            for n in _walk(node)
        )
        if not has_input:
            continue
        title_span = _first_by_class(node, "itemTitleSpan") or _first_by_class(node, "rowtitlediv")
        first_td = next((n for n in _walk(node) if n.tag in ("td", "th")), None)
        raw_lbl = (_text(title_span) or _text(first_td)).strip().rstrip("：:")
        tr_labels.append(raw_lbl)

    blanks: list[str] = []
    for idx, inp in enumerate(text_inputs):
        row_lbl = tr_labels[idx] if idx < len(tr_labels) else ""
        lbl = (
            row_lbl
            or inp.attrs.get("placeholder")
            or inp.attrs.get("title")
            or inp.attrs.get("name")
            or f"第 {idx + 1} 空"
        ).strip().rstrip("：:")
        blanks.append(lbl or f"第 {idx + 1} 空")
    return blanks


def _extract_choice_options(
    block: _Node, *, multi: bool, base_url: str = "https://www.wjx.cn/"
) -> list[WjxOption]:
    wrapper_cls = "ui-checkbox" if multi else "ui-radio"
    input_type = "checkbox" if multi else "radio"
    wrappers = [n for n in _walk(block) if _has_class(n, wrapper_cls)]
    options: list[WjxOption] = []

    if wrappers:
        for idx, wrap in enumerate(wrappers, start=1):
            inp = next(
                (n for n in _walk(wrap) if n.tag == "input" and (n.attrs.get("type") or "").lower() == input_type),
                None,
            )
            lbl_node = _first_by_class(wrap, "label") or next(
                (n for n in _walk(wrap) if n.tag == "label"), None
            )
            opt_imgs = _extract_images(wrap, base_url=base_url)
            label = _text(lbl_node) or _text(wrap) or (f"图片选项 {idx}" if opt_imgs else "")
            has_other = any(
                n.tag == "input" and (n.attrs.get("type") or "text").lower() == "text"
                for n in _walk(wrap)
            )
            val = (inp.attrs.get("value") if inp else "") or str(idx)
            if label:
                options.append(
                    WjxOption(
                        index=len(options) + 1,
                        label=label,
                        value=val,
                        has_other_input=has_other,
                        images=opt_imgs,
                    )
                )
        return options

    # 兼容 PC 端 <li><input type=radio/checkbox><label>...</label></li>
    lis = [n for n in _walk(block) if n.tag == "li"]
    for li in lis:
        inp = next(
            (n for n in _walk(li) if n.tag == "input" and (n.attrs.get("type") or "").lower() == input_type),
            None,
        )
        if inp is None:
            continue
        lbl_node = next((n for n in _walk(li) if n.tag == "label"), None)
        opt_imgs = _extract_images(li, base_url=base_url)
        label = _text(lbl_node) or _text(li) or (f"图片选项 {len(options) + 1}" if opt_imgs else "")
        has_other = any(
            n.tag == "input" and (n.attrs.get("type") or "text").lower() == "text"
            for n in _walk(li)
        )
        if label:
            options.append(
                WjxOption(
                    index=len(options) + 1,
                    label=label,
                    value=inp.attrs.get("value") or str(len(options) + 1),
                    has_other_input=has_other,
                    images=opt_imgs,
                )
            )
    if options:
        return options

    # 兜底：直接遍历 input + label[for]
    labels_by_for: dict[str, str] = {}
    for n in _walk(block):
        if n.tag == "label" and n.attrs.get("for"):
            labels_by_for[n.attrs["for"]] = _text(n)
    for inp in _walk(block):
        if inp.tag == "input" and (inp.attrs.get("type") or "").lower() == input_type:
            iid = inp.attrs.get("id") or ""
            label = labels_by_for.get(iid) or inp.attrs.get("value") or f"选项 {len(options) + 1}"
            options.append(
                WjxOption(index=len(options) + 1, label=label, value=inp.attrs.get("value") or str(len(options) + 1))
            )
    return options


def _parse_scale(
    block: _Node,
    holder: _Node | None,
    qid: str,
    topic: int,
    title: str,
    required: bool,
    raw_type: str,
    images: list[str],
    page: int,
) -> WjxQuestion | None:
    scope = holder or block
    options: list[WjxOption] = []
    # 1) <a class="rate-off" val="1">1</a>
    rate_links = [
        n for n in _walk(scope)
        if n.tag == "a" and ("rate-off" in _classes(n) or n.attrs.get("val") or n.attrs.get("dval"))
    ]
    if rate_links:
        for idx, link in enumerate(rate_links, start=1):
            val = (link.attrs.get("val") or link.attrs.get("dval") or str(idx)).strip()
            lbl = _text(link) or val
            options.append(WjxOption(index=idx, label=lbl, value=val))
    else:
        options = _extract_choice_options(scope, multi=False)
    if not options:
        return None
    title_spans = [
        _text(n)
        for n in _walk(block)
        if _has_class(n, "scale-title") or _has_class(n, "scaleTitle")
    ]
    min_lbl = title_spans[0] if title_spans else ""
    max_lbl = title_spans[-1] if len(title_spans) >= 2 else ""
    return WjxQuestion(
        qid=qid, topic=topic, kind="scale", title=title or f"第 {topic} 题",
        required=required, raw_type=raw_type, options=options,
        scale_min_label=min_lbl, scale_max_label=max_lbl,
        images=images, page=page,
    )


def _parse_matrix(
    table: _Node,
    qid: str,
    topic: int,
    title: str,
    required: bool,
    raw_type: str,
    images: list[str],
    page: int,
) -> WjxQuestion | None:
    trs = [n for n in _walk(table) if n.tag == "tr"]
    if not trs:
        return None
    columns: list[WjxOption] = []
    rows: list[WjxMatrixRow] = []
    is_multi = False

    # 表头行通常在第一行（不含 input 且有 th/td 列表头）
    header_tr = trs[0]
    has_controls_in_first = any(
        n.tag == "input" or (n.tag == "a" and "rate-off" in _classes(n))
        for n in _walk(header_tr)
    )
    data_trs = trs[1:] if not has_controls_in_first else trs
    if not has_controls_in_first:
        cells = [n for n in _walk(header_tr) if n.tag in ("th", "td")]
        for c in cells:
            txt = _text(c)
            if txt:
                columns.append(WjxOption(index=len(columns) + 1, label=txt, value=str(len(columns) + 1)))

    for tr in data_trs:
        controls = [
            n for n in _walk(tr)
            if (n.tag == "input" and (n.attrs.get("type") or "").lower() in ("radio", "checkbox"))
            or (n.tag == "a" and ("rate-off" in _classes(n) or n.attrs.get("dval")))
        ]
        if not controls:
            continue
        if any(n.tag == "input" and (n.attrs.get("type") or "").lower() == "checkbox" for n in controls):
            is_multi = True
        first_cell = next((n for n in _walk(tr) if n.tag in ("td", "th")), None)
        row_label = _text(first_cell) or f"第 {len(rows) + 1} 行"
        rows.append(
            WjxMatrixRow(
                index=len(rows) + 1,
                label=row_label,
                row_id=tr.attrs.get("rowindex") or tr.attrs.get("id") or str(len(rows)),
            )
        )
        if not columns:
            for idx, ctrl in enumerate(controls, start=1):
                val = (ctrl.attrs.get("value") or ctrl.attrs.get("dval") or str(idx)).strip()
                columns.append(WjxOption(index=idx, label=f"选项 {idx}", value=val))

    if not rows or not columns:
        return None
    return WjxQuestion(
        qid=qid, topic=topic,
        kind="matrix_multi" if is_multi else "matrix_single",
        title=title or f"第 {topic} 题",
        required=required, raw_type=raw_type,
        options=columns, matrix_rows=rows,
        images=images, page=page,
    )


def parse_survey_html(html: str, *, url: str = "") -> WjxSurvey:
    """解析问卷星整页 HTML → :class:`WjxSurvey`。"""
    source = html or ""
    root = _parse_html(source)

    title_node = (
        _first_by_id(root, "htitle")
        or _first_by_class(root, "htitle")
        or _first_by_id(root, "divTitle")
        or next((n for n in _walk(root) if n.tag == "h1"), None)
        or next((n for n in _walk(root) if n.tag == "title"), None)
    )
    title = _text(title_node)
    if title.endswith("- 问卷星"):
        title = title[: -len("- 问卷星")].strip()

    desc_node = (
        _first_by_id(root, "divDesc")
        or _first_by_class(root, "surveydescription")
        or _first_by_class(root, "description")
    )
    description = _text(desc_node)

    blocks = _question_blocks(root)
    questions: list[WjxQuestion] = []
    max_page = 1
    for idx, (block, page) in enumerate(blocks, start=1):
        max_page = max(max_page, page)
        parsed = _parse_question_block(block, idx, page, base_url=url or "https://www.wjx.cn/")
        if parsed is not None:
            questions.append(parsed)

    blocked = ""
    if not questions:
        blocked = _detect_blocked(_text(root))

    return WjxSurvey(
        url=url,
        title=title,
        description=description,
        questions=questions,
        page_count=max_page,
        blocked_reason=blocked,
        source="http",
    )


#: 在 Playwright 实时页面里提取题目结构（覆盖动态渲染 / 移动端 SPA / PC 端）
EXTRACT_SURVEY_JS = r"""(() => {
  const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const titleEl = document.querySelector('#htitle, .htitle, #divTitle h1, #divTitle, h1') || document.querySelector('title');
  const descEl = document.querySelector('#divDesc, .surveydescription, .description');
  const blocks = Array.from(document.querySelectorAll('div.field[topic], div.div_question[topic], div.field[id^="div"], div.div_question[id^="div"]'));
  const seen = new Set();
  const out = [];

  for (const el of blocks) {
    const id = el.id || '';
    const topicAttr = el.getAttribute('topic') || (id.match(/^div(\d+)$/) || [])[1] || '';
    if (!topicAttr) continue;
    const key = id || ('div' + topicAttr);
    if (seen.has(key)) continue;
    seen.add(key);

    const rawType = String(el.getAttribute('type') || '').trim();
    const titleNode = el.querySelector('.field-label, .div_title_question, .div_title, .topichtml');
    let title = clean(titleNode ? titleNode.innerText : '');
    title = title.replace(/^\*?\s*\d+\s*[.、．]\s*/, '').replace(/^\*\s*/, '').replace(/\s*\*$/, '').trim();
    const req = el.getAttribute('req') === '1' || !!el.querySelector('.req');
    const normImg = (u) => {
      const s = String(u || '').trim();
      if (!s || s.startsWith('data:')) return '';
      if (s.startsWith('//')) return location.protocol + s;
      try { return new URL(s, location.href).href; } catch (e) { return s; }
    };
    const imgs = Array.from(el.querySelectorAll('img')).map(i => normImg(i.getAttribute('data-original') || i.getAttribute('data-src') || i.src)).filter(Boolean);
    const fs = el.closest('fieldset[id^="fieldset"], div.fieldset[id^="fieldset"]');
    const page = fs ? (parseInt((fs.id.match(/\d+/) || ['1'])[0], 10) || 1) : 1;
    const textAll = clean(el.innerText);

    let kind = 'unknown';
    let options = [];
    let matrix_rows = [];
    let blanks = [];
    let min_choices = parseInt(el.getAttribute('minvalue') || el.getAttribute('datamin') || '', 10);
    let max_choices = parseInt(el.getAttribute('maxvalue') || el.getAttribute('datamax') || '', 10);
    if (Number.isNaN(min_choices)) min_choices = null;
    if (Number.isNaN(max_choices)) max_choices = null;
    let min_value = null, max_value = null, step = null;
    let scale_min_label = '', scale_max_label = '';

    if (rawType === '13' || el.querySelector('input[type=file], .upload-box')) {
      kind = 'upload';
    } else if (el.querySelector('canvas, .sig-pad') || textAll.includes('手写签名')) {
      kind = 'signature';
    } else if (el.querySelector('.get_Local') || textAll.includes('获取当前位置') || textAll.includes('点击获取位置')) {
      kind = 'location';
    } else if (rawType === '12') {
      kind = 'weight';
    } else if (rawType === '11' || el.querySelector('.sort-list, ul.ui-listview')) {
      const lis = Array.from(el.querySelectorAll('.sort-list li, ul.ui-listview li, ul li'));
      options = lis.map((li, i) => ({ index: i + 1, label: clean(li.innerText), value: li.getAttribute('itemvalue') || li.getAttribute('value') || String(i + 1), has_other_input: false })).filter(o => o.label);
      if (options.length) kind = 'sort';
    } else if (el.querySelector('table')) {
      const tbl = el.querySelector('table');
      const trs = Array.from(tbl.querySelectorAll('tr'));
      const headerHasCtrl = trs[0] && !!trs[0].querySelector('input[type=radio], input[type=checkbox], a.rate-off');
      const dataTrs = headerHasCtrl ? trs : trs.slice(1);
      if (!headerHasCtrl && trs[0]) {
        options = Array.from(trs[0].querySelectorAll('th, td')).map(c => clean(c.innerText)).filter(Boolean).map((lbl, i) => ({ index: i + 1, label: lbl, value: String(i + 1), has_other_input: false }));
      }
      let multi = false;
      for (const tr of dataTrs) {
        const ctrls = Array.from(tr.querySelectorAll('input[type=radio], input[type=checkbox], a.rate-off'));
        if (!ctrls.length) continue;
        if (ctrls.some(c => c.type === 'checkbox')) multi = true;
        const firstCell = tr.querySelector('td, th');
        matrix_rows.push({ index: matrix_rows.length + 1, label: clean(firstCell ? firstCell.innerText : '') || ('第 ' + (matrix_rows.length + 1) + ' 行'), row_id: tr.getAttribute('rowindex') || tr.id || String(matrix_rows.length) });
        if (!options.length) {
          options = ctrls.map((c, i) => ({ index: i + 1, label: '选项 ' + (i + 1), value: c.getAttribute('value') || c.getAttribute('dval') || String(i + 1), has_other_input: false }));
        }
      }
      if (matrix_rows.length && options.length) kind = multi ? 'matrix_multi' : 'matrix_single';
    }

    if (kind === 'unknown') {
      const rng = el.querySelector('input[type=range]');
      if (rawType === '8' || rng || el.querySelector('.slider-container')) {
        kind = 'slider';
        min_value = parseFloat((rng && rng.min) || el.getAttribute('minvalue') || '0');
        max_value = parseFloat((rng && rng.max) || el.getAttribute('maxvalue') || '100');
        step = parseFloat((rng && rng.step) || '1') || 1;
      } else if (el.querySelector('select')) {
        const sel = el.querySelector('select');
        options = Array.from(sel.querySelectorAll('option'))
          .filter(o => o.value && o.value !== '-1' && o.value !== '-2' && !['请选择', '--请选择--'].includes(clean(o.innerText)))
          .map((o, i) => ({ index: i + 1, label: clean(o.innerText), value: o.value, has_other_input: false }));
        if (options.length) kind = 'select';
      } else if (rawType === '5' || el.querySelector('.scale-rating, .scale-div')) {
        const links = Array.from(el.querySelectorAll('.scale-rating a, .scale-div a, a.rate-off'));
        if (links.length) {
          options = links.map((a, i) => ({ index: i + 1, label: clean(a.innerText) || a.getAttribute('val') || String(i + 1), value: a.getAttribute('val') || a.getAttribute('dval') || String(i + 1), has_other_input: false }));
        } else {
          const rs = Array.from(el.querySelectorAll('input[type=radio]'));
          options = rs.map((r, i) => ({ index: i + 1, label: clean((r.parentElement && r.parentElement.innerText) || r.value || String(i + 1)), value: r.value || String(i + 1), has_other_input: false }));
        }
        const st = Array.from(el.querySelectorAll('.scale-title, .scaleTitle')).map(s => clean(s.innerText)).filter(Boolean);
        scale_min_label = st[0] || '';
        scale_max_label = st.length > 1 ? st[st.length - 1] : '';
        if (options.length) kind = 'scale';
      } else if (el.querySelector('.ui-checkbox, input[type=checkbox]')) {
        kind = 'multiple';
        const wraps = Array.from(el.querySelectorAll('.ui-checkbox'));
        if (wraps.length) {
          options = wraps.map((w, i) => {
            const inp = w.querySelector('input[type=checkbox]');
            const lbl = w.querySelector('.label, label');
            return { index: i + 1, label: clean(lbl ? lbl.innerText : w.innerText), value: (inp && inp.value) || String(i + 1), has_other_input: !!w.querySelector('input[type=text]') };
          }).filter(o => o.label);
        } else {
          const cbs = Array.from(el.querySelectorAll('input[type=checkbox]'));
          options = cbs.map((inp, i) => {
            const li = inp.closest('li') || inp.parentElement;
            const lbl = (inp.id && el.querySelector('label[for="' + inp.id + '"]')) || (li && li.querySelector('label'));
            return { index: i + 1, label: clean(lbl ? lbl.innerText : (li ? li.innerText : inp.value)), value: inp.value || String(i + 1), has_other_input: !!(li && li.querySelector('input[type=text]')) };
          }).filter(o => o.label);
        }
      } else if (el.querySelector('.ui-radio, input[type=radio]')) {
        kind = 'single';
        const wraps = Array.from(el.querySelectorAll('.ui-radio'));
        if (wraps.length) {
          options = wraps.map((w, i) => {
            const inp = w.querySelector('input[type=radio]');
            const lbl = w.querySelector('.label, label');
            return { index: i + 1, label: clean(lbl ? lbl.innerText : w.innerText), value: (inp && inp.value) || String(i + 1), has_other_input: !!w.querySelector('input[type=text]') };
          }).filter(o => o.label);
        } else {
          const rds = Array.from(el.querySelectorAll('input[type=radio]'));
          options = rds.map((inp, i) => {
            const li = inp.closest('li') || inp.parentElement;
            const lbl = (inp.id && el.querySelector('label[for="' + inp.id + '"]')) || (li && li.querySelector('label'));
            return { index: i + 1, label: clean(lbl ? lbl.innerText : (li ? li.innerText : inp.value)), value: inp.value || String(i + 1), has_other_input: !!(li && li.querySelector('input[type=text]')) };
          }).filter(o => o.label);
        }
      } else {
        const inputs = Array.from(el.querySelectorAll('textarea, input[type=text], input[type=number], input[type=tel], input[type=email], input:not([type])'));
        if (inputs.length > 1) {
          kind = 'multi_fill';
          blanks = inputs.map((inp, i) => {
            const tr = inp.closest('tr');
            const span = tr && (tr.querySelector('.itemTitleSpan, .rowtitlediv') || tr.querySelector('td, th'));
            const rowLbl = clean(span ? span.innerText : '').replace(/[：:]\s*$/, '');
            return rowLbl || clean(inp.placeholder || inp.title || inp.name || ('第 ' + (i + 1) + ' 空'));
          });
        } else if (inputs.length === 1) {
          kind = (inputs[0].tagName.toLowerCase() === 'textarea' || rawType === '2') ? 'textarea' : 'text';
        }
      }
    }

    out.push({
      qid: key,
      topic: parseInt(topicAttr, 10) || (out.length + 1),
      kind,
      title: title || ('第 ' + topicAttr + ' 题'),
      required: req,
      raw_type: rawType,
      options,
      matrix_rows,
      blanks,
      min_choices,
      max_choices,
      min_value,
      max_value,
      step,
      scale_min_label,
      scale_max_label,
      images: imgs,
      page,
    });
  }

  return {
    title: clean(titleEl ? titleEl.innerText : document.title).replace(/\s*-\s*问卷星$/, ''),
    description: clean(descEl ? descEl.innerText : ''),
    page_count: Math.max(1, ...out.map(q => q.page || 1)),
    body_text: clean(document.body ? document.body.innerText : '').slice(0, 600),
    questions: out,
  };
})()"""
