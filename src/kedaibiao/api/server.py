"""Web 控制台的 HTTP 外壳 —— 标准库 ``http.server``。

**为什么不是 FastAPI**：本机 ``python3`` 没有 pip，``python3 -m venv`` 缺
``ensurepip`` 装不起来，FastAPI / uvicorn 都装不上。控制台是本地单人用，
标准库足够。

关键是**逻辑不在这里** —— 全部在 ``service.py``。这个文件只做三件事：
路由、JSON 编解码、安全检查。将来换 FastAPI，本文件整个删掉即可。

安全约定（详见 docs/web-console-api.md 第 5 节）：

- 默认只绑定 ``127.0.0.1``；
- 校验 ``Host`` 头，挡 DNS rebinding；
- POST 要求 ``Content-Type: application/json`` 且拒绝跨站 ``Origin`` ——
  浏览器对跨站 JSON 请求会先发预检，而本服务不返回任何 CORS 头，预检必然失败。
"""

from __future__ import annotations

import json
import logging
import signal
import socket
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from kedaibiao.api.service import ConsoleError, ConsoleService, Viewer
from kedaibiao.security.auth import SESSION_TTL

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".png": "image/png",
}
MAX_BODY = 64 * 1024

SESSION_COOKIE = "kdb_session"
#: 不需要登录就能访问的路径。
#:
#: **登录页本身必须公开** —— 它就在 index.html 里，被登录门拦住的话
#: 浏览器只会看到一个 401，用户连输入账号密码的地方都没有。
PUBLIC_PATHS = {
    # 控制台（v3）就是 / —— 自带登录门，所以入口必须公开。
    "/", "/index.html", "/v3", "/v3/",
    "/api/auth/login", "/api/auth/me",
    # 健康检查：排障时先确认服务活着（不返回任何数据）
    "/healthz",
    # 飞书事件与互动卡片回调（由飞书服务端直连，内部校验 verification_token 与白名单）
    "/api/feishu/events",
    "/api/feishu/card",
}
PUBLIC_PREFIXES = ("/static/",)
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self' data:; font-src 'self'; form-action 'none'; base-uri 'none'; "
    "frame-ancestors 'none'"
)


