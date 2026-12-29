"""东软教务管理系统（``teach.neusoft.edu.cn``，金智 EMAP）协议客户端。

纯标准库实现，不启动浏览器，支持两种登录方式与完整学业数据读取：

1. **账号密码登录**：获取登录页 ``rsaPublicKey`` → 纯 Python RSA PKCS#1 v1.5 加密 →
   ``POST /jwapp/sys/emapfunauth/loginValidate.do``（支持图形验证码兜底）；
2. **企业微信扫码登录**：访问 ``/jwapp/sys/emapfunauth/qyLogin/index.do`` 拉取企业微信
   SSO 二维码图片，后台长轮询 ``/wwopen/sso/l/qrConnect`` 等待扫码确认，拿到
   ``auth_code`` 后自动完成 ``qyLogin/oauth.do`` 回调并持久化会话 Cookie；
3. **学业信息读取**：
   - 学生身份与当前学期（``homeapp/api/home/currentUser.do``）；
   - 全量课程成绩与明细（``cjcx/modules/cjcx/xscjcx.do``，含总评/平时/期中/期末/占比/
     学分/绩点/是否有效，并自动按有效成绩计算总计与分学期加权 GPA、加权均分、已修学分）；
   - 学期课程与上课时间地点（``homeapp/api/home/student/courses.do``）；
   - 学期考试安排（``homeapp/api/home/student/exams.do``）。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kedaibiao.net.http import HttpClient, ResponseNotJson, TransportError

log = logging.getLogger(__name__)

DEFAULT_JW_BASE_URL = "https://teach.neusoft.edu.cn"

#: 教务入口有 WAF（默认 Python UA 会返回 598 Forbidden），必须带标准浏览器头。
BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

_LOGIN_PAGE = "/jwapp/sys/emapfunauth/pages/funauth-login.do"
_LOGIN_VALIDATE = "/jwapp/sys/emapfunauth/loginValidate.do"
_REFRESH_CAPTCHA = "/jwapp/sys/emapfunauth/getRefreshVerifyCode.do"
_QYWX_INDEX = "/jwapp/sys/emapfunauth/qyLogin/index.do"
_HOME_INDEX = "/jwapp/sys/homeapp/index.do"
_CURRENT_USER = "/jwapp/sys/homeapp/api/home/currentUser.do"
_TERMS_LIST = "/jwapp/sys/homeapp/api/home/kb/xnxq.do"
_STUDENT_COURSES = "/jwapp/sys/homeapp/api/home/student/courses.do"
_STUDENT_EXAMS = "/jwapp/sys/homeapp/api/home/student/exams.do"
_CJCX_APP_CONFIG = "/jwapp/sys/funauthapp/api/getAppConfig/cjcx-4768574631264620.do"
_CJCX_SET_ROLE = "/jwapp/sys/jwpubapp/pub/setJwCommonAppRole.do"
_CJCX_QUERY = "/jwapp/sys/cjcx/modules/cjcx/xscjcx.do"


class NeusoftJwError(Exception):
    """教务系统请求或协议错误。"""


class NeusoftJwNotLoggedIn(NeusoftJwError):
    """教务系统未登录或会话已失效。"""


# --------------------------------------------------------------------------
# 纯 Python RSA PKCS#1 v1.5 加密（与前端 rsa-encrypt.js 逐字节等价）
# --------------------------------------------------------------------------


def _der_read_len(buf: bytes, idx: int) -> tuple[int, int]:
    first = buf[idx]
    idx += 1
    if first < 0x80:
        return first, idx
    num_bytes = first & 0x7F
    return int.from_bytes(buf[idx : idx + num_bytes], "big"), idx + num_bytes


def parse_rsa_spki(public_key_b64: str) -> tuple[int, int]:
    """解析 Base64 DER 编码的 SubjectPublicKeyInfo，返回 ``(n, e)``。"""
    der = base64.b64decode(public_key_b64.strip())
    if not der or der[0] != 0x30:
        raise NeusoftJwError("RSA 公钥格式不是有效的 DER SEQUENCE")
    _, pos = _der_read_len(der, 1)
    # 跳过 AlgorithmIdentifier SEQUENCE
    if der[pos] != 0x30:
        raise NeusoftJwError("RSA 公钥缺少 AlgorithmIdentifier")
    alg_len, pos = _der_read_len(der, pos + 1)
    pos += alg_len
    # BIT STRING
    if der[pos] != 0x03:
        raise NeusoftJwError("RSA 公钥缺少 BIT STRING")
    _, pos = _der_read_len(der, pos + 1)
    pos += 1  # unused bits byte (0x00)
    # RSAPublicKey SEQUENCE { modulus INTEGER, publicExponent INTEGER }
    if der[pos] != 0x30:
        raise NeusoftJwError("RSA 公钥内层结构异常")
    _, pos = _der_read_len(der, pos + 1)
    if der[pos] != 0x02:
        raise NeusoftJwError("RSA 公钥缺少模数 INTEGER")
    n_len, pos = _der_read_len(der, pos + 1)
    n = int.from_bytes(der[pos : pos + n_len], "big")
    pos += n_len
    if der[pos] != 0x02:
        raise NeusoftJwError("RSA 公钥缺少指数 INTEGER")
    e_len, pos = _der_read_len(der, pos + 1)
    e = int.from_bytes(der[pos : pos + e_len], "big")
    return n, e


def rsa_encrypt_spki_b64(plaintext: str, public_key_b64: str) -> str:
    """使用教务登录页 ``rsaPublicKey`` 进行 RSA PKCS#1 v1.5 加密并输出 Base64。"""
    n, e = parse_rsa_spki(public_key_b64)
    key_bytes = (n.bit_length() + 7) // 8
    msg = plaintext.encode("utf-8")
    pad_len = key_bytes - len(msg) - 3
    if pad_len < 8:
        raise NeusoftJwError("明文过长，无法使用当前 RSA 公钥加密")
    # 非零随机填充字节
    pad = bytearray()
    while len(pad) < pad_len:
        for b in os.urandom(pad_len - len(pad) + 8):
            if b != 0:
                pad.append(b)
                if len(pad) >= pad_len:
                    break
    em = b"\x00\x02" + bytes(pad) + b"\x00" + msg
    cipher_int = pow(int.from_bytes(em, "big"), e, n)
    return base64.b64encode(cipher_int.to_bytes(key_bytes, "big")).decode("ascii")


