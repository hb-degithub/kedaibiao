"""交互式登录会话：支持密码+验证码登录、纯短信验证码登录（免密码）与实时人机验证中继。

## 为什么需要它

很多平台的登录会弹验证码（图片码 / 短信码 / 滑块）。仓库的纪律是**不硬闯**，
但直接抛「请去浏览器登录」对用户也不好用 —— 尤其他可能根本不在服务器旁边。

这里做的是「一个后台浏览器 + 一个会话」，支持两条入口模式：

1. **密码+验证码模式（``mode="password"``）**：
   - 打开登录页、填账号密码、点登录；
   - 弹图片验证码时先尝试识别（最多 ``AUTO_RETRIES`` 次），不成功转 ``manual_captcha`` 交人工；
2. **短信验证码模式（``mode="sms"``，免密码）**：
   - 打开登录页、切换到「验证码登录」标签、勾选协议、填手机号、点「获取短信验证码」；
   - 若平台弹出图形验证码 → 状态转 ``manual_captcha``，由用户输入图形码；
   - 若平台弹出滑块/点选人机验证 → 状态转 ``manual_verify``，控制台展示实时画面并把用户自己的
     鼠标/触摸拖动原样转发到页面完成验证（**不绕过、不代过**）；
   - 收到短信后用户在控制台填短信码提交 → 登录成功状态转 ``done``；
3. 登录成功 → 调用方通过 :meth:`LoginSessionManager.extract_session` 拿到完整浏览器
   cookie 与 localStorage，落盘成各平台适配器可直接复用的会话文件。

## 会话是线程 + 事件循环

Playwright 的异步对象绑定在创建它的事件循环上，不能每次请求 ``asyncio.run``。
所以每个会话一个后台线程（自带 loop），控制台通过线程安全的方法下发命令：
``submit_code`` / ``send_sms`` / ``submit_sms`` / ``pointer_event`` / ``live_frame`` /
``refresh`` / ``extract_session`` / ``snapshot``。

## 边界

- 只做**用户本人账号**的登录，不做批量、不做绕过风控；
- 短信模式下遇到人机验证一律交由用户在控制台实时画面里亲手完成；
- 会话有 TTL（默认 5 分钟），过期自动关浏览器，避免留下僵尸进程。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

#: 会话闲置多久自动关闭（秒）
SESSION_TTL = 300.0

#: 自动识别最多重试几次。错码会让平台刷新验证码，撞多了会加重风控。
AUTO_RETRIES = 2

#: 交互式登录浏览器的默认视口（兼顾清晰度与控制台抽屉实时交互体验）
DEFAULT_VIEWPORT = (1280, 800)

#: 非支持短信登录的平台说明（均已实测核验官方登录页）
UNSUPPORTED_SMS_REASONS: dict[str, str] = {
    "pinco": "希沃品课网页端仅提供「扫码登录 / 希沃账号密码登录 / 机构登录」，无短信验证码登录入口。",
    "neusoft": "东软智慧教育登录页仅提供「学校 + 学号/职工号 + 密码」登录，无短信验证码登录入口（且 App 接口已免验证码）。",
    "pigai": "批改网仅提供「账号密码」与第三方合作登录，官方无短信验证码登录功能。",
}


@dataclass(slots=True)
class LoginSpec:
    """一个平台的登录页描述（**只写已核实的 DOM**，没核实的不猜）。"""

    platform: str
    url: str
    username_selector: str
    password_selector: str
    submit_selector: str
    #: 验证码图片的候选选择器（按顺序试，取第一个有内容的）
    captcha_image_selectors: tuple[str, ...] = ()
    #: 验证码输入框的候选选择器
    captcha_input_selectors: tuple[str, ...] = ()
    #: 短信登录入口 / 获取验证码按钮（按文本点）
    sms_entry_text: tuple[str, ...] = ()
    sms_send_text: tuple[str, ...] = ()
    #: 登录成功的判据（页面正文包含任一且不含登录页标记）
    success_markers: tuple[str, ...] = ()
    #: 登录页特征（出现说明还没登进去）
    login_markers: tuple[str, ...] = ("用户登录", "登录", "密码")
    # -- 以下为短信验证码登录扩展字段（均有安全默认值，兼容旧构造方式） --
    #: 该平台官方登录页是否支持短信验证码登录
    sms_supported: bool = False
    #: 短信登录直达 URL（留空则复用 url 后切标签）
    sms_url: str = ""
    #: 切换到短信登录标签的选择器（优先于 sms_entry_text）
    sms_tab_selectors: tuple[str, ...] = ()
    #: 短信登录的手机号输入框候选选择器
    sms_phone_selectors: tuple[str, ...] = ()
    #: 短信验证码输入框候选选择器
    sms_code_selectors: tuple[str, ...] = ()
    #: 发送短信验证码按钮候选选择器
    sms_send_selectors: tuple[str, ...] = ()
    #: 短信登录提交按钮候选选择器（留空回退 submit_selector）
    sms_submit_selectors: tuple[str, ...] = ()
    #: 登录前需要勾选的协议复选框（只勾选当前可见的）
    agreement_selectors: tuple[str, ...] = ()
    #: 图形验证码弹窗里的确认按钮候选选择器
    captcha_confirm_selectors: tuple[str, ...] = ()
    #: 人机验证弹窗（极验滑块 / 超星滑块等）可见检测选择器
    human_verify_selectors: tuple[str, ...] = ()
    #: 登录页错误提示条选择器
    error_selectors: tuple[str, ...] = ()
    #: 登录成功后 URL 不应再包含这些片段（用于辅助判登）
    success_url_excludes: tuple[str, ...] = ()
    #: 登录成功后上下文里应出现的关键会话 cookie（任一或全部，配合 URL 判登）
    success_cookie_names: tuple[str, ...] = ()
    #: 给前端向导展示的平台短信登录提示
    sms_note: str = ""


#: 已核实的平台登录页。**只放实测过的选择器**；没有的平台先不进来。
SPECS: dict[str, LoginSpec] = {
    "chaoxing": LoginSpec(
        platform="chaoxing",
        url=(
            "https://passport2.chaoxing.com/login"
            "?fid=&newversion=true&refer=https%3A%2F%2Fi.chaoxing.com"
        ),
        username_selector="#phone",
        password_selector="#pwd",
        submit_selector="#loginBtn",
        captcha_image_selectors=(
            "#captcha img",
            "img#captchaImg",
            "img[src*='captcha']",
            "img[src*='vcode']",
            ".captcha img",
        ),
        captcha_input_selectors=(
            "#vcode",
            "input[name='vcode']",
            "input#captcha",
            "input[name='captcha']",
            "input[placeholder*='图形']",
            "input[placeholder*='验证码']",
        ),
        sms_entry_text=("验证码登录", "短信登录"),
        sms_send_text=("获取验证码", "发送验证码", "重新获取"),
        success_markers=("课程", "收件箱", "小组", "云盘"),
        sms_supported=True,
        sms_url=(
            "https://passport2.chaoxing.com/login"
            "?loginType=2&newversion=true&fid=-1&refer=https%3A%2F%2Fi.chaoxing.com"
        ),
        sms_phone_selectors=("#phone", "input[name='user_mobile']", "input[placeholder*='手机']"),
        sms_code_selectors=("#vercode", "input.ipt-code", "input[placeholder*='验证码']"),
        sms_send_selectors=("#sendCodeBtn", "a.get-code"),
        sms_submit_selectors=("#loginBtn",),
        human_verify_selectors=(
            "#eject",
            ".geetest_panel_box",
            ".geetest_popup_box",
            ".geetest_widget",
            ".geetest_panel",
            ".yidun_modal",
            "#cx_imgBg",
            ".cx_rightBtn",
        ),
        error_selectors=("#err-txt", "#phoneMsg", "#pwdMsg", "#vercodeMsg", ".err-tip", ".err-txt"),
        success_url_excludes=("passport2.chaoxing.com",),
        success_cookie_names=("_uid", "uf"),
        sms_note="使用学习通绑定手机号接收短信验证码登录（免密码）；若弹出安全验证可在下方实时画面中手动完成。",
    ),
    "unipus": LoginSpec(
        platform="unipus",
        url="https://uai.unipus.cn/portal/sso/login",
        username_selector="#username",
        password_selector="#password",
        submit_selector="button.usso-btn-primary",
        captcha_image_selectors=(
            "img[src*='captcha']",
            "img[src*='image_captcha']",
            ".captcha img",
            ".usso-modal img[src^='data:image']",
        ),
        captcha_input_selectors=(
            "input[placeholder*='图形']",
            "input[placeholder*='图片']",
            "input[name='captcha']",
            "input[placeholder*='验证码']",
        ),
        sms_entry_text=("验证码登录",),
        sms_send_text=("获取短信验证码", "获取验证码"),
        success_markers=("我的课程", "学习中心", "书架", "待办", "课程"),
        login_markers=("密码登录", "验证码登录", "获取短信验证码"),
        sms_supported=True,
        sms_tab_selectors=("#rc-tabs-0-tab-2",),
        sms_phone_selectors=("#phone", "input[placeholder*='手机号']"),
        sms_code_selectors=("#code", "input[placeholder*='短信验证码']"),
        sms_send_selectors=("span.usso-addon a", ".usso-addon a"),
        sms_submit_selectors=("button.usso-btn-primary",),
        agreement_selectors=("#agreement", "input.usso-checkbox-input[type='checkbox']"),
        human_verify_selectors=(
            ".geetest_panel_box",
            ".geetest_popup_box",
            ".geetest_widget",
            ".geetest_panel",
            ".geetest_holder",
            ".geetest_wind",
        ),
        error_selectors=(
            ".usso-message-notice-content",
            ".usso-form-item-explain-error",
            ".ant-message-notice-content",
            ".err-tip",
        ),
        success_url_excludes=("/portal/sso/login", "sso.unipus.cn"),
        success_cookie_names=("jwt",),
        sms_note="U校园 AI 版支持手机短信验证码登录；点击获取若弹出极验滑块，直接在下方实时画面中手动拖动完成即可。",
    ),
    "itest": LoginSpec(
        platform="itest",
        url="https://itestcloud.unipus.cn/utest/itest/login",
        username_selector="input[name='username']",
        password_selector="input[name='password']",
        submit_selector="#login",
        captcha_image_selectors=(
            "img[src*='captcha']",
            "img[src*='image_captcha']",
            ".captcha img",
        ),
        captcha_input_selectors=(
            "input[placeholder*='图形']",
            "input[placeholder*='图片']",
            "input[name='captcha']",
            "input[placeholder*='验证码']",
        ),
        sms_entry_text=("验证码登录",),
        sms_send_text=("获取短信验证码", "获取验证码"),
        success_markers=("我的考试", "班级测试", "进入考试", "在线测评", "考试列表"),
        login_markers=("密码登录", "验证码登录", "获取短信验证码"),
        sms_supported=True,
        sms_phone_selectors=("#phone", "input[name='phone']", "input[placeholder*='手机号']"),
        sms_code_selectors=("#sms-code", "input[name='code']", "input[placeholder*='短信验证码']"),
        sms_send_selectors=("button.get-auth-code", ".get-code button"),
        sms_submit_selectors=("#login", "button.btn-login"),
        agreement_selectors=("input[type='checkbox']:not([name='rememberMe'])",),
        human_verify_selectors=(
            ".geetest_panel_box",
            ".geetest_popup_box",
            ".geetest_widget",
            ".geetest_panel",
            ".geetest_holder",
            ".geetest_wind",
        ),
        error_selectors=(
            ".error-msg",
            ".err-tip",
            ".alert-danger",
            ".layui-layer-content",
            ".toast",
        ),
        success_url_excludes=("sso.unipus.cn", "/utest/itest/login"),
        success_cookie_names=("jwt", "iTSsiD"),
        sms_note="iTEST 走外研社 SSO 短信验证码登录；点击获取若弹出极验滑块，直接在下方实时画面中手动拖动完成即可。",
    ),
}


def sms_supported_platforms() -> list[str]:
    """返回所有已核实支持短信验证码登录的平台名。"""
    return [name for name, spec in SPECS.items() if spec.sms_supported]


def sms_platform_catalog(all_platforms: list[str] | tuple[str, ...] | None = None) -> list[dict[str, Any]]:
    """汇总各平台的短信验证码登录能力与说明，供控制台前端动态展示。"""
    names = list(all_platforms) if all_platforms is not None else sorted(
        set(SPECS) | set(UNSUPPORTED_SMS_REASONS)
    )
    out: list[dict[str, Any]] = []
    for name in names:
        spec = SPECS.get(name)
        if spec is not None and spec.sms_supported:
            out.append({
                "platform": name,
                "supported": True,
                "note": spec.sms_note or "支持手机短信验证码登录（免密码）。",
                "may_need_verify": bool(spec.human_verify_selectors or spec.captcha_image_selectors),
            })
        else:
            out.append({
                "platform": name,
                "supported": False,
                "note": UNSUPPORTED_SMS_REASONS.get(name, "该平台官方登录页暂不支持短信验证码登录。"),
                "may_need_verify": False,
            })
    return out


def normalize_browser_cookies(cookies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把 Playwright 导出的 cookie 规范化成 ``UrllibTransport.load_cookies`` 兼容格式。

    关键点：Playwright 会话 cookie 的 ``expires`` 为 ``-1``，直接塞进 Python
    ``http.cookiejar.Cookie`` 会被判定成 1969 年已过期而丢弃；必须转为 ``None``。
    """
    normalized: list[dict[str, Any]] = []
    for item in cookies or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        domain = str(item.get("domain") or "").strip()
        if not name or not domain:
            continue
        raw_exp = item.get("expires")
        expires: int | None = None
        if raw_exp not in (None, ""):
            try:
                exp_val = float(raw_exp)
                if exp_val > 0:
                    expires = int(exp_val)
            except (TypeError, ValueError):
                expires = None
        normalized.append({
            "domain": domain,
            "path": str(item.get("path") or "/"),
            "name": name,
            "value": str(item.get("value") or ""),
            "secure": bool(item.get("secure")),
            "expires": expires,
        })
    return normalized


