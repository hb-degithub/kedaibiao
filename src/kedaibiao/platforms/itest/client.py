"""iTEST 智能测评云平台（外研社 Unipus）客户端 —— 只读链路。

## 平台定位

iTEST 是**考试系统**，不是作业平台：教师围绕**班级**发布「班级测试」，学生凭
班级授权码加入后，考试出现在考试列表里。所以它的「作业」实际是**考试**。

## 本模块只做只读的三步

1. **SSO 登录**：复用 Unipus SSO 的 AES 表单加密（与 U校园 同一套 SSO）；
2. **考试列表**：`/utest/itest-mobile-api/student/exam/list`；
3. **换答题窗口令牌**：`/utest/itest/s/exam/judgeEntry` —— **不会开始考试**
   （调研已核验：调用前后 `ansBeginTime` 仍为空、`finish` 仍为 0）。

## 刻意不做的事

- **不进答题窗口、不取卷、不交卷**。取卷（`answer/load`）需要浏览器里的设备检测
  产生的两个不透明 cookie（`envTest*` / `iTMExam`），而且一旦进入答题页就开始
  计时；交卷是不可逆的写操作。这两件都不在本适配器范围内。
- 所以 ``capabilities.fetch_questions = False``、``submit = False``。

## 依据

`docs/research/itest.md`（已核验：登录链路、考试列表、judgeEntry 不发卷）。
"""

from __future__ import annotations

import json
import logging
import re
import urllib.parse
from dataclasses import dataclass
from typing import Any

from kedaibiao.net.http import HttpClient
from kedaibiao.platforms.unipus.crypto import encrypt_login_field

log = logging.getLogger(__name__)

#: iTEST 云平台基址（校内端是另一套，未接入）
BASE = "https://itestcloud.unipus.cn"
#: Unipus 统一登录
SSO = "https://sso.unipus.cn"

LOGIN_PATH = "/utest/itest/login"
EXAM_PAGE_PATH = "/utest/itest/s/exam"
EXAM_LIST_PATH = "/utest/itest-mobile-api/student/exam/list"
JUDGE_ENTRY_PATH = "/utest/itest/s/exam/judgeEntry"
ANSWER_WINDOW_PATH = "/itest-api/itest/s/answer/index"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

#: 登录后会出现的会话 cookie（用于判断「是否需要重新登录」）
SESSION_COOKIES = ("jwt", "iTSsiD")


class ItestError(RuntimeError):
    pass


class ItestAuthError(ItestError):
    pass


class CaptchaRequired(ItestAuthError):
    """SSO 要求验证码（code 1506）。

    这不是「密码错」，而是风控要求人机验证 —— 调用方可以退回浏览器求解，
    不要把这种情况报成凭据问题。
    """

    def __init__(self, login_url: str = "") -> None:
        super().__init__(
            "SSO 要求图片/滑块验证码（code 1506）。需要走浏览器求解后重试。"
        )
        self.login_url = login_url


@dataclass(slots=True)
class ExamEntry:
    """考试列表里的一条（覆盖待完成与历史已完成）。"""

    exam_id: str
    title: str = ""
    code: str = ""
    start_at: str = ""
    end_at: str = ""
    duration: str = ""
    #: 是否已完成（平台的 finish=1/2 且不可再进入）
    finished: bool = False
    #: 作答开始时间
    started_at: str = ""
    #: 交卷时间（平台给的 ms 时间戳或格式化串）
    submitted_at: str = ""
    #: 成绩数值与可读文案（来自 canViewKaojuanJudgeBean.scoreText 或顶层 score）
    score: float | None = None
    score_text: str = ""
    #: 无成绩时的原因说明（如「暂未公布成绩」）
    score_note: str = ""
    #: 平台展示的状态文案（如「进行中」「已交卷」「已结束」）
    status_text: str = ""
    #: 是否来自 history=True 历史列表
    history: bool = False
    #: 成绩报告页面链接（如有）
    report_url: str = ""
    raw: dict[str, Any] | None = None

    def to_assignment_fields(self) -> dict[str, str]:
        return {
            "exam_id": self.exam_id,
            "title": self.title,
            "code": self.code,
            "start_at": self.start_at,
            "end_at": self.end_at,
            "duration": self.duration,
            "score": self.score_text,
            "submitted_at": self.submitted_at,
        }


def _format_ms(value: Any) -> str:
    """把平台的毫秒时间戳转成 ``YYYY-MM-DD HH:MM``。

    平台很多时间字段是 13 位毫秒数（例如 ``1792354500000``）。
    直接展示原始数字对用户毫无意义 —— 实测控制台就显示成了
    「开始 1792354500000」，所以在解析层统一转掉。
    """
    if value in (None, ""):
        return ""
    text = str(value).strip()
    if text.isdigit() and len(text) >= 12:
        try:
            from datetime import datetime

            return datetime.fromtimestamp(int(text) / 1000).strftime("%Y-%m-%d %H:%M")
        except (ValueError, OSError, OverflowError):
            return ""
    return text