def parse_jsonp_or_json(text: str) -> dict[str, Any]:
    """解析企微长轮询返回的 ``jsonpCallback({...})`` 或纯 JSON。"""
    raw = (text or "").strip()
    if not raw:
        return {}
    if not raw.startswith("{"):
        lpar = raw.find("(")
        rpar = raw.rfind(")")
        if lpar >= 0 and rpar > lpar:
            raw = raw[lpar + 1 : rpar].strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def normalize_grade_row(row: dict[str, Any]) -> dict[str, Any]:
    """将 EMAP ``xscjcx`` 原始行整理成前端友好的成绩对象。"""
    credit = _to_float(row.get("XF"))
    gpa = _to_float(row.get("XFJD"))
    score_num = _to_float(row.get("ZCJ"))
    score_str = str(row.get("XSZCJMC") or row.get("DJCJMC") or (row.get("ZCJ") if row.get("ZCJ") is not None else "") or "—")
    valid = str(row.get("SFYX") or "1") == "1"
    passed = str(row.get("SFJG") or "") == "1" or (score_num is not None and score_num >= 60.0)
    usual = str(row.get("PSCJ_DISPLAY") or row.get("PSCJ") or "").strip()
    usual_w = str(row.get("PSCJXS") or "").strip()
    midterm = str(row.get("QZCJ_DISPLAY") or row.get("QZCJ") or "").strip()
    final = str(row.get("QMCJ_DISPLAY") or row.get("QMCJ") or "").strip()
    final_w = str(row.get("QMCJXS") or "").strip()
    lab = str(row.get("SYCJ_DISPLAY") or row.get("SYCJ") or "").strip()
    parts: list[str] = []
    if usual:
        parts.append(f"平时 {usual}" + (f"({usual_w}%)" if usual_w and usual_w != "0" else ""))
    if midterm:
        parts.append(f"期中 {midterm}")
    if final:
        parts.append(f"期末 {final}" + (f"({final_w}%)" if final_w and final_w != "0" else ""))
    if lab:
        parts.append(f"实验 {lab}")

    return {
        "term": str(row.get("XNXQDM") or ""),
        "term_name": str(row.get("XNXQDM_DISPLAY") or row.get("XNXQDM") or ""),
        "course_no": str(row.get("KCH") or row.get("XSKCH") or ""),
        "course_name": str(row.get("KCM") or row.get("XSKCM") or ""),
        "department": str(row.get("KKDWDM_DISPLAY") or ""),
        "score": score_str,
        "score_num": score_num,
        "gpa": gpa,
        "credit": credit,
        "hours": _to_float(row.get("XS")),
        "detail_text": " / ".join(parts) if parts else "—",
        "usual_score": usual,
        "final_score": final,
        "course_nature": str(row.get("KCXZDM_DISPLAY") or ""),
        "course_category": str(row.get("KCLBDM_DISPLAY") or ""),
        "study_mode": str(row.get("CXCKDM_DISPLAY") or ""),
        "passed": passed,
        "valid": valid,
        "exam_date": str(row.get("KSSJ") or row.get("SJKSRQ") or ""),
    }