class ConsoleHandler(BaseHTTPRequestHandler):
    server_version = "kedaibiao-console"
    protocol_version = "HTTP/1.1"  # 始终带 Content-Length，可保持长连接

    #: 由 ``make_server`` 注入
    service: ConsoleService
    allowed_hosts: set[str] = set()
    #: 本次请求的 body 缓存（keep-alive 复用实例，每个请求开头重置）
    _raw_body: bytes | None = None
    _body_too_large: bool = False

    # -- 基础设施 ---------------------------------------------------------

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        log.debug("%s - %s", self.address_string(), fmt % args)

    def _send(self, status: int, body: bytes, content_type: str, **extra: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        pending = getattr(self, "_session_cookie", None)
        if pending:
            self.send_header("Set-Cookie", pending)
            self._session_cookie = None
        for key, value in extra.items():
            self.send_header(key.replace("_", "-"), value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _error(self, status: int, message: str, kind: str = "bad_request") -> None:
        self._json(status, {"error": message, "kind": kind})

    def _host_ok(self) -> bool:
        """挡 DNS rebinding：Host 头必须是本机可达的名字之一。"""
        if not self.allowed_hosts:
            return True
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return False
        # 含 userinfo 的 Host（user@p host）不是合法请求，出现就是伪造
        if "@" in host:
            return False
        bare = host.rsplit(":", 1)[0].strip("[]")
        return host in self.allowed_hosts or bare in self.allowed_hosts

    def _origin_ok(self) -> bool:
        """拒绝跨站 Origin。同源或没有 Origin（命令行工具）都放行。"""
        origin = self.headers.get("Origin")
        if not origin:
            return True
        if origin == "null":
            return False
        try:
            parsed = urlparse(origin)
        except ValueError:
            return False
        if not self.allowed_hosts:
            return True
        host = (parsed.netloc or "").lower()
        # ⚠️ 这里必须显式拒绝 userinfo：`http://127.0.0.1:8765@evil.example` 的
        # netloc 是 `127.0.0.1:8765@evil.example`，下面 rsplit(":") 会得到
        # `127.0.0.1` 从而命中白名单 —— 等于放行了跨站请求。
        # 浏览器序列化 Origin 时不带 userinfo，所以真实浏览器发不出这种值；
        # 但守卫自己要严格，不能依赖「浏览器不会这么发」。
        if "@" in host:
            return False
        bare = host.rsplit(":", 1)[0].strip("[]")
        return host in self.allowed_hosts or bare in self.allowed_hosts

    def _guard(self) -> bool:
        if not self._host_ok():
            self._error(HTTPStatus.FORBIDDEN, "Host 头不被允许", "forbidden")
            return False
        if not self._origin_ok():
            self._error(HTTPStatus.FORBIDDEN, "跨站请求被拒绝", "forbidden")
            return False
        return True

    # -- 会话 -------------------------------------------------------------

    def _token(self) -> str:
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            name, _, value = part.strip().partition("=")
            if name == SESSION_COOKIE:
                return value.strip()
        return ""

    def _viewer(self) -> Viewer:
        token = self._token()
        if not token:
            return Viewer()
        user = self.service.user_for_token(token)
        if user is None:
            return Viewer()
        return Viewer(
            user_id=int(user["id"]),
            is_superadmin=user.get("role") == "superadmin",
            username=user.get("username", ""),
        )

    def _require_auth(self, path: str, viewer: Viewer) -> bool:
        """返回 True 表示放行。未登录时已经写好 401，调用方直接返回。"""
        if path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES):
            return True
        if viewer.authenticated:
            return True
        self._error(HTTPStatus.UNAUTHORIZED, "请先登录", "unauthorized")
        return False

    def _set_session_cookie(self, token: str, max_age: int) -> None:
        self._session_cookie = (
            f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"
        )

    def _clear_session_cookie(self) -> None:
        self._session_cookie = (
            f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"
        )

    def _query(self) -> dict[str, list[str]]:
        return parse_qs(urlparse(self.path).query)

    def _drain_body(self) -> None:
        """把请求体读进缓存 —— 即使这条路由根本不解析它。

        为什么必须读：HTTP/1.1 是 keep-alive，socket 上没被读走的 body 字节会被
        当成**下一个请求行**。实测：``POST /api/accounts/1/activate`` 带 ``{}``
        （该路由不解析 body）之后，同一连接上的下一个请求报
        ``501 Unsupported method ('{}GET')``。
        缓存进 ``_raw_body`` 后，``_body_json`` 仍按需解析，行为不变。
        """
        if self._raw_body is not None:
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            self._raw_body = b""
            return
        if length > MAX_BODY:
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 64 * 1024))
                if not chunk:
                    break
                remaining -= len(chunk)
            self._raw_body = b""
            self._body_too_large = True
            return
        self._raw_body = self.rfile.read(length)

    def _body_json(self) -> Any:
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise ConsoleError(
                "POST 必须使用 Content-Type: application/json", kind="bad_request", status=415
            )
        if self._body_too_large:
            raise ConsoleError("请求体过大", kind="bad_request", status=413)
        raw = self._raw_body if self._raw_body is not None else b""
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ConsoleError(f"请求体不是合法 JSON: {exc}", kind="bad_request", status=400) from exc

    # -- 路由 -------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        self._dispatch("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    # 契约要求「失败一律 JSON」。http.server 对未实现的方法会回一段 HTML 501，
    # 既不走 {error,kind} 也不带安全响应头，所以在路由层显式接住这几种方法。
    def _method_not_allowed(self) -> None:
        self._raw_body = None
        if not self._guard():
            return
        self._error(
            HTTPStatus.METHOD_NOT_ALLOWED,
            f"{self.command} 不被支持；本控制台只有 GET / HEAD / POST",
            "method_not_allowed",
        )

    do_PUT = _method_not_allowed       # noqa: N815
    do_DELETE = _method_not_allowed    # noqa: N815
    do_PATCH = _method_not_allowed     # noqa: N815
    do_OPTIONS = _method_not_allowed   # noqa: N815

    def _dispatch(self, method: str) -> None:
        # keep-alive 下每个请求都要重置 body 缓存（handler 实例是复用的）
        self._raw_body = None
        self._body_too_large = False
        if method == "POST":
            # 先把 body 读掉：路由不解析它时也不能留在 socket 里（见 _drain_body）
            self._drain_body()
        if not self._guard():
            return
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            viewer = self._viewer()
            if not self._require_auth(path, viewer):
                return
            if method == "GET":
                self._route_get(path, viewer)
            else:
                self._route_post(path, viewer)
        except ConsoleError as exc:
            self._error(exc.status, str(exc), exc.kind)
        except Exception as exc:  # noqa: BLE001 - 兜底，别让服务线程静默死掉
            log.exception("处理 %s %s 失败", method, path)
            self._error(500, f"{type(exc).__name__}: {exc}", "internal")

    def _route_get(self, path: str, viewer: Viewer) -> None:
        if path == "/healthz":
            return self._json(200, {"ok": True, "service": "kedaibiao-console"})
        svc = self.service
        # / 与 /v3 = 模块化控制台（v3，资源在 /static/v3/）
        if path in ("/", "/index.html", "/v3", "/v3/"):
            return self._static("v3/index.html")
        if path.startswith("/static/"):
            return self._static(path[len("/static/") :])

        # -- 认证与用户 --
        if path == "/api/auth/me":
            if not viewer.authenticated:
                # 明确返回 null，别给一个 id=None 的假用户 —— 前端会误判成已登录
                return self._json(200, {"user": None, "is_superadmin": False})
            return self._json(200, {
                "user": {
                    "id": viewer.user_id,
                    "username": viewer.username,
                    "role": "superadmin" if viewer.is_superadmin else "user",
                },
                "is_superadmin": viewer.is_superadmin,
            })
        if path == "/api/users":
            return self._json(200, svc.users(viewer))
        if path.startswith("/api/users/"):
            return self._error(404, f"没有这个路由: {path}", "not_found")
        if path == "/api/accounts/login/platforms":
            return self._json(200, {
                "platforms": svc.auto_captcha_platforms(),
                "sms_platforms": svc.sms_login_platforms(),
            })
        if path.startswith("/api/accounts/auto-login/"):
            rest = path[len("/api/accounts/auto-login/") :].strip("/")
            if rest and "/" not in rest:
                return self._json(200, svc.auto_login_state(rest))
        if path.startswith("/api/accounts/login/"):
            parts = path[len("/api/accounts/login/") :].strip("/").split("/")
            if len(parts) == 1 and parts[0]:
                refresh = (self._query().get("refresh") or ["0"])[0] in ("1", "true", "yes")
                return self._json(200, svc.login_session_state(parts[0], refresh=refresh))
            if len(parts) == 2 and parts[0] and parts[1] == "frame":
                frame = svc.login_session_frame(parts[0])
                if frame is None:
                    self._send(404, b"no frame", "text/plain")
                    return
                self._send(200, frame, "image/jpeg")
                return
        if path == "/api/accounts":
            return self._json(200, svc.accounts(
                viewer,
                platform=self._query().get("platform", [None])[0],
                owner_id=self._owner_param(),
            ))
        if path == "/api/platforms/chaoxing/captcha":
            query = parse_qs(urlparse(self.path).query)
            job_id = (query.get("job") or [""])[0]
            info = svc.chaoxing_captcha(job_id) if job_id else None
            if info is None:
                return self._json(200, {"ok": False, "error": "当前页面没有滑块验证码"})
            return self._json(200, {"ok": True, **info})

        if path == "/api/wjx/image":
            query = parse_qs(urlparse(self.path).query)
            img_url = (query.get("url") or [""])[0]
            from kedaibiao.platforms.wjx.solver import fetch_wjx_image_bytes  # noqa: PLC0415

            fetched = fetch_wjx_image_bytes(img_url) if img_url else None
            if fetched is None:
                self._send(404, b"image not available", "text/plain")
                return
            mime, data = fetched
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, max-age=300")
            self.end_headers()
            self.wfile.write(data)
            return

        if path in ("/api/platforms/chaoxing/live", "/api/wjx/live"):
            query = parse_qs(urlparse(self.path).query)
            job_id = (query.get("job") or [""])[0]
            frame = svc.chaoxing_live(job_id) if job_id else None
            if frame is None:
                self._send(404, b"no frame", "text/plain")
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(frame)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(frame)
            return
        # 注意顺序：/api/platforms/<name>/actions 必须先于 /api/platforms 判断
        if path.startswith("/api/platforms/") and path.endswith("/pending-summary"):
            name = path[len("/api/platforms/") : -len("/pending-summary")].strip("/")
            if not name or "/" in name:
                return self._error(404, f"没有这个路由: {path}", "not_found")
            query = self._query()
            raw_acct = (query.get("account_id") or [""])[0].strip()
            include_ended = (query.get("include_ended") or ["0"])[0] in ("1", "true", "yes")
            return self._json(200, self.service.unipus_pending_summary(
                name,
                viewer=viewer,
                account_id=int(raw_acct) if raw_acct else None,
                include_ended=include_ended,
            ))

        if path.startswith("/api/platforms/") and path.endswith("/course-tree"):
            name = path[len("/api/platforms/") : -len("/course-tree")].strip("/")
            if not name or "/" in name:
                return self._error(404, f"没有这个路由: {path}", "not_found")
            query = self._query()
            course = (query.get("course") or [""])[0]
            with_state = (query.get("with_state") or ["1"])[0] not in ("0", "false", "no")
            state_scope = (query.get("state") or ["required"])[0]
            if state_scope not in ("required", "all", "none"):
                state_scope = "required"
            return self._json(200, self.service.course_tree(
                name, course, viewer=viewer, with_state=with_state,
                state_scope=state_scope,
            ))

        if path.startswith("/api/platforms/"):
            parts = path[len("/api/platforms/") :].split("/")
            if len(parts) == 3 and parts[1] == "session" and parts[2] == "login-info":
                return self._json(200, svc.session_login_info(parts[0]))
            if len(parts) == 2 and parts[1] == "logs" and parts[0]:
                return self._json(200, svc.platform_logs(
                    parts[0], limit=self._int_param("limit", 200)
                ))
            if len(parts) == 2 and parts[1] == "actions" and parts[0]:
                return self._json(200, svc.actions(parts[0]))
            if self._try_module_route("GET", path, viewer):
                return
            return self._error(404, f"没有这个路由: {path}", "not_found")

        if path == "/api/modules":
            return self._json(200, svc.modules(viewer))

        scope = self._platform_param()
        if path == "/api/overview":
            return self._json(200, svc.overview(scope, owner_id=self._owner_param(), viewer=viewer))
        if path == "/api/statistics":
            return self._json(200, svc.statistics(owner_id=self._owner_param(), viewer=viewer))
        if path == "/api/settings":
            return self._json(200, svc.settings_view())
        if path == "/api/settings/llm":
            # 只读视图：工具页（LLM 配置中心）首屏靠它；密钥只报有没有设
            return self._json(200, svc.llm_status())
        if path == "/api/platforms":
            return self._json(200, svc.platforms())
        if path == "/api/schedule":
            return self._json(200, svc.schedule_status())
        if path == "/api/monitor/status":
            return self._json(200, svc.monitor_status(viewer=viewer))
        if path == "/api/monitor/feishu/chats":
            return self._json(200, svc.list_feishu_chats(viewer=viewer))
        if path == "/api/neusoft/jw/overview":
            term = (self._query().get("term") or [""])[0]
            return self._json(200, svc.neusoft_jw_overview(viewer=viewer, term_code=term))
        if path.startswith("/api/neusoft/jw/qr/"):
            sid = path[len("/api/neusoft/jw/qr/") :].strip("/")
            if sid and "/" not in sid:
                return self._json(200, svc.neusoft_jw_qr_status(sid))
        if path == "/api/neusoft/xk/status":
            return self._json(200, svc.neusoft_xk_status(viewer=viewer))
        if path == "/api/runs":
            return self._json(200, svc.runs(self._int_param("limit", 50), scope, owner_id=self._owner_param(), viewer=viewer))
        if path == "/api/submissions":
            return self._json(200, svc.submissions(self._int_param("limit", 50), scope, owner_id=self._owner_param(), viewer=viewer))
        if path == "/api/bank":
            return self._json(200, svc.bank(scope, owner_id=self._owner_param(), viewer=viewer))
        if path == "/api/events":
            return self._json(200, svc.events(self._int_param("limit", 100)))
        if path == "/api/jobs":
            return self._json(200, svc.jobs(scope, owner_id=self._owner_param(), viewer=viewer))
        if path.startswith("/api/essays/jobs/"):
            return self._json(200, svc.grade_job(path[len("/api/essays/jobs/") :]))
        if path.startswith("/api/jobs/"):
            return self._json(200, svc.job(path[len("/api/jobs/") :]))
        self._error(404, f"没有这个路由: {path}", "not_found")

    def _route_post(self, path: str, viewer: Viewer) -> None:
        # -- 认证 --
        if path == "/api/auth/login":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            user, session = self.service.login(
                str(payload.get("username") or ""), str(payload.get("password") or "")
            )
            self._set_session_cookie(session.token, int(SESSION_TTL.total_seconds()))
            return self._json(200, {"user": user})

        if path == "/api/auth/logout":
            self.service.logout(self._token())
            self._clear_session_cookie()
            return self._json(200, {"ok": True})

        # -- 大模型配置（控制台可改，只有超管能写）--
        if path == "/api/settings/llm":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.update_llm_config(viewer, payload))
        if path == "/api/settings/llm/test":
            self._body_json()  # 统一要求 JSON Content-Type，body 可为空
            return self._json(200, self.service.test_llm_connection(viewer))

        if path == "/api/modules/watcher":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            enabled = payload.get("enabled")
            debounce = payload.get("debounce_ms")
            return self._json(200, self.service.configure_watcher(
                viewer,
                enabled=None if enabled is None else bool(enabled),
                debounce_ms=None if debounce is None else int(debounce),
            ))
        if path.startswith("/api/modules/"):
            parts = path[len("/api/modules/") :].split("/")
            if len(parts) == 2 and parts[0]:
                mod_id, op = parts
                if op == "reload":
                    self._body_json()
                    return self._json(200, self.service.reload_module(viewer, mod_id))
                if op == "enable":
                    self._body_json()
                    return self._json(200, self.service.enable_module(viewer, mod_id))
                if op == "disable":
                    self._body_json()
                    return self._json(200, self.service.disable_module(viewer, mod_id))
            return self._error(404, f"没有这个路由: {path}", "not_found")

        # -- 飞书事件订阅 / 互动卡片回调（免控制台 cookie，内部按 verification_token 鉴权） --
        if path == "/api/feishu/events":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            res = self.service.handle_feishu_event(payload)
            status = int(res.pop("status", 200)) if isinstance(res, dict) and "status" in res else 200
            return self._json(status, res)
        if path == "/api/feishu/card":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            res = self.service.handle_feishu_card(payload)
            status = int(res.pop("status", 200)) if isinstance(res, dict) and "status" in res else 200
            return self._json(status, res)

        # -- 作业/课程智能提醒轮询与飞书远程控制 --
        if path == "/api/monitor/config":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.save_monitor_config(payload, viewer=viewer))
        if path == "/api/monitor/run":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.run_monitor_scan(payload, viewer=viewer))
        if path == "/api/monitor/test-feishu":
            self._body_json()
            return self._json(200, self.service.test_feishu_monitor(viewer=viewer))
        if path == "/api/monitor/feishu/autodiscover":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.autodiscover_feishu(payload, viewer=viewer))
        if path == "/api/monitor/command":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.run_monitor_command(payload, viewer=viewer))

        # -- 东软教务系统（teach.neusoft.edu.cn：账号密码 / 企业微信扫码 + 成绩课表考试） --
        if path == "/api/neusoft/jw/login":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.neusoft_jw_login(payload, viewer=viewer))
        if path == "/api/neusoft/jw/qr/start":
            self._body_json()
            return self._json(200, self.service.neusoft_jw_qr_start(viewer=viewer))
        if path.startswith("/api/neusoft/jw/qr/") and path.endswith("/cancel"):
            sid = path[len("/api/neusoft/jw/qr/") : -len("/cancel")].strip("/")
            if sid and "/" not in sid:
                self._body_json()
                return self._json(200, self.service.neusoft_jw_qr_cancel(sid))
        if path == "/api/neusoft/jw/logout":
            self._body_json()
            return self._json(200, self.service.neusoft_jw_logout(viewer=viewer))

        # -- 东软选课助手（xk.neusoft.edu.cn） --
        if path == "/api/neusoft/xk/captcha":
            self._body_json()
            return self._json(200, self.service.neusoft_xk_captcha())
        if path == "/api/neusoft/xk/login":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.neusoft_xk_login(payload, viewer=viewer))
        if path == "/api/neusoft/xk/logout":
            self._body_json()
            return self._json(200, self.service.neusoft_xk_logout(viewer=viewer))
        if path == "/api/neusoft/xk/batch":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.neusoft_xk_select_batch(payload, viewer=viewer))
        if path == "/api/neusoft/xk/courses":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.neusoft_xk_courses(payload, viewer=viewer))
        if path == "/api/neusoft/xk/enrolled":
            payload = self._body_json()
            if not isinstance(payload, dict):
                payload = {}
            return self._json(200, self.service.neusoft_xk_enrolled(payload, viewer=viewer))
        if path == "/api/neusoft/xk/batch-courses":
            payload = self._body_json()
            if not isinstance(payload, dict):
                payload = {}
            return self._json(200, self.service.neusoft_xk_batch_courses(payload, viewer=viewer))
        if path == "/api/neusoft/xk/select":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.neusoft_xk_select_one(payload, viewer=viewer))
        if path == "/api/neusoft/xk/drop":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.neusoft_xk_drop_one(payload, viewer=viewer))
        if path == "/api/neusoft/xk/plan":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.neusoft_xk_save_plan(payload, viewer=viewer))
        if path.startswith("/api/neusoft/xk/task/"):
            op = path[len("/api/neusoft/xk/task/") :].strip("/")
            if op in ("start", "pause", "resume", "stop"):
                payload = self._body_json()
                if not isinstance(payload, dict):
                    payload = {}
                return self._json(200, self.service.neusoft_xk_task_action(op, payload, viewer=viewer))

        # -- 用户管理 --
        if path == "/api/users":
            return self._json(200, self._create_user(viewer))
        if path.startswith("/api/users/"):
            parts = path[len("/api/users/") :].split("/")
            if len(parts) == 2 and parts[0].isdigit():
                user_id = int(parts[0])
                if parts[1] == "delete":
                    self.service.delete_user(viewer, user_id)
                    return self._json(200, {"ok": True})
                if parts[1] == "update":
                    payload = self._body_json()
                    if not isinstance(payload, dict):
                        raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
                    return self._json(200, self.service.update_user(
                        viewer, user_id,
                        username=payload.get("username"),
                        password=payload.get("password"),
                        role=payload.get("role"),
                        disabled=payload.get("disabled"),
                        note=payload.get("note"),
                    ))
            return self._error(404, f"没有这个路由: {path}", "not_found")

        # -- 滑块类平台：自动求解登录（复用 geetest 求解器） --
        if path == "/api/accounts/auto-login/start":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.start_auto_login(
                viewer,
                str(payload.get("platform") or ""),
                username=str(payload.get("username") or ""),
                password=str(payload.get("password") or ""),
                label=str(payload.get("label") or ""),
            ))

        # -- 粘贴会话（用户自己登，我们只存会话） --
        if path.startswith("/api/platforms/") and path.endswith("/session"):
            name = path[len("/api/platforms/") : -len("/session")].strip("/")
            if name and "/" not in name:
                payload = self._body_json()
                if not isinstance(payload, dict):
                    raise ConsoleError(
                        "请求体必须是 JSON 对象", kind="bad_request", status=400
                    )
                return self._json(200, self.service.import_session(
                    viewer, name, str(payload.get("cookie") or ""),
                    account_id=payload.get("account_id"),
                ))

        # -- 交互式登录（密码+验证码 / 免密短信验证码） --
        if path == "/api/accounts/login/start":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.start_interactive_login(
                viewer,
                str(payload.get("platform") or ""),
                username=str(payload.get("username") or ""),
                password=str(payload.get("password") or ""),
                mode=str(payload.get("mode") or "password"),
            ))
        if path.startswith("/api/accounts/login/"):
            parts = path[len("/api/accounts/login/") :].split("/")
            session_id = parts[0]
            if len(parts) != 2:
                return self._error(404, f"没有这个路由: {path}", "not_found")
            action = parts[1]
            if action == "code":
                payload = self._body_json()
                code = str((payload or {}).get("code") or "") if isinstance(payload, dict) else ""
                return self._json(200, self.service.login_session_code(session_id, code))
            if action == "sms":
                payload = self._body_json()
                payload = payload if isinstance(payload, dict) else {}
                return self._json(200, self.service.login_session_sms(
                    session_id,
                    action=str(payload.get("action") or "send"),
                    code=str(payload.get("code") or ""),
                ))
            if action == "pointer":
                payload = self._body_json()
                if not isinstance(payload, dict):
                    raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
                kind = str(payload.get("type") or "")
                raw_points = payload.get("points")
                if kind.strip().lower() == "drag":
                    if not isinstance(raw_points, list):
                        raise ConsoleError("drag 请求必须提供 points 数组", kind="bad_request", status=400)
                    return self._json(200, self.service.login_session_pointer(
                        session_id, "drag", points=raw_points
                    ))
                return self._json(200, self.service.login_session_pointer(
                    session_id,
                    kind,
                    float(payload.get("nx") or 0.0),
                    float(payload.get("ny") or 0.0),
                ))
            if action == "finish":
                payload = self._body_json()
                payload = payload if isinstance(payload, dict) else {}
                return self._json(200, self.service.finish_interactive_login(
                    viewer,
                    session_id,
                    account_id=payload.get("account_id"),
                    label=str(payload.get("label") or ""),
                    username=str(payload.get("username") or ""),
                ))
            if action == "cancel":
                return self._json(200, self.service.cancel_interactive_login(session_id))
            return self._error(404, f"没有这个路由: {path}", "not_found")

        # -- 平台账号 --
        if path == "/api/accounts":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(201, self.service.add_account(
                viewer,
                str(payload.get("platform") or ""),
                label=str(payload.get("label") or ""),
                username=str(payload.get("username") or ""),
                password=str(payload.get("password") or ""),
                login_now=bool(payload.get("login", True)),
                owner_id=payload.get("owner_id"),
            ))
        if path.startswith("/api/accounts/"):
            parts = path[len("/api/accounts/") :].split("/")
            if len(parts) == 2 and parts[0].isdigit():
                account_id = int(parts[0])
                if parts[1] == "activate":
                    return self._json(200, self.service.activate_account(viewer, account_id))
                if parts[1] == "delete":
                    self.service.delete_account(viewer, account_id)
                    return self._json(200, {"ok": True})
                if parts[1] == "login":
                    payload = self._body_json()
                    if not isinstance(payload, dict):
                        raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
                    return self._json(200, self.service.login_account(
                        viewer, account_id, str(payload.get("password") or "")
                    ))
                if parts[1] == "auto-login":
                    # 打开/关闭「记住密码」：打开时必须当场登录成功才保存
                    payload = self._body_json()
                    if not isinstance(payload, dict):
                        raise ConsoleError(
                            "请求体必须是 JSON 对象", kind="bad_request", status=400
                        )
                    return self._json(200, self.service.set_auto_login(
                        viewer, account_id,
                        enabled=bool(payload.get("enabled")),
                        password=str(payload.get("password") or ""),
                    ))
                if parts[1] == "session":
                    # 粘贴会话登录：用户在自己浏览器登好，把 Cookie 整行粘过来
                    payload = self._body_json()
                    if not isinstance(payload, dict):
                        raise ConsoleError(
                            "请求体必须是 JSON 对象", kind="bad_request", status=400
                        )
                    return self._json(200, self.service.import_session(
                        viewer,
                        str(payload.get("platform") or ""),
                        str(payload.get("cookie") or ""),
                        account_id=account_id,
                    ))
                if parts[1] == "update":
                    payload = self._body_json()
                    if not isinstance(payload, dict):
                        raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
                    return self._json(200, self.service.update_account(
                        viewer, account_id,
                        label=payload.get("label"), username=payload.get("username"),
                    ))
                if parts[1] == "progress":
                    return self._json(200, self.service.sync_account_progress(
                        viewer, account_id
                    ))
            return self._error(404, f"没有这个路由: {path}", "not_found")

        # -- iTEST 一键自动化（后台任务 + 流式日志）--
        if path == "/api/platforms/itest/auto":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            wait = payload.get("autosave_wait")
            raw_acct = payload.get("account_id")
            job = self.service.start_itest_auto(
                str(payload.get("exam_id") or ""),
                viewer=viewer,
                autosave_wait=None if wait is None else float(wait),
                account_id=int(raw_acct) if raw_acct not in (None, "") else None,
            )
            return self._json(202, job)
        if path == "/api/platforms/itest/manual":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            answers = payload.get("answers")
            if not isinstance(answers, dict):
                raise ConsoleError("answers 必须是对象", kind="bad_request", status=400)
            return self._json(200, self.service.save_itest_manual(
                str(payload.get("exam_id") or ""),
                {str(k): str(v) for k, v in answers.items()},
                viewer=viewer,
            ))

        # -- 品课：计划 → 人工复核 → 提交 --
        # 两步必须分开：plan 只读，把「要交什么」和内容 digest 摆给用户看；
        # submit-reviewed 带回那个 digest，服务层重新 plan 比对一致才真提交。
        if path == "/api/platforms/pinco/plan":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.pinco_plan(
                viewer,
                course=str(payload.get("course") or ""),
                limit=self._body_int(payload, "limit", default=0),
            ))
        if path == "/api/platforms/pinco/submit-reviewed":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.pinco_submit_reviewed(
                viewer,
                str(payload.get("assignment_id") or ""),
                # 字段名两种都收：digest 是新接口的名字，plan_digest 是早期草稿用的
                str(payload.get("digest") or payload.get("plan_digest") or ""),
                course=str(payload.get("course") or ""),
                limit=self._body_int(payload, "limit", default=0),
            ))

        if path.startswith("/api/jobs/") and path.endswith("/cancel"):
            job_id = path[len("/api/jobs/") : -len("/cancel")].strip("/")
            if not job_id or "/" in job_id:
                return self._error(404, f"没有这个路由: {path}", "not_found")
            return self._json(200, self.service.cancel_job(job_id))

        if path in ("/api/platforms/chaoxing/pointer", "/api/wjx/pointer"):
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.chaoxing_pointer(
                str(payload.get("job") or ""),
                str(payload.get("type") or ""),
                float(payload.get("nx") or 0.0),
                float(payload.get("ny") or 0.0),
            ))

        # -- 问卷星（wjx）：读取题目结构 / AI 多题型作答 / 人工接管填表 --
        if path == "/api/wjx/inspect":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.wjx_inspect(
                str(payload.get("url") or ""),
                cookie=str(payload.get("cookie") or ""),
                prefer_browser=bool(payload.get("prefer_browser")),
            ))
        if path == "/api/wjx/plan":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.wjx_plan(
                payload.get("survey") if isinstance(payload.get("survey"), dict) else {},
                mode=str(payload.get("mode") or "survey"),
                instruction=str(payload.get("instruction") or ""),
            ))
        if path == "/api/wjx/jobs":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(202, self.service.start_wjx_job(payload, viewer=viewer))

        if path.startswith("/api/jobs/") and path.endswith("/human"):
            job_id = path[len("/api/jobs/") : -len("/human")].strip("/")
            return self._json(200, {"ok": self.service.mark_human(job_id)})

        if path.startswith("/api/platforms/") and path.endswith("/meta-batch"):
            name = path[len("/api/platforms/") : -len("/meta-batch")].strip("/")
            if name != "chaoxing":
                raise ConsoleError(
                    f"{name} 没有考试元信息入口", kind="not_supported", status=501
                )
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.chaoxing_meta_batch(payload, viewer=viewer))

        if path.startswith("/api/platforms/") and path.endswith("/meta"):
            name = path[len("/api/platforms/") : -len("/meta")].strip("/")
            if name != "chaoxing":
                raise ConsoleError(
                    f"{name} 没有考试元信息入口", kind="not_supported", status=501
                )
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.chaoxing_meta(payload, viewer=viewer))

        if path.startswith("/api/platforms/") and path.endswith("/jobs"):
            name = path[len("/api/platforms/") : -len("/jobs")].strip("/")
            if not name or "/" in name:
                return self._error(404, f"没有这个路由: {path}", "not_found")
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            action = str(payload.pop("action", "") or "")
            if name != "chaoxing":
                raise ConsoleError(
                    f"{name} 没有后台任务入口", kind="not_supported", status=501
                )
            raw_acct = payload.get("account_id")
            return self._json(202, self.service.start_chaoxing_job(
                action,
                payload,
                viewer=viewer,
                account_id=int(raw_acct) if raw_acct not in (None, "") else None,
            ))

        if path.startswith("/api/platforms/") and path.endswith("/auto-complete-all"):
            name = path[len("/api/platforms/") : -len("/auto-complete-all")].strip("/")
            if not name or "/" in name:
                return self._error(404, f"没有这个路由: {path}", "not_found")
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError(
                    "请求体必须是 JSON 对象", kind="bad_request", status=400
                )
            raw_acct = payload.get("account_id")
            raw_llm = payload.get("llm_subjective")
            raw_round = payload.get("round_minutes")
            raw_courses = payload.get("courses")
            courses_list = list(raw_courses) if isinstance(raw_courses, list) else None
            return self._json(202, self.service.start_unipus_auto_complete_all(
                name,
                courses=courses_list,
                do_tasks=bool(payload.get("do_tasks", True)),
                do_duration=bool(payload.get("do_duration", True)),
                confirm=bool(payload.get("confirm", False)),
                only_required=bool(payload.get("only_required", True)),
                llm_subjective=None if raw_llm is None else bool(raw_llm),
                subjective_placeholder=str(payload.get("subjective_placeholder") or ""),
                interval=payload.get("interval") or 20,
                max_groups_per_course=payload.get("max_groups_per_course") or 200,
                round_minutes=None if raw_round in (None, "") else raw_round,
                include_ended=bool(payload.get("include_ended", False)),
                viewer=viewer,
                account_id=int(raw_acct) if raw_acct not in (None, "") else None,
            ))

        if path.startswith("/api/platforms/") and path.endswith("/brush"):
            name = path[len("/api/platforms/") : -len("/brush")].strip("/")
            if not name or "/" in name:
                return self._error(404, f"没有这个路由: {path}", "not_found")
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError(
                    "请求体必须是 JSON 对象", kind="bad_request", status=400
                )
            raw_acct = payload.get("account_id")
            raw_llm = payload.get("llm_subjective")
            raw_target_hours = payload.get("target_hours")
            raw_round_min = payload.get("round_minutes")
            return self._json(202, self.service.start_brush(
                name,
                course=str(payload.get("course") or ""),
                minutes=payload.get("minutes") if payload.get("minutes") not in (None, "") else 10,
                confirm=bool(payload.get("confirm", False)),
                submit_pending=bool(payload.get("submit_pending", False)),
                only_required=bool(payload.get("only_required", True)),
                interval=payload.get("interval") or 20,
                max_groups=payload.get("max_groups") or 60,
                subjective_placeholder=str(payload.get("subjective_placeholder") or ""),
                llm_subjective=None if raw_llm is None else bool(raw_llm),
                resubmit_incomplete=bool(payload.get("resubmit_incomplete", False)),
                rooms=payload.get("rooms") or 6,
                mode=str(payload.get("mode") or ""),
                duration_strategy=str(payload.get("duration_strategy") or "task"),
                until_target=bool(payload.get("until_target", False)),
                target_hours=None if raw_target_hours in (None, "") else raw_target_hours,
                round_minutes=None if raw_round_min in (None, "") else raw_round_min,
                viewer=viewer,
                account_id=int(raw_acct) if raw_acct not in (None, "") else None,
            ))

        if path.startswith("/api/platforms/") and path.endswith("/batch-submit"):
            name = path[len("/api/platforms/") : -len("/batch-submit")].strip("/")
            if not name or "/" in name:
                return self._error(404, f"没有这个路由: {path}", "not_found")
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError(
                    "请求体必须是 JSON 对象", kind="bad_request", status=400
                )
            try:
                limit = int(payload.get("limit") or 0)
            except (TypeError, ValueError) as exc:
                raise ConsoleError(
                    "limit 必须是整数", kind="bad_request", status=400
                ) from exc
            try:
                interval = float(payload.get("interval") or 8.0)
            except (TypeError, ValueError) as exc:
                raise ConsoleError(
                    "interval 必须是数字（秒）", kind="bad_request", status=400
                ) from exc
            raw_acct = payload.get("account_id")
            raw_llm = payload.get("llm_subjective")
            return self._json(202, self.service.start_batch_submit(
                name,
                course=str(payload.get("course") or ""),
                confirm=bool(payload.get("confirm", False)),
                limit=limit,
                interval=interval,
                skip_done=bool(payload.get("skip_done", True)),
                llm_subjective=None if raw_llm is None else bool(raw_llm),
                subjective_placeholder=str(payload.get("subjective_placeholder") or ""),
                viewer=viewer,
                account_id=int(raw_acct) if raw_acct not in (None, "") else None,
            ))

        if path.startswith("/api/platforms/"):
            parts = path[len("/api/platforms/") :].split("/")
            if len(parts) == 3 and parts[1] == "actions" and parts[0] and parts[2]:
                payload = self._body_json()
                if not isinstance(payload, dict):
                    raise ConsoleError(
                        "请求体必须是 JSON 对象", kind="bad_request", status=400
                    )
                return self._json(200, self.service.run_action(
                    parts[0], parts[2], payload, viewer=viewer
                ))
            if self._try_module_route("POST", path, viewer):
                return
            return self._error(404, f"没有这个路由: {path}", "not_found")

        if path == "/api/essays/lookup":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            raw_acct = payload.get("account_id")
            return self._json(200, self.service.lookup_essay(
                str(payload.get("rid") or payload.get("assignment_id") or ""),
                platform=str(payload.get("platform") or "pigai"),
                viewer=viewer,
                account_id=int(raw_acct) if raw_acct not in (None, "") else None,
            ))

        if path == "/api/essays/grade-loop":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            raw_acct = payload.get("account_id")
            return self._json(202, self.service.start_grade_loop(
                str(payload.get("platform") or ""),
                str(payload.get("assignment_id") or payload.get("rid") or ""),
                target_score=float(payload.get("target_score") or 90),
                max_attempts=int(payload.get("max_attempts") or 3),
                initial_essay=str(payload.get("initial_essay") or ""),
                viewer=viewer,
                analysis_timeout=float(payload.get("analysis_timeout") or 180),
                resubmit_without_score=bool(payload.get("resubmit_without_score")),
                account_id=int(raw_acct) if raw_acct not in (None, "") else None,
            ))

        if path == "/api/essays/wait":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            raw_acct = payload.get("account_id")
            return self._json(200, self.service.wait_essay_grade(
                str(payload.get("assignment_id") or payload.get("rid") or ""),
                str(payload.get("eid") or ""),
                platform=str(payload.get("platform") or "pigai"),
                timeout=float(payload.get("timeout") or 180),
                viewer=viewer,
                account_id=int(raw_acct) if raw_acct not in (None, "") else None,
            ))

        if path == "/api/essays/fetch":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            raw_acct = payload.get("account_id")
            return self._json(200, self.service.fetch_essay_grade(
                str(payload.get("platform") or "pigai"),
                str(payload.get("assignment_id") or payload.get("rid") or ""),
                str(payload.get("eid") or ""),
                viewer=viewer,
                trigger_analysis=bool(payload.get("trigger_analysis", True)),
                account_id=int(raw_acct) if raw_acct not in (None, "") else None,
            ))

        if path == "/api/assignments/detail":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.assignment_detail(
                str(payload.get("platform") or ""),
                str(payload.get("assignment_id") or ""),
                viewer=viewer,
            ))

        if path == "/api/essays/history":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.essay_history(
                str(payload.get("assignment_id") or payload.get("rid") or ""),
                platform=str(payload.get("platform") or "pigai"),
                viewer=viewer,
            ))

        if path == "/api/assignments/submit":
            payload = self._body_json()
            if not isinstance(payload, dict):
                raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
            return self._json(200, self.service.submit_assignment(
                str(payload.get("platform") or ""),
                str(payload.get("assignment_id") or ""),
                viewer=viewer,
                confirm=bool(payload.get("confirm", False)),
                # 人工改过的答案（只随 confirm=true 生效），形状由服务层校验。
                overrides=payload.get("answers"),
            ))

        if path != "/api/run":
            return self._error(404, f"没有这个路由: {path}", "not_found")

        payload = self._body_json()
        if not isinstance(payload, dict):
            raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)

        platform = payload.get("platform")
        if not isinstance(platform, str) or not platform.strip():
            raise ConsoleError("缺少 platform 字段", kind="bad_request", status=400)

        kinds = payload.get("kinds") or []
        if not isinstance(kinds, list):
            raise ConsoleError("kinds 必须是数组", kind="bad_request", status=400)

        try:
            limit = int(payload.get("limit") or 0)
        except (TypeError, ValueError) as exc:
            raise ConsoleError("limit 必须是整数", kind="bad_request", status=400) from exc

        raw_acct = payload.get("account_id")
        job = self.service.start_run(
            platform.strip(),
            live=bool(payload.get("live", False)),
            limit=limit,
            kinds=[str(k) for k in kinds],
            viewer=viewer,
            account_id=int(raw_acct) if raw_acct not in (None, "") else None,
        )
        self._json(HTTPStatus.ACCEPTED, job)

    def _try_module_route(self, method: str, path: str, viewer: Viewer) -> bool:
        if not path.startswith("/api/platforms/"):
            return False
        rest = path[len("/api/platforms/") :]
        name, sep, subpath = rest.partition("/")
        if not name or not sep or not subpath:
            return False
        manager = getattr(self.service, "module_manager", None)
        if manager is None or not manager.has_module(name):
            return False
        matched = manager.match_route(name, method, subpath)
        if matched is None:
            return False
        _gen, spec, route_params = matched
        if spec.requires_superadmin:
            viewer.require_superadmin()
        body = self._body_json() if method == "POST" else None
        ctx = {
            "service": self.service,
            "viewer": viewer,
            "platform": name,
            "params": route_params,
            "query": self._query(),
            "body": body,
        }
        with self.service._acquire_platform_module(name):
            result = spec.handler(ctx)
        if isinstance(result, tuple) and len(result) == 3 and isinstance(result[1], (bytes, bytearray)):
            self._send(int(result[0]), bytes(result[1]), str(result[2]))
        elif isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], int):
            self._json(result[0], result[1])
        else:
            self._json(200, result)
        return True

    def _owner_param(self) -> int | None:
        """超管用 ``?owner_id=`` 指定看谁的数据。普通用户传别人会被 403。"""
        raw = self._query().get("owner_id", [None])[0]
        if raw in (None, ""):
            return None
        try:
            return int(raw)
        except ValueError:
            raise ConsoleError("owner_id 必须是整数", kind="bad_request", status=400) from None

    def _create_user(self, viewer: Viewer) -> dict[str, Any]:
        payload = self._body_json()
        if not isinstance(payload, dict):
            raise ConsoleError("请求体必须是 JSON 对象", kind="bad_request", status=400)
        return self.service.create_user(
            viewer,
            str(payload.get("username") or ""),
            str(payload.get("password") or ""),
            role=str(payload.get("role") or "user"),
            note=str(payload.get("note") or ""),
        )

    def _platform_param(self) -> str | None:
        """``?platform=`` 原样返回给服务层校验（不在这里判存在性）。"""
        raw = self._query().get("platform", [None])[0]
        return raw or None

    def _int_param(self, name: str, default: int) -> int:
        raw = self._query().get(name, [None])[0]
        if raw is None:
            return default
        try:
            return int(raw)
        except ValueError:
            raise ConsoleError(f"{name} 必须是整数", kind="bad_request", status=400) from None

    @staticmethod
    def _body_int(payload: dict[str, Any], name: str, *, default: int = 0) -> int:
        """从 JSON body 里取一个整数（缺省/空串用默认值）。

        与 ``_int_param`` 分开：查询参数是字符串，body 里已经是 JSON 数字或
        字符串，两种都得认，且错误信息要指向 body 字段。
        """
        raw = payload.get(name)
        if raw is None or raw == "":
            return default
        try:
            return int(raw)
        except (TypeError, ValueError):
            raise ConsoleError(
                f"{name} 必须是整数", kind="bad_request", status=400
            ) from None

    def _static(self, relative: str) -> None:
        base = STATIC_DIR.resolve()
        target = (base / relative).resolve()
        # 防目录穿越：解析后必须仍在 static/ 之内
        if base not in target.parents and target != base:
            return self._error(403, "越界访问", "forbidden")
        if not target.is_file():
            return self._error(404, f"静态资源不存在: {relative}", "not_found")
        ctype = STATIC_TYPES.get(target.suffix.lower(), "application/octet-stream")
        self._send(200, target.read_bytes(), ctype)