class LoginSessionError(RuntimeError):
    def __init__(self, message: str, *, kind: str = "login_failed") -> None:
        super().__init__(message)
        self.kind = kind


@dataclass(slots=True)
class SessionState:
    """给控制台看的只读快照。"""

    session_id: str
    platform: str
    #: starting / auto_captcha / manual_captcha / manual_verify / manual_sms / done / failed / cancelled
    state: str = "starting"
    message: str = ""
    screenshot: bytes = b""
    attempts: int = 0
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    #: password / sms
    mode: str = "password"
    username: str = ""
    sms_sent: bool = False
    needs_verify: bool = False

    def public(self, *, include_image: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "session_id": self.session_id,
            "platform": self.platform,
            "mode": self.mode,
            "username": self.username,
            "state": self.state,
            "message": self.message,
            "attempts": self.attempts,
            "sms_sent": self.sms_sent,
            "needs_verify": self.needs_verify,
            "expires_in": max(0, int(SESSION_TTL - (time.time() - self.updated_at))),
        }
        if include_image and self.screenshot:
            data["image_b64"] = base64.b64encode(self.screenshot).decode("ascii")
        return data


def _b64_png(data: bytes) -> str:
    return base64.b64encode(data or b"").decode("ascii")


class InteractiveLogin:
    """一次登录会话（在**一个**事件循环里跑，别跨循环调它）。"""

    def __init__(
        self,
        spec: LoginSpec,
        *,
        username: str,
        password: str = "",
        page: Any,
        environ: dict[str, str] | None = None,
        ocr: Any = None,
        settle_timeout: float = 8.0,
        mode: str = "password",
        sms_settle_timeout: float = 2.5,
    ) -> None:
        self.spec = spec
        #: 提交后等「页面稳定/跳转」的上限。测试里调到很小，避免每个用例真等 8 秒。
        self.settle_timeout = settle_timeout
        self.sms_settle_timeout = min(sms_settle_timeout, max(0.05, settle_timeout))
        self.username = username
        self.password = password
        self.mode = mode if mode in ("password", "sms") else "password"
        self.page = page
        self.environ = environ or {}
        self._ocr = ocr
        self.state = SessionState(
            session_id="",
            platform=spec.platform,
            mode=self.mode,
            username=username,
        )

    # -- 内部工具 ---------------------------------------------------------

    def _raw_page(self) -> Any:
        return getattr(self.page, "raw", None)

    async def _page_url(self) -> str:
        raw = self._raw_page()
        if raw is not None:
            url = getattr(raw, "url", "")
            if url:
                return str(url)
        return str(getattr(self.page, "url", "") or "")

    async def _session_cookie_names(self) -> set[str]:
        raw = self._raw_page()
        context = getattr(raw, "context", None) if raw is not None else None
        if context is None:
            return set()
        try:
            cookies = await context.cookies()
        except Exception:  # noqa: BLE001
            return set()
        return {str(c.get("name") or "") for c in (cookies or []) if c.get("value")}

    async def _is_selector_visible(self, selector: str) -> bool:
        raw = self._raw_page()
        if raw is not None:
            try:
                loc = raw.locator(selector)
                count = await loc.count()
                for idx in range(min(count, 6)):
                    if await loc.nth(idx).is_visible():
                        return True
                return False
            except Exception:  # noqa: BLE001
                return False
        try:
            return bool(await self.page.count(selector))
        except Exception:  # noqa: BLE001
            return False

    async def _first_present(self, selectors: tuple[str, ...]) -> str:
        for selector in selectors:
            try:
                if await self.page.count(selector):
                    return selector
            except Exception:  # noqa: BLE001 - 选择器不合法就试下一个
                continue
        return ""

    async def _first_visible(self, selectors: tuple[str, ...]) -> str:
        for selector in selectors:
            if await self._is_selector_visible(selector):
                return selector
        return ""

    async def _fill_visible(self, selector: str, value: str) -> None:
        """优先用 Playwright 原生 locator.fill（兼容 React/Vue 受控输入框），假页面回退 page.fill。"""
        raw = self._raw_page()
        if raw is not None:
            loc = raw.locator(selector)
            count = await loc.count()
            for idx in range(min(count, 6)):
                item = loc.nth(idx)
                with suppress(Exception):
                    if await item.is_visible():
                        await item.click(timeout=5000)
                        await item.fill(value, timeout=5000)
                        return
            # 若没标为 visible，至少尝试 first.fill
            if count > 0:
                await loc.first.fill(value, timeout=5000)
                return
        await self.page.fill(selector, value)

    async def _click_visible(self, selector: str) -> bool:
        raw = self._raw_page()
        if raw is not None:
            loc = raw.locator(selector)
            count = await loc.count()
            for idx in range(min(count, 8)):
                item = loc.nth(idx)
                with suppress(Exception):
                    if await item.is_visible():
                        await item.scroll_into_view_if_needed(timeout=5000)
                        await item.click(timeout=5000)
                        return True
            return False
        if await self.page.count(selector):
            await self.page.click(selector)
            return True
        return False

    async def _ensure_agreements(self) -> None:
        """勾选当前标签页里可见且未勾选的协议复选框（忽略隐藏标签里的同名元素）。"""
        if not self.spec.agreement_selectors:
            return
        raw = self._raw_page()
        if raw is not None:
            for selector in self.spec.agreement_selectors:
                try:
                    loc = raw.locator(selector)
                    count = await loc.count()
                    for idx in range(min(count, 6)):
                        item = loc.nth(idx)
                        if not await item.is_visible():
                            continue
                        if not await item.is_checked():
                            with suppress(Exception):
                                await item.check(force=True, timeout=3000)
                            if not await item.is_checked():
                                with suppress(Exception):
                                    await item.click(force=True, timeout=3000)
                except Exception:  # noqa: BLE001
                    continue
            return
        for selector in self.spec.agreement_selectors:
            with suppress(Exception):
                await self.page.eval(
                    "(() => { const els = Array.from(document.querySelectorAll("
                    + _js_str(selector)
                    + ")); els.forEach(el => { if (!el.checked) el.click(); }); return true; })()"
                )

    async def _click_text(self, text: str) -> bool:
        """按可见文本点元素（优先可见节点，找不到返回 False）。"""
        if not text:
            return False
        raw = self._raw_page()
        if raw is not None:
            try:
                script = (
                    "(() => { const t = " + _js_str(text) + ".replace(/\\s+/g, ''); "
                    "const els = Array.from(document.querySelectorAll('a,button,li,span,div')); "
                    "const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length) "
                    "&& getComputedStyle(e).visibility !== 'hidden'; "
                    "const exact = els.filter(e => vis(e) && (e.textContent||'').replace(/\\s+/g,'') === t); "
                    "const hit = exact.find(e => e.children.length === 0) || exact[0]; "
                    "if (!hit) return false; "
                    "hit.scrollIntoView({block:'center', inline:'center'}); hit.click(); return true; })()"
                )
                return bool(await self.page.eval(script))
            except Exception:  # noqa: BLE001
                return False
        try:
            script = (
                "(() => { const t = " + _js_str(text) + "; const els = Array.from("
                "document.querySelectorAll('a,button,li,span,div')); "
                "const hit = els.find(e => (e.textContent||'').trim() === t); "
                "if (!hit) return false; hit.click(); return true; })()"
            )
            found = await self.page.eval(script)
            return bool(found)
        except Exception:  # noqa: BLE001
            return False

    async def _has_visible_human_verify(self) -> bool:
        if not self.spec.human_verify_selectors:
            return False
        raw = self._raw_page()
        if raw is not None:
            # 主帧 + 所有子 frame（极验/超星滑块可能在 iframe 里）
            frames = [raw.main_frame] + [f for f in raw.frames if f is not raw.main_frame]
            for frame in frames:
                for selector in self.spec.human_verify_selectors:
                    try:
                        loc = frame.locator(selector)
                        if await loc.count() and await loc.first.is_visible():
                            return True
                    except Exception:  # noqa: BLE001
                        continue
            return False
        return bool(await self._first_visible(self.spec.human_verify_selectors))

    async def _read_page_error(self) -> str:
        if not self.spec.error_selectors:
            return ""
        raw = self._raw_page()
        if raw is not None:
            for selector in self.spec.error_selectors:
                try:
                    loc = raw.locator(selector)
                    count = await loc.count()
                    for idx in range(min(count, 4)):
                        item = loc.nth(idx)
                        if await item.is_visible():
                            txt = (await item.inner_text() or "").strip()
                            if txt and len(txt) <= 120:
                                return txt
                except Exception:  # noqa: BLE001
                    continue
            return ""
        for selector in self.spec.error_selectors:
            with suppress(Exception):
                if await self.page.count(selector):
                    txt = (await self.page.text(selector) or "").strip()
                    if txt and len(txt) <= 120:
                        return txt
        return ""

    async def _has_sms_countdown(self) -> bool:
        """检查发送按钮是否已经进入倒计时（如 59s / 59秒后重发），表示短信已发出。"""
        selectors = self.spec.sms_send_selectors
        if not selectors:
            return False
        for selector in selectors:
            with suppress(Exception):
                txt = await self.page.text(selector)
                if txt and any(ch.isdigit() for ch in txt) and ("秒" in txt or "s" in txt.lower() or "重" in txt):
                    return True
        return False

    async def _logged_in(self) -> bool:
        try:
            body = await self.page.text("body")
        except Exception:  # noqa: BLE001
            body = ""
        url = await self._page_url()
        still_on_login = bool(
            url and self.spec.success_url_excludes
            and any(ex in url for ex in self.spec.success_url_excludes)
        )
        if still_on_login:
            return False

        # 1) URL 已经离开登录页 + 拿到关键会话 cookie（最稳）
        if url and self.spec.success_url_excludes and self.spec.success_cookie_names:
            cookie_names = await self._session_cookie_names()
            if any(name in cookie_names for name in self.spec.success_cookie_names):
                return True

        # 2) 页面正文包含成功标记，且不含登录页独占标记
        markers = self.spec.success_markers
        if not markers:
            return False
        hit = any(marker in body for marker in markers)
        if not hit:
            return False
        if "用户登录" in body:
            return False
        if self.spec.login_markers and all(m in body for m in self.spec.login_markers[:2]):
            return False
        return True

    async def _shot(self, selector: str = "") -> bytes:
        try:
            return await self.page.screenshot_bytes(selector)
        except Exception as exc:  # noqa: BLE001
            log.debug("截图失败（%s）：%s", selector or "整页", exc)
            return b""

    async def _ocr_code(self, image: bytes) -> str:
        if self._ocr is not None:
            try:
                return str(await self._ocr(image, self.environ) or "")
            except Exception as exc:  # noqa: BLE001
                log.debug("自定义 OCR 失败：%s", exc)
                return ""
        from kedaibiao.browser.captcha_ocr import solve_image_captcha

        return await solve_image_captcha(image, environ=self.environ)

    # -- 流程 -------------------------------------------------------------

    async def start(self) -> SessionState:
        """按 ``mode`` 启动登录：密码+验证码 或 纯短信验证码（免密码）。"""
        if self.mode == "sms":
            return await self.start_sms()
        return await self._start_password()

    async def _start_password(self) -> SessionState:
        """打开登录页、填账号密码、点登录；必要时自动过验证码。"""
        spec = self.spec
        try:
            await self.page.goto(spec.url)
            await self.page.wait_for(spec.username_selector, timeout=30000)
            await self._ensure_agreements()
            await self._fill_visible(spec.username_selector, self.username)
            await self._fill_visible(spec.password_selector, self.password)
            if not await self._click_visible(spec.submit_selector):
                await self.page.click(spec.submit_selector)
        except Exception as exc:  # noqa: BLE001
            return self._fail(f"打开登录页/提交表单失败：{exc}")

        await self._settle()
        if await self._logged_in():
            return self._done("账号密码登录成功（没有遇到验证码）")

        # 有验证码就自动试；识别不出来/码不对就转人工
        for attempt in range(AUTO_RETRIES + 1):
            image_selector = await self._first_present(spec.captcha_image_selectors)
            if not image_selector:
                break
            self.state.state = "auto_captcha"
            self.state.attempts = attempt
            image = await self._shot(image_selector)
            self.state.screenshot = image
            if not image:
                break
            code = await self._ocr_code(image)
            if not code:
                self.state.message = "自动识别验证码失败，已转人工输入"
                self.state.state = "manual_captcha"
                return self.state
            await self._fill_code(code, image_selector)
            self.state.attempts = attempt + 1
            if await self._logged_in():
                return self._done(f"自动识别验证码（{code}）后登录成功")
            self.state.message = f"自动识别的验证码 {code} 未被接受，重试中"

        # 走到这里：需要人工
        image_selector = await self._first_present(spec.captcha_image_selectors)
        self.state.screenshot = await self._shot(image_selector or "")
        self.state.state = "manual_captcha"
        self.state.message = self.state.message or (
            "登录需要验证码：自动识别没成功，请照着图输入"
        )
        return self.state

    async def _switch_to_sms_tab(self) -> None:
        """确保页面处于短信验证码登录标签，且手机号输入框可见。"""
        spec = self.spec
        phone_selectors = spec.sms_phone_selectors or (spec.username_selector,)
        if await self._first_visible(phone_selectors) and await self._first_visible(
            spec.sms_code_selectors or spec.sms_send_selectors
        ):
            return
        clicked = False
        for sel in spec.sms_tab_selectors:
            if await self._click_visible(sel):
                clicked = True
                break
        if not clicked:
            for text in spec.sms_entry_text:
                if await self._click_text(text):
                    clicked = True
                    break
        if clicked:
            # 等短信页签渲染出来
            deadline = time.time() + min(5.0, max(0.2, self.settle_timeout))
            while time.time() < deadline:
                if await self._first_visible(phone_selectors):
                    return
                await asyncio.sleep(0.1)

    async def _trigger_sms_send(self) -> SessionState:
        """在短信标签页填手机号、勾协议、点「获取短信验证码」并判断后续状态。"""
        spec = self.spec
        phone_selectors = spec.sms_phone_selectors or (spec.username_selector,)
        await self._switch_to_sms_tab()
        await self._ensure_agreements()

        phone_sel = await self._first_visible(phone_selectors) or await self._first_present(phone_selectors)
        if not phone_sel:
            return self._fail("找不到手机号输入框（平台登录页结构可能已变更）")
        await self._fill_visible(phone_sel, self.username)

        # 点「获取短信验证码」
        sent_clicked = False
        for sel in spec.sms_send_selectors:
            if await self._click_visible(sel):
                sent_clicked = True
                break
        if not sent_clicked:
            for text in spec.sms_send_text:
                if await self._click_text(text):
                    sent_clicked = True
                    break
        if not sent_clicked:
            return self._fail("找不到「获取短信验证码」按钮")

        await asyncio.sleep(self.sms_settle_timeout)
        return await self._inspect_sms_state(after_send=True)

    async def _inspect_sms_state(self, *, after_send: bool = False) -> SessionState:
        """检查短信登录页当前状态：已登录 / 需图形码 / 需人机验证 / 等填短信码。"""
        if await self._logged_in():
            return self._done("短信验证码登录成功")

        self.state.updated_at = time.time()
        page_err = await self._read_page_error()

        # 1) 图形验证码弹窗
        img_sel = await self._first_visible(self.spec.captcha_image_selectors)
        if img_sel:
            self.state.state = "manual_captcha"
            self.state.needs_verify = False
            self.state.screenshot = await self._shot(img_sel) or await self._shot("")
            self.state.message = page_err or "发送短信前需要输入图形验证码，请照图输入后提交"
            return self.state

        # 2) 人机验证弹窗（极验滑块 / 超星滑块等）—— 交由用户在实时画面手动完成
        if await self._has_visible_human_verify():
            self.state.state = "manual_verify"
            self.state.needs_verify = True
            self.state.screenshot = await self._shot("")
            self.state.message = (
                page_err
                or "平台弹出人机验证（滑块/点选），请在下方实时画面中手动拖动或点击完成验证；完成后短信会自动发送"
            )
            return self.state

        # 3) 正常进入等待输入短信验证码状态
        countdown = await self._has_sms_countdown()
        self.state.state = "manual_sms"
        self.state.needs_verify = False
        if countdown or (after_send and not page_err):
            self.state.sms_sent = True
        self.state.screenshot = await self._shot("")
        if page_err:
            self.state.message = f"平台提示：{page_err}"
        elif countdown:
            self.state.message = "短信验证码已发送（页面已进入倒计时），收到后请在下方输入并登录"
        else:
            self.state.message = "已请求发送短信验证码；收到后请在下方输入短信码并提交"
        return self.state

    async def start_sms(self) -> SessionState:
        """纯短信验证码登录入口（免密码）：打开登录页 → 切短信标签 → 填手机号 → 发短信。"""
        spec = self.spec
        if not spec.sms_supported:
            return self._fail(f"{spec.platform} 暂不支持短信验证码登录")
        target_url = spec.sms_url or spec.url
        try:
            await self.page.goto(target_url)
            # 等登录页任一关键元素就绪
            wait_candidates = (
                *spec.sms_phone_selectors,
                *spec.sms_tab_selectors,
                spec.username_selector,
            )
            waited = False
            for sel in wait_candidates:
                if not sel:
                    continue
                try:
                    await self.page.wait_for(sel, timeout=15000, state="attached")
                    waited = True
                    break
                except Exception:  # noqa: BLE001
                    continue
            if not waited:
                await asyncio.sleep(1.5)
            # 某些平台如果已有旧会话可能直接跳转了
            if await self._logged_in():
                return self._done("会话已登录")
            return await self._trigger_sms_send()
        except Exception as exc:  # noqa: BLE001
            return self._fail(f"打开短信登录页失败：{exc}")

    async def _fill_code(self, code: str, image_selector: str = "") -> None:
        input_selector = (
            await self._first_visible(self.spec.captcha_input_selectors)
            or await self._first_present(self.spec.captcha_input_selectors)
        )
        if not input_selector:
            raise LoginSessionError("页面里找不到验证码输入框", kind="no_input")
        await self._fill_visible(input_selector, code)
        confirm_clicked = False
        if self.mode == "sms":
            for sel in self.spec.captcha_confirm_selectors:
                if await self._click_visible(sel):
                    confirm_clicked = True
                    break
            if not confirm_clicked and not self.state.sms_sent:
                for sel in self.spec.sms_send_selectors:
                    if await self._click_visible(sel):
                        confirm_clicked = True
                        break
        if not confirm_clicked:
            if not await self._click_visible(self.spec.submit_selector):
                await self.page.click(self.spec.submit_selector)
        await self._settle()

    async def submit_captcha(self, code: str) -> SessionState:
        """用户手动输入图形验证码后调用。"""
        code = str(code or "").strip()
        if not code:
            raise LoginSessionError("验证码不能为空", kind="bad_code")
        self.state.state = "auto_captcha"  # 临时态：正在提交
        self.state.message = f"已提交验证码 {code}"
        try:
            await self._fill_code(code)
        except LoginSessionError as exc:
            return self._fail(str(exc))
        except Exception as exc:  # noqa: BLE001
            return self._fail(f"提交验证码失败：{exc}")
        if await self._logged_in():
            return self._done("人工输入验证码后登录成功")
        if self.mode == "sms":
            return await self._inspect_sms_state(after_send=True)
        # 码错了：刷新图片给用户再来一次
        image_selector = await self._first_present(self.spec.captcha_image_selectors)
        self.state.screenshot = await self._shot(image_selector or "")
        self.state.state = "manual_captcha"
        self.state.message = "验证码不对（平台刷新了图片），请重新输入"
        return self.state

    async def send_sms(self) -> SessionState:
        """点「验证码登录 / 获取验证码」，把页面状态交回控制台。"""
        try:
            if self.mode == "sms" or self.spec.sms_supported:
                return await self._trigger_sms_send()
            for text in self.spec.sms_entry_text:
                if await self._click_text(text):
                    break
            for text in self.spec.sms_send_text:
                if await self._click_text(text):
                    break
            await self._settle()
        except Exception as exc:  # noqa: BLE001
            return self._fail(f"触发短信验证码失败：{exc}")
        self.state.state = "manual_sms"
        self.state.sms_sent = True
        self.state.screenshot = await self._shot("")
        self.state.message = "已尝试发送短信验证码；收到后填入短信码并提交"
        return self.state

    async def submit_sms(self, code: str) -> SessionState:
        code = str(code or "").strip()
        if not code:
            raise LoginSessionError("短信验证码不能为空", kind="bad_code")
        try:
            await self._ensure_agreements()
            code_candidates = (
                *self.spec.sms_code_selectors,
                "input[placeholder*='短信']",
                "input[name='email_code']",
                "#checkCode",
                *self.spec.captcha_input_selectors,
            )
            input_selector = (
                await self._first_visible(code_candidates)
                or await self._first_present(code_candidates)
            )
            if not input_selector:
                raise LoginSessionError("找不到短信验证码输入框", kind="no_input")
            await self._fill_visible(input_selector, code)

            submit_candidates = self.spec.sms_submit_selectors or (self.spec.submit_selector,)
            submitted = False
            for sel in submit_candidates:
                if await self._click_visible(sel):
                    submitted = True
                    break
            if not submitted:
                submitted = await self._click_text("登录")
            if not submitted:
                await self.page.click(self.spec.submit_selector)
            await self._settle()
        except LoginSessionError as exc:
            return self._fail(str(exc))
        except Exception as exc:  # noqa: BLE001
            return self._fail(f"提交短信验证码失败：{exc}")
        if await self._logged_in():
            return self._done("短信验证码登录成功")
        if await self._has_visible_human_verify():
            self.state.state = "manual_verify"
            self.state.needs_verify = True
            self.state.screenshot = await self._shot("")
            self.state.message = "登录提交后弹出人机验证，请在下方实时画面中手动完成"
            return self.state
        page_err = await self._read_page_error()
        self.state.screenshot = await self._shot("")
        self.state.state = "manual_sms"
        self.state.needs_verify = False
        self.state.updated_at = time.time()
        self.state.message = (
            f"短信登录未通过（{page_err}），请核对验证码或重新获取"
            if page_err
            else "短信验证码没通过，请换一个或重新获取"
        )
        return self.state

    async def refresh_status(self) -> SessionState:
        """刷新当前页面状态（人机验证完成后自动切回 manual_sms 或 done）。"""
        if self.state.state in ("done", "failed", "cancelled"):
            return self.state
        if await self._logged_in():
            return self._done("短信验证码登录成功" if self.mode == "sms" else "登录成功")
        if self.mode == "sms" and self.state.state in ("manual_verify", "manual_captcha", "manual_sms"):
            prev = self.state.state
            state = await self._inspect_sms_state(after_send=False)
            if prev == "manual_verify" and state.state == "manual_sms":
                state.sms_sent = True
                if not state.message or "已请求" in state.message:
                    state.message = "人机验证已通过，请查收手机短信并输入验证码"
            return state
        return self.state

    async def _settle(self, *, timeout: float | None = None) -> None:
        """登录/提交后等页面稳定（跳转或渲染），不无限等。"""
        deadline = time.time() + (self.settle_timeout if timeout is None else timeout)
        while time.time() < deadline:
            try:
                if await self._logged_in():
                    return
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(max(0.01, self.settle_timeout / 20))

    def _done(self, message: str) -> SessionState:
        self.state.state = "done"
        self.state.message = message
        self.state.needs_verify = False
        self.state.updated_at = time.time()
        self.state.screenshot = b""
        return self.state

    def _fail(self, message: str) -> SessionState:
        self.state.state = "failed"
        self.state.message = message
        self.state.needs_verify = False
        self.state.updated_at = time.time()
        return self.state