def summarize_grades(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """按有效成绩（``valid=True``）汇总总 GPA、加权均分、已修学分与分学期统计。"""
    valid_rows = [r for r in rows if r.get("valid", True)]
    # 防止同一课程有多条有效记录，优先保留按时间排在前面的最新有效成绩
    total_courses = len(valid_rows)
    passed_courses = sum(1 for r in valid_rows if r.get("passed"))
    failed_courses = sum(1 for r in valid_rows if not r.get("passed"))

    earned_credits = 0.0
    gpa_credit_sum = 0.0
    gpa_weighted_sum = 0.0
    score_credit_sum = 0.0
    score_weighted_sum = 0.0

    by_term: dict[str, list[dict[str, Any]]] = {}
    for r in valid_rows:
        by_term.setdefault(r.get("term") or "未知学期", []).append(r)
        cr = r.get("credit")
        if isinstance(cr, (int, float)) and cr > 0:
            if r.get("passed"):
                earned_credits += cr
            if isinstance(r.get("gpa"), (int, float)):
                gpa_credit_sum += cr
                gpa_weighted_sum += cr * float(r["gpa"])
            if isinstance(r.get("score_num"), (int, float)):
                score_credit_sum += cr
                score_weighted_sum += cr * float(r["score_num"])

    term_stats: list[dict[str, Any]] = []
    for term_code in sorted(by_term.keys(), reverse=True):
        trows = by_term[term_code]
        t_cr = sum(float(r["credit"]) for r in trows if isinstance(r.get("credit"), (int, float)) and r.get("passed"))
        t_gpa_cr = sum(float(r["credit"]) for r in trows if isinstance(r.get("credit"), (int, float)) and isinstance(r.get("gpa"), (int, float)))
        t_gpa_w = sum(float(r["credit"]) * float(r["gpa"]) for r in trows if isinstance(r.get("credit"), (int, float)) and isinstance(r.get("gpa"), (int, float)))
        t_sc_cr = sum(float(r["credit"]) for r in trows if isinstance(r.get("credit"), (int, float)) and isinstance(r.get("score_num"), (int, float)))
        t_sc_w = sum(float(r["credit"]) * float(r["score_num"]) for r in trows if isinstance(r.get("credit"), (int, float)) and isinstance(r.get("score_num"), (int, float)))
        term_stats.append(
            {
                "term": term_code,
                "term_name": trows[0].get("term_name") or term_code,
                "course_count": len(trows),
                "passed_count": sum(1 for r in trows if r.get("passed")),
                "earned_credits": round(t_cr, 2),
                "weighted_gpa": round(t_gpa_w / t_gpa_cr, 3) if t_gpa_cr > 0 else None,
                "weighted_avg": round(t_sc_w / t_sc_cr, 2) if t_sc_cr > 0 else None,
            }
        )

    return {
        "total_courses": total_courses,
        "all_rows_count": len(rows),
        "passed_courses": passed_courses,
        "failed_courses": failed_courses,
        "earned_credits": round(earned_credits, 2),
        "weighted_gpa": round(gpa_weighted_sum / gpa_credit_sum, 3) if gpa_credit_sum > 0 else None,
        "weighted_avg": round(score_weighted_sum / score_credit_sum, 2) if score_credit_sum > 0 else None,
        "terms": term_stats,
    }


class NeusoftJwClient:
    """东软教务系统（``teach.neusoft.edu.cn``）异步协议客户端。"""

    def __init__(
        self,
        http: HttpClient,
        *,
        base_url: str = DEFAULT_JW_BASE_URL,
        cookie_file: str | Path | None = None,
    ) -> None:
        self._http = http
        self.base_url = base_url.rstrip("/")
        self.cookie_file = Path(cookie_file) if cookie_file else None
        if self.cookie_file and self.cookie_file.is_file():
            try:
                loader = getattr(self._http, "load_cookies", None) or getattr(
                    getattr(self._http, "transport", None), "load_cookies", None
                )
                if callable(loader):
                    loader(self.cookie_file)
            except Exception as exc:  # noqa: BLE001
                log.warning("加载教务系统 Cookie 失败（忽略）: %s", exc)

    def save_cookies(self) -> None:
        if self.cookie_file:
            self.cookie_file.parent.mkdir(parents=True, exist_ok=True)
            saver = getattr(self._http, "save_cookies", None) or getattr(
                getattr(self._http, "transport", None), "save_cookies", None
            )
            if callable(saver):
                saver(self.cookie_file)

    def clear_cookies(self) -> None:
        if self.cookie_file and self.cookie_file.is_file():
            self.cookie_file.unlink(missing_ok=True)

    async def _get(self, path: str, *, params: dict[str, Any] | None = None, timeout: float = 20.0) -> Any:
        url = f"{self.base_url}{path}"
        if params:
            qs = urllib.parse.urlencode({k: str(v) for k, v in params.items() if v is not None and v != ""})
            if qs:
                url = f"{url}?{qs}"
        return await self._http.request("GET", url, headers=BROWSER_HEADERS, timeout=timeout)

    async def _post_form(
        self, path: str, data: dict[str, Any] | None = None, *, timeout: float = 20.0
    ) -> Any:
        url = f"{self.base_url}{path}"
        encoded = urllib.parse.urlencode(
            {k: str(v) for k, v in (data or {}).items() if v is not None}
        ).encode("utf-8")
        headers = {
            **BROWSER_HEADERS,
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
        }
        return await self._http.request("POST", url, headers=headers, body=encoded, timeout=timeout)

    # -- 账号密码登录 -----------------------------------------------------

    async def login_password(
        self,
        username: str,
        password: str,
        *,
        verify_code: str = "",
    ) -> dict[str, Any]:
        """纯 HTTP RSA 登录教务系统。"""
        user = (username or "").strip()
        pwd = password or ""
        if not user or not pwd:
            raise NeusoftJwError("学号和密码不能为空")

        r_page = await self._get(_LOGIN_PAGE)
        m = re.search(r'rsaPublicKey\s*=\s*"([^"]+)"', r_page.text())
        if not m:
            raise NeusoftJwError("教务登录页未找到 RSA 公钥，可能页面已改版")
        pub_key = m.group(1)

        form: dict[str, Any] = {
            "userName": rsa_encrypt_spki_b64(user, pub_key),
            "password": rsa_encrypt_spki_b64(pwd, pub_key),
            "isWeekLogin": "true",
        }
        if verify_code.strip():
            form["verifyCode"] = verify_code.strip()

        r_val = await self._post_form(_LOGIN_VALIDATE, form)
        try:
            body = r_val.json()
        except ResponseNotJson as exc:
            raise NeusoftJwError(f"登录响应异常: {r_val.text()[:160]}") from exc

        validate = str(body.get("validate") or "").strip().lower()
        msg = str(body.get("msg") or "").strip()
        if validate != "success":
            captcha_img = ""
            if "验证码" in msg:
                try:
                    rc = await self._post_form(_REFRESH_CAPTCHA, {})
                    raw_path = rc.text().strip().strip('"')
                    if raw_path:
                        captcha_img = (
                            raw_path
                            if raw_path.startswith(("http://", "https://", "data:"))
                            else f"{self.base_url}/jwapp/sys/emapfunauth/{raw_path.lstrip('./')}"
                        )
                except Exception:  # noqa: BLE001
                    pass
            return {
                "ok": False,
                "needs_captcha": "验证码" in msg,
                "captcha_image": captcha_img,
                "error": msg or "教务系统登录失败（请检查学号或密码）",
            }

        # 建立 homeapp 会话并拉取用户信息
        await self._get(_HOME_INDEX)
        profile = await self.fetch_profile()
        if not profile.get("logged_in"):
            raise NeusoftJwError("登录校验通过但未能建立教务会话")
        self.save_cookies()
        return {"ok": True, "profile": profile}

    # -- 学业信息查询 -----------------------------------------------------

    async def fetch_profile(self) -> dict[str, Any]:
        """获取当前登录学生信息与当前学期；未登录返回 ``logged_in=False``。"""
        resp = await self._get(_CURRENT_USER)
        try:
            payload = resp.json()
        except ResponseNotJson:
            return {"logged_in": False}
        if not isinstance(payload, dict) or str(payload.get("code")) != "0":
            return {"logged_in": False}
        data = payload.get("datas") or {}
        if not isinstance(data, dict) or not (data.get("userId") or data.get("userName")):
            return {"logged_in": False}
        welcome = data.get("welcomeInfo") if isinstance(data.get("welcomeInfo"), dict) else {}
        groups = data.get("userGroups") if isinstance(data.get("userGroups"), list) else []
        role_name = str((groups[0] or {}).get("roleName") or "") if groups else ""
        return {
            "logged_in": True,
            "user_id": str(data.get("userId") or ""),
            "name": str(data.get("userName") or ""),
            "user_type": str(data.get("userType") or "student"),
            "role": role_name,
            "current_term": str(welcome.get("xnxqdm") or ""),
            "current_term_name": str(welcome.get("xnxqmc") or ""),
            "current_week": welcome.get("classWeek"),
            "date_text": str(welcome.get("date") or ""),
        }

    async def fetch_terms(self) -> list[dict[str, str]]:
        resp = await self._get(_TERMS_LIST)
        try:
            payload = resp.json()
        except ResponseNotJson as exc:
            raise NeusoftJwNotLoggedIn("教务会话已失效，请重新登录") from exc
        if str(payload.get("code")) != "0":
            return []
        out: list[dict[str, str]] = []
        for item in payload.get("datas") or []:
            if not isinstance(item, dict):
                continue
            code = str(item.get("itemCode") or "").strip()
            if code:
                out.append({"code": code, "name": str(item.get("itemName") or code)})
        return out

    async def fetch_grades(self, term_code: str = "") -> dict[str, Any]:
        """拉取全量（或指定学期）成绩明细，并计算加权 GPA 与学分汇总。"""
        # 初始化成绩查询应用角色上下文（EMAP 必需步骤，否则 xscjcx.do 可能 404/空）
        await self._get(_CJCX_APP_CONFIG)
        await self._post_form(_CJCX_SET_ROLE, {})

        query_setting: list[dict[str, Any]] = []
        if term_code.strip():
            query_setting.append(
                {
                    "name": "XNXQDM",
                    "value": term_code.strip(),
                    "linkOpt": "and",
                    "builder": "m_value_equal",
                }
            )
        resp = await self._post_form(
            _CJCX_QUERY,
            {
                "querySetting": json.dumps(query_setting, ensure_ascii=False),
                "*order": "-XNXQDM,-KCH,-KXH",
                "pageSize": 300,
                "pageNumber": 1,
            },
        )
        try:
            payload = resp.json()
        except ResponseNotJson as exc:
            raise NeusoftJwNotLoggedIn("教务会话已失效，请重新登录") from exc
        if str(payload.get("code")) != "0":
            raise NeusoftJwError(f"查询成绩失败: {payload.get('msg') or payload.get('code')}")
        raw_rows = (((payload.get("datas") or {}).get("xscjcx") or {}).get("rows")) or []
        grades = [normalize_grade_row(r) for r in raw_rows if isinstance(r, dict)]
        stats = summarize_grades(grades)
        return {"grades": grades, "stats": stats}

    async def fetch_courses(self, term_code: str) -> list[dict[str, Any]]:
        if not term_code:
            return []
        resp = await self._get(_STUDENT_COURSES, params={"termCode": term_code})
        try:
            payload = resp.json()
        except ResponseNotJson as exc:
            raise NeusoftJwNotLoggedIn("教务会话已失效，请重新登录") from exc
        if str(payload.get("code")) != "0":
            return []
        out: list[dict[str, Any]] = []
        for row in payload.get("datas") or []:
            if not isinstance(row, dict):
                continue
            out.append(
                {
                    "course_no": str(row.get("courseNo") or ""),
                    "course_name": str(row.get("courseName") or ""),
                    "credit": _to_float(row.get("credit")),
                    "hours": str(row.get("creditHours") or ""),
                    "class_id": str(row.get("classId") or ""),
                    "schedule": str(row.get("classDateAndPlace") or ""),
                    "exam_date": str(row.get("examDate") or ""),
                    "exam_place": str(row.get("examPlace") or ""),
                }
            )
        return out

    async def fetch_exams(self, term_code: str) -> list[dict[str, Any]]:
        if not term_code:
            return []
        resp = await self._get(_STUDENT_EXAMS, params={"termCode": term_code})
        try:
            payload = resp.json()
        except ResponseNotJson as exc:
            raise NeusoftJwNotLoggedIn("教务会话已失效，请重新登录") from exc
        if str(payload.get("code")) != "0":
            return []
        out: list[dict[str, Any]] = []
        for row in payload.get("datas") or []:
            if not isinstance(row, dict):
                continue
            out.append(
                {
                    "course_no": str(row.get("courseNo") or ""),
                    "course_name": str(row.get("courseName") or ""),
                    "exam_type": str(row.get("examType") or ""),
                    "week": row.get("week"),
                    "time": str(row.get("examTimeDescription") or row.get("examDate") or ""),
                    "place": str(row.get("examPlace") or ""),
                    "seat_no": str(row.get("examSeatNo") or ""),
                }
            )
        return out

    async def fetch_overview(self, *, term_code: str = "") -> dict[str, Any]:
        """一次性拉取学生身份 + 全量成绩/GPA + 选定学期课表与考试安排。"""
        profile = await self.fetch_profile()
        if not profile.get("logged_in"):
            raise NeusoftJwNotLoggedIn("教务系统尚未登录或会话已过期")
        active_term = term_code.strip() or profile.get("current_term") or ""
        grade_bundle = await self.fetch_grades()
        courses = await self.fetch_courses(active_term) if active_term else []
        exams = await self.fetch_exams(active_term) if active_term else []
        self.save_cookies()
        # 从成绩里的学期 + 当前学期生成可选学期列表（避免拉出 2029-2030 这种未来空学期）
        term_map: dict[str, str] = {}
        if profile.get("current_term"):
            term_map[profile["current_term"]] = profile.get("current_term_name") or profile["current_term"]
        for t in grade_bundle["stats"]["terms"]:
            term_map[t["term"]] = t["term_name"]
        terms = [{"code": k, "name": term_map[k]} for k in sorted(term_map.keys(), reverse=True)]
        return {
            "logged_in": True,
            "profile": profile,
            "active_term": active_term,
            "terms": terms,
            "stats": grade_bundle["stats"],
            "grades": grade_bundle["grades"],
            "courses": courses,
            "exams": exams,
        }


# --------------------------------------------------------------------------
# 企业微信扫码登录会话管理（后台长轮询，前端无阻塞短轮询状态）
# --------------------------------------------------------------------------


@dataclass(slots=True)
class WeComQRSession:
    sid: str
    owner_id: int
    cookie_file: Path
    base_url: str
    qr_image: str
    corp_name: str
    app_name: str
    key: str
    appid: str
    state: str
    redirect_uri: str
    referer: str
    http: HttpClient
    status: str = "waiting"  # waiting | scanned | succeeded | expired | canceled | error
    message: str = "请使用企业微信扫描二维码登录"
    profile: dict[str, Any] | None = None
    created_at: float = field(default_factory=time.monotonic)
    _stop: threading.Event = field(default_factory=threading.Event)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "sid": self.sid,
            "status": self.status,
            "message": self.message,
            "qr_image": self.qr_image,
            "corp_name": self.corp_name,
            "app_name": self.app_name,
            "profile": self.profile,
        }


