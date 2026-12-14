"""在浏览器里触发验证码、在外面解掉、再注入登录。

## 为什么是这个架构

极验 v3 的 challenge 是**一次性**的：页面自己用它取过图（``get.php``）之后，
再用它取图会报 ``error_02 old challenge``。而新 challenge 只能由站点后端签发。

所以自己注册一个 challenge 走不通（会 ``error_21 not proof``）。正确做法是
**蹭页面那一次**：

```
1. 浏览器打开 SSO 登录页 → 填账号密码 → 点登录 → 极验弹出
2. 抓页面自己那次 get.php(is_next=true) 的响应 → 拿到 challenge / s / 图片地址
3. 用我们的求解器算距离 + 轨迹 + w（纯 HTTP，不依赖浏览器）
4. 打 ajax.php → geetest_validate
5. 把 {challenge, validate, seccode} 注入 SSO 登录请求 → serviceTicket
```

## 实测记录（2026-10-19）

- 抓包要点：极验跑在**跨域 iframe** 里，必须 ``Target.setAutoAttach(flatten)``，
  否则请求不出现在当前会话上
- 求解结果：缺口 135 / w 1132 字符 / ajax.php 返回
  ``{"success":1,"validate":"57492d…","score":"1"}``
- 登录结果：``cip/login`` 返回 ``{"code":"0","rs":{"serviceTicket":"ST-…"}}``
  —— **裸字段与 geetest_ 前缀两种命名都能通过**

## 复用

:func:`solve_login_captcha` 是入口：给一个已启动的 :class:`Browser` 与登录信息，
返回 :class:`CaptchaSolution`。它不负责把 ticket 换成会话 cookie —— 那是
:mod:`kedaibiao.platforms.unipus.client` 的事。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import random
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from kedaibiao.browser.cdp import Browser, CDPError
from kedaibiao.platforms.unipus.geetest import v3

log = logging.getLogger(__name__)

#: 页面自己那次取图请求（含图片素材的那一次）
GET_PHP_MARK = "get.php"

#: **带图**的那一次（``is_next=true``）。见 :func:`trigger_captcha` 的说明。
GET_PHP_NEXT_MARK = "is_next=true"

#: Unipus SSO 登录页（各平台跳到这里）
SSO_LOGIN = "https://sso.unipus.cn/sso/login"

#: 判定「真的登录上了」的会话 cookie 名。空 cookie 集就是没登录 ——
#: 2026-11-24 实测：入口错时页面会跳到 www.unipus.cn 首页，只有两个统计 cookie。
_SESSION_COOKIE_HINTS = frozenset({
    "jwt", "TGC", "CASTGC", "SESSION", "token", "ssoToken", "sso_token",
})


class CaptchaSolutionError(RuntimeError):
    pass


@dataclass(slots=True)
class CaptchaSolution:
    """一次验证码求解的产物 —— 可直接塞进 ``cip/login``。"""

    gt: str
    challenge: str
    validate: str
    distance: int = 0
    elapsed: float = 0.0

    @property
    def seccode(self) -> str:
        """极验 v3 的 seccode 约定：``validate|jordan``。"""
        return f"{self.validate}|jordan"

    def login_fields(self, *, prefixed: bool = False) -> dict[str, str]:
        """转成登录请求要带的字段。

        ``prefixed=True`` 用 ``geetest_*`` 命名 —— 实测两种都能通过，
        保留开关是为了别的站点可能只认其中一种。
        """
        if prefixed:
            return {
                "geetest_challenge": self.challenge,
                "geetest_validate": self.validate,
                "geetest_seccode": self.seccode,
            }
        return {
            "challenge": self.challenge,
            "validate": self.validate,
            "seccode": self.seccode,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "gt": self.gt, "challenge": self.challenge,
            "validate": self.validate, "seccode": self.seccode,
            "distance": self.distance, "elapsed": round(self.elapsed, 2),
        }


def _parse_jsonp(text: str) -> dict[str, Any]:
    body = (text or "").strip()
    if "(" in body and body.endswith(")"):
        body = body[body.find("(") + 1: body.rfind(")")]
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise CaptchaSolutionError(f"响应不是 JSON: {text[:160]!r}") from exc
    return data if isinstance(data, dict) else {}


#: 在登录页里填表并点「登录」的脚本。
#: 用页面自己的按钮触发（而不是 form.submit()）—— 否则会绕过页面的加密与验证码逻辑。
#: 只探测表单在不在，**不提交**（提交交给 capture_response 的 trigger_script，
#: 否则点击那一瞬间的网络事件会被 call() 丢掉）。
_PROBE_FORM = """
(() => !!(document.querySelector('input[name=username], #username')
          && document.querySelector('input[name=password], #password')))()