def _pick(raw: dict[str, Any], *names: str) -> str:
    """从平台字段里挑第一个非空值（字段名在不同版本之间有差异）。"""
    for name in names:
        value = raw.get(name)
        if value not in (None, ""):
            return str(value)
    return ""


def _exam_is_finished(item: dict[str, Any]) -> bool:
    """判定一场考试是否真正不可再交。

    实测发现（如 1103061215）：学生进入考场尚未交卷时，平台列表可能同时返回
    ``finish=1`` 与 ``canKaoshiJudgeBean.stuCanEnterKaoshi=True``（状态「进行中」/
    按钮「继续考试」、``ansSubmitTime=None``）。凡平台明确允许继续进考场，就不算已完成。
    """
    judge = item.get("canKaoshiJudgeBean")
    if isinstance(judge, dict) and judge.get("stuCanEnterKaoshi") is True:
        return False
    return str(item.get("finish") or "0") not in ("0", "", "None", "False", "false")


_HREF_RE = re.compile(r'href\s*=\s*["\']([^"\']+)["\']', re.I)


def _parse_exam_score(item: dict[str, Any], *, finished: bool) -> tuple[float | None, str, str]:
    """从考试列表项里提取成绩。

    实测（2026-12-19）：历史考试的分数不在顶层 ``score``（常为 ``null``），
    而在 ``canViewKaojuanJudgeBean.scoreText``（如 ``"82"`` / ``"107.11"`` / ``"0"``）。
    未公布成绩的已交卷场次该字段为空且 ``viewScore=False``，此时返回原因提示。
    """
    view = item.get("canViewKaojuanJudgeBean")
    view = view if isinstance(view, dict) else {}
    raw_score = view.get("scoreText")
    if raw_score in (None, ""):
        raw_score = item.get("score")
    if raw_score not in (None, ""):
        text = str(raw_score).strip()
        if text:
            try:
                num = float(text)
                return num, f"{num:g} 分", ""
            except ValueError:
                return None, text, ""
    if finished:
        if item.get("viewScore") is False or view.get("stuCanViewScore") is False:
            return None, "", "暂未公布成绩"
        reason = str(view.get("scoreReason") or "").strip()
        if reason and reason != "成功交卷":
            return None, "", reason
    return None, "", ""


def _parse_report_url(item: dict[str, Any]) -> str:
    view = item.get("canViewKaojuanJudgeBean")
    if not isinstance(view, dict):
        return ""
    html = str(view.get("kaojuanReason") or "")
    match = _HREF_RE.search(html)
    if not match:
        return ""
    href = match.group(1).strip()
    if not href:
        return ""
    if href.startswith("http://") or href.startswith("https://"):
        return href
    return urllib.parse.urljoin(BASE + "/", href)


def parse_exam_list(payload: Any, *, history: bool = False) -> list[ExamEntry]:
    """解析考试列表响应。

    平台结构是 ``{"code":0|1,"rs":{"data":[...]}}``；字段名按调研与实测记录取，
    取不到就留空 —— **不猜同义字段之外的语义**。
    """
    if not isinstance(payload, dict):
        raise ItestError("考试列表响应不是对象")
    rs = payload.get("rs")
    rows = None
    if isinstance(rs, dict):
        rows = rs.get("data")
    elif isinstance(rs, list):
        rows = rs
    if rows is None:
        rows = payload.get("data")
    if not isinstance(rows, list):
        raise ItestError("考试列表响应里没有 data 数组")

    out: list[ExamEntry] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        exam_id = _pick(item, "ksdId", "examId", "id")
        if not exam_id:
            continue
        # 时长在平台上是分钟数（ksLimit=999 表示 999 分钟）
        minutes = _pick(item, "limitTime", "examTime", "ksLimit")
        finished = _exam_is_finished(item)
        score, score_text, score_note = _parse_exam_score(item, finished=finished)
        judge = item.get("canKaoshiJudgeBean")
        status_text = (
            str(judge.get("kaoshiStatusInfo") or "").strip()
            if isinstance(judge, dict)
            else ""
        )
        out.append(
            ExamEntry(
                exam_id=exam_id,
                title=_pick(item, "examName", "name", "title", "ksName"),
                code=_pick(item, "examCode", "code"),
                start_at=_format_ms(_pick(item, "restrictBeginTimeStr", "restrictBeginTime",
                                          "beginTimeStr", "beginTime", "startTime", "beginDate")),
                end_at=_format_ms(_pick(item, "restrictEndTimeStr", "restrictEndTime",
                                        "endTimeStr", "endTime", "stopTime", "endDate")),
                duration=f"{minutes} 分钟" if minutes.isdigit() else minutes,
                finished=finished,
                started_at=_format_ms(_pick(item, "ansBeginTimeStr", "ansBeginTime")),
                submitted_at=_format_ms(_pick(item, "ansSubmitTimeStr", "ansSubmitTime")),
                score=score,
                score_text=score_text,
                score_note=score_note,
                status_text=status_text,
                history=bool(history),
                report_url=_parse_report_url(item),
                raw=item,
            )
        )
    return out


