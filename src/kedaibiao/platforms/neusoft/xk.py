"""东软选课系统（``xk.neusoft.edu.cn/xsxk``）协议客户端与后台选课任务引擎。

参考 ``DNUI-Course-Grabber v1.2.0`` 的协议与安全设计，纯 Python 标准库实现：

1. **合规登录（绝不绕过验证码）**：``/xsxk/auth/captcha`` 拉取官方图形验证码交由用户
   在控制台可见界面亲自填写；密码使用纯 Python AES-128-ECB + PKCS#7 加密；
2. **动态轮次与课程菜单**：支持普通轮次（``electiveBatchList``）与实验课轮次
   （``expElectiveBatchList``），从 ``grablessons`` 页面动态识别 ``FAWKC`` / ``TJKC`` /
   ``XGKC`` 等课程分类；
3. **精准余量与过滤**：支持按官方协议携带 ``SFYM="0"`` 持续查询未满课程，自动展开
   ``tcList`` 教学班并计算余量、冲突与已选状态；
4. **三种后台任务模式**：
   - ``targeted``：多选目标教学班定时/循环抢课，支持暂停、恢复、停止与保活；
   - ``any_available``：任意未满课程模式（持续查 ``SFYM="0"``，可选关键词过滤，
     按顺序尝试并在第一门选课成功后立即停止）；
   - ``swap``：安全 A→B 有位换课（先确认 B 有空位且无冲突后再退 A；退 A 阶段
     若遇到结果不确定的响应，绝不重放危险写请求）。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from kedaibiao.net.http import HttpClient, ResponseNotJson, TransportError
from kedaibiao.platforms.unipus.crypto import aes128_encrypt_block, pkcs7_pad

log = logging.getLogger(__name__)

DEFAULT_XK_HOST = "https://xk.neusoft.edu.cn"
DEFAULT_XK_AES_KEY = "MWMqg2tPcDkxcm11"

XK_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Origin": DEFAULT_XK_HOST,
    "Referer": f"{DEFAULT_XK_HOST}/xsxk/profile/index.html",
}


class NeusoftXkError(Exception):
    """选课系统协议或接口错误。"""


class NeusoftXkSessionExpired(NeusoftXkError):
    """选课登录会话已失效（接口返回了登录页或 401）。"""


class NeusoftXkVpnRequired(NeusoftXkError):
    """需要校园网或学校 VPN 才能访问选课系统。"""


# --------------------------------------------------------------------------
# 纯 Python AES-128-ECB + PKCS#7 密码加密（零第三方依赖）
# --------------------------------------------------------------------------


def aes128_ecb_pkcs7_b64(plaintext: str, key: str = DEFAULT_XK_AES_KEY) -> str:
    """与 ``DNUI-Course-Grabber`` / 选课前端一致的 AES-128-ECB + PKCS#7 + Base64。"""
    key_bytes = key.encode("utf-8")
    if len(key_bytes) != 16:
        raise NeusoftXkError(f"选课 AES 密钥长度异常：{len(key_bytes)}，预期 16")
    padded = pkcs7_pad(plaintext.encode("utf-8"))
    out = bytearray()
    for off in range(0, len(padded), 16):
        out.extend(aes128_encrypt_block(key_bytes, padded[off : off + 16]))
    return base64.b64encode(bytes(out)).decode("ascii")


# --------------------------------------------------------------------------
# 响应解析与课程模型标准化
# --------------------------------------------------------------------------


def _looks_like_login_page(text: str, url: str) -> bool:
    low = (text or "").lower()
    path = urllib.parse.urlparse(url).path
    return (
        path == "/xsxk/profile/index.html"
        or "loginvue" in low
        or "loginform" in low
        or ('type="password"' in low and "登录" in text)
    )


def parse_xk_json(text: str, *, stage: str, status: int, url: str) -> dict[str, Any]:
    """安全解析选课接口 JSON，识别 VPN / 会话过期 / 频率限制，避免泄漏原始 HTML。"""
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except (TypeError, ValueError):
        pass

    low = (text or "").lower()
    if "vpn.neuedu.com" in low:
        raise NeusoftXkVpnRequired("需要连接校园网或学校 VPN 后再访问选课系统")
    if status == 401 or _looks_like_login_page(text, url):
        raise NeusoftXkSessionExpired("选课登录会话已失效，请重新输入验证码登录")
    if any(k in text for k in ("请求过于频繁", "操作频繁", "访问频繁", "安全校验", "访问被拒绝")):
        raise NeusoftXkError(f"{stage}触发频率限制或安全校验，请暂停请求并调大间隔后再试")
    if status == 403:
        raise NeusoftXkError(f"{stage}返回 HTTP 403（可能触发限流或无权访问）")
    raise NeusoftXkError(f"{stage}返回非 JSON 响应（HTTP {status}），请检查选课开放状态或重新登录")


def build_course_list_payload(
    teaching_class_type: str,
    *,
    page: int = 1,
    page_size: int = 20,
    campus: str = "1",
    only_available: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "teachingClassType": teaching_class_type,
        "pageNumber": page,
        "pageSize": page_size,
        "orderBy": "",
        "campus": campus or "1",
    }
    if only_available:
        # 官方抓包参数：SFYM="0" 表示只查未满课程
        payload["SFYM"] = "0"
    return payload


def _text(raw: dict[str, Any], key: str) -> str:
    v = raw.get(key)
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v).strip()