"""

_FILL_AND_SUBMIT = """
(() => {
  document.querySelectorAll('input[type=checkbox]').forEach(b => { if (!b.checked) b.click(); });
  const nativeSetter = Object.getOwnPropertyDescriptor(
    window.HTMLInputElement.prototype, 'value'
  )?.set;
  const set = (el, v) => {
    el.focus();
    if (nativeSetter) { nativeSetter.call(el, v); } else { el.value = v; }
    el.dispatchEvent(new Event('input',  { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  };
  const u = document.querySelector('input[name=username], #username');
  const p = document.querySelector('input[name=password], #password');
  if (!u || !p) return 'no-form';
  set(u, %s); set(p, %s);
  const isLogin = x => x.offsetParent && x.textContent.replace(/\\s+/g, '') === '登录';
  const btn = [...document.querySelectorAll('button, [role=button], a')].find(isLogin)
      || [...document.querySelectorAll('div, span')].find(x => x.children.length === 0 && isLogin(x));
  if (!btn) return 'no-button';
  btn.click();
  return 'clicked';
})()
"""


def _run_sync(coro: Any) -> Any:
    """在同步上下文运行协程：无运行中事件循环时直接 ``asyncio.run``，否则丢给独立线程。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _merge_cookies(
    browser_cookies: list[dict[str, Any]],
    extra_cookies: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """合并浏览器 cookie 与纯 HTTP 登录 cookie（按 ``(name, domain)`` 去重，后者优先）。"""
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for item in browser_cookies:
        if isinstance(item, dict) and item.get("name"):
            merged[(str(item["name"]), str(item.get("domain") or ""))] = dict(item)
    for item in extra_cookies:
        if isinstance(item, dict) and item.get("name"):
            merged[(str(item["name"]), str(item.get("domain") or ""))] = dict(item)
    return list(merged.values())


def trigger_captcha(
    browser: Browser,
    *,
    login_url: str,
    username: str,
    password: str,
    wait: float = 9.0,
) -> dict[str, str]:
    """打开登录页 → 填表点登录 → 抓回含图片素材的那次 ``get.php`` 响应。

    返回 ``{"url": ..., "body": ...}``；抓不到就是空 dict。
    """
    browser.enable_network()
    browser.navigate(login_url)
    time.sleep(4.0)

    script = _FILL_AND_SUBMIT % (json.dumps(username), json.dumps(password))
    # 先用一次普通求值确认页面结构（这一步不点提交，只探测表单在不在）
    probe = _PROBE_FORM
    try:
        has_form = browser.evaluate(probe)
    except CDPError as exc:
        raise CaptchaSolutionError(f"探测登录页失败：{exc}") from exc
    if not has_form:
        raise CaptchaSolutionError("登录页结构不符（找不到用户名/密码输入框）—— 可能已改版")

    # 关键：**点提交与监听必须在同一个读窗口里**。
    # ``browser.evaluate()`` 走的是 ``call()``，它会丢弃事件；如果先 evaluate 再
    # capture，极验那两发 get.php 早已发完，抓到的永远是空（2026-11-24 实测）。
    # ``trigger_script`` 就是为这种场景准备的：由 capture_response 自己发点击。
    # 极验 2026-11 的形态是**两发** get.php：
    #   ① api.geetest.com/get.php            → 只有配置（无 slice）
    #   ② api.geevisit.com/get.php?is_next=  → 才带背景图/滑块图
    # 所以必须直接匹配第 ②，不能笼统抓 "get.php"（抓到第 ① 就没图可用）。
    for pattern in (GET_PHP_NEXT_MARK, GET_PHP_MARK):
        captured = browser.capture_response(
            pattern, trigger_script=script, timeout=max(3.0, wait), settle=2.0,
        )
        body = captured.get("body") or ""
        if '"slice"' in body:
            return captured
        if captured:
            break   # 抓到了但没有图：别再空等第二种
    return {}


def solution_from_capture(captured: dict[str, str], *, referer: str = SSO_LOGIN,
                          http: Any = None) -> CaptchaSolution:
    """把抓到的素材交给求解器，拿 validate。"""
    from kedaibiao.net.http import HttpClient, UrllibTransport

    body = captured.get("body") or ""
    if not body:
        raise CaptchaSolutionError("没有素材（get.php 响应为空）")
    data = _parse_jsonp(body)
    payload = data.get("data") if isinstance(data.get("data"), dict) else data
    if not payload.get("slice") or not payload.get("bg"):
        raise CaptchaSolutionError("素材里没有图片地址 —— 可能抓错了那一次 get.php")

    own_http = http is None
    client = http or HttpClient(UrllibTransport(), timeout=45)
    gt = str(payload.get("gt") or "")
    challenge = str(payload.get("challenge") or "")
    s = str(payload.get("s") or "")
    headers = {"Referer": referer}

    def normalize(host: str, fallback: str) -> str:
        value = host or fallback
        return value.split("://", 1)[-1].strip("/")

    server = normalize(
        (payload.get("static_servers") or ["static.geetest.com"])[0], "static.geetest.com"
    )
    api = normalize(str(payload.get("api_server") or ""), "api.geevisit.com")

    async def run() -> v3.SolveResult:
        slice_bytes = (await client.get(f"https://{server}/{payload['slice']}",
                                        headers=headers)).body
        bg_bytes = (await client.get(f"https://{server}/{payload['bg']}",
                                     headers=headers)).body
        distance = v3.find_gap(slice_bytes, v3.unscramble(bg_bytes))
        slide_length = max(0, distance - 5)      # 与原实现一致的 5px 容差
        trace = v3.build_trace(slide_length)
        w = v3.compute_w(
            slide_length=slide_length, trace=trace, s=s, challenge=challenge,
            passtime=trace[-1][2], imgload=random.randint(100, 200), gt=gt,
        )
        query = (f"gt={gt}&challenge={challenge}&lang=zh-cn&pt=0&w={w}"
                 f"&callback=geetest_{int(time.time() * 1000)}")
        response = await client.get(f"https://{api}/ajax.php?{query}", headers=headers)
        parsed = _parse_jsonp(response.text())
        ok = bool(parsed.get("success")) or str(parsed.get("status") or "") in ("success", "ok")
        return v3.SolveResult(
            ok=ok, distance=distance,
            validate=str(parsed.get("validate") or ""),
            seccode=str(parsed.get("geetest_seccode") or ""),
            message="" if ok else str(parsed.get("message") or response.text()[:120]),
            raw=parsed,
        )

    try:
        started = time.time()
        result = _run_sync(run())
    finally:
        if own_http:
            del client

    if not result.ok:
        raise CaptchaSolutionError(f"极验校验未通过：{result.message}")
    return CaptchaSolution(
        gt=gt, challenge=challenge, validate=result.validate,
        distance=result.distance, elapsed=time.time() - started,
    )


def solve_login_captcha(
    browser: Browser,
    *,
    login_url: str,
    username: str,
    password: str,
    on_event: Callable[[str], None] | None = None,
) -> CaptchaSolution:
    """端到端：触发 → 抓素材 → 求解。**不负责登录**（那是调用方的事）。

    调用方拿到 :class:`CaptchaSolution` 后，用
    ``solution.login_fields()`` 拼进 ``cip/login`` 的请求体即可。
    """
    def emit(message: str) -> None:
        if on_event is not None:
            try:
                on_event(message)
            except Exception:  # noqa: BLE001
                pass

    emit("打开登录页并触发验证码…")
    captured = trigger_captcha(browser, login_url=login_url,
                               username=username, password=password)
    if not captured:
        raise CaptchaSolutionError(
            "没抓到极验素材。常见原因：页面结构变了、等待太短、"
            "或者没开 Target.setAutoAttach（跨域 iframe 里的请求看不到）。"
        )
    emit("已拿到素材，正在求解…")
    solution = solution_from_capture(captured)
    emit(f"求解成功：缺口 {solution.distance}px，耗时 {solution.elapsed:.2f}s")
    return solution


def save_session(session: CaptchaSolution, cookies: list[dict[str, Any]],
                 cookie_file: str | Path) -> Path:
    """把浏览器里的会话 cookie 落盘成账号的 cookie 文件（0600）。

    求解成功后浏览器里就是已登录态，取它的 cookie 等价于手动登录拿到的会话。
    """
    import stat
    from pathlib import Path as _Path

    out = _Path(cookie_file)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(cookies, ensure_ascii=False), encoding="utf-8")
    try:
        out.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    return out


# --------------------------------------------------------------------------
# 完整登录：密码 → （需要验证码就解）→ 会话 cookie
# --------------------------------------------------------------------------

#: 各平台的 SSO 登录入口（都跳到 sso.unipus.cn）
#: 各平台的**登录入口**。unipus 必须直接指向 SSO 并带 ``service``：
#: 访问 ``https://ucontent.unipus.cn/`` 会被重定向到 ``www.unipus.cn`` 首页
#: 而不是登录页（2026-11-24 实测：填表脚本返回 ``no-form``，随后「URL 不在
#: sso/login」被误判成登录成功）。``service`` 用门户地址，登录后才会下发门户 JWT。
PLATFORM_ENTRIES = {
    # AI 版（uai.unipus.cn）有**自己的**登录页，标题「U校园AI版5.0」，
    # 密码登录走 sso/0.1/sso/agreement + cip/login，service 是 https://uai.unipus.cn。
    # 之前指向 sso 登录页：那是经典版入口，页面上没有 AI 版的门户上下文。
    "unipus": "https://uai.unipus.cn/portal/sso/login",
    "pinco": "https://pinco.seewo.com/",
    "itest": "https://itestcloud.unipus.cn/utest/itest/login",
}


@dataclass(slots=True)
class SsoLoginResult:
    ok: bool
    cookies: list[dict[str, Any]] = field(default_factory=list)
    solution: CaptchaSolution | None = None
    message: str = ""
    needed_captcha: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "needed_captcha": self.needed_captcha,
            "message": self.message,
            "cookie_count": len(self.cookies),
            "cookie_names": [c.get("name") for c in self.cookies],
            "captcha": self.solution.to_dict() if self.solution else None,
        }


def login_via_browser(
    *,
    platform: str,
    username: str,
    password: str,
    service: str = "",
    cookie_file: str | Path | None = None,
    on_event: Callable[[str], None] | None = None,
    wait_after: float = 8.0,
) -> SsoLoginResult:
    """在浏览器里完成 SSO 登录，返回会话 cookie。

    两条路径自动选择：

    1. **风控已放行**（解过一次验证码之后常见）→ 直接填表登录，不弹验证码；
    2. **弹了验证码** → 抓页面那一次 ``get.php`` → 求解 → 把
       ``{challenge, validate, seccode}`` 注入 ``cip/login``。

    步骤 2 的登录请求**不走浏览器**（纯 HTTP），因为字段含义已经实测确认；
    浏览器只负责「触发验证码」和「把会话带起来」。
    """
    import json as _json

    from kedaibiao.browser.cdp import Browser, CDPError, find_browser
    from kedaibiao.net.http import HttpClient, UrllibTransport
    from kedaibiao.platforms.unipus import endpoints as _ep
    from kedaibiao.platforms.unipus.crypto import encrypt_login_field

    def emit(message: str) -> None:
        if on_event is not None:
            try:
                on_event(message)
            except Exception:  # noqa: BLE001
                pass

    entry = PLATFORM_ENTRIES.get(platform, "")
    if not entry:
        return SsoLoginResult(ok=False, message=f"未知平台 {platform!r}（没有登录入口）")
    service = service or (_ep.PORTAL_SERVICE if platform == "unipus" else entry)
    executable = find_browser()
    if not executable:
        return SsoLoginResult(ok=False, message="找不到 Chrome/Chromium")

    browser = Browser(executable=executable, timeout=40)
    result = SsoLoginResult(ok=False)
    try:
        browser.start()
        emit("打开 SSO 登录页…")
        browser.enable_network()
        browser.navigate(entry)
        time.sleep(4.0)

        # 只点一次：把「提交」放进抓包的**同一个读窗口**里。
        #
        # 不能先 evaluate 再 capture —— 极验的两次 get.php 会在 evaluate 返回前
        # 就发完，那些事件被 call() 丢掉，后面再听就永远等不到（2026-11-24 实测：
        # 报「停在登录页但没抓到极验素材」，其实是早就发过了）。
        script = _FILL_AND_SUBMIT % (_json.dumps(username), _json.dumps(password))
        captured = browser.capture_response(
            GET_PHP_NEXT_MARK,
            trigger_script=script,
            timeout=max(6.0, wait_after),
            settle=2.0,
        )

        def _landed_url() -> str:
            try:
                return str(browser.evaluate("location.href"))
            except CDPError:
                return ""

        def _has_session(cookies: list[Any]) -> bool:
            return any(c.name in _SESSION_COOKIE_HINTS for c in cookies)

        if not captured.get("body") or '"slice"' not in captured["body"]:
            # 没弹验证码 —— 风控放行，这次点击本身就是一次真登录。
            landed = _landed_url()
            cookies = browser.cookies()
            if _has_session(cookies):
                emit(f"直接登录成功（{landed[:60]}）")
                result.ok = True
                result.cookies = [c.to_dict() for c in cookies]
                if cookie_file:
                    save_session(None, result.cookies, cookie_file)  # type: ignore[arg-type]
                return result
            emit(f"没弹验证码但也没拿到会话（{landed[:60]}）")
            result.message = (
                "既没抓到极验素材、也没有会话 cookie："
                "可能账号或密码不对、被限流，或登录页改版了"
            )
            return result

        result.needed_captcha = True
        landed = _landed_url() or entry
        emit("求解中…")
        solution = solution_from_capture(captured, referer=landed)
        result.solution = solution
        emit(f"求解成功（缺口 {solution.distance}px）")

        # 纯 HTTP 登录（字段已实测确认）
        async def do_login() -> tuple[Any, Any, str]:
            transport = UrllibTransport()
            http = HttpClient(transport, timeout=45)
            payload = {
                "service": service,
                "username": encrypt_login_field(username),
                "password": encrypt_login_field(password),
                **solution.login_fields(),
            }
            response = await http.request(
                "POST", "https://sso.unipus.cn/sso/0.1/sso/cip/login",
                headers={"Content-Type": "application/json", "Referer": landed},
                body=_json.dumps(payload).encode(),
            )
            jwt_token = ""
            try:
                login_data = response.json()
            except Exception:  # noqa: BLE001
                login_data = {}
            ticket = (
                (login_data.get("rs") or {}).get("serviceTicket")
                if isinstance(login_data, dict)
                else ""
            )
            if str(login_data.get("code")) == "0" and ticket and platform == "unipus":
                qs = urllib.parse.urlencode({"ticket": ticket, "service": service})
                val_resp = await http.request(
                    "GET",
                    f"https://sso.unipus.cn{_ep.SSO_TICKET_VALIDATE}?{qs}",
                    headers={"Referer": landed},
                )
                try:
                    val_data = val_resp.json()
                    jwt_token = str(
                        ((val_data.get("rs") or {}).get("jwt") if isinstance(val_data, dict) else "")
                        or ""
                    )
                except Exception:  # noqa: BLE001
                    jwt_token = ""
            return response, transport, jwt_token

        response, transport, jwt_token = _run_sync(do_login())
        data = {}
        try:
            data = response.json()
        except Exception:  # noqa: BLE001
            pass
        if str(data.get("code")) != "0":
            result.message = f"注入验证码后登录仍被拒：{response.text()[:160]}"
            return result

        emit("登录成功，取会话 cookie…")
        extra_cookies: list[dict[str, Any]] = []
        for c in getattr(transport, "cookies", ()) or ():
            extra_cookies.append({
                "name": getattr(c, "name", ""),
                "value": getattr(c, "value", ""),
                "domain": getattr(c, "domain", ".unipus.cn"),
                "path": getattr(c, "path", "/") or "/",
                "secure": bool(getattr(c, "secure", False)),
                "expires": getattr(c, "expires", None),
            })
        if jwt_token:
            extra_cookies.append({
                "name": "jwt",
                "value": jwt_token,
                "domain": ".unipus.cn",
                "path": "/",
                "secure": True,
                "expires": None,
            })
        # 浏览器那边也把会话带起来（有些平台要额外跳一次）
        try:
            browser.navigate(service)
            time.sleep(3.0)
        except CDPError:
            pass
        result.ok = True
        browser_ck = [c.to_dict() for c in browser.cookies()]
        result.cookies = _merge_cookies(browser_ck, extra_cookies)
        if cookie_file:
            save_session(None, result.cookies, cookie_file)  # type: ignore[arg-type]
        result.message = "登录成功（验证码已自动求解）"
        return result
    except (CDPError, CaptchaSolutionError) as exc:
        result.message = f"{type(exc).__name__}: {exc}"
        return result
    except Exception as exc:  # noqa: BLE001
        result.message = f"{type(exc).__name__}: {exc}"
        return result
    finally:
        browser.close()