class WeComQRManager:
    """管理并发的企业微信扫码登录会话，纯 HTTP 完成 OAuth 回调与 Cookie 落盘。"""

    def __init__(self, *, base_url: str = DEFAULT_JW_BASE_URL) -> None:
        self.base_url = base_url.rstrip("/")
        self._lock = threading.Lock()
        self._sessions: dict[str, WeComQRSession] = {}

    def start(self, *, owner_id: int, cookie_file: Path) -> dict[str, Any]:
        self._gc()
        http = HttpClient()

        async def _init() -> WeComQRSession:
            r = await http.request("GET", f"{self.base_url}{_QYWX_INDEX}", headers=BROWSER_HEADERS, timeout=15.0)
            m = re.search(r"window\.settings\s*=\s*(\{.*?\});", r.text(), re.S)
            if not m:
                raise NeusoftJwError("未能从企业微信授权页解析扫码参数")
            settings = json.loads(m.group(1))
            key = str(settings.get("key") or "").strip()
            qr_url = str(settings.get("qrUrl") or "").strip()
            if not key or not qr_url:
                raise NeusoftJwError("企业微信扫码参数缺少 key 或 qrUrl")
            if qr_url.startswith("//"):
                qr_url = "https:" + qr_url
            r_qr = await http.request("GET", qr_url, headers={**BROWSER_HEADERS, "Referer": r.url}, timeout=15.0)
            if not r_qr.ok or not r_qr.body:
                raise NeusoftJwError("获取企业微信二维码图片失败")
            qr_b64 = "data:image/png;base64," + base64.b64encode(r_qr.body).decode("ascii")
            return WeComQRSession(
                sid=uuid.uuid4().hex[:12],
                owner_id=owner_id,
                cookie_file=cookie_file,
                base_url=self.base_url,
                qr_image=qr_b64,
                corp_name=str((settings.get("userInfo") or {}).get("corp_name") or "东软教务"),
                app_name=str((settings.get("appInfo") or {}).get("name") or "金智教务系统"),
                key=key,
                appid=str(settings.get("appid") or ""),
                state=str(settings.get("state") or ""),
                redirect_uri=str(settings.get("redirect_uri") or ""),
                referer=r.url,
                http=http,
            )

        sess = asyncio.run(_init())
        with self._lock:
            self._sessions[sess.sid] = sess
        threading.Thread(
            target=self._poll_loop,
            args=(sess,),
            name=f"kedaibiao-jw-qr-{sess.sid}",
            daemon=True,
        ).start()
        return sess.to_public_dict()

    def get(self, sid: str) -> dict[str, Any] | None:
        with self._lock:
            sess = self._sessions.get(sid)
            return sess.to_public_dict() if sess else None

    def cancel(self, sid: str) -> bool:
        with self._lock:
            sess = self._sessions.get(sid)
        if not sess:
            return False
        sess._stop.set()
        if sess.status in ("waiting", "scanned"):
            sess.status = "canceled"
            sess.message = "已取消扫码登录"
        return True

    def _gc(self) -> None:
        now = time.monotonic()
        with self._lock:
            stale = [k for k, s in self._sessions.items() if now - s.created_at > 600]
            for k in stale:
                self._sessions[k]._stop.set()
                del self._sessions[k]

    def _poll_loop(self, sess: WeComQRSession) -> None:
        last_status = "QRCODE_SCAN_NEVER"
        deadline = time.monotonic() + 240.0
        while not sess._stop.is_set() and time.monotonic() < deadline:
            try:
                poll_url = (
                    "https://open.work.weixin.qq.com/wwopen/sso/l/qrConnect?"
                    + urllib.parse.urlencode({"key": sess.key, "lastStatus": last_status})
                )
                r = asyncio.run(
                    sess.http.request(
                        "GET",
                        poll_url,
                        headers={**BROWSER_HEADERS, "Referer": sess.referer},
                        timeout=18.0,
                    )
                )
                data = parse_jsonp_or_json(r.text())
                st = str(data.get("status") or "").strip()
                if not st:
                    continue
                last_status = st
                if st == "QRCODE_SCAN_ING":
                    sess.status = "scanned"
                    sess.message = "已扫码，请在手机企业微信上点击「确认登录」"
                elif st == "QRCODE_SCAN_SUCC":
                    auth_code = str(data.get("auth_code") or "").strip()
                    if not auth_code:
                        sess.status = "error"
                        sess.message = "扫码成功但未收到 auth_code"
                        return
                    self._finish_oauth(sess, auth_code)
                    return
                elif st in ("QRCODE_SCAN_FAIL", "QRCODE_SCAN_ERR"):
                    sess.status = "expired"
                    sess.message = "二维码已过期或取消，请点击刷新二维码重试"
                    return
            except TransportError:
                # 企微长轮询超时属于正常保活，继续下一轮
                continue
            except Exception as exc:  # noqa: BLE001
                log.warning("企微扫码长轮询异常: %s", exc)
                sess.status = "error"
                sess.message = f"扫码监听异常: {exc}"
                return
        if sess.status in ("waiting", "scanned"):
            sess.status = "expired"
            sess.message = "二维码已超时，请重新获取"

    def _finish_oauth(self, sess: WeComQRSession, auth_code: str) -> None:
        async def _complete() -> dict[str, Any]:
            sep = "&" if "?" in sess.redirect_uri else "?"
            cb_url = (
                f"{sess.redirect_uri}{sep}"
                + urllib.parse.urlencode(
                    {
                        "code": auth_code,
                        "state": sess.state,
                        "appid": sess.appid,
                        "auth_source": "SOURCE_FROM_WEWORK",
                    }
                )
            )
            await sess.http.request("GET", cb_url, headers=BROWSER_HEADERS, timeout=20.0)
            client = NeusoftJwClient(
                sess.http, base_url=sess.base_url, cookie_file=sess.cookie_file
            )
            await client._get(_HOME_INDEX)
            profile = await client.fetch_profile()
            if not profile.get("logged_in"):
                raise NeusoftJwError("企业微信授权回调完成，但未能进入教务系统会话")
            client.save_cookies()
            return profile

        try:
            profile = asyncio.run(_complete())
            sess.profile = profile
            sess.status = "succeeded"
            sess.message = f"欢迎，{profile.get('name') or profile.get('user_id')}"
        except Exception as exc:  # noqa: BLE001
            log.warning("企业微信 OAuth 回调失败: %s", exc)
            sess.status = "error"
            sess.message = f"企业微信登录收尾失败: {exc}"


__all__ = [
    "BROWSER_HEADERS",
    "DEFAULT_JW_BASE_URL",
    "NeusoftJwClient",
    "NeusoftJwError",
    "NeusoftJwNotLoggedIn",
    "WeComQRManager",
    "WeComQRSession",
    "normalize_grade_row",
    "parse_jsonp_or_json",
    "parse_rsa_spki",
    "rsa_encrypt_spki_b64",
    "summarize_grades",
]