LOOPBACK_NAMES = ("127.0.0.1", "localhost", "::1")


def build_allowed_hosts(
    bind_host: str, port: int, allow_hosts: list[str] | None = None
) -> set[str]:
    """算出可接受的 ``Host`` 头集合。空集表示不做校验。

    - 绑回环 → 只认回环名字；
    - 绑具体非回环地址 → 认该地址 + 额外名字 + 回环名字。这样用主机名访问也能过，
      同时仍然挡得住 DNS rebinding；
    - 绑 ``0.0.0.0`` / ``::``（通配）→ 无法枚举合法名字，只认显式给的额外名字。
    """
    bind_host = bind_host or "127.0.0.1"
    extra = list(allow_hosts or [])

    def expand(name: str) -> set[str]:
        return {name, f"{name}:{port}"}

    if bind_host in LOOPBACK_NAMES:
        allowed: set[str] = set()
        for name in LOOPBACK_NAMES:
            allowed |= expand(name)
        return allowed

    allowed = set()
    for name in extra:
        allowed |= expand(name)
    if bind_host not in ("0.0.0.0", "::", ""):
        allowed |= expand(bind_host)
        for name in LOOPBACK_NAMES:
            allowed |= expand(name)
    return allowed


def make_server(
    service: ConsoleService,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    allow_hosts: list[str] | None = None,
) -> ThreadingHTTPServer:
    """建好但**不启动**服务，便于测试里用 ``port=0`` 拿随机端口。

    ``Host`` 白名单见 :func:`build_allowed_hosts`。
    """
    handler = type("BoundConsoleHandler", (ConsoleHandler,), {"service": service})
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    handler.allowed_hosts = build_allowed_hosts(
        host, httpd.server_address[1], allow_hosts
    )
    return httpd