class ItestClient:
    """只读客户端。会话靠 cookie（``jwt`` / ``iTSsiD``），可跨进程复用。"""

    def __init__(self, http: HttpClient, *, logger: logging.Logger | None = None) -> None:
        self.http = http
        self.log = logger or log
        self._user_id = ""

    # -- 会话 -------------------------------------------------------------

    def _headers(self, *, json_body: bool = False, referer: str = "") -> dict[str, str]:
        headers = {
            "User-Agent": USER_AGENT,
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Accept": "application/json, text/plain, */*",
        }
        if json_body:
            headers["Content-Type"] = "application/json; charset=UTF-8"
        if referer:
            headers["Referer"] = referer
        return headers

    def session_cookie_names(self) -> list[str]:
        jar = getattr(getattr(self.http, "transport", None), "cookies", None)
        if jar is None:
            return []
        return [c.name for c in jar]

    async def is_logged_in(self) -> bool:
        """有会话 cookie 就认为登录态还在（真正的失效会由具体接口报错暴露）。"""
        names = set(self.session_cookie_names())
        return any(name in names for name in SESSION_COOKIES)

    async def login(self, username: str, password: str) -> bool:
        """Unipus SSO 登录 → 拿 serviceTicket → 换 iTEST 会话 cookie。

        两步都必须是**同一个 cookie 会话**（登录页会先种下跳转所需的 cookie）。
        """
        if not username or not password:
            raise ItestAuthError(
                "iTEST 登录需要账号密码（该平台没有别的登录方式）。"
                "请在控制台「账号」页点「重新登录」并输入密码。"
            )

        # 1) 打开登录入口，从跳转里取 service
        resp = await self.http.get(
            f"{BASE}{LOGIN_PATH}", headers=self._headers(referer=f"{BASE}/")
        )
        service = _extract_service(resp.url or "")
        if not service:
            # 没有跳 SSO，说明**已经是登录态**（旧 cookie 还有效）——
            # 这不是错误，直接当成登录成功返回。
            if await self.is_logged_in():
                self.log.info("登录入口直接进了业务页 —— 会话仍然有效，跳过登录")
                return True
            raise ItestAuthError(
                f"登录页没有跳转到 SSO（拿到的是 {resp.url!r}）—— "
                "平台改版或网络异常，无法继续。"
            )

        # 2) SSO 表单登录（用户名/密码各自 AES 加密）
        payload = {
            "service": service,
            "username": encrypt_login_field(username),
            "password": encrypt_login_field(password),
        }
        body = json.dumps(payload).encode("utf-8")
        sso_resp = await self.http.request(
            "POST",
            f"{SSO}/sso/0.1/sso/cip/login",
            headers=self._headers(json_body=True, referer=resp.url or ""),
            body=body,
        )
        data = sso_resp.json() if sso_resp.body else {}
        rs = data.get("rs") or {}
        ticket = rs.get("serviceTicket") if isinstance(rs, dict) else None
        if str(data.get("code")) == "1506":
            # 风控要验证码：交回上层用浏览器求解，不当作凭据错误
            raise CaptchaRequired(resp.url or "")
        if str(data.get("code")) != "0" or not ticket:
            raise ItestAuthError(
                f"SSO 登录失败：code={data.get('code')} msg={data.get('msg')!r}"
            )

        # 3) 带 ticket 回登录页 → 种下 iTEST 会话
        query = urllib.parse.urlencode({"ticket": ticket})
        await self.http.get(
            f"{BASE}{LOGIN_PATH}?{query}", headers=self._headers(referer=resp.url or "")
        )
        await self.http.get(
            f"{BASE}{EXAM_PAGE_PATH}", headers=self._headers(referer=f"{BASE}/")
        )
        return await self.is_logged_in()

    # -- 只读接口 ---------------------------------------------------------

    async def _fetch_exam_list_page(
        self, *, history: bool, page: int, page_size: int
    ) -> tuple[list[ExamEntry], int]:
        body: dict[str, Any] = {
            "history": bool(history),
            "curPage": int(page),
            "pageSize": int(page_size),
        }
        resp = await self.http.post_json(
            f"{BASE}{EXAM_LIST_PATH}",
            body,
            headers=self._headers(json_body=True, referer=f"{BASE}{EXAM_PAGE_PATH}"),
        )
        if not resp.ok:
            raise ItestError(f"考试列表 HTTP {resp.status}")
        try:
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise ItestError(f"考试列表返回的不是 JSON（可能登录态失效）：{exc}") from exc
        if str(payload.get("code")) not in ("1", "0") and payload.get("rs") is None:
            raise ItestAuthError(
                f"考试列表被拒：code={payload.get('code')} msg={payload.get('msg')!r}"
            )
        entries = parse_exam_list(payload, history=history)
        rs = payload.get("rs")
        total_page = 1
        if isinstance(rs, dict):
            raw_tp = rs.get("totalPage")
            try:
                if raw_tp is not None:
                    total_page = max(1, int(raw_tp))
            except (TypeError, ValueError):
                total_page = 1
        return entries, total_page

    async def _fetch_exam_tab(
        self, *, history: bool, page_size: int = 50, max_pages: int = 10
    ) -> list[ExamEntry]:
        out: list[ExamEntry] = []
        seen: set[str] = set()
        for page in range(1, max(1, max_pages) + 1):
            entries, total_page = await self._fetch_exam_list_page(
                history=history, page=page, page_size=page_size
            )
            added = 0
            for item in entries:
                if item.exam_id not in seen:
                    seen.add(item.exam_id)
                    out.append(item)
                    added += 1
            if page >= total_page or not entries or added == 0:
                break
        return out

    async def list_exams(
        self,
        *,
        history: bool | None = False,
        page_size: int = 50,
        max_pages: int = 10,
    ) -> list[ExamEntry]:
        """读取考试列表。

        - ``history=False``（默认）：待完成 / 进行中考试；
        - ``history=True``：已完成 / 已结束历史考试（含成绩与交卷时间）；
        - ``history=None``：合并待完成与历史考试（按 ``exam_id`` 去重，待完成优先）。
        """
        if history is not None:
            return await self._fetch_exam_tab(
                history=bool(history), page_size=page_size, max_pages=max_pages
            )
        pending = await self._fetch_exam_tab(
            history=False, page_size=page_size, max_pages=max_pages
        )
        done = await self._fetch_exam_tab(
            history=True, page_size=page_size, max_pages=max_pages
        )
        merged: list[ExamEntry] = []
        by_id: dict[str, int] = {}
        for item in pending:
            by_id[item.exam_id] = len(merged)
            merged.append(item)
        for item in done:
            idx = by_id.get(item.exam_id)
            if idx is None:
                by_id[item.exam_id] = len(merged)
                merged.append(item)
            else:
                # 同一考试若同时出现在两页，以信息更全（带成绩/已交卷）的一条为准
                cur = merged[idx]
                if (item.score_text and not cur.score_text) or (
                    item.finished and not cur.finished
                ):
                    merged[idx] = item
        return merged

    async def list_history_exams(
        self, *, page_size: int = 50, max_pages: int = 10
    ) -> list[ExamEntry]:
        """读取历史已完成/已结束考试列表（含成绩与交卷时间）。"""
        return await self.list_exams(
            history=True, page_size=page_size, max_pages=max_pages
        )

    async def judge_entry(self, exam_id: str, exam_code: str = "") -> str:
        """换答题窗口 URL。**只签发令牌，不会开始考试**（调研已核验）。"""
        body = urllib.parse.urlencode(
            {"examId": exam_id, "examCode": exam_code}
        ).encode("utf-8")
        resp = await self.http.request(
            "POST",
            f"{BASE}{JUDGE_ENTRY_PATH}",
            headers={
                **self._headers(referer=f"{BASE}{EXAM_PAGE_PATH}"),
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            },
            body=body,
        )
        if not resp.ok:
            raise ItestError(f"judgeEntry HTTP {resp.status}")
        data = resp.json()
        if data.get("code") != 1:
            raise ItestError(
                f"judgeEntry 失败：code={data.get('code')} msg={data.get('msg')!r}"
            )
        answer_url = (data.get("data") or {}).get("url")
        if not answer_url:
            raise ItestError("judgeEntry 没返回答题窗口 URL")
        return answer_url

    @staticmethod
    def window_url(answer_url: str) -> str:
        """弹窗实际 URL：必须补 ``returnUrl``，否则平台报「没有权限」。"""
        return answer_url + "&returnUrl=" + urllib.parse.quote(
            f"{BASE}{EXAM_PAGE_PATH}", safe=""
        )


def _extract_service(url: str) -> str:
    from urllib.parse import parse_qs

    query = urllib.parse.urlparse(url).query
    values = parse_qs(query).get("service")
    return values[0] if values else ""