def _js_str(text: str) -> str:
    from kedaibiao.browser.driver import js_str

    return js_str(text)


class _Holder:
    """一个会话的线程/循环/对象引用（只在 manager 内部用）。"""

    def __init__(self) -> None:
        self.thread: threading.Thread | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.queue: asyncio.Queue | None = None
        self.login: InteractiveLogin | None = None
        self.browser: Any = None
        self.state: SessionState | None = None
        self.cancelled = threading.Event()
        self.finished = threading.Event()
        self.error = ""
        self.platform: str = ""
        self.username: str = ""
        self.mode: str = "password"
        #: 最近一次 live_frame 裁剪区域（主视口坐标系），用于把前端归一化坐标精确映射回页面
        self.frame_clip: dict[str, float] | None = None


class LoginSessionManager:
    """管理若干并发登录会话（每个一个后台线程 + 浏览器）。"""

    def __init__(
        self,
        *,
        environ: dict[str, str] | None = None,
        browser_factory: Any = None,
        ocr: Any = None,
        ttl: float = SESSION_TTL,
        max_sessions: int = 2,
    ) -> None:
        self.environ = environ or {}
        self._browser_factory = browser_factory
        self._ocr = ocr
        self.ttl = ttl
        self.max_sessions = max_sessions
        self._lock = threading.RLock()
        self._holders: dict[str, _Holder] = {}
        self._seq = 0

    # -- 公开 API ---------------------------------------------------------

    def start(
        self,
        platform: str,
        *,
        username: str,
        password: str = "",
        mode: str = "password",
    ) -> dict[str, Any]:
        clean_mode = (mode or "password").strip().lower()
        if clean_mode not in ("password", "sms"):
            raise LoginSessionError(f"不支持的登录模式：{mode}", kind="bad_request")
        spec = SPECS.get(platform)
        if spec is None:
            if clean_mode == "sms":
                reason = UNSUPPORTED_SMS_REASONS.get(platform) or (
                    f"{platform} 不支持短信验证码登录（当前支持：{'、'.join(sorted(sms_supported_platforms()))}）"
                )
                raise LoginSessionError(reason, kind="not_supported")
            raise LoginSessionError(
                f"{platform} 还没有人工验证码登录的页面描述（只支持：{'、'.join(sorted(SPECS))}）",
                kind="not_supported",
            )
        if clean_mode == "sms":
            if not spec.sms_supported:
                raise LoginSessionError(
                    UNSUPPORTED_SMS_REASONS.get(platform) or f"{platform} 暂不支持短信验证码登录",
                    kind="not_supported",
                )
            if not (username or "").strip():
                raise LoginSessionError("请填写手机号", kind="bad_request")
        else:
            if not username or not password:
                raise LoginSessionError("账号和密码都要填", kind="bad_request")

        clean_user = username.strip()
        with self._lock:
            alive = [h for h in self._holders.values() if not h.finished.is_set()]
            if len(alive) >= self.max_sessions:
                raise LoginSessionError(
                    f"同时最多 {self.max_sessions} 个登录会话，先关掉一个再试",
                    kind="busy",
                )
            self._seq += 1
            sid = f"lg-{self._seq}"
            holder = _Holder()
            holder.platform = platform
            holder.username = clean_user
            holder.mode = clean_mode
            self._holders[sid] = holder
        holder.thread = threading.Thread(
            target=self._thread_main,
            args=(sid, spec, clean_user, password, clean_mode),
            name=f"kedaibiao-login-{sid}",
            daemon=True,
        )
        holder.thread.start()
        return self._wait_state(sid, {"starting"})

    def snapshot(self, sid: str, *, refresh: bool = False) -> dict[str, Any]:
        holder = self._require(sid)
        if refresh and holder.state and holder.state.state in ("manual_verify", "manual_captcha", "manual_sms"):
            self._call(holder, lambda login: login.refresh_status())
        state = holder.state
        if state is None:
            return {
                "session_id": sid,
                "platform": holder.platform,
                "mode": holder.mode,
                "username": holder.username,
                "state": "starting",
                "message": "",
            }
        data = state.public()
        data["session_id"] = sid
        return data

    def submit_code(self, sid: str, code: str) -> dict[str, Any]:
        holder = self._require(sid)
        if holder.state is not None:
            holder.state.state = "submitting"
        self._call(holder, lambda login: login.submit_captcha(code))
        return self.snapshot(sid)

    def send_sms(self, sid: str) -> dict[str, Any]:
        holder = self._require(sid)
        self._call(holder, lambda login: login.send_sms())
        return self.snapshot(sid)

    def submit_sms(self, sid: str, code: str) -> dict[str, Any]:
        holder = self._require(sid)
        self._call(holder, lambda login: login.submit_sms(code))
        return self.snapshot(sid)

    def _map_point(self, holder: _Holder, raw: Any, nx: float, ny: float) -> tuple[float, float]:
        """把前端相对当前画面（可能是裁剪后的弹窗）的归一化坐标映射回主视口 CSS 像素。"""
        vp = getattr(raw, "viewport_size", None) or {
            "width": DEFAULT_VIEWPORT[0],
            "height": DEFAULT_VIEWPORT[1],
        }
        vw = float(vp.get("width") or DEFAULT_VIEWPORT[0])
        vh = float(vp.get("height") or DEFAULT_VIEWPORT[1])
        clip = holder.frame_clip
        if clip and clip.get("width", 0) > 0 and clip.get("height", 0) > 0:
            x = float(clip["x"]) + max(0.0, min(1.0, float(nx))) * float(clip["width"])
            y = float(clip["y"]) + max(0.0, min(1.0, float(ny))) * float(clip["height"])
        else:
            x = max(0.0, min(1.0, float(nx))) * vw
            y = max(0.0, min(1.0, float(ny))) * vh
        return max(0.0, min(vw - 1.0, x)), max(0.0, min(vh - 1.0, y))

    async def _detect_verify_clip(self, holder: _Holder, raw: Any) -> dict[str, float] | None:
        """定位当前可见的人机验证弹窗外框（含留白），用于 1:1 放大裁剪推流。"""
        spec = getattr(holder.login, "spec", None)
        selectors = getattr(spec, "human_verify_selectors", ()) if spec is not None else ()
        if not selectors:
            return None
        vp = getattr(raw, "viewport_size", None) or {
            "width": DEFAULT_VIEWPORT[0],
            "height": DEFAULT_VIEWPORT[1],
        }
        vw = float(vp.get("width") or DEFAULT_VIEWPORT[0])
        vh = float(vp.get("height") or DEFAULT_VIEWPORT[1])
        frames = [raw.main_frame] + [f for f in raw.frames if f is not raw.main_frame]
        for frame in frames:
            offset_x = 0.0
            offset_y = 0.0
            if frame is not raw.main_frame:
                try:
                    el = await frame.frame_element()
                    fbox = await el.bounding_box()
                    if fbox:
                        offset_x = float(fbox.get("x") or 0.0)
                        offset_y = float(fbox.get("y") or 0.0)
                except Exception:  # noqa: BLE001
                    continue
            for selector in selectors:
                try:
                    loc = frame.locator(selector)
                    if not await loc.count():
                        continue
                    item = loc.first
                    if not await item.is_visible():
                        continue
                    box = await item.bounding_box()
                    if not box:
                        continue
                    bw = float(box.get("width") or 0.0)
                    bh = float(box.get("height") or 0.0)
                    if bw < 160 or bh < 100:
                        continue
                    pad = 24.0
                    x0 = max(0.0, offset_x + float(box.get("x") or 0.0) - pad)
                    y0 = max(0.0, offset_y + float(box.get("y") or 0.0) - pad)
                    x1 = min(vw, offset_x + float(box.get("x") or 0.0) + bw + pad)
                    y1 = min(vh, offset_y + float(box.get("y") or 0.0) + bh + pad)
                    cw = x1 - x0
                    ch = y1 - y0
                    if cw >= 160 and ch >= 120 and (cw < vw * 0.92 or ch < vh * 0.92):
                        return {"x": x0, "y": y0, "width": cw, "height": ch}
                except Exception:  # noqa: BLE001
                    continue
        return None

    def live_frame(self, sid: str) -> bytes | None:
        """按需截一帧 JPEG 画面：检测到人机验证弹窗时自动 1:1 裁剪放大，提高清晰度与跟手度。"""
        holder = self._require(sid)
        if holder.loop is None or holder.login is None or holder.finished.is_set():
            return None

        async def _capture() -> bytes:
            page = holder.login.page  # type: ignore[union-attr]
            raw = getattr(page, "raw", None)
            if raw is not None:
                clip = await self._detect_verify_clip(holder, raw)
                if clip is not None:
                    holder.frame_clip = clip
                    return await raw.screenshot(
                        type="jpeg", quality=86, clip=clip, timeout=5000
                    )
                vp = getattr(raw, "viewport_size", None) or {
                    "width": DEFAULT_VIEWPORT[0],
                    "height": DEFAULT_VIEWPORT[1],
                }
                holder.frame_clip = {
                    "x": 0.0,
                    "y": 0.0,
                    "width": float(vp.get("width") or DEFAULT_VIEWPORT[0]),
                    "height": float(vp.get("height") or DEFAULT_VIEWPORT[1]),
                }
                return await raw.screenshot(type="jpeg", quality=72, timeout=5000)
            return await page.screenshot_bytes("")

        try:
            future = asyncio.run_coroutine_threadsafe(_capture(), holder.loop)
            frame = future.result(timeout=8)
            return bytes(frame) if frame else None
        except Exception as exc:  # noqa: BLE001
            log.debug("登录会话实时截图失败（%s）：%s", sid, exc)
            return None

    def pointer_event(
        self, sid: str, kind: str, nx: float, ny: float
    ) -> dict[str, Any]:
        """把用户在控制台实时画面上的单次鼠标/触摸事件转发给浏览器。"""
        holder = self._require(sid)
        if holder.loop is None or holder.login is None or holder.finished.is_set():
            raise LoginSessionError("登录会话已结束，无法操作画面", kind="bad_request")
        clean_kind = (kind or "").strip().lower()
        if clean_kind not in ("move", "down", "up", "click"):
            raise LoginSessionError(f"不支持的鼠标动作：{kind}", kind="bad_request")

        async def _dispatch() -> None:
            page = holder.login.page  # type: ignore[union-attr]
            raw = getattr(page, "raw", None)
            if raw is None:
                return
            x, y = self._map_point(holder, raw, nx, ny)
            mouse = raw.mouse
            if clean_kind == "move":
                await mouse.move(x, y)
            elif clean_kind == "down":
                await mouse.move(x, y)
                await mouse.down()
            elif clean_kind == "up":
                await mouse.move(x, y)
                await mouse.up()
            elif clean_kind == "click":
                await mouse.click(x, y)

        try:
            future = asyncio.run_coroutine_threadsafe(_dispatch(), holder.loop)
            future.result(timeout=8)
        except Exception as exc:  # noqa: BLE001
            raise LoginSessionError(f"画面交互失败：{exc}", kind="bad_request") from exc

        if clean_kind in ("up", "click"):
            with suppress(Exception):
                time.sleep(0.5)
                self._call(holder, lambda login: login.refresh_status())
        return {"ok": True, "session": self.snapshot(sid)}

    def replay_drag(
        self, sid: str, points: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """一次请求顺序回放用户在前端本地录制的完整鼠标/触摸拖动轨迹（消除公网逐帧转发卡顿与乱序）。"""
        holder = self._require(sid)
        if holder.loop is None or holder.login is None or holder.finished.is_set():
            raise LoginSessionError("登录会话已结束，无法操作画面", kind="bad_request")
        if not isinstance(points, list) or not points:
            raise LoginSessionError("拖动轨迹不能为空", kind="bad_request")

        parsed: list[tuple[float, float, float]] = []
        for item in points[:240]:
            if not isinstance(item, dict):
                continue
            try:
                nx = float(item.get("nx", 0.0))
                ny = float(item.get("ny", 0.0))
                ts = float(item.get("t", 0.0))
            except (TypeError, ValueError):
                continue
            parsed.append((nx, ny, ts))
        if not parsed:
            raise LoginSessionError("拖动轨迹格式无效", kind="bad_request")

        async def _dispatch() -> None:
            page = holder.login.page  # type: ignore[union-attr]
            raw = getattr(page, "raw", None)
            if raw is None:
                return
            mapped = [(*self._map_point(holder, raw, nx, ny), ts) for nx, ny, ts in parsed]
            x0, y0, t0 = mapped[0]
            x_end, y_end, _ = mapped[-1]
            mouse = raw.mouse
            # 位移很小视为普通点击（点选验证 / 刷新按钮等）
            if len(mapped) < 2 or ((x_end - x0) ** 2 + (y_end - y0) ** 2) < 16.0:
                await mouse.click(x0, y0)
                return
            await mouse.move(x0, y0)
            await asyncio.sleep(0.02)
            await mouse.down()
            prev_t = t0
            elapsed = 0.0
            for xi, yi, ti in mapped[1:]:
                dt = max(0.004, min(0.06, (ti - prev_t) / 1000.0))
                prev_t = ti
                if elapsed + dt <= 2.4:
                    await asyncio.sleep(dt)
                    elapsed += dt
                await mouse.move(xi, yi)
            await asyncio.sleep(0.04)
            await mouse.up()

        try:
            future = asyncio.run_coroutine_threadsafe(_dispatch(), holder.loop)
            future.result(timeout=12)
        except Exception as exc:  # noqa: BLE001
            raise LoginSessionError(f"拖动轨迹执行失败：{exc}", kind="bad_request") from exc

        with suppress(Exception):
            time.sleep(0.8)
            self._call(holder, lambda login: login.refresh_status())
        return {"ok": True, "session": self.snapshot(sid)}

    def extract_session(self, sid: str) -> dict[str, Any] | None:
        """提取已登录会话的完整 cookie、storage_state 与 localStorage。"""
        holder = self._require(sid)
        if not holder.state or holder.state.state != "done":
            return None
        if holder.loop is None or holder.login is None:
            return None
        try:
            future = asyncio.run_coroutine_threadsafe(
                self._extract(holder), holder.loop
            )
            return future.result(timeout=30)
        except Exception as exc:  # noqa: BLE001
            log.warning("提取登录态失败：%s", exc)
            return None

    def save_state(self, sid: str, path: str) -> bool:
        """把登录态落盘；会话没成功返回 False。

        目标路径是 ``*.cookies.json`` 时，按 ``UrllibTransport.load_cookies`` 期望的
        规范化 cookie 列表格式写入；其余路径写完整 Playwright ``storage_state``。
        """
        holder = self._require(sid)
        if not holder.state or holder.state.state != "done":
            return False
        try:
            future = asyncio.run_coroutine_threadsafe(
                self._save(holder, path), holder.loop
            )
            return bool(future.result(timeout=30))
        except Exception as exc:  # noqa: BLE001
            log.warning("保存登录态失败：%s", exc)
            return False

    def close(self, sid: str) -> None:
        with self._lock:
            holder = self._holders.pop(sid, None)
        if holder is None:
            return
        holder.cancelled.set()
        self._call(holder, lambda login: login.close() if hasattr(login, "close") else None,
                   allow_finished=True)
        holder.finished.wait(timeout=10)

    def close_all(self) -> None:
        for sid in list(self._holders):
            self.close(sid)

    # -- 内部 -------------------------------------------------------------

    def _require(self, sid: str) -> _Holder:
        with self._lock:
            holder = self._holders.get(sid)
        if holder is None:
            raise LoginSessionError(f"没有这个登录会话：{sid}", kind="not_found")
        return holder

    def _wait_state(self, sid: str, states: set[str], timeout: float = 60.0) -> dict[str, Any]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            snap = self.snapshot(sid)
            if snap.get("state") not in states:
                return snap
            time.sleep(0.2)
        return self.snapshot(sid)

    def _call(self, holder: _Holder, fn: Any, *, allow_finished: bool = False) -> None:
        if holder.loop is None or holder.login is None:
            return
        if holder.finished.is_set() and not allow_finished:
            return
        try:
            future = asyncio.run_coroutine_threadsafe(
                self._apply(holder, fn), holder.loop
            )
            future.result(timeout=120)
        except Exception as exc:  # noqa: BLE001 - 命令失败反映到 state
            log.warning("登录会话命令失败：%s", exc)
            if holder.state is not None:
                holder.state.state = "failed"
                holder.state.message = f"操作失败：{exc}"

    async def _apply(self, holder: _Holder, fn: Any) -> None:
        if holder.login is None:
            return
        result = fn(holder.login)
        if asyncio.iscoroutine(result):
            result = await result
        if isinstance(result, SessionState):
            holder.state = result

    async def _extract(self, holder: _Holder) -> dict[str, Any] | None:
        page = getattr(holder.login, "page", None)
        raw = getattr(page, "raw", None)
        context = getattr(raw, "context", None) if raw is not None else None
        if context is None:
            return None
        raw_cookies = await context.cookies()
        storage_state: dict[str, Any] = {}
        with suppress(Exception):
            storage_state = await context.storage_state()
        local_storage: dict[str, str] = {}
        with suppress(Exception):
            ls = await page.eval(
                "(() => { const out = {}; "
                "for (let i = 0; i < localStorage.length; i++) { "
                "const k = localStorage.key(i); out[k] = String(localStorage.getItem(k) || ''); "
                "} return out; })()"
            )
            if isinstance(ls, dict):
                local_storage = {str(k): str(v) for k, v in ls.items()}
        return {
            "platform": holder.platform,
            "username": holder.username,
            "mode": holder.mode,
            "url": str(getattr(raw, "url", "") or ""),
            "cookies": normalize_browser_cookies(list(raw_cookies or [])),
            "raw_cookies": list(raw_cookies or []),
            "storage_state": storage_state,
            "local_storage": local_storage,
        }

    async def _save(self, holder: _Holder, path: str) -> bool:
        data = await self._extract(holder)
        if data is None:
            return False
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if str(target).endswith(".cookies.json"):
            target.write_text(
                json.dumps(data["cookies"], ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        else:
            target.write_text(
                json.dumps(data["storage_state"], ensure_ascii=False),
                encoding="utf-8",
            )
        with suppress(OSError):
            target.chmod(0o600)
        return True

    def _thread_main(
        self, sid: str, spec: LoginSpec, username: str, password: str, mode: str
    ) -> None:
        holder = self._holders[sid]
        loop = asyncio.new_event_loop()
        holder.loop = loop
        asyncio.set_event_loop(loop)
        holder.queue = asyncio.Queue()
        try:
            loop.run_until_complete(self._run_session(holder, spec, username, password, mode))
        except Exception as exc:  # noqa: BLE001
            holder.error = f"{type(exc).__name__}: {exc}"
            if holder.state is not None:
                holder.state.state = "failed"
                holder.state.message = holder.error
            else:
                holder.state = SessionState(
                    session_id=sid,
                    platform=spec.platform,
                    mode=mode,
                    username=username,
                    state="failed",
                    message=holder.error,
                )
        finally:
            holder.finished.set()
            with suppress(Exception):
                loop.close()

    async def _run_session(
        self, holder: _Holder, spec: LoginSpec, username: str, password: str, mode: str
    ) -> None:
        browser = None
        try:
            if self._browser_factory is not None:
                browser = self._browser_factory()
                page = await browser.new_page()
            else:
                from kedaibiao.browser.pw import PwBrowser, PwConfig

                browser = PwBrowser(PwConfig(headless=True, viewport=DEFAULT_VIEWPORT))
                await browser.start()
                page = await browser.new_page()
            holder.browser = browser
            login = InteractiveLogin(
                spec,
                username=username,
                password=password,
                page=page,
                environ=self.environ,
                ocr=self._ocr,
                mode=mode,
            )
            holder.login = login
            holder.state = await login.start()
            # 成功后保持浏览器存活一段时间，等控制台来取登录态 / 关会话
            deadline = time.time() + self.ttl
            while time.time() < deadline and not holder.cancelled.is_set():
                if holder.state.state in ("failed", "cancelled"):
                    break
                await asyncio.sleep(0.3)
        finally:
            if browser is not None:
                with suppress(Exception):
                    await browser.close()


__all__ = [
    "AUTO_RETRIES",
    "DEFAULT_VIEWPORT",
    "InteractiveLogin",
    "LoginSessionError",
    "LoginSessionManager",
    "LoginSpec",
    "SESSION_TTL",
    "SPECS",
    "SessionState",
    "UNSUPPORTED_SMS_REASONS",
    "normalize_browser_cookies",
    "sms_platform_catalog",
    "sms_supported_platforms",
]