def _raise_nofile_limit(target: int = 16384) -> None:
    """在 POSIX 下尽量拉高软文件句柄上限，避免长跑多账号并发时撞上 1024。"""
    try:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        want = target if hard == resource.RLIM_INFINITY else min(target, hard)
        if soft < want:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    except Exception:  # noqa: BLE001 - 非 POSIX 或容器受限时静默忽略
        pass


def _setup_lifecycle_logging() -> None:
    """将 ``kedaibiao.lifecycle`` 日志按带时间戳格式输出到 stderr（即 web-console.log）。"""
    logger = logging.getLogger("kedaibiao.lifecycle")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter(
            "[%(asctime)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        ))
        logger.addHandler(handler)


def serve(
    service: ConsoleService,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    allow_hosts: list[str] | None = None,
    banner: bool = True,
    stop_jobs_on_exit: bool = False,
) -> None:
    """启动控制台并阻塞。默认保留脱离运行的 Worker 子进程；传入 ``stop_jobs_on_exit`` 时结算退出。"""
    _raise_nofile_limit()
    _setup_lifecycle_logging()
    try:
        httpd = make_server(service, host=host, port=port, allow_hosts=allow_hosts)
    except OSError as exc:
        if exc.errno in (48, 98):  # EADDRINUSE
            raise SystemExit(f"端口 {port} 已被占用；换一个 --port 再试。") from exc
        raise
    # 首次启动创建超管（密码只在这一刻打印一次）
    created, generated = service.bootstrap_admin()
    if created is not None and generated:
        print("=" * 60)
        print("已创建超级管理员账号：")
        print(f"  用户名: {created['username']}")
        print(f"  密码  : {generated}")
        print("这串密码只显示这一次，请立刻保存（库里只存哈希，无法找回）。")
        print("=" * 60)
        sys.stdout.flush()

    actual = httpd.server_address[1]
    shown = "127.0.0.1" if host in ("", "0.0.0.0", "::") else host
    url = f"http://{shown}:{actual}/"

    if banner:
        print(f"课代表控制台已启动： {url}")
        print(f"  绑定 {host}:{actual}   数据目录 {service.root.resolve()}")
        if host not in ("127.0.0.1", "localhost", "::1", ""):
            print(f"  ⚠️  绑定的是 {host}，不是回环地址。")
            print("     同网络内能访问到这个地址的设备都可以操作本控制台，")
            print("     包括触发跑批。请确认这是你要的。")
        print("  Ctrl-C 退出")
        sys.stdout.flush()

    prev_sigterm = None
    has_sigterm = hasattr(signal, "SIGTERM") and (
        threading.current_thread() is threading.main_thread()
    )
    if has_sigterm:
        shutting_down = {"done": False}
        lifecycle = logging.getLogger("kedaibiao.lifecycle")

        def _on_sigterm(signum: int, _frame: Any) -> None:
            if shutting_down["done"]:
                return
            shutting_down["done"] = True
            lifecycle.info("[SERVER] 收到 SIGTERM，准备优雅关闭并结算运行中任务…")
            threading.Thread(
                target=httpd.shutdown,
                name="kedaibiao-httpd-shutdown",
                daemon=True,
            ).start()

        prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        if has_sigterm and prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)
        if hasattr(service, "shutdown_jobs"):
            service.shutdown_jobs(wait_seconds=15.0, detach_workers=not stop_jobs_on_exit)
        httpd.shutdown()
        httpd.server_close()


def pick_free_port(host: str = "127.0.0.1") -> int:
    """要一个当前空闲的端口号（拿完就释放，存在极小的竞态，够本地用）。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])