def _int_or_none(raw: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for k in keys:
        val = _text(raw, k)
        if val:
            try:
                return int(float(val))
            except ValueError:
                continue
    return None


def expand_and_normalize_course(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """展开 ``tcList`` 并整理为前端与任务引擎统一使用的教学班结构。"""
    tc_list = raw.get("tcList")
    merged_rows: list[dict[str, Any]] = []
    if isinstance(tc_list, list) and tc_list:
        base = {k: v for k, v in raw.items() if k != "tcList"}
        for cls in tc_list:
            if isinstance(cls, dict):
                merged = {**base, **cls}
                merged_rows.append(merged)
    else:
        merged_rows.append(raw)

    return [_normalize_single_class(r) for r in merged_rows]


def _format_sksj_time(raw: dict[str, Any]) -> str:
    sksj = raw.get("SKSJ")
    if not isinstance(sksj, list) or not sksj:
        return (
            _text(raw, "teachingPlace")
            or _text(raw, "teachingPlaceHide")
            or _text(raw, "YPSJDD")
        )
    day_map = {"1": "周一", "2": "周二", "3": "周三", "4": "周四", "5": "周五", "6": "周六", "7": "周日"}
    parts: list[str] = []
    for item in sksj:
        if not isinstance(item, dict):
            continue
        weeks = _text(item, "SKZCMC")
        day = day_map.get(_text(item, "SKXQ"), "")
        ks = _text(item, "KSJC")
        js = _text(item, "JSJC")
        sec = f"第{ks}-{js}节" if ks and js and ks != js else (f"第{ks}节" if ks else "")
        line = " ".join(p for p in (weeks, day, sec) if p)
        if line:
            parts.append(line)
    return "；".join(parts)


def _format_sksj_location(raw: dict[str, Any]) -> str:
    sksj = raw.get("SKSJ")
    if isinstance(sksj, list) and sksj:
        locs: list[str] = []
        for item in sksj:
            if isinstance(item, dict):
                loc = _text(item, "YPSJDD")
                if loc and loc not in locs:
                    locs.append(loc)
        if locs:
            return "；".join(locs)
    return (
        _text(raw, "YPSJDD")
        or _text(raw, "teachingPlace")
        or _text(raw, "teachingPlaceHide")
        or _text(raw, "XQMC")
    )


def _split_schedule_segments(text: str) -> list[str]:
    """拆分多段上课时间地点串，兼容 ``教学楼A7-209, 1-8周[讲授]/星期五/...`` 与 ``1-5周,7-13周/...``。"""
    segments: list[str] = []
    for major in re.split(r"[；;，\n]", text or ""):
        major = major.strip()
        if not major:
            continue
        parts = [p.strip() for p in major.split(",") if p.strip()]
        buf = ""
        for p in parts:
            if not buf:
                buf = p
            elif ("节" in buf or "星期" in buf) and ("星期" in p or "周" in p):
                segments.append(buf)
                buf = p
            else:
                buf = f"{buf},{p}"
        if buf:
            segments.append(buf)
    return segments


def _extract_sksj_slots(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """提取结构化上课节次列表，供前端直接渲染「已选课程专属周课表」。"""
    slots: list[dict[str, Any]] = []
    sksj = raw.get("SKSJ")
    if isinstance(sksj, list) and sksj:
        for item in sksj:
            if not isinstance(item, dict):
                continue
            try:
                day = int(str(_text(item, "SKXQ") or "0"))
            except ValueError:
                day = 0
            try:
                ks = int(str(_text(item, "KSJC") or "0"))
            except ValueError:
                ks = 0
            try:
                js = int(str(_text(item, "JSJC") or str(ks)))
            except ValueError:
                js = ks
            if day in range(1, 8) and ks > 0:
                slots.append(
                    {
                        "day": day,
                        "start_sec": ks,
                        "end_sec": max(ks, js),
                        "weeks": _text(item, "SKZCMC"),
                        "location": _text(item, "YPSJDD"),
                    }
                )
        if slots:
            return slots

    # 兜底：部分接口（如 /elective/select）返回文本串 teachingPlace / YPSJDD
    fallback = (
        _text(raw, "teachingPlace")
        or _text(raw, "teachingPlaceHide")
        or _text(raw, "YPSJDD")
    )
    if fallback:
        day_words = {
            "星期一": 1, "周一": 1,
            "星期二": 2, "周二": 2,
            "星期三": 3, "周三": 3,
            "星期四": 4, "周四": 4,
            "星期五": 5, "周五": 5,
            "星期六": 6, "周六": 6,
            "星期日": 7, "星期天": 7, "周日": 7, "周天": 7,
        }
        for piece in _split_schedule_segments(fallback):
            day = 0
            for word, num in day_words.items():
                if word in piece:
                    day = num
                    break
            m_sec = re.search(r"第?\s*(\d+)\s*节?\s*[-~到至]\s*第?\s*(\d+)\s*节", piece) or re.search(r"第\s*(\d+)\s*节", piece)
            if day and m_sec:
                ks = int(m_sec.group(1))
                js = int(m_sec.group(2)) if m_sec.lastindex and m_sec.lastindex >= 2 else ks
                slash_parts = [s.strip() for s in piece.split("/") if s.strip()]
                weeks_text = ""
                if slash_parts and "周" in slash_parts[0]:
                    weeks_text = re.sub(r"\[[^\]]*\]", "", slash_parts[0]).strip()
                else:
                    m_wk = re.search(r"[\d,\-]+周(?:\([单双]\))?", piece)
                    weeks_text = m_wk.group(0) if m_wk else ""
                room = slash_parts[-1] if len(slash_parts) >= 4 else piece
                slots.append(
                    {
                        "day": day,
                        "start_sec": ks,
                        "end_sec": max(ks, js),
                        "weeks": weeks_text,
                        "location": room,
                    }
                )
    return slots


def _normalize_single_class(raw: dict[str, Any]) -> dict[str, Any]:
    clazz_id = _text(raw, "JXBID") or _text(raw, "clazzId") or _text(raw, "teachingClassId")
    secret_val = _text(raw, "secretVal") or _text(raw, "secret") or _text(raw, "SECRETVAL")
    capacity = _int_or_none(raw, ("KRL", "classCapacity"))
    selected = _int_or_none(raw, ("YXRS", "numberOfSelected"))
    if capacity is None or selected is None:
        for ratio_key in ("QXKCKRL", "YXRSKRL"):
            ratio = _text(raw, ratio_key)
            if "/" in ratio:
                left, right = ratio.split("/", 1)
                try:
                    selected = int(left.strip())
                    capacity = int(right.strip())
                    break
                except ValueError:
                    pass
    remaining: int | None = None
    has_seat: bool | None = None
    if capacity is not None and selected is not None:
        remaining = max(0, capacity - selected)
        has_seat = selected < capacity

    conflict_desc = _text(raw, "conflictDesc")
    conflict = _text(raw, "SFCT") == "1" or ("冲突" in conflict_desc)
    enrolled = bool(raw.get("_enrolled")) or _text(raw, "SFYX") == "1"
    selectable = _text(raw, "SFKT") == "1" and not conflict
    teacher = _text(raw, "SKJS")
    title_suffix = _text(raw, "SKJSZC")
    if teacher and title_suffix and title_suffix not in teacher:
        teacher_display = f"{teacher} ({title_suffix})"
    else:
        teacher_display = teacher or "—"

    return {
        "clazz_id": clazz_id,
        "secret_val": secret_val,
        "course_no": _text(raw, "KCH"),
        "course_name": _text(raw, "KCM"),
        "class_no": _text(raw, "KXH"),
        "teacher": teacher_display,
        "department": _text(raw, "KKDW"),
        "credit": _text(raw, "XF"),
        "category": _text(raw, "KCLB") or _text(raw, "KCXZ"),
        "class_time": _format_sksj_time(raw),
        "location": _format_sksj_location(raw),
        "slots": _extract_sksj_slots(raw),
        "capacity": capacity,
        "selected": selected,
        "remaining": remaining,
        "has_seat": has_seat,
        "conflict": conflict,
        "conflict_desc": conflict_desc,
        "enrolled": enrolled,
        "selectable": selectable,
        "can_select_reason": _text(raw, "BKXYY") or conflict_desc,
    }


# --------------------------------------------------------------------------
# 选课系统 HTTP 客户端
# --------------------------------------------------------------------------


class NeusoftXkClient:
    """``https://xk.neusoft.edu.cn/xsxk`` 异步协议客户端。"""

    def __init__(
        self,
        http: HttpClient,
        *,
        host: str = DEFAULT_XK_HOST,
        token: str = "",
    ) -> None:
        self._http = http
        self.host = host.rstrip("/")
        self.api = f"{self.host}/xsxk"
        self.token = token

    def _headers(
        self,
        *,
        batch_id: str = "",
        content_type: str = "",
        referer: str = "",
    ) -> dict[str, str]:
        h = {
            **XK_HEADERS,
            "Origin": self.host,
            "Referer": referer or f"{self.api}/profile/index.html",
        }
        if self.token:
            h["Authorization"] = self.token
            h["Cookie"] = f"Authorization={self.token}"
        if batch_id:
            h["batchId"] = batch_id
        if content_type:
            h["Content-Type"] = content_type
        return h

    async def fetch_captcha(self) -> dict[str, Any]:
        """拉取官方图形验证码，返回给前端由用户人工识别输入。"""
        resp = await self._http.request(
            "POST", f"{self.api}/auth/captcha", headers=self._headers(), timeout=15.0
        )
        body = parse_xk_json(resp.text(), stage="验证码接口", status=resp.status, url=resp.url)
        if int(body.get("code") or 0) != 200:
            raise NeusoftXkError(f"获取验证码失败：{body.get('msg') or body.get('code')}")
        data = body.get("data") or {}
        img = str(data.get("captcha") or "")
        uid = str(data.get("uuid") or "")
        if not img or not uid:
            raise NeusoftXkError("验证码接口返回不完整")
        return {"uuid": uid, "captcha_image": img}

    async def login(
        self,
        username: str,
        password: str,
        captcha: str,
        captcha_uuid: str,
    ) -> dict[str, Any]:
        user = (username or "").strip()
        pwd = password or ""
        ans = (captcha or "").strip()
        uid = (captcha_uuid or "").strip()
        if not user or not pwd:
            raise NeusoftXkError("学号和密码不能为空")
        if not ans or not uid:
            raise NeusoftXkError("请填写图形验证码")

        # 动态读取页面 aesKey
        aes_key = DEFAULT_XK_AES_KEY
        try:
            r_prof = await self._http.request(
                "GET", f"{self.api}/profile/index.html", headers=self._headers(), timeout=15.0
            )
            m = re.search(r'loginVue\.loginForm\.aesKey\s*=\s*"([^"]+)"', r_prof.text())
            if m and len(m.group(1)) == 16:
                aes_key = m.group(1)
        except Exception:  # noqa: BLE001
            pass

        enc_pwd = aes128_ecb_pkcs7_b64(pwd, aes_key)
        form = urllib.parse.urlencode(
            {
                "loginname": user,
                "password": enc_pwd,
                "captcha": ans,
                "uuid": uid,
            }
        ).encode("utf-8")
        resp = await self._http.request(
            "POST",
            f"{self.api}/auth/login",
            headers=self._headers(content_type="application/x-www-form-urlencoded"),
            body=form,
            timeout=15.0,
        )
        body = parse_xk_json(resp.text(), stage="登录接口", status=resp.status, url=resp.url)
        if int(body.get("code") or 0) != 200:
            raise NeusoftXkError(str(body.get("msg") or "选课系统登录失败"))
        data = body.get("data") or {}
        token = str(data.get("token") or "").strip()
        if not token:
            raise NeusoftXkError("登录成功但未返回 token")
        self.token = token
        student = data.get("student") or {}
        batches: list[dict[str, Any]] = []
        for field_name, group_label in (
            ("electiveBatchList", "普通轮次"),
            ("expElectiveBatchList", "实验课轮次"),
        ):
            for item in student.get(field_name) or []:
                if not isinstance(item, dict):
                    continue
                batches.append(
                    {
                        "code": str(item.get("code") or ""),
                        "name": str(item.get("name") or item.get("code") or ""),
                        "term": str(item.get("schoolTermName") or ""),
                        "begin_time": str(item.get("beginTime") or ""),
                        "end_time": str(item.get("endTime") or ""),
                        "can_select": str(item.get("canSelect") or ""),
                        "no_select_reason": str(item.get("noSelectReason") or ""),
                        "group": group_label,
                    }
                )
        return {
            "token": token,
            "username": user,
            "student_name": str(student.get("XM") or student.get("name") or user),
            "campus": str(student.get("campus") or "1"),
            "batches": batches,
        }

    async def bind_batch(self, batch_id: str) -> str:
        form = urllib.parse.urlencode({"batchId": batch_id}).encode("utf-8")
        resp = await self._http.request(
            "POST",
            f"{self.api}/elective/user",
            headers=self._headers(content_type="application/x-www-form-urlencoded"),
            body=form,
            timeout=15.0,
        )
        body = parse_xk_json(resp.text(), stage="进入轮次接口", status=resp.status, url=resp.url)
        if int(body.get("code") or 0) != 200:
            raise NeusoftXkError(f"进入轮次失败：{body.get('msg') or body.get('code')}")
        return str(((body.get("data") or {}).get("student") or {}).get("campus") or "1")

    async def discover_menus(self, batch_id: str) -> list[dict[str, str]]:
        """从 ``grablessons`` 页面动态识别该轮次的课程菜单（``FAWKC``/``TJKC``/``XGKC`` 等）。"""
        headers = self._headers(batch_id=batch_id)
        if self.token:
            headers["Cookie"] = f"Authorization={self.token}"
        resp = await self._http.request(
            "GET",
            f"{self.api}/elective/grablessons?batchId={urllib.parse.quote(batch_id)}",
            headers=headers,
            timeout=15.0,
        )
        html = resp.text()
        if _looks_like_login_page(html, resp.url):
            raise NeusoftXkSessionExpired("选课登录会话已失效，请重新登录")
        m = re.search(r"grablessonsVue\.menuData\.menuList\s*=\s*(\[.*?\])\s*;", html, re.S)
        if not m:
            raise NeusoftXkError("未能从选课页面识别课程分类菜单（轮次可能未开放或已结束）")
        try:
            raw_menus = json.loads(m.group(1))
        except json.JSONDecodeError as exc:
            raise NeusoftXkError(f"课程分类菜单解析失败: {exc}") from exc
        menus: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in raw_menus:
            if not isinstance(item, dict):
                continue
            tct = str(item.get("teachingClassType") or "").strip()
            if not tct or tct in seen or tct in ("ALLKC",):
                continue
            seen.add(tct)
            name = str(item.get("menuName") or item.get("name") or tct).strip()
            menus.append({"type": tct, "name": name})
        if not menus:
            raise NeusoftXkError("该轮次没有可抓取的课程分类菜单")
        return menus

    async def fetch_courses(
        self,
        batch_id: str,
        teaching_class_type: str,
        *,
        campus: str = "1",
        only_available: bool = False,
        page_size: int = 20,
        interval_ms: int = 1600,
        max_pages: int = 40,
        retry_403: int = 4,
    ) -> list[dict[str, Any]]:
        """分页抓取课程并展开教学班，支持 ``SFYM="0"`` 查询未满课程。"""
        rows: list[dict[str, Any]] = []
        fetched_groups = 0
        page = 1
        referer = f"{self.api}/elective/grablessons?batchId={urllib.parse.quote(batch_id)}"
        while page <= max_pages:
            payload = build_course_list_payload(
                teaching_class_type,
                page=page,
                page_size=page_size,
                campus=campus,
                only_available=only_available,
            )
            body: dict[str, Any] | None = None
            rebound = False
            for attempt in range(max(1, retry_403)):
                resp = await self._http.request(
                    "POST",
                    f"{self.api}/elective/clazz/list",
                    headers=self._headers(
                        batch_id=batch_id,
                        content_type="application/json;charset=UTF-8",
                        referer=referer,
                    ),
                    body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    timeout=18.0,
                )
                if resp.status == 403 and attempt + 1 < max(1, retry_403):
                    await asyncio.sleep(1.5)
                    continue
                try:
                    body = parse_xk_json(resp.text(), stage="课程列表接口", status=resp.status, url=resp.url)
                except NeusoftXkSessionExpired:
                    # 服务端当前绑定的 batchId 与本次请求不一致时也会跳回登录页；自动重绑一次区分真过期 vs 轮次漂移
                    if batch_id and not rebound:
                        rebound = True
                        await self.bind_batch(batch_id)
                        continue
                    raise
                break
            assert body is not None
            if int(body.get("code") or 0) != 200:
                raise NeusoftXkError(f"抓取课程失败：{body.get('msg') or body.get('code')}")
            data = body.get("data") or {}
            total = int(data.get("total") or 0)
            page_rows = data.get("rows") or []
            if not isinstance(page_rows, list) or not page_rows:
                break
            fetched_groups += len(page_rows)
            for item in page_rows:
                if isinstance(item, dict):
                    expanded = expand_and_normalize_course(item)
                    if teaching_class_type == "YXKC":
                        for row in expanded:
                            row["enrolled"] = True
                    rows.extend(expanded)
            if fetched_groups >= total:
                break
            page += 1
            await asyncio.sleep(max(1.2, interval_ms / 1000.0))
        return rows

    async def fetch_enrolled_in_batch(
        self,
        batch_id: str,
        *,
        campus: str = "1",
    ) -> list[dict[str, Any]]:
        """拉取指定轮次的已选课程（官方 ``/elective/select`` + 志愿已选，最后回退 ``clazz/list YXKC``）。"""
        referer = (
            f"{self.api}/elective/grablessons?batchId={urllib.parse.quote(batch_id)}"
            if batch_id
            else f"{self.api}/profile/index.html"
        )
        headers = self._headers(
            batch_id=batch_id,
            content_type="application/x-www-form-urlencoded",
            referer=referer,
        )
        if self.token:
            headers["Cookie"] = f"Authorization={self.token}"

        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for endpoint, stage in (
            ("/elective/select", "已选课程接口"),
            ("/volunteer/select", "方案志愿已选接口"),
            ("/volunteer/xgxk/select", "公选志愿已选接口"),
        ):
            try:
                resp = await self._http.request(
                    "POST",
                    f"{self.api}{endpoint}",
                    headers=headers,
                    body=b"",
                    timeout=18.0,
                )
                body = parse_xk_json(resp.text(), stage=stage, status=resp.status, url=resp.url)
            except NeusoftXkSessionExpired:
                raise
            except Exception as exc:  # noqa: BLE001
                log.debug("已选接口 %s (batch=%s) 跳过: %s", endpoint, batch_id, exc)
                continue
            if int(body.get("code") or 0) != 200:
                continue
            data = body.get("data")
            items = data.get("rows") if isinstance(data, dict) else data
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                for norm in expand_and_normalize_course(item):
                    key = str(norm.get("clazz_id") or f"{norm.get('course_no')}:{norm.get('class_no')}:{norm.get('course_name')}")
                    if key in seen:
                        continue
                    seen.add(key)
                    norm["enrolled"] = True
                    rows.append(norm)

        if not rows and batch_id:
            try:
                fallback_rows = await self.fetch_courses(
                    batch_id, "YXKC", campus=campus, page_size=100, max_pages=10
                )
                for norm in fallback_rows:
                    key = str(norm.get("clazz_id") or f"{norm.get('course_no')}:{norm.get('class_no')}:{norm.get('course_name')}")
                    if key not in seen:
                        seen.add(key)
                        norm["enrolled"] = True
                        rows.append(norm)
            except NeusoftXkSessionExpired:
                raise
            except Exception:  # noqa: BLE001
                pass
        return rows

    async def heartbeat(self) -> None:
        resp = await self._http.request(
            "POST", f"{self.api}/web/now", headers=self._headers(), timeout=12.0
        )
        if resp.status == 401 or _looks_like_login_page(resp.text(), resp.url):
            raise NeusoftXkSessionExpired("保活检测到选课会话已失效")

    async def select_course(
        self,
        batch_id: str,
        teaching_class_type: str,
        clazz_id: str,
        secret_val: str,
    ) -> dict[str, Any]:
        if not clazz_id.strip() or not secret_val.strip() or not teaching_class_type.strip():
            raise NeusoftXkError("课程编号、选课类型或 secretVal 缺失，请重新抓取课程列表")
        form = urllib.parse.urlencode(
            {
                "clazzType": teaching_class_type,
                "clazzId": clazz_id,
                "secretVal": secret_val,
            }
        ).encode("utf-8")
        referer = f"{self.api}/elective/grablessons?batchId={urllib.parse.quote(batch_id)}"
        resp = await self._http.request(
            "POST",
            f"{self.api}/elective/clazz/add",
            headers=self._headers(
                batch_id=batch_id,
                content_type="application/x-www-form-urlencoded",
                referer=referer,
            ),
            body=form,
            timeout=15.0,
        )
        body = parse_xk_json(resp.text(), stage="选课接口", status=resp.status, url=resp.url)
        ok = int(body.get("code") or 0) == 200
        return {
            "ok": ok,
            "code": body.get("code"),
            "msg": str(body.get("msg") or ("选课成功" if ok else "选课未成功")),
            "raw": body,
        }

    async def drop_course(
        self,
        batch_id: str,
        teaching_class_type: str,
        clazz_id: str,
        secret_val: str,
    ) -> dict[str, Any]:
        if not clazz_id.strip() or not secret_val.strip() or not teaching_class_type.strip():
            raise NeusoftXkError("退课所需字段缺失，请重新抓取课程列表")
        form = urllib.parse.urlencode(
            {
                "clazzType": teaching_class_type,
                "clazzId": clazz_id,
                "secretVal": secret_val,
            }
        ).encode("utf-8")
        referer = f"{self.api}/elective/grablessons?batchId={urllib.parse.quote(batch_id)}"
        resp = await self._http.request(
            "POST",
            f"{self.api}/elective/clazz/del",
            headers=self._headers(
                batch_id=batch_id,
                content_type="application/x-www-form-urlencoded",
                referer=referer,
            ),
            body=form,
            timeout=15.0,
        )
        body = parse_xk_json(resp.text(), stage="退课接口", status=resp.status, url=resp.url)
        ok = int(body.get("code") or 0) == 200
        return {
            "ok": ok,
            "code": body.get("code"),
            "msg": str(body.get("msg") or ("退课成功" if ok else "退课未成功")),
            "raw": body,
        }


# --------------------------------------------------------------------------
# 后台抢课 / 余量监控 / A→B 安全换课任务管理器
# --------------------------------------------------------------------------


def _now_hms() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _fmt_countdown(seconds: float) -> str:
    sec = max(0, int(seconds))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}小时{m:02d}分{s:02d}秒"
    if m > 0:
        return f"{m}分{s:02d}秒"
    return f"{s}秒"


def _fmt_course_tag(item: dict[str, Any]) -> str:
    """把教学班格式化为紧凑可读的日志标签：如 ``Python语言程序设计基础[001]·李老师``。"""
    name = str(item.get("course_name") or item.get("clazz_id") or "").strip()
    cno = str(item.get("class_no") or "").strip()
    teacher = str(item.get("teacher") or "").strip()
    if teacher in ("—", "-"):
        teacher = ""
    # 去掉 [工号] 前缀让日志更清爽
    if teacher:
        teacher = re.sub(r"^\[[^\]]+\]", "", teacher).strip()
    tag = f"{name}[{cno}]" if cno else name
    return f"{tag}·{teacher}" if teacher else tag


def _summarize_stage_courses(targets: list[dict[str, Any]], kw_list: list[str] | None = None) -> str:
    """把一组待抢教学班汇总为紧凑可读串：如 ``Python语言程序设计基础×3、互联网应用开发技术×3``。"""
    counts: dict[str, int] = {}
    for t in targets:
        n = str(t.get("course_name") or t.get("clazz_id") or "").strip()
        if n:
            counts[n] = counts.get(n, 0) + 1
    parts = [f"{n}×{c}" if c > 1 else n for n, c in counts.items()]
    for kw in kw_list or []:
        parts.append(f"关键词:{kw}")
    return "、".join(parts) if parts else "未指定课程"


def _is_already_enrolled_course_msg(msg: str) -> bool:
    """区分『已选/不能重复选同一门课』：说明这门课已在课表里，直接移除其余平行教学班不再死循环。"""
    return any(
        k in (msg or "")
        for k in ("不能重复", "不可重复", "重复选", "该课程已选", "已选该课", "已修", "同门课程", "重复教学班")
    )


def _is_secret_invalid_msg(msg: str) -> bool:
    return any(k in (msg or "") for k in ("secret", "参数异常", "校验失败", "非法请求", "令牌无效", "请刷新"))


def _is_not_open_yet_msg(msg: str) -> bool:
    return any(k in (msg or "") for k in ("不在选课时间", "未开始", "尚未开放", "未到选课时间", "选课未开始"))


def _is_rate_limit_msg(msg: str) -> bool:
    return any(k in (msg or "") for k in ("请求过快", "操作频繁", "请求过于频繁", "访问频繁"))


def _is_relogin_msg(msg: str) -> bool:
    return any(k in (msg or "") for k in ("请重新登录", "登录已过期", "登录失效", "未登录", "会话失效"))


def _parse_scheduled_start(text: str) -> datetime | None:
    raw = (text or "").strip().replace("T", " ")
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%H:%M:%S", "%H:%M"):
        try:
            dt = datetime.strptime(raw, fmt)
            if fmt.startswith("%H"):
                now = datetime.now()
                dt = now.replace(hour=dt.hour, minute=dt.minute, second=dt.second, microsecond=0)
            return dt
        except ValueError:
            continue
    raise NeusoftXkError(f"定时开抢时间格式不识别：{text!r}（示例：2026-12-30 12:00:00 或 12:00:00）")


@dataclass(slots=True)
class XkTaskState:
    mode: str = ""  # targeted | any_available | swap | chain
    status: str = "idle"  # idle | running | paused | succeeded | stopped | failed
    summary: str = ""
    started_at: str = ""
    finished_at: str = ""
    attempts: int = 0
    current_stage: int = 0
    total_stages: int = 0
    current_batch_name: str = ""
    succeeded_courses: list[str] = field(default_factory=list)
    logs: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "status": self.status,
            "summary": self.summary,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "attempts": self.attempts,
            "current_stage": self.current_stage,
            "total_stages": self.total_stages,
            "current_batch_name": self.current_batch_name,
            "succeeded_courses": list(self.succeeded_courses),
            "logs": list(self.logs[-300:]),
        }


class NeusoftXkSessionManager:
    """按控制台用户管理选课会话持久化与后台抢课/监控/换课任务。"""

    def __init__(
        self,
        session_dir: Path,
        *,
        on_notify: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self._session_dir = Path(session_dir)
        self._on_notify = on_notify
        self._lock = threading.RLock()
        self._tasks: dict[int, XkTaskState] = {}
        self._stops: dict[int, threading.Event] = {}
        self._pauses: dict[int, threading.Event] = {}
        self._threads: dict[int, threading.Thread] = {}
        self._clients: dict[int, NeusoftXkClient] = {}
        self._relogin_events: dict[int, threading.Event] = {}
        self._activity_logs: dict[int, list[dict[str, str]]] = {}

    def _record_log(self, owner_id: int, level: str, text: str) -> None:
        with self._lock:
            buf = self._activity_logs.setdefault(owner_id, [])
            buf.append({"time": _now_hms(), "level": level, "text": text})
            if len(buf) > 400:
                self._activity_logs[owner_id] = buf[-300:]

    def _session_path(self, owner_id: int) -> Path:
        return self._session_dir / f"neusoft_xk_{owner_id}.json"

    def _plan_path(self, owner_id: int) -> Path:
        return self._session_dir / f"neusoft_xk_plan_{owner_id}.json"

    def load_plan(self, owner_id: int) -> dict[str, Any]:
        path = self._plan_path(owner_id)
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def save_plan(self, owner_id: int, plan: dict[str, Any], *, silent: bool = False) -> dict[str, Any]:
        clean = dict(plan) if isinstance(plan, dict) else {}
        clean["saved_at"] = datetime.now().isoformat(timespec="seconds")
        path = self._plan_path(owner_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
        if not silent:
            stages = clean.get("stages") or []
            targets = clean.get("targets") or []
            mode = str(clean.get("mode") or "targeted")
            desc = (
                f"多轮次 {len(stages)} 轮（共 {sum(len(s.get('targets') or []) for s in stages if isinstance(s, dict))} 门备选课）"
                if mode == "chain"
                else f"模式 {mode}（目标 {len(targets)} 门）"
            )
            self._record_log(owner_id, "ok", f"已保存选课方案到服务端：{desc}")
        return clean

    def load_session(self, owner_id: int) -> dict[str, Any]:
        path = self._session_path(owner_id)
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def save_session(self, owner_id: int, data: dict[str, Any]) -> None:
        path = self._session_path(owner_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def clear_session(self, owner_id: int) -> None:
        self.stop_task(owner_id)
        path = self._session_path(owner_id)
        if path.is_file():
            path.unlink(missing_ok=True)

    def status(self, owner_id: int) -> dict[str, Any]:
        sess = self.load_session(owner_id)
        with self._lock:
            task = self._tasks.get(owner_id, XkTaskState()).to_dict()
            act_logs = list(self._activity_logs.get(owner_id) or [])[-300:]
        logged_in = bool(sess.get("token"))
        return {
            "logged_in": logged_in,
            "username": sess.get("username", ""),
            "student_name": sess.get("student_name", ""),
            "campus": sess.get("campus", "1"),
            "batches": sess.get("batches") or [],
            "active_batch_id": sess.get("active_batch_id", ""),
            "menus": sess.get("menus") or [],
            "enrolled": sess.get("enrolled") or [],
            "plan": self.load_plan(owner_id),
            "activity_logs": act_logs,
            "task": task,
        }

    def _make_client(self, owner_id: int) -> tuple[NeusoftXkClient, dict[str, Any]]:
        sess = self.load_session(owner_id)
        token = str(sess.get("token") or "").strip()
        if not token:
            raise NeusoftXkSessionExpired("请先登录选课系统")
        return NeusoftXkClient(HttpClient(), token=token), sess

    def fetch_captcha(self) -> dict[str, Any]:
        client = NeusoftXkClient(HttpClient())
        return asyncio.run(client.fetch_captcha())

    def login(self, owner_id: int, username: str, password: str, captcha: str, captcha_uuid: str) -> dict[str, Any]:
        client = NeusoftXkClient(HttpClient())
        res = asyncio.run(client.login(username, password, captcha, captcha_uuid))
        sess = {
            **res,
            "active_batch_id": "",
            "menus": [],
            "enrolled": [],
        }
        # 若只有一个轮次，自动绑定并探测菜单
        if len(res["batches"]) == 1 and res["batches"][0].get("code"):
            bid = res["batches"][0]["code"]
            try:
                sess["campus"] = asyncio.run(client.bind_batch(bid))
                sess["active_batch_id"] = bid
                sess["menus"] = asyncio.run(client.discover_menus(bid))
            except Exception:  # noqa: BLE001
                pass
        # 登录后独立聚合拉取全部轮次的已选课程，不绑定单个轮次
        try:
            sess["enrolled"] = self._collect_enrolled_across_batches(client, sess)
        except Exception:  # noqa: BLE001
            sess["enrolled"] = []
        self.save_session(owner_id, sess)
        self._record_log(
            owner_id,
            "ok",
            f"登录选课系统成功：{sess.get('student_name') or username}，识别 {len(res['batches'])} 个轮次，汇总已选 {len(sess['enrolled'])} 门",
        )
        # 若后台有任务因登录掉线正在等待重登续接，立刻热注入新 token 并无缝恢复抢课
        self._resume_waiting_relogin(owner_id, res["token"])
        return self.status(owner_id)

    def _resume_waiting_relogin(self, owner_id: int, new_token: str) -> bool:
        with self._lock:
            st = self._tasks.get(owner_id)
            live_client = self._clients.get(owner_id)
            ev = self._relogin_events.get(owner_id)
            if live_client is not None and new_token:
                live_client.token = new_token
            if st is not None and st.status == "need_relogin" and ev is not None:
                st.status = "running"
                st.summary = "已检测到重新登录，正在自动恢复抢课…"
                ev.set()
                self._record_log(owner_id, "ok", "✅ 新登录会话已热注入，后台抢课任务自动无缝恢复！")
                return True
        return False

    def _collect_enrolled_across_batches(
        self,
        client: NeusoftXkClient,
        sess: dict[str, Any],
        *,
        only_batch_id: str = "",
    ) -> list[dict[str, Any]]:
        """独立聚合全部轮次（或指定单个轮次）的已选课程（``YXKC``），按教学班去重。"""
        batches = [b for b in (sess.get("batches") or []) if isinstance(b, dict) and b.get("code")]
        if only_batch_id:
            targets = [b for b in batches if str(b.get("code")) == only_batch_id]
            if not targets:
                targets = [{"code": only_batch_id, "name": only_batch_id}]
        else:
            targets = batches

        orig_bid = str(sess.get("active_batch_id") or "").strip()
        all_rows: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        last_bound = orig_bid

        for b in targets:
            bid = str(b.get("code") or "").strip()
            bname = str(b.get("name") or bid)
            if not bid:
                continue
            campus = str(sess.get("campus") or "1")
            try:
                campus = asyncio.run(client.bind_batch(bid))
                last_bound = bid
            except NeusoftXkSessionExpired:
                raise
            except Exception as exc:  # noqa: BLE001
                log.debug("绑定轮次 %s 跳过（仍尝试拉取该轮已选）: %s", bid, exc)
            try:
                rows = asyncio.run(client.fetch_enrolled_in_batch(bid, campus=campus))
            except NeusoftXkSessionExpired:
                raise
            except Exception as exc:  # noqa: BLE001
                log.debug("拉取轮次 %s 已选课程跳过: %s", bid, exc)
                continue
            for r in rows:
                key = str(r.get("clazz_id") or f"{r.get('course_no')}:{r.get('class_no')}:{r.get('course_name')}")
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                item = dict(r)
                item["enrolled"] = True
                item["batch_id"] = bid
                item["batch_name"] = bname
                all_rows.append(item)

        if not all_rows and not only_batch_id:
            try:
                for r in asyncio.run(client.fetch_enrolled_in_batch("", campus=str(sess.get("campus") or "1"))):
                    key = str(r.get("clazz_id") or f"{r.get('course_no')}:{r.get('class_no')}:{r.get('course_name')}")
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    item = dict(r)
                    item["enrolled"] = True
                    item.setdefault("batch_id", orig_bid)
                    item.setdefault("batch_name", "全部已选")
                    all_rows.append(item)
            except NeusoftXkSessionExpired:
                raise
            except Exception:  # noqa: BLE001
                pass

        if orig_bid and last_bound != orig_bid:
            try:
                asyncio.run(client.bind_batch(orig_bid))
            except Exception:  # noqa: BLE001
                pass
        return all_rows

    def select_batch(self, owner_id: int, batch_id: str) -> dict[str, Any]:
        client, sess = self._make_client(owner_id)
        bmeta = next((b for b in (sess.get("batches") or []) if str(b.get("code") or "") == batch_id), None)
        bname = str((bmeta or {}).get("name") or batch_id)
        if isinstance(bmeta, dict) and str(bmeta.get("can_select") or "") == "0":
            reason = str(bmeta.get("no_select_reason") or "当前账号不允许进入该轮次")
            msg = f"无法进入「{bname}」：教务提示「{reason}」"
            self._record_log(owner_id, "warn", msg)
            raise NeusoftXkError(msg)
        try:
            campus = asyncio.run(client.bind_batch(batch_id))
            menus = asyncio.run(client.discover_menus(batch_id))
        except Exception as exc:  # noqa: BLE001
            self._record_log(owner_id, "error", f"进入轮次「{bname}」失败：{exc}")
            raise
        sess["campus"] = campus
        sess["active_batch_id"] = batch_id
        sess["menus"] = menus
        if not sess.get("enrolled"):
            try:
                sess["enrolled"] = self._collect_enrolled_across_batches(client, sess)
            except Exception:  # noqa: BLE001
                pass
        self.save_session(owner_id, sess)
        self._record_log(
            owner_id,
            "ok",
            f"已进入轮次「{bname}」（校区 {campus}），识别分类：{', '.join(m['type'] for m in menus)}",
        )
        return self.status(owner_id)

    def fetch_courses_for_batch(
        self,
        owner_id: int,
        *,
        batch_id: str,
        teaching_class_type: str = "",
        only_available: bool = False,
    ) -> dict[str, Any]:
        """一键切换并拉取指定轮次的课程列表（供跨轮次接力直接勾选，无需手动复制课名）。"""
        client, sess = self._make_client(owner_id)
        bid = (batch_id or "").strip() or str(sess.get("active_batch_id") or "")
        if not bid:
            raise NeusoftXkError("请选择选课轮次")
        bmeta = next((b for b in (sess.get("batches") or []) if str(b.get("code") or "") == bid), None)
        if isinstance(bmeta, dict) and str(bmeta.get("can_select") or "") == "0":
            reason = str(bmeta.get("no_select_reason") or "当前账号不允许进入该轮次")
            raise NeusoftXkError(f"无法加载「{bmeta.get('name') or bid}」：教务提示「{reason}」")
        orig_bid = str(sess.get("active_batch_id") or "").strip()
        campus = asyncio.run(client.bind_batch(bid))
        menus = asyncio.run(client.discover_menus(bid))
        tct = (teaching_class_type or "").strip()
        if not tct:
            pick = next((m for m in menus if m["type"] != "YXKC"), menus[0])
            tct = pick["type"]
        rows = asyncio.run(
            client.fetch_courses(bid, tct, campus=campus, only_available=only_available)
        )
        if orig_bid and orig_bid != bid:
            try:
                asyncio.run(client.bind_batch(orig_bid))
            except Exception:  # noqa: BLE001
                pass
        return {
            "batch_id": bid,
            "campus": campus,
            "menus": menus,
            "teaching_class_type": tct,
            "courses": rows,
            "total": len(rows),
        }

    def fetch_enrolled(
        self,
        owner_id: int,
        *,
        batch_id: str = "",
        all_batches: bool = True,
    ) -> list[dict[str, Any]]:
        """独立拉取全部轮次（默认）或指定单个轮次的已选课程（``YXKC``）。"""
        client, sess = self._make_client(owner_id)
        only_bid = "" if all_batches else (batch_id or str(sess.get("active_batch_id") or ""))
        if not all_batches and not only_bid:
            raise NeusoftXkError("请先选择选课轮次")
        rows = self._collect_enrolled_across_batches(client, sess, only_batch_id=only_bid)
        if all_batches:
            sess["enrolled"] = rows
            self.save_session(owner_id, sess)
        self._record_log(owner_id, "ok", f"刷新已选课程完成：共 {len(rows)} 门")
        return rows

    def fetch_courses(
        self,
        owner_id: int,
        *,
        batch_id: str,
        teaching_class_type: str,
        only_available: bool = False,
    ) -> list[dict[str, Any]]:
        client, sess = self._make_client(owner_id)
        bid = batch_id or str(sess.get("active_batch_id") or "")
        if not bid:
            raise NeusoftXkError("请先选择选课轮次")
        bmeta = next((b for b in (sess.get("batches") or []) if str(b.get("code") or "") == bid), None)
        bname = str((bmeta or {}).get("name") or bid)
        try:
            # 每次抓取前先向服务端确认绑定到当前轮次，防止多轮次切换后 batchId 漂移被踢回登录页
            campus = asyncio.run(client.bind_batch(bid))
            rows = asyncio.run(
                client.fetch_courses(
                    bid,
                    teaching_class_type,
                    campus=campus or str(sess.get("campus") or "1"),
                    only_available=only_available,
                )
            )
        except Exception as exc:  # noqa: BLE001
            self._record_log(owner_id, "error", f"抓取「{bname} / {teaching_class_type}」失败：{exc}")
            raise
        self._record_log(
            owner_id,
            "ok",
            f"抓取「{bname} / {teaching_class_type}」成功：共 {len(rows)} 个教学班"
            + ("（仅未满 SFYM=0）" if only_available else ""),
        )
        return rows

    def select_one(
        self,
        owner_id: int,
        *,
        batch_id: str,
        teaching_class_type: str,
        clazz_id: str,
        secret_val: str,
    ) -> dict[str, Any]:
        client, sess = self._make_client(owner_id)
        bid = batch_id or str(sess.get("active_batch_id") or "")
        if bid:
            asyncio.run(client.bind_batch(bid))
        res = asyncio.run(client.select_course(bid, teaching_class_type, clazz_id, secret_val))
        self._record_log(
            owner_id,
            "ok" if res.get("ok") else "warn",
            f"手动选课 {clazz_id}：{'成功' if res.get('ok') else '未成功'}（{res.get('msg') or ''}）",
        )
        return res

    def drop_one(
        self,
        owner_id: int,
        *,
        batch_id: str,
        teaching_class_type: str,
        clazz_id: str,
        secret_val: str,
    ) -> dict[str, Any]:
        client, sess = self._make_client(owner_id)
        bid = batch_id or str(sess.get("active_batch_id") or "")
        if bid:
            asyncio.run(client.bind_batch(bid))
        res = asyncio.run(
            client.drop_course(bid, teaching_class_type or "YXKC", clazz_id, secret_val)
        )
        self._record_log(
            owner_id,
            "ok" if res.get("ok") else "warn",
            f"手动退课 {clazz_id}：{'成功' if res.get('ok') else '未成功'}（{res.get('msg') or ''}）",
        )
        return res

    # -- 后台任务控制 -----------------------------------------------------

    def start_task(self, owner_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        client, sess = self._make_client(owner_id)
        mode = str(payload.get("mode") or "targeted").strip().lower()
        if mode not in ("targeted", "any_available", "swap", "chain"):
            raise NeusoftXkError(f"不支持的任务模式：{mode}")
        # 校验分时段变频时间点格式（留空不启用）
        _parse_scheduled_start(str(payload.get("rate_switch_at") or ""))

        if mode == "chain":
            raw_stages = payload.get("stages") or []
            if not isinstance(raw_stages, list) or not raw_stages:
                raise NeusoftXkError("跨轮次接力模式请至少添加 1 个轮次阶段")
            for idx, st_cfg in enumerate(raw_stages, start=1):
                if not isinstance(st_cfg, dict) or not str(st_cfg.get("batch_id") or "").strip():
                    raise NeusoftXkError(f"第 {idx} 个接力阶段缺少选课轮次 batch_id")
                _parse_scheduled_start(str(st_cfg.get("scheduled_start") or ""))
                _parse_scheduled_start(str(st_cfg.get("end_time") or ""))
            scheduled_dt = None
        else:
            batch_id = str(payload.get("batch_id") or sess.get("active_batch_id") or "").strip()
            tct = str(payload.get("teaching_class_type") or "").strip()
            if not batch_id or not tct:
                raise NeusoftXkError("请先选择选课轮次和课程分类")
            scheduled_dt = _parse_scheduled_start(str(payload.get("scheduled_start") or ""))
            targets = payload.get("targets") or []
            if mode == "targeted" and not targets:
                raise NeusoftXkError("指定抢课模式请至少勾选一门目标课程")
            swap_from = payload.get("swap_from") if isinstance(payload.get("swap_from"), dict) else None
            swap_to = payload.get("swap_to") if isinstance(payload.get("swap_to"), dict) else None
            if mode == "swap" and (not swap_from or not swap_to):
                raise NeusoftXkError("A→B 有位换课模式请先指定原课 A（已选）与目标课 B")

        with self._lock:
            existing = self._threads.get(owner_id)
            if existing is not None and existing.is_alive():
                raise NeusoftXkError("已有选课任务运行中，请先停止当前任务")
            state = XkTaskState(
                mode=mode,
                status="running",
                summary="任务已启动…",
                started_at=datetime.now().isoformat(timespec="seconds"),
                total_stages=len(payload.get("stages") or []) if mode == "chain" else 1,
                current_stage=1,
            )
            stop_ev = threading.Event()
            pause_ev = threading.Event()
            relogin_ev = threading.Event()
            self._tasks[owner_id] = state
            self._stops[owner_id] = stop_ev
            self._pauses[owner_id] = pause_ev
            self._clients[owner_id] = client
            self._relogin_events[owner_id] = relogin_ev
            # 启动任务时顺手把当前方案持久化到服务端，防止刷新/重登丢配置
            try:
                self.save_plan(owner_id, payload, silent=True)
            except Exception:  # noqa: BLE001
                pass

            th = threading.Thread(
                target=self._run_task,
                args=(owner_id, client, sess, payload, scheduled_dt, state, stop_ev, pause_ev),
                name=f"kedaibiao-xk-{owner_id}",
                daemon=True,
            )
            self._threads[owner_id] = th
            th.start()
            return state.to_dict()

    def pause_task(self, owner_id: int) -> dict[str, Any]:
        with self._lock:
            ev = self._pauses.get(owner_id)
            st = self._tasks.get(owner_id)
            if ev and st and st.status == "running":
                ev.set()
                st.status = "paused"
                st.summary = "已暂停（点击继续可恢复）"
                st.logs.append({"time": _now_hms(), "level": "warn", "text": "用户暂停任务"})
            return (st or XkTaskState()).to_dict()

    def resume_task(self, owner_id: int) -> dict[str, Any]:
        with self._lock:
            ev = self._pauses.get(owner_id)
            st = self._tasks.get(owner_id)
            if ev and st and st.status == "paused":
                ev.clear()
                st.status = "running"
                st.summary = "已恢复运行"
                st.logs.append({"time": _now_hms(), "level": "info", "text": "用户恢复任务"})
            return (st or XkTaskState()).to_dict()

    def stop_task(self, owner_id: int) -> dict[str, Any]:
        with self._lock:
            ev = self._stops.get(owner_id)
            pe = self._pauses.get(owner_id)
            re_ev = self._relogin_events.get(owner_id)
            st = self._tasks.get(owner_id)
            if ev:
                ev.set()
            if pe:
                pe.clear()
            if re_ev:
                re_ev.set()
            if st and st.status in ("running", "paused", "need_relogin"):
                st.status = "stopped"
                st.finished_at = datetime.now().isoformat(timespec="seconds")
                st.summary = "已手动停止"
                st.logs.append({"time": _now_hms(), "level": "warn", "text": "用户停止任务"})
            return (st or XkTaskState()).to_dict()

    def _wait_for_relogin(
        self,
        owner_id: int,
        state: XkTaskState,
        stop_ev: threading.Event,
        reason: str = "选课登录会话已过期",
    ) -> bool:
        """遇到登录掉线时不丢队列、不直接崩盘：挂起任务并立刻发飞书紧急告警，重登验证码后自动无缝续抢。"""
        with self._lock:
            re_ev = self._relogin_events.setdefault(owner_id, threading.Event())
            re_ev.clear()
            state.status = "need_relogin"
        msg = f"🚨 {reason}！任务已自动挂起并保留全部选课队列，请在控制台重新输入验证码登录，登录后自动无缝续抢！"
        self._emit(state, "error", msg)
        self._notify(
            "🚨 东软选课掉线提醒（请立刻重登验证码）",
            f"原因：{reason}\n\n你的多轮次抢课队列已完整保留并挂起；打开控制台输入验证码重新登录后，系统会自动注入新会话并继续抢课，无需重新挑课！",
            "red",
        )
        last_alert_at = time.monotonic()
        alert_count = 1
        while not stop_ev.is_set():
            if re_ev.wait(timeout=0.5):
                if stop_ev.is_set():
                    return False
                self._emit(state, "ok", "✅ 新会话已注入，立即恢复抢课！")
                return True
            # 若仍未重登，每 2 分钟重复推送一次飞书告警（最多 10 次），防漏看
            if alert_count < 10 and (time.monotonic() - last_alert_at) >= 120.0:
                alert_count += 1
                last_alert_at = time.monotonic()
                self._notify(
                    f"🚨 东软选课仍在等待重登（第 {alert_count} 次提醒）",
                    f"选课队列仍挂起等待新验证码会话（{reason}）。请尽快打开控制台输入验证码重登，系统会自动无缝续抢！",
                    "red",
                )
        return False

    def _emit(self, state: XkTaskState, level: str, text: str) -> None:
        with self._lock:
            entry = {"time": _now_hms(), "level": level, "text": text}
            state.logs.append(entry)
            if len(state.logs) > 400:
                state.logs = state.logs[-300:]
            state.summary = text
            for oid, st in self._tasks.items():
                if st is state:
                    buf = self._activity_logs.setdefault(oid, [])
                    buf.append(entry)
                    if len(buf) > 400:
                        self._activity_logs[oid] = buf[-300:]
                    break

    def _notify(self, title: str, body: str, template: str = "green") -> None:
        if callable(self._on_notify):
            try:
                self._on_notify(title, body, template)
            except Exception:  # noqa: BLE001
                pass

    def _wait_or_pause(
        self, seconds: float, stop_ev: threading.Event, pause_ev: threading.Event
    ) -> bool:
        """返回 True 表示已收到停止信号。"""
        deadline = time.monotonic() + max(0.05, seconds)
        while time.monotonic() < deadline:
            if stop_ev.is_set():
                return True
            while pause_ev.is_set() and not stop_ev.is_set():
                stop_ev.wait(0.3)
            stop_ev.wait(min(0.25, max(0.05, deadline - time.monotonic())))
        return stop_ev.is_set()

    def _run_task(
        self,
        owner_id: int,
        client: NeusoftXkClient,
        sess: dict[str, Any],
        payload: dict[str, Any],
        scheduled_dt: datetime | None,
        state: XkTaskState,
        stop_ev: threading.Event,
        pause_ev: threading.Event,
    ) -> None:
        mode = state.mode
        batch_id = str(payload.get("batch_id") or sess.get("active_batch_id") or "")
        tct = str(payload.get("teaching_class_type") or "")
        campus = str(sess.get("campus") or "1")
        click_interval = max(0.25, float(payload.get("click_interval_ms") or 500) / 1000.0)
        poll_interval = max(1.5, float(payload.get("poll_interval_ms") or 2000) / 1000.0)
        until_success = bool(payload.get("until_success", False))
        raw_rounds = int(payload.get("max_rounds") or 0) if payload.get("max_rounds") not in (None, "") else 50
        max_rounds = 0 if (until_success or raw_rounds <= 0) else max(1, min(5000, raw_rounds))
        keep_alive = bool(payload.get("keep_alive", True))
        keep_alive_sec = max(15.0, float(payload.get("keep_alive_seconds") or 25.0))
        early_lead_sec = max(0.0, float(payload.get("early_lead_minutes") or 0.0) * 60.0)
        rate_switch_dt = _parse_scheduled_start(str(payload.get("rate_switch_at") or ""))
        rate_before_sec = max(0.3, float(payload.get("rate_before_seconds") or 30.0))
        rate_after_sec = max(0.25, float(payload.get("rate_after_seconds") or 1.0))
        rate_phase = ""  # "", "before", "after"
        keyword = str(payload.get("keyword") or "").strip().lower()
        last_hb = time.monotonic()
        last_session_touch = time.monotonic()

        def resolve_interval(default_sec: float, *, not_open: bool = False) -> float:
            """根据分时段变频时间点 X，自动返回「X 之前间隔」或「X 之后间隔」，且绝不睡过时间点 X。"""
            nonlocal rate_phase
            if rate_switch_dt is None:
                return max(3.0, default_sec) if not_open else default_sec
            now_dt = datetime.now()
            if now_dt < rate_switch_dt:
                if rate_phase != "before":
                    rate_phase = "before"
                    self._emit(
                        state,
                        "info",
                        f"🐢 分时段变频：当前在 {rate_switch_dt.strftime('%Y-%m-%d %H:%M:%S')} 之前，按每 {rate_before_sec:g} 秒轮询一次（到点自动切每 {rate_after_sec:g} 秒）",
                    )
                until_switch = max(0.1, (rate_switch_dt - now_dt).total_seconds())
                return min(rate_before_sec, until_switch)
            if rate_phase != "after":
                rate_phase = "after"
                self._emit(
                    state,
                    "ok",
                    f"🚀 已到达变速时间点 {rate_switch_dt.strftime('%H:%M:%S')}！自动切换为每 {rate_after_sec:g} 秒轮询一次！",
                )
            return rate_after_sec

        def sleep_with_heartbeat(seconds: float, active_bid: str = "") -> bool:
            """等待指定秒数，长间隔期间仍定时保活，返回 True 表示收到停止信号。"""
            deadline = time.monotonic() + max(0.05, seconds)
            while not stop_ev.is_set():
                remain = deadline - time.monotonic()
                if remain <= 0:
                    return False
                if not maybe_heartbeat(active_bid):
                    return True
                if self._wait_or_pause(min(5.0, remain), stop_ev, pause_ev):
                    return True
            return True

        def maybe_heartbeat(active_bid: str = "") -> bool:
            """双层保活：25秒心跳 /web/now + 3分钟活跃触达 /elective/user；若掉线则挂起发飞书告警等重登。"""
            nonlocal last_hb, last_session_touch
            if not keep_alive:
                return True
            now_m = time.monotonic()
            try:
                if now_m - last_hb >= keep_alive_sec:
                    asyncio.run(client.heartbeat())
                    last_hb = now_m
                touch_bid = active_bid or batch_id
                if touch_bid and (now_m - last_session_touch >= 180.0):
                    asyncio.run(client.bind_batch(touch_bid))
                    last_session_touch = now_m
            except NeusoftXkSessionExpired as exc:
                if not self._wait_for_relogin(owner_id, state, stop_ev, str(exc)):
                    return False
                last_hb = time.monotonic()
                last_session_touch = time.monotonic()
            except Exception as exc:  # noqa: BLE001
                # 保活偶发 HTTP 502/503/504 或超时绝不中止主任务，推迟到下一心跳周期重试
                last_hb = now_m
                self._emit(state, "warn", f"保活心跳短暂波动（{exc}），任务继续运行不受影响")
            return True

        try:
            # 定时开抢倒计时（支持提前 N 分钟抢跑探测，期间双层保活）
            if scheduled_dt is not None:
                probe_start_dt = scheduled_dt - timedelta(seconds=early_lead_sec)
                last_cd_log = 0.0
                while not stop_ev.is_set():
                    remain = (probe_start_dt - datetime.now()).total_seconds()
                    if remain <= 0:
                        if early_lead_sec > 0:
                            self._emit(state, "info", f"⚡ 已进入提前 {int(early_lead_sec // 60)} 分钟抢跑探测窗口，开始轻柔探测轮询…")
                        break
                    cd_msg = (
                        f"等待进入抢跑探测（距探测 {_fmt_countdown(remain)}，正式开抢 {scheduled_dt.strftime('%H:%M:%S')}）…"
                        if early_lead_sec > 0
                        else f"等待定时开抢（剩余 {_fmt_countdown(remain)}）…"
                    )
                    state.summary = cd_msg
                    now_m = time.monotonic()
                    if remain <= 10 or (now_m - last_cd_log) >= (10.0 if remain <= 60 else 30.0):
                        self._emit(state, "info", cd_msg)
                        last_cd_log = now_m
                    if not maybe_heartbeat():
                        return
                    if self._wait_or_pause(min(2.0, remain), stop_ev, pause_ev):
                        return

            if mode == "chain":
                chain_strategy = str(payload.get("chain_strategy") or "interleave").strip().lower()
                if chain_strategy == "serial":
                    self._run_chain_task(
                        owner_id=owner_id,
                        client=client,
                        sess=sess,
                        payload=payload,
                        state=state,
                        stop_ev=stop_ev,
                        pause_ev=pause_ev,
                        click_interval=click_interval,
                        poll_interval=poll_interval,
                        maybe_heartbeat=maybe_heartbeat,
                        resolve_interval=resolve_interval,
                        sleep_with_heartbeat=sleep_with_heartbeat,
                    )
                else:
                    self._run_interleave_chain_task(
                        owner_id=owner_id,
                        client=client,
                        sess=sess,
                        payload=payload,
                        state=state,
                        stop_ev=stop_ev,
                        pause_ev=pause_ev,
                        click_interval=click_interval,
                        poll_interval=poll_interval,
                        maybe_heartbeat=maybe_heartbeat,
                        resolve_interval=resolve_interval,
                        sleep_with_heartbeat=sleep_with_heartbeat,
                    )
                return

            if mode == "targeted":
                if batch_id:
                    try:
                        campus = asyncio.run(client.bind_batch(batch_id))
                    except NeusoftXkSessionExpired as exc:
                        if not self._wait_for_relogin(owner_id, state, stop_ev, str(exc)):
                            return
                    except Exception:  # noqa: BLE001
                        pass
                pending = [dict(t) for t in (payload.get("targets") or []) if isinstance(t, dict)]
                target_count = max(0, int(payload.get("target_count") or 0))
                round_desc = "直到抢到为止" if max_rounds == 0 else f"最多 {max_rounds} 轮"
                quota_desc = f"备选 {len(pending)} 门、抢够 {target_count} 门即停" if target_count > 0 else f"共 {len(pending)} 门全抢"
                self._emit(state, "info", f"开始指定抢课：{quota_desc}（{round_desc}，未开放时自动轻柔探测直到开放）")
                rnd = 0
                last_wait_log = 0.0
                while not stop_ev.is_set() and pending:
                    rnd += 1
                    if max_rounds > 0 and rnd > max_rounds:
                        break
                    if target_count > 0 and len(state.succeeded_courses) >= target_count:
                        break
                    if not maybe_heartbeat(batch_id):
                        return
                    next_pending: list[dict[str, Any]] = []
                    not_open_this_round = False
                    for item in pending:
                        if stop_ev.is_set():
                            break
                        if target_count > 0 and len(state.succeeded_courses) >= target_count:
                            break
                        while pause_ev.is_set() and not stop_ev.is_set():
                            stop_ev.wait(0.3)
                        state.attempts += 1
                        cname = str(item.get("course_name") or item.get("clazz_id") or "")
                        ctag = _fmt_course_tag(item)
                        try:
                            res = asyncio.run(
                                client.select_course(
                                    batch_id,
                                    tct,
                                    str(item.get("clazz_id") or ""),
                                    str(item.get("secret_val") or ""),
                                )
                            )
                        except NeusoftXkSessionExpired as exc:
                            next_pending.append(item)
                            if not self._wait_for_relogin(owner_id, state, stop_ev, str(exc)):
                                return
                            try:
                                asyncio.run(client.bind_batch(batch_id))
                            except Exception:  # noqa: BLE001
                                pass
                            break
                        except Exception as exc:  # noqa: BLE001
                            # 高峰期网络抖动/超时绝不直接崩掉任务，记录并退避 1 秒继续重试
                            self._emit(state, "warn", f"[第{rnd}轮] {ctag} 请求异常（{exc}），1 秒后重试")
                            next_pending.append(item)
                            if self._wait_or_pause(1.0, stop_ev, pause_ev):
                                return
                            continue
                        if res["ok"]:
                            state.succeeded_courses.append(cname)
                            self._emit(state, "ok", f"✅ 选中成功：{ctag}（{res['msg']}）")
                            self._notify("🎉 东软选课成功", f"课程：**{ctag}**\n结果：{res['msg']}", "green")
                            if target_count > 0 and len(state.succeeded_courses) >= target_count:
                                self._emit(state, "ok", f"🎯 已达目标门数（{len(state.succeeded_courses)}/{target_count}），自动停止")
                                next_pending = []
                                break
                        elif _is_already_enrolled_course_msg(res["msg"]) or "已选" in res["msg"]:
                            self._emit(state, "info", f"[第{rnd}轮] {ctag} 已在课表/同门课已选（{res['msg']}），移出待抢列表")
                        elif _is_rate_limit_msg(res["msg"]):
                            self._emit(state, "warn", f"[第{rnd}轮] {ctag} 触发频控（{res['msg']}），退避 3.5 秒并核验会话…")
                            next_pending.append(item)
                            if self._wait_or_pause(3.5, stop_ev, pause_ev):
                                return
                            try:
                                asyncio.run(client.heartbeat())
                                self._emit(state, "info", "会话核验仍有效，继续抢课（已自动放缓节奏）")
                            except NeusoftXkSessionExpired as exc:
                                if not self._wait_for_relogin(owner_id, state, stop_ev, str(exc)):
                                    return
                                try:
                                    asyncio.run(client.bind_batch(batch_id))
                                except Exception:  # noqa: BLE001
                                    pass
                                break
                            except Exception as exc:  # noqa: BLE001
                                self._emit(state, "warn", f"会话核验短暂异常（{exc}），继续抢课")
                        elif _is_relogin_msg(res["msg"]):
                            next_pending.append(item)
                            if not self._wait_for_relogin(owner_id, state, stop_ev, res["msg"]):
                                return
                            try:
                                asyncio.run(client.bind_batch(batch_id))
                            except Exception:  # noqa: BLE001
                                pass
                            break
                        elif _is_not_open_yet_msg(res["msg"]):
                            # 轮次尚未开放：不中止、不刷爆其他备选，每轮探测滚动输出一条日志，一开放立刻全速开抢
                            not_open_this_round = True
                            next_pending = list(pending)
                            pending_desc = _summarize_stage_courses(pending)
                            wait_msg = f"⏳ [第{rnd}轮] 探测《{ctag}》（待抢：{pending_desc}）→ 尚未开放（{res['msg']}），继续守候…"
                            self._emit(state, "info", wait_msg)
                            break
                        elif any(k in res["msg"] for k in ("冲突", "学分超出", "超出选课门数", "不可选")):
                            self._emit(state, "warn", f"[第{rnd}轮] 跳过 {cname}（{res['msg']}），继续尝试其余备选课")
                        else:
                            self._emit(state, "info", f"[第{rnd}轮] {cname}：{res['msg']}")
                            next_pending.append(item)
                        if self._wait_or_pause(click_interval, stop_ev, pause_ev):
                            return
                    if target_count > 0 and len(state.succeeded_courses) >= target_count:
                        break
                    pending = next_pending
                    if not pending:
                        break
                    if not_open_this_round:
                        wait_s = resolve_interval(poll_interval, not_open=True)
                        if sleep_with_heartbeat(wait_s, batch_id):
                            return
                    elif rate_switch_dt is not None:
                        wait_s = resolve_interval(click_interval, not_open=False)
                        if sleep_with_heartbeat(wait_s, batch_id):
                            return
                if not stop_ev.is_set():
                    state.status = "succeeded" if state.succeeded_courses else "stopped"
                    state.finished_at = datetime.now().isoformat(timespec="seconds")
                    state.summary = (
                        f"抢课结束：成功选中 {len(state.succeeded_courses)} 门（{', '.join(state.succeeded_courses) or '无'}）"
                    )

            elif mode == "any_available":
                round_desc = "直到抢到为止" if max_rounds == 0 else f"最多 {max_rounds} 轮"
                self._emit(state, "info", f"开启任意未满课程监控（SFYM=0，{round_desc}，关键词：{keyword or '不限'}）")
                rnd = 0
                while not stop_ev.is_set():
                    rnd += 1
                    if max_rounds > 0 and rnd > max_rounds:
                        break
                    if not maybe_heartbeat(batch_id):
                        return
                    try:
                        rows = asyncio.run(
                            client.fetch_courses(
                                batch_id, tct, campus=campus, only_available=True, interval_ms=1500
                            )
                        )
                    except NeusoftXkSessionExpired as exc:
                        if not self._wait_for_relogin(owner_id, state, stop_ev, str(exc)):
                            return
                        continue
                    except Exception as exc:  # noqa: BLE001
                        self._emit(state, "warn", f"[第{rnd}轮] 查表遇网关抖动（{exc}），2 秒后自动重试")
                        if self._wait_or_pause(2.0, stop_ev, pause_ev):
                            return
                        continue
                    candidates = [
                        r
                        for r in rows
                        if not r["enrolled"]
                        and r["selectable"]
                        and r["has_seat"] is not False
                        and (
                            not keyword
                            or keyword
                            in f"{r['course_name']} {r['course_no']} {r['teacher']} {r['class_time']}".lower()
                        )
                    ]
                    self._emit(state, "info", f"[第{rnd}轮] 查到未满可选课程 {len(candidates)} 门")
                    for cand in candidates:
                        if stop_ev.is_set():
                            return
                        state.attempts += 1
                        try:
                            res = asyncio.run(
                                client.select_course(batch_id, tct, cand["clazz_id"], cand["secret_val"])
                            )
                        except NeusoftXkSessionExpired as exc:
                            if not self._wait_for_relogin(owner_id, state, stop_ev, str(exc)):
                                return
                            break
                        except Exception as exc:  # noqa: BLE001
                            self._emit(state, "warn", f"尝试 {cand['course_name']} 遇网关抖动（{exc}），2 秒后继续")
                            if self._wait_or_pause(2.0, stop_ev, pause_ev):
                                return
                            continue
                        if res["ok"]:
                            state.succeeded_courses.append(cand["course_name"])
                            state.status = "succeeded"
                            state.finished_at = datetime.now().isoformat(timespec="seconds")
                            self._emit(
                                state,
                                "ok",
                                f"✅ 任意未满模式成功选中：{cand['course_name']}（{cand['teacher']}），已自动停止防止多选",
                            )
                            self._notify(
                                "🎉 东软任意未满选课成功",
                                f"课程：**{cand['course_name']}**\n教师：{cand['teacher']}\n时间：{cand['class_time']}",
                                "green",
                            )
                            return
                        self._emit(state, "info", f"尝试 {cand['course_name']} 未中：{res['msg']}")
                        if self._wait_or_pause(click_interval, stop_ev, pause_ev):
                            return
                    if self._wait_or_pause(resolve_interval(poll_interval), stop_ev, pause_ev):
                        return
                if not stop_ev.is_set():
                    state.status = "stopped"
                    state.finished_at = datetime.now().isoformat(timespec="seconds")
                    state.summary = f"监控结束（共 {max_rounds} 轮，未命中可选空位）"

            elif mode == "swap":
                course_a = dict(payload["swap_from"])
                course_b = dict(payload["swap_to"])
                name_a = str(course_a.get("course_name") or course_a.get("clazz_id"))
                name_b = str(course_b.get("course_name") or course_b.get("clazz_id"))
                round_desc = "直到换课成功为止" if max_rounds == 0 else f"最多 {max_rounds} 轮"
                self._emit(state, "info", f"开启 A→B 安全换课监控（{round_desc}）：原课 A={name_a} → 目标课 B={name_b}")
                rnd = 0
                while not stop_ev.is_set():
                    rnd += 1
                    if max_rounds > 0 and rnd > max_rounds:
                        break
                    maybe_heartbeat()
                    rows = asyncio.run(
                        client.fetch_courses(
                            batch_id, tct, campus=campus, only_available=True, interval_ms=1500
                        )
                    )
                    hit_b = next(
                        (r for r in rows if r["clazz_id"] == course_b.get("clazz_id") and r["has_seat"]),
                        None,
                    )
                    if not hit_b:
                        self._emit(state, "info", f"[第{rnd}轮] 目标课 B（{name_b}）暂无空位，继续监控…")
                        if self._wait_or_pause(poll_interval, stop_ev, pause_ev):
                            return
                        continue

                    # 确认 B 有空位，执行一次不可重放的退 A
                    self._emit(state, "warn", f"检测到 {name_b} 有空位（剩 {hit_b['remaining']}），正在提交退选 A（{name_a}）…")
                    state.attempts += 1
                    try:
                        drop_res = asyncio.run(
                            client.drop_course(
                                batch_id,
                                tct,
                                str(course_a.get("clazz_id") or ""),
                                str(course_a.get("secret_val") or ""),
                            )
                        )
                    except Exception as exc:  # noqa: BLE001
                        # 严格不重放退 A，防止状态不确定导致重复退课
                        state.status = "failed"
                        state.finished_at = datetime.now().isoformat(timespec="seconds")
                        self._emit(state, "error", f"退选 A 结果不确定（{exc}），已立即停止且不重放，请刷新确认已选列表！")
                        self._notify("⚠️ 东软换课中止（状态不确定）", f"退选 {name_a} 时异常：{exc}\n请立刻登录教务核对已选课程。", "red")
                        return

                    if not drop_res["ok"]:
                        self._emit(state, "warn", f"退选 A 未成功（{drop_res['msg']}），未执行选 B，任务停止以确保安全")
                        state.status = "failed"
                        state.finished_at = datetime.now().isoformat(timespec="seconds")
                        return

                    self._emit(state, "ok", f"退选 A（{name_a}）成功，立刻提交选课 B（{name_b}）…")
                    sel_res = asyncio.run(
                        client.select_course(
                            batch_id, tct, hit_b["clazz_id"], hit_b["secret_val"]
                        )
                    )
                    if sel_res["ok"]:
                        state.succeeded_courses.append(name_b)
                        state.status = "succeeded"
                        state.finished_at = datetime.now().isoformat(timespec="seconds")
                        self._emit(state, "ok", f"✅ A→B 换课成功：{name_a} → {name_b}")
                        self._notify("🎉 东软 A→B 换课成功", f"已退：**{name_a}**\n已选：**{name_b}**", "green")
                    else:
                        state.status = "failed"
                        state.finished_at = datetime.now().isoformat(timespec="seconds")
                        self._emit(state, "error", f"退 A 成功但选 B 失败：{sel_res['msg']}，请立刻前往选课页面处理！")
                        self._notify("⚠️ 东软换课选 B 失败", f"已退 {name_a}，但选 {name_b} 失败：{sel_res['msg']}", "red")
                    return
                if not stop_ev.is_set():
                    state.status = "stopped"
                    state.finished_at = datetime.now().isoformat(timespec="seconds")
                    state.summary = f"换课监控结束（共 {max_rounds} 轮，目标课 B 未出现空位）"

        except Exception as exc:  # noqa: BLE001
            state.status = "failed"
            state.finished_at = datetime.now().isoformat(timespec="seconds")
            self._emit(state, "error", f"任务中止：{exc}")
            self._notify("⚠️ 东软选课任务异常中止", str(exc), "red")

    def _run_interleave_chain_task(
        self,
        *,
        owner_id: int,
        client: NeusoftXkClient,
        sess: dict[str, Any],
        payload: dict[str, Any],
        state: XkTaskState,
        stop_ev: threading.Event,
        pause_ev: threading.Event,
        click_interval: float,
        poll_interval: float,
        maybe_heartbeat: Callable[..., Any],
        resolve_interval: Callable[..., float] | None = None,
        sleep_with_heartbeat: Callable[..., bool] | None = None,
    ) -> None:
        """多轮次同开自动快速切换（防单轮卡死或备选抢空导致全线崩盘）。

        每个循环在全部已开放且未达标的轮次间快速交替切换（如「跨专业选修课」⇄「体育俱乐部选课」），
        每个轮次按备选志愿优先级逐一尝试；某轮次抢够 ``target_count`` 门即标记达标，
        立刻将全部请求火力集中到其余未完成轮次。
        """
        raw_stages = [dict(s) for s in (payload.get("stages") or []) if isinstance(s, dict)]
        batches_by_code = {str(b.get("code") or ""): b for b in (sess.get("batches") or []) if isinstance(b, dict)}
        until_all = bool(payload.get("until_success", True))
        raw_global_rounds = int(payload.get("max_rounds") or 0) if payload.get("max_rounds") not in (None, "") else 50
        global_max_rounds = 0 if (until_all or raw_global_rounds <= 0) else max(1, min(5000, raw_global_rounds))
        early_lead_sec = max(0.0, float(payload.get("early_lead_minutes") or 0.0) * 60.0)

        entries: list[dict[str, Any]] = []
        for idx, stage in enumerate(raw_stages, start=1):
            bid = str(stage.get("batch_id") or "").strip()
            bmeta = batches_by_code.get(bid) or {}
            bname = str(stage.get("batch_name") or bmeta.get("name") or bid)
            sub_mode = str(stage.get("mode") or "targeted").strip().lower()
            tct = str(stage.get("teaching_class_type") or "").strip()
            raw_kw = stage.get("target_keywords") or stage.get("keyword") or ""
            if isinstance(raw_kw, list):
                kw_list = [str(x).strip().lower() for x in raw_kw if str(x).strip()]
            else:
                kw_list = [x.strip().lower() for x in str(raw_kw).replace("，", ",").split(",") if x.strip()]
            pre_targets = [dict(t) for t in (stage.get("targets") or []) if isinstance(t, dict)]
            # target_count: 0 表示本轮所有勾选目标全抢；N>0 表示备选志愿模式，抢够 N 门即本轮达标
            raw_tc = stage.get("target_count")
            target_count = max(0, int(raw_tc)) if raw_tc not in (None, "") else (1 if sub_mode == "any_available" else 0)
            start_dt = _parse_scheduled_start(str(stage.get("scheduled_start") or ""))
            if start_dt is not None and early_lead_sec > 0:
                start_dt = start_dt - timedelta(seconds=early_lead_sec)
            if start_dt is None and stage.get("wait_for_open") is True and bmeta.get("begin_time"):
                try:
                    start_dt = _parse_scheduled_start(str(bmeta["begin_time"]))
                    if start_dt is not None and early_lead_sec > 0:
                        start_dt = start_dt - timedelta(seconds=early_lead_sec)
                except NeusoftXkError:
                    start_dt = None
            end_dt = _parse_scheduled_start(str(stage.get("end_time") or ""))
            batch_end_dt: datetime | None = None
            if bmeta.get("end_time"):
                try:
                    batch_end_dt = _parse_scheduled_start(str(bmeta["end_time"]))
                except NeusoftXkError:
                    batch_end_dt = None
            entries.append(
                {
                    "idx": idx,
                    "bid": bid,
                    "bname": bname,
                    "sub_mode": sub_mode,
                    "tct": tct,
                    "campus": str(sess.get("campus") or "1"),
                    "pre_targets": pre_targets,
                    "kw_list": kw_list,
                    "target_count": target_count,
                    "start_dt": start_dt,
                    "end_dt": end_dt,
                    "batch_end_dt": batch_end_dt,
                    "succeeded": [],
                    "done": False,
                    "closed": False,
                    "not_open": False,
                    "force_refresh": False,
                    "last_refresh": time.monotonic(),
                    "last_not_open_log": 0.0,
                }
            )

        total = len(entries)
        round_desc = "直到全部达标为止" if global_max_rounds == 0 else f"最多 {global_max_rounds} 轮"
        stage_summaries = [
            f"{e['bname']}({_summarize_stage_courses(e['pre_targets'], e['kw_list'])})"
            for e in entries
        ]
        self._emit(
            state,
            "info",
            f"⚡ 启动多轮次同开快速切换：共 {total} 个轮次（{' ⇄ '.join(stage_summaries)}，{round_desc}）",
        )

        active_bound_bid = ""
        last_cd_log = 0.0
        last_switch_at = 0.0
        # 切换不同轮次时的安全冷却（防止频繁 bind_batch 触发教务「请求过快」或强制踢出登录）
        switch_cooldown = max(0.25, float(payload.get("batch_switch_interval_ms") or 1200) / 1000.0)
        rnd = 0
        while not stop_ev.is_set():
            remaining = [e for e in entries if not e["done"] and not e["closed"]]
            if not remaining:
                break
            rnd += 1
            if global_max_rounds > 0 and rnd > global_max_rounds:
                break

            now = datetime.now()
            # 检查是否所有未完成轮次都还没到开抢时间，若是则保活等待最早开抢的轮次
            ready: list[dict[str, Any]] = []
            earliest_wait: tuple[float, str] | None = None
            for e in remaining:
                if e["end_dt"] is not None and now >= e["end_dt"]:
                    e["closed"] = True
                    self._emit(state, "warn", f"轮次【{e['bname']}】已到截止时间，停止切换该轮次")
                    continue
                if e["start_dt"] is not None and now < e["start_dt"]:
                    rem_s = (e["start_dt"] - now).total_seconds()
                    if earliest_wait is None or rem_s < earliest_wait[0]:
                        earliest_wait = (rem_s, e["bname"])
                    continue
                ready.append(e)

            if not ready:
                if earliest_wait is None:
                    break
                rem_s, next_name = earliest_wait
                cd_msg = f"等待最早开抢轮次【{next_name}】（剩余 {_fmt_countdown(rem_s)}，自动保活中）…"
                state.summary = cd_msg
                now_m = time.monotonic()
                if rem_s <= 10 or (now_m - last_cd_log) >= (10.0 if rem_s <= 60 else 30.0):
                    self._emit(state, "info", cd_msg)
                    last_cd_log = now_m
                maybe_heartbeat()
                if self._wait_or_pause(min(2.0, max(0.2, rem_s)), stop_ev, pause_ev):
                    return
                rnd -= 1
                continue

            did_any_attempt = False
            all_not_open_yet = True
            not_open_batches_this_round: set[str] = set()
            for e in ready:
                if stop_ev.is_set() or e["done"] or e["closed"]:
                    continue
                if e["bid"] in not_open_batches_this_round:
                    # 同一轮次的其他卡片本轮已确认尚未开放，避免重复探同一个 batchId
                    continue
                if not maybe_heartbeat(e["bid"]):
                    return
                bid = e["bid"]
                bname = e["bname"]
                state.current_stage = e["idx"]
                state.current_batch_name = bname

                # 严格串行安全切换轮次：若需切往另一轮次，留出安全间隔防止教务踢出或频控
                try:
                    if active_bound_bid != bid:
                        if active_bound_bid and last_switch_at > 0:
                            gap = switch_cooldown - (time.monotonic() - last_switch_at)
                            if gap > 0.05:
                                if self._wait_or_pause(gap, stop_ev, pause_ev):
                                    return
                        e["campus"] = asyncio.run(client.bind_batch(bid))
                        active_bound_bid = bid
                        last_switch_at = time.monotonic()
                        sess["campus"] = e["campus"]
                        sess["active_batch_id"] = bid
                    if not e["tct"]:
                        menus = asyncio.run(client.discover_menus(bid))
                        sess["menus"] = menus
                        pick = next((m for m in menus if m["type"] != "YXKC"), menus[0])
                        e["tct"] = pick["type"]
                except NeusoftXkSessionExpired as exc:
                    active_bound_bid = ""
                    if not self._wait_for_relogin(owner_id, state, stop_ev, str(exc)):
                        return
                    for ent in entries:
                        ent["force_refresh"] = True
                    continue
                except Exception as exc:  # noqa: BLE001
                    self._emit(state, "warn", f"[第{rnd}轮 · {bname}] 切换轮次暂未就绪（{exc}），先切往其他轮次")
                    continue

                tct = e["tct"]
                campus = e["campus"]
                tc = e["target_count"]

                if e["sub_mode"] == "targeted":
                    pre_targets = e["pre_targets"]
                    kw_list = e["kw_list"]
                    need_refresh = (
                        bool(e["force_refresh"])
                        or bool(kw_list)
                        or any(not t.get("secret_val") for t in pre_targets)
                    )
                    # 未开放守候阶段不刷新全量课程表，避免通宵刷爆 clazz/list；已开放后每 60 秒低频刷新一次余量
                    periodic_refresh = (
                        (not e["not_open"])
                        and (time.monotonic() - e["last_refresh"]) >= 60.0
                        and len(pre_targets) > 1
                    )
                    active_targets = list(pre_targets)
                    if need_refresh or periodic_refresh:
                        try:
                            live_rows = asyncio.run(
                                client.fetch_courses(bid, tct, campus=campus, only_available=False, interval_ms=1200)
                            )
                            e["last_refresh"] = time.monotonic()
                            e["force_refresh"] = False
                            by_id = {r["clazz_id"]: r for r in live_rows if r.get("clazz_id")}
                            resolved: list[dict[str, Any]] = []
                            seen_ids: set[str] = set()
                            for t in pre_targets:
                                cid = str(t.get("clazz_id") or "")
                                fresh = by_id.get(cid)
                                if fresh:
                                    if fresh.get("enrolled"):
                                        continue
                                    resolved.append(fresh)
                                    seen_ids.add(cid)
                                elif t.get("secret_val"):
                                    resolved.append(t)
                                    if cid:
                                        seen_ids.add(cid)
                            # 同步最新 secret_val 回 pre_targets
                            e["pre_targets"] = [by_id.get(str(t.get("clazz_id") or ""), t) for t in pre_targets if not (by_id.get(str(t.get("clazz_id") or ""), {}) or {}).get("enrolled")]
                            for kw in kw_list:
                                for r in live_rows:
                                    if r["clazz_id"] in seen_ids or r.get("enrolled"):
                                        continue
                                    hay = f"{r['course_name']} {r['course_no']} {r['teacher']} {r['class_time']}".lower()
                                    if kw in hay and r.get("selectable"):
                                        resolved.append(r)
                                        seen_ids.add(r["clazz_id"])
                            # 有空位的备选优先尝试，避免卡在 0 余量课程上耽误其他备选
                            with_seat = [r for r in resolved if r.get("has_seat") is not False]
                            no_seat = [r for r in resolved if r.get("has_seat") is False]
                            active_targets = with_seat + no_seat
                        except NeusoftXkSessionExpired as exc:
                            active_bound_bid = ""
                            if not self._wait_for_relogin(owner_id, state, stop_ev, str(exc)):
                                return
                            for ent in entries:
                                ent["force_refresh"] = True
                            continue
                        except Exception as exc:  # noqa: BLE001
                            self._emit(state, "warn", f"[第{rnd}轮 · {bname}] 拉取课程失败（{exc}），继续用已有目标尝试")
                            e["last_refresh"] = time.monotonic()

                    if not active_targets:
                        if not pre_targets and not kw_list:
                            e["done"] = True
                        else:
                            self._emit(state, "info", f"[第{rnd}轮 · {bname}] 暂未匹配到待选目标，切往下一轮次")
                        continue

                    for item in active_targets:
                        if stop_ev.is_set() or e["done"] or e["closed"]:
                            break
                        did_any_attempt = True
                        state.attempts += 1
                        cname = str(item.get("course_name") or item.get("clazz_id") or "")
                        ctag = _fmt_course_tag(item)
                        try:
                            res = asyncio.run(
                                client.select_course(
                                    bid, tct, str(item.get("clazz_id") or ""), str(item.get("secret_val") or "")
                                )
                            )
                        except NeusoftXkSessionExpired as exc:
                            active_bound_bid = ""
                            if not self._wait_for_relogin(owner_id, state, stop_ev, str(exc)):
                                return
                            for ent in entries:
                                ent["force_refresh"] = True
                            break
                        except Exception as exc:  # noqa: BLE001
                            # 教务网关 502/503/504 或超时绝不中止任务：退避 2 秒切往下一轮次继续守候
                            if not e["not_open"]:
                                all_not_open_yet = False
                            self._emit(state, "warn", f"[第{rnd}轮 · {bname}] 《{ctag}》教务网关抖动（{exc}），自动退避 2 秒继续运行")
                            if self._wait_or_pause(2.0, stop_ev, pause_ev):
                                return
                            break
                        if res["ok"]:
                            all_not_open_yet = False
                            e["not_open"] = False
                            e["succeeded"].append(cname)
                            state.succeeded_courses.append(f"[{bname}] {cname}")
                            self._emit(state, "ok", f"✅ [{bname}] 选中：《{ctag}》（{res['msg']}）")
                            self._notify(
                                f"🎉 多轮次快切命中 · {bname}",
                                f"轮次：**{bname}**\n课程：**{ctag}**\n结果：{res['msg']}",
                                "green",
                            )
                            # 移出已选教学班；同课程号(KCH)其余平行教学班在后续收到「已选/不能重复」时也会自动移出
                            e["pre_targets"] = [t for t in e["pre_targets"] if t.get("clazz_id") != item.get("clazz_id")]
                            e["kw_list"] = [k for k in e["kw_list"] if k not in cname.lower()]
                            if (tc > 0 and len(e["succeeded"]) >= tc) or (not e["pre_targets"] and not e["kw_list"]):
                                e["done"] = True
                                self._emit(state, "ok", f"🎯 轮次【{bname}】已达标（选中 {len(e['succeeded'])} 门），专注其余轮次！")
                                break
                        elif _is_already_enrolled_course_msg(res["msg"]) or "已选" in res["msg"]:
                            all_not_open_yet = False
                            e["not_open"] = False
                            self._emit(state, "info", f"[第{rnd}轮 · {bname}] 《{ctag}》已选/同门课已有（{res['msg']}），移出队列")
                            e["pre_targets"] = [t for t in e["pre_targets"] if t.get("clazz_id") != item.get("clazz_id")]
                            if not e["pre_targets"] and not e["kw_list"]:
                                e["done"] = True
                                self._emit(state, "ok", f"🎯 轮次【{bname}】全部目标处理完成（共选中 {len(e['succeeded'])} 门）")
                                break
                        elif _is_secret_invalid_msg(res["msg"]):
                            all_not_open_yet = False
                            e["force_refresh"] = True
                            self._emit(state, "warn", f"[第{rnd}轮 · {bname}] 《{ctag}》令牌需刷新（{res['msg']}），下轮自动重拉 secretVal")
                            break
                        elif _is_rate_limit_msg(res["msg"]):
                            all_not_open_yet = False
                            # 遇到「请求过快，请登录后再试」时，自动拉大跨轮切换间隔，退避 3.5 秒后用 heartbeat 确认是否真掉线
                            switch_cooldown = min(4.0, switch_cooldown + 0.8)
                            self._emit(
                                state,
                                "warn",
                                f"[第{rnd}轮 · {bname}] 《{ctag}》触发频控（{res['msg']}），已将切轮间隔调稳至 {switch_cooldown:.1f}s，退避 3.5s 核验会话…",
                            )
                            if self._wait_or_pause(3.5, stop_ev, pause_ev):
                                return
                            try:
                                asyncio.run(client.heartbeat())
                                self._emit(state, "info", "会话核验仍在线，继续稳态轮切抢课！")
                            except NeusoftXkSessionExpired as exc:
                                active_bound_bid = ""
                                if not self._wait_for_relogin(owner_id, state, stop_ev, str(exc)):
                                    return
                                for ent in entries:
                                    ent["force_refresh"] = True
                            except Exception as exc:  # noqa: BLE001
                                self._emit(state, "warn", f"会话核验遇网关波动（{exc}），继续稳态轮切抢课")
                            break
                        elif _is_relogin_msg(res["msg"]):
                            active_bound_bid = ""
                            if not self._wait_for_relogin(owner_id, state, stop_ev, res["msg"]):
                                return
                            for ent in entries:
                                ent["force_refresh"] = True
                            break
                        elif _is_not_open_yet_msg(res["msg"]):
                            # 尚未到开放时间（或老师提前/延后开）：绝不中止，每轮探测滚动记录一条含课程名的日志，一开立刻全速开抢
                            e["not_open"] = True
                            not_open_batches_this_round.add(bid)
                            if e["batch_end_dt"] is not None and datetime.now() >= e["batch_end_dt"]:
                                self._emit(state, "warn", f"轮次【{bname}】已超过结束时间（{res['msg']}），停止该轮次")
                                e["closed"] = True
                            else:
                                batch_targets = [
                                    t
                                    for ent in ready
                                    if ent["bid"] == bid and not ent["done"] and not ent["closed"]
                                    for t in ent["pre_targets"]
                                ]
                                batch_desc = _summarize_stage_courses(batch_targets)
                                wait_msg = f"⏳ [第{rnd}轮 · {bname}] 探测《{ctag}》（本轮待抢：{batch_desc}）→ 尚未开放（{res['msg']}）"
                                self._emit(state, "info", wait_msg)
                            break
                        elif any(k in res["msg"] for k in ("已结束", "选课时间已过")):
                            all_not_open_yet = False
                            if e["batch_end_dt"] is not None and datetime.now() < e["batch_end_dt"]:
                                now_m = time.monotonic()
                                if now_m - e["last_not_open_log"] >= 25.0:
                                    self._emit(state, "info", f"⏳ [{bname}] 《{ctag}》提示「{res['msg']}」，但未到轮次截止时间，继续守候探测…")
                                    e["last_not_open_log"] = now_m
                            else:
                                self._emit(state, "warn", f"轮次【{bname}】提示「{res['msg']}」，停止该轮次并专注其余轮次")
                                e["closed"] = True
                            break
                        elif any(k in res["msg"] for k in ("冲突", "学分超出", "超出选课门数", "不可选")):
                            all_not_open_yet = False
                            e["not_open"] = False
                            self._emit(state, "warn", f"[第{rnd}轮 · {bname}] 跳过《{ctag}》（{res['msg']}），立即试下一备选")
                            e["pre_targets"] = [t for t in e["pre_targets"] if t.get("clazz_id") != item.get("clazz_id")]
                            if not e["pre_targets"] and not e["kw_list"]:
                                e["done"] = True
                                break
                        else:
                            all_not_open_yet = False
                            e["not_open"] = False
                            self._emit(state, "info", f"[第{rnd}轮 · {bname}] 《{ctag}》：{res['msg']}")
                        if self._wait_or_pause(click_interval, stop_ev, pause_ev):
                            return

                elif e["sub_mode"] == "any_available":
                    kw = e["kw_list"][0] if e["kw_list"] else ""
                    want_n = tc if tc > 0 else 1
                    try:
                        rows = asyncio.run(
                            client.fetch_courses(bid, tct, campus=campus, only_available=True, interval_ms=1200)
                        )
                    except NeusoftXkSessionExpired as exc:
                        active_bound_bid = ""
                        if not self._wait_for_relogin(owner_id, state, stop_ev, str(exc)):
                            return
                        for ent in entries:
                            ent["force_refresh"] = True
                        continue
                    except Exception as exc:  # noqa: BLE001
                        self._emit(state, "warn", f"[第{rnd}轮 · {bname}] 查询未满课失败：{exc}，先切其他轮次")
                        continue
                    cands = [
                        r
                        for r in rows
                        if not r["enrolled"]
                        and r["selectable"]
                        and r["has_seat"] is not False
                        and (not kw or kw in f"{r['course_name']} {r['course_no']} {r['teacher']} {r['class_time']}".lower())
                    ]
                    self._emit(state, "info", f"[第{rnd}轮 · {bname}] 未满可选 {len(cands)} 门")
                    for cand in cands:
                        if stop_ev.is_set() or e["done"] or e["closed"]:
                            break
                        did_any_attempt = True
                        state.attempts += 1
                        try:
                            res = asyncio.run(client.select_course(bid, tct, cand["clazz_id"], cand["secret_val"]))
                        except NeusoftXkSessionExpired as exc:
                            active_bound_bid = ""
                            if not self._wait_for_relogin(owner_id, state, stop_ev, str(exc)):
                                return
                            break
                        except Exception as exc:  # noqa: BLE001
                            self._emit(state, "warn", f"[第{rnd}轮 · {bname}] 尝试 {cand['course_name']} 异常：{exc}")
                            continue
                        if res["ok"]:
                            all_not_open_yet = False
                            e["succeeded"].append(cand["course_name"])
                            state.succeeded_courses.append(f"[{bname}] {cand['course_name']}")
                            self._emit(state, "ok", f"✅ [{bname}] 任意未满选中：{cand['course_name']}")
                            self._notify(
                                f"🎉 多轮次快切命中 · {bname}",
                                f"轮次：**{bname}**\n课程：**{cand['course_name']}**",
                                "green",
                            )
                            if len(e["succeeded"]) >= want_n:
                                e["done"] = True
                                break
                        elif _is_not_open_yet_msg(res["msg"]):
                            e["not_open"] = True
                            not_open_batches_this_round.add(bid)
                            break
                        elif _is_rate_limit_msg(res["msg"]):
                            all_not_open_yet = False
                            if self._wait_or_pause(3.5, stop_ev, pause_ev):
                                return
                            break
                        elif _is_relogin_msg(res["msg"]):
                            active_bound_bid = ""
                            if not self._wait_for_relogin(owner_id, state, stop_ev, res["msg"]):
                                return
                            break
                        else:
                            all_not_open_yet = False
                            self._emit(state, "info", f"[第{rnd}轮 · {bname}] 尝试 {cand['course_name']}：{res['msg']}")
                        if self._wait_or_pause(click_interval, stop_ev, pause_ev):
                            return

            if not did_any_attempt or all_not_open_yet:
                # 所有轮次均尚未开放时，优先使用分时段变频间隔（X 前/X 后）；否则按轻柔探测间隔（>=3s）守候
                wait_sec = (
                    resolve_interval(poll_interval, not_open=all_not_open_yet)
                    if resolve_interval is not None
                    else (max(3.0, poll_interval) if all_not_open_yet else poll_interval)
                )
                if sleep_with_heartbeat is not None:
                    if sleep_with_heartbeat(wait_sec, active_bound_bid):
                        return
                elif self._wait_or_pause(wait_sec, stop_ev, pause_ev):
                    return
            elif resolve_interval is not None and payload.get("rate_switch_at"):
                wait_sec = resolve_interval(click_interval, not_open=False)
                if sleep_with_heartbeat is not None:
                    if sleep_with_heartbeat(wait_sec, active_bound_bid):
                        return
                elif self._wait_or_pause(wait_sec, stop_ev, pause_ev):
                    return

        # 全部结束后刷新全轮次已选课程缓存
        try:
            sess["enrolled"] = self._collect_enrolled_across_batches(client, sess)
            self.save_session(owner_id, sess)
        except Exception:  # noqa: BLE001
            pass

        if not stop_ev.is_set():
            done_cnt = sum(1 for e in entries if e["done"])
            state.status = "succeeded" if state.succeeded_courses else "stopped"
            state.finished_at = datetime.now().isoformat(timespec="seconds")
            state.summary = (
                f"多轮次同开快切完成（{done_cnt}/{total} 个轮次达标）：共选中 {len(state.succeeded_courses)} 门"
                + (f"（{'、'.join(state.succeeded_courses)}）" if state.succeeded_courses else "")
            )
            self._notify("📋 东软多轮次同开快切结束", state.summary, "green" if state.succeeded_courses else "blue")

    def _run_chain_task(
        self,
        *,
        owner_id: int,
        client: NeusoftXkClient,
        sess: dict[str, Any],
        payload: dict[str, Any],
        state: XkTaskState,
        stop_ev: threading.Event,
        pause_ev: threading.Event,
        click_interval: float,
        poll_interval: float,
        maybe_heartbeat: Callable[..., Any],
        resolve_interval: Callable[..., float] | None = None,
        sleep_with_heartbeat: Callable[..., bool] | None = None,
    ) -> None:
        """跨轮次自动接力：轮次 A 完成或到截止时间后，自动切换绑定轮次 B 并继续选课。"""
        stages = [dict(s) for s in (payload.get("stages") or []) if isinstance(s, dict)]
        batches_by_code = {str(b.get("code") or ""): b for b in (sess.get("batches") or []) if isinstance(b, dict)}
        total = len(stages)
        self._emit(state, "info", f"启动跨轮次自动接力：共 {total} 个阶段")

        for idx, stage in enumerate(stages, start=1):
            if stop_ev.is_set():
                return
            bid = str(stage.get("batch_id") or "").strip()
            bmeta = batches_by_code.get(bid) or {}
            bname = str(stage.get("batch_name") or bmeta.get("name") or bid)
            sub_mode = str(stage.get("mode") or "targeted").strip().lower()
            tct = str(stage.get("teaching_class_type") or "").strip()
            st_until = bool(stage.get("until_success", payload.get("until_success", False)))
            raw_st_rounds = stage.get("max_rounds", payload.get("max_rounds", 30))
            st_max_rounds = 0 if (st_until or int(raw_st_rounds or 0) <= 0) else max(1, min(5000, int(raw_st_rounds)))
            start_dt = _parse_scheduled_start(str(stage.get("scheduled_start") or ""))
            if start_dt is None and stage.get("wait_for_open") and bmeta.get("begin_time"):
                try:
                    start_dt = _parse_scheduled_start(str(bmeta["begin_time"]))
                except NeusoftXkError:
                    start_dt = None
            end_dt = _parse_scheduled_start(str(stage.get("end_time") or ""))

            state.current_stage = idx
            state.current_batch_name = bname
            self._emit(state, "info", f"═══ 阶段 {idx}/{total}：切换至轮次【{bname}】({sub_mode}) ═══")

            if end_dt is not None and datetime.now() >= end_dt:
                self._emit(state, "warn", f"阶段 {idx}【{bname}】已超过截止时间（{stage.get('end_time')}），直接跳过进入下一轮次")
                continue

            if start_dt is not None:
                while not stop_ev.is_set():
                    remain = (start_dt - datetime.now()).total_seconds()
                    if remain <= 0:
                        break
                    self._emit(state, "info", f"[阶段 {idx}/{total}] 等待轮次【{bname}】开放（剩 {int(remain)} 秒）…")
                    maybe_heartbeat()
                    if self._wait_or_pause(min(2.0, remain), stop_ev, pause_ev):
                        return

            # 自动绑定切换到当前阶段轮次并识别菜单
            try:
                campus = asyncio.run(client.bind_batch(bid))
                sess["campus"] = campus
                sess["active_batch_id"] = bid
                if not tct:
                    menus = asyncio.run(client.discover_menus(bid))
                    sess["menus"] = menus
                    pick = next((m for m in menus if m["type"] != "YXKC"), menus[0])
                    tct = pick["type"]
                self.save_session(owner_id, sess)
                self._emit(state, "info", f"已切换到轮次【{bname}】（校区 {campus}，分类 {tct}）")
            except Exception as exc:  # noqa: BLE001
                self._emit(state, "warn", f"切换轮次【{bname}】失败（{exc}），尝试继续下一阶段")
                continue

            stage_succeeded: list[str] = []

            if sub_mode == "targeted":
                pre_targets = [dict(t) for t in (stage.get("targets") or []) if isinstance(t, dict)]
                raw_kw = stage.get("target_keywords") or stage.get("keyword") or ""
                if isinstance(raw_kw, list):
                    kw_list = [str(x).strip().lower() for x in raw_kw if str(x).strip()]
                else:
                    kw_list = [x.strip().lower() for x in str(raw_kw).replace("，", ",").split(",") if x.strip()]

                rnd = 0
                while not stop_ev.is_set():
                    rnd += 1
                    if st_max_rounds > 0 and rnd > st_max_rounds:
                        break
                    if end_dt is not None and datetime.now() >= end_dt:
                        self._emit(state, "warn", f"轮次【{bname}】到达截止时间，自动切换下一轮次…")
                        break
                    maybe_heartbeat()

                    # 若有关键词目标，或目标缺少 secret_val，实时拉取本轮次课程解析最新 secretVal
                    need_refresh = bool(kw_list) or any(not t.get("secret_val") for t in pre_targets)
                    active_targets = list(pre_targets)
                    if need_refresh:
                        try:
                            live_rows = asyncio.run(
                                client.fetch_courses(bid, tct, campus=campus, only_available=False, interval_ms=1500)
                            )
                        except Exception as exc:  # noqa: BLE001
                            self._emit(state, "warn", f"[阶段 {idx} 第{rnd}轮] 拉取课程失败：{exc}")
                            if self._wait_or_pause(poll_interval, stop_ev, pause_ev):
                                return
                            continue
                        by_id = {r["clazz_id"]: r for r in live_rows if r.get("clazz_id")}
                        resolved: list[dict[str, Any]] = []
                        seen_ids: set[str] = set()
                        for t in pre_targets:
                            cid = str(t.get("clazz_id") or "")
                            fresh = by_id.get(cid)
                            if fresh:
                                if not fresh.get("enrolled"):
                                    resolved.append(fresh)
                                    seen_ids.add(cid)
                            elif t.get("secret_val"):
                                resolved.append(t)
                                if cid:
                                    seen_ids.add(cid)
                        for kw in kw_list:
                            for r in live_rows:
                                if r["clazz_id"] in seen_ids or r.get("enrolled"):
                                    continue
                                hay = f"{r['course_name']} {r['course_no']} {r['teacher']} {r['class_time']}".lower()
                                if kw in hay and r.get("selectable"):
                                    resolved.append(r)
                                    seen_ids.add(r["clazz_id"])
                        active_targets = resolved

                    if not active_targets:
                        self._emit(state, "info", f"[阶段 {idx} 第{rnd}轮] 暂未匹配到待选目标课程，等待重试…")
                        if self._wait_or_pause(poll_interval, stop_ev, pause_ev):
                            return
                        continue

                    batch_closed = False
                    still_pending: list[dict[str, Any]] = []
                    for item in active_targets:
                        if stop_ev.is_set():
                            return
                        if end_dt is not None and datetime.now() >= end_dt:
                            batch_closed = True
                            break
                        state.attempts += 1
                        cname = str(item.get("course_name") or item.get("clazz_id") or "")
                        try:
                            res = asyncio.run(
                                client.select_course(
                                    bid, tct, str(item.get("clazz_id") or ""), str(item.get("secret_val") or "")
                                )
                            )
                        except NeusoftXkSessionExpired as exc:
                            still_pending.append(item)
                            if not self._wait_for_relogin(owner_id, state, stop_ev, str(exc)):
                                return
                            break
                        except Exception as exc:  # noqa: BLE001
                            self._emit(state, "warn", f"[阶段 {idx} 第{rnd}轮] 教务网关抖动（{exc}），2 秒后自动重试")
                            still_pending.append(item)
                            if self._wait_or_pause(2.0, stop_ev, pause_ev):
                                return
                            continue
                        if res["ok"] or "已选" in res["msg"]:
                            stage_succeeded.append(cname)
                            state.succeeded_courses.append(f"[{bname}] {cname}")
                            self._emit(state, "ok", f"✅ [阶段 {idx}] 选中：{cname}（{res['msg']}）")
                            self._notify(
                                f"🎉 跨轮次选课命中（阶段 {idx}/{total}）",
                                f"轮次：**{bname}**\n课程：**{cname}**\n结果：{res['msg']}",
                                "green",
                            )
                            # 已命中目标移出 pre_targets 与对应关键词
                            pre_targets = [t for t in pre_targets if t.get("clazz_id") != item.get("clazz_id")]
                            kw_list = [k for k in kw_list if k not in cname.lower()]
                        elif any(k in res["msg"] for k in ("不在选课时间", "已结束", "选课时间已过")):
                            self._emit(state, "warn", f"轮次【{bname}】提示「{res['msg']}」，准备自动跳往下一轮次")
                            batch_closed = True
                            break
                        else:
                            self._emit(state, "info", f"[阶段 {idx} 第{rnd}轮] {cname}：{res['msg']}")
                            still_pending.append(item)
                        if self._wait_or_pause(click_interval, stop_ev, pause_ev):
                            return

                    if batch_closed or (not pre_targets and not kw_list):
                        break
                    if not still_pending:
                        break

            elif sub_mode == "any_available":
                kw = str(stage.get("keyword") or "").strip().lower()
                rnd = 0
                while not stop_ev.is_set():
                    rnd += 1
                    if st_max_rounds > 0 and rnd > st_max_rounds:
                        break
                    if end_dt is not None and datetime.now() >= end_dt:
                        self._emit(state, "warn", f"轮次【{bname}】到达截止时间，自动切换下一轮次…")
                        break
                    if not maybe_heartbeat(bid):
                        return
                    try:
                        rows = asyncio.run(
                            client.fetch_courses(bid, tct, campus=campus, only_available=True, interval_ms=1500)
                        )
                    except NeusoftXkSessionExpired as exc:
                        if not self._wait_for_relogin(owner_id, state, stop_ev, str(exc)):
                            return
                        continue
                    except Exception as exc:  # noqa: BLE001
                        self._emit(state, "warn", f"[阶段 {idx} 第{rnd}轮] 查表遇网关抖动（{exc}），2 秒后自动重试")
                        if self._wait_or_pause(2.0, stop_ev, pause_ev):
                            return
                        continue
                    cands = [
                        r
                        for r in rows
                        if not r["enrolled"]
                        and r["selectable"]
                        and r["has_seat"] is not False
                        and (not kw or kw in f"{r['course_name']} {r['course_no']} {r['teacher']} {r['class_time']}".lower())
                    ]
                    self._emit(state, "info", f"[阶段 {idx} 第{rnd}轮] 未满可选 {len(cands)} 门")
                    picked = False
                    closed = False
                    for cand in cands:
                        if stop_ev.is_set():
                            return
                        state.attempts += 1
                        res = asyncio.run(client.select_course(bid, tct, cand["clazz_id"], cand["secret_val"]))
                        if res["ok"]:
                            stage_succeeded.append(cand["course_name"])
                            state.succeeded_courses.append(f"[{bname}] {cand['course_name']}")
                            self._emit(state, "ok", f"✅ [阶段 {idx}] 任意未满选中：{cand['course_name']}，准备进入下一轮次")
                            self._notify(
                                f"🎉 跨轮次任意未满命中（阶段 {idx}/{total}）",
                                f"轮次：**{bname}**\n课程：**{cand['course_name']}**",
                                "green",
                            )
                            picked = True
                            break
                        if any(k in res["msg"] for k in ("不在选课时间", "已结束", "选课时间已过")):
                            closed = True
                            break
                        self._emit(state, "info", f"[阶段 {idx}] 尝试 {cand['course_name']}：{res['msg']}")
                        if self._wait_or_pause(click_interval, stop_ev, pause_ev):
                            return
                    if picked or closed:
                        break
                    if self._wait_or_pause(poll_interval, stop_ev, pause_ev):
                        return

            if idx < total:
                self._emit(
                    state,
                    "info",
                    f"阶段 {idx}/{total}【{bname}】结束（本阶段选中 {len(stage_succeeded)} 门），即将自动跳往下一轮次…",
                )

        if not stop_ev.is_set():
            try:
                sess["enrolled"] = self._collect_enrolled_across_batches(client, sess)
                self.save_session(owner_id, sess)
            except Exception:  # noqa: BLE001
                pass
            state.status = "succeeded" if state.succeeded_courses else "stopped"
            state.finished_at = datetime.now().isoformat(timespec="seconds")
            state.summary = (
                f"跨轮次接力全部完成（{total} 个阶段）：共选中 {len(state.succeeded_courses)} 门"
                + (f"（{'、'.join(state.succeeded_courses)}）" if state.succeeded_courses else "")
            )
            self._notify("📋 东软跨轮次自动接力结束", state.summary, "green" if state.succeeded_courses else "blue")


__all__ = [
    "DEFAULT_XK_AES_KEY",
    "DEFAULT_XK_HOST",
    "NeusoftXkClient",
    "NeusoftXkError",
    "NeusoftXkSessionExpired",
    "NeusoftXkSessionManager",
    "NeusoftXkVpnRequired",
    "aes128_ecb_pkcs7_b64",
    "build_course_list_payload",
    "expand_and_normalize_course",
    "parse_xk_json",
]
