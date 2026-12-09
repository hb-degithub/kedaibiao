"""验证码登录：自动识别 → 人工兜底（离线单测）。

钉住四件事：

1. **识别结果只接受纯字符**：带解释、空格、标点的输出一律丢弃，不猜；
2. **先自动**：OCR 拿到码就填进去提交，成功即结束（不弹人工）；
3. **失败才转人工**：识别不出、码不对、页面上找不到输入框，都落到
   ``manual_captcha`` 并把截图交给控制台；
4. **不硬撞**：自动重试有上限（``AUTO_RETRIES``），错码后不再无限试。
"""

from __future__ import annotations

import asyncio
import unittest

from kedaibiao.browser.captcha_ocr import normalize_code
from kedaibiao.browser.login_session import (
    AUTO_RETRIES,
    InteractiveLogin,
    LoginSessionError,
    LoginSpec,
)


class NormalizeCodeTest(unittest.TestCase):
    def test_accepts_plain_codes(self) -> None:
        # 模型经常带空格/引号/句号回来 —— 这些都按「同一个码」处理
        for raw in ("1234", "ab12", " 8x9y ", "`5678`", "1234。", "12 34"):
            with self.subTest(raw=raw):
                self.assertTrue(normalize_code(raw), raw)

    def test_rejects_explanations(self) -> None:
        for raw in ("", "图片里的验证码是 1234", "验证码", "abcdefgh", "12-34"):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_code(raw), "", "不合形态就丢弃，不猜")


class FakePage:
    """够用的假页面：记录动作，按剧本返回验证码与登录态。"""

    def __init__(self, *, codes: list[str] | None = None, login_after: int = 99) -> None:
        self.codes = list(codes or ["1234"])
        self.login_after = login_after
        self.fills: list[tuple[str, str]] = []
        self.clicks: list[str] = []
        self.index = 0
        self.code_index = 0
        self._logged = False

    async def goto(self, url: str, **_k: object) -> None:
        self.url = url

    async def wait_for(self, selector: str, **_k: object) -> None:
        return None

    async def fill(self, selector: str, value: str) -> None:
        self.fills.append((selector, value))

    async def click(self, selector: str) -> None:
        self.clicks.append(selector)
        if selector == "#loginBtn":
            self.index += 1
            if self.index >= self.login_after:
                self._logged = True

    async def count(self, selector: str) -> int:
        return 1 if selector in ("#captcha img", "#vcode") else 0

    async def text(self, selector: str = "body") -> str:
        return "课程 收件箱" if self._logged else "用户登录 密码 验证码"

    async def screenshot_bytes(self, selector: str = "", **_k: object) -> bytes:
        return b"\x89PNG\r\n\x1a\nfake"

    async def eval(self, js: str) -> bool:
        return False


SPEC = LoginSpec(
    platform="test",
    url="https://example.test/login",
    username_selector="#user",
    password_selector="#pass",
    submit_selector="#loginBtn",
    captcha_image_selectors=("#captcha img",),
    captcha_input_selectors=("#vcode",),
    success_markers=("课程", "收件箱"),
)


def run(coro):  # noqa: ANN001, ANN201 - 测试小工具
    return asyncio.run(coro)


class AutoFirstTest(unittest.TestCase):
    def test_auto_ocr_success_skips_manual(self) -> None:
        page = FakePage(login_after=2)  # 第一次点登录弹码，第二次（带码）成功
        seen: list[bytes] = []

        async def ocr(image: bytes, _env: dict) -> str:
            seen.append(image)
            return "1234"

        login = InteractiveLogin(
            SPEC, username="u", password="p", page=page, ocr=ocr, settle_timeout=0.05
        )
        state = run(login.start())

        self.assertEqual(state.state, "done")
        self.assertEqual(len(seen), 1, "只该识别一次")
        self.assertIn(("#vcode", "1234"), page.fills, "识别的码要填进验证码框")

    def test_ocr_missing_falls_back_to_manual(self) -> None:
        page = FakePage(login_after=99)  # 永远登不进去

        async def ocr(_image: bytes, _env: dict) -> str:
            return ""

        login = InteractiveLogin(
            SPEC, username="u", password="p", page=page, ocr=ocr, settle_timeout=0.05
        )
        state = run(login.start())

        self.assertEqual(state.state, "manual_captcha")
        self.assertIn("人工", state.message)
        self.assertTrue(state.screenshot, "要把验证码图交给控制台")

    def test_wrong_auto_codes_stop_after_retries(self) -> None:
        page = FakePage(login_after=99)
        calls = {"n": 0}

        async def ocr(_image: bytes, _env: dict) -> str:
            calls["n"] += 1
            return "9999"  # 永远不对

        login = InteractiveLogin(
            SPEC, username="u", password="p", page=page, ocr=ocr, settle_timeout=0.05
        )
        state = run(login.start())

        self.assertEqual(state.state, "manual_captcha")
        self.assertLessEqual(calls["n"], AUTO_RETRIES + 1, "自动重试必须有上限")

    def test_manual_code_success(self) -> None:
        page = FakePage(login_after=2, codes=["1234"])

        async def ocr(_image: bytes, _env: dict) -> str:
            return ""  # 直接转人工

        login = InteractiveLogin(
            SPEC, username="u", password="p", page=page, ocr=ocr, settle_timeout=0.05
        )
        state = run(login.start())
        self.assertEqual(state.state, "manual_captcha")

        state = run(login.submit_captcha("5678"))
        self.assertEqual(state.state, "done")

    def test_manual_wrong_code_returns_new_image(self) -> None:
        page = FakePage(login_after=99)

        async def ocr(_image: bytes, _env: dict) -> str:
            return ""

        login = InteractiveLogin(
            SPEC, username="u", password="p", page=page, ocr=ocr, settle_timeout=0.05
        )
        run(login.start())
        state = run(login.submit_captcha("0000"))

        self.assertEqual(state.state, "manual_captcha")
        self.assertIn("验证码不对", state.message)
        self.assertTrue(state.screenshot)

    def test_empty_code_is_rejected_without_http(self) -> None:
        page = FakePage()
        login = InteractiveLogin(SPEC, username="u", password="p", page=page, ocr=None,
                                 settle_timeout=0.05)
        with self.assertRaises(LoginSessionError):
            run(login.submit_captcha("  "))
        self.assertEqual(page.clicks, [], "空码不该触发任何点击")


class SpecCoverageTest(unittest.TestCase):
    def test_only_verified_specs_are_shipped(self) -> None:
        """只允许出现「已核实登录页」的平台；新增平台必须先补 DOM 证据。"""
        from kedaibiao.browser.login_session import SPECS

        self.assertIn("chaoxing", SPECS)
        for platform, spec in SPECS.items():
            with self.subTest(platform=platform):
                self.assertTrue(spec.captcha_input_selectors, "必须写明验证码输入框候选")
                self.assertTrue(spec.url.startswith("https://"))


if __name__ == "__main__":
    unittest.main()


class AutoSliderPlatformsTest(unittest.TestCase):
    """滑块类平台复用已有的 geetest 求解器，不需要人工看图。"""

    def test_only_unipus_and_itest_are_slider_platforms(self) -> None:
        from kedaibiao.api.service import ConsoleService

        self.assertEqual(
            set(ConsoleService.AUTO_SLIDER_PLATFORMS), {"unipus", "itest"},
            "只有这两个平台的登录会弹极验，且已有自动求解",
        )

    def test_platforms_endpoint_lists_both_mechanisms(self) -> None:
        import tempfile
        from pathlib import Path

        from kedaibiao.api.service import ConsoleService

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "config").mkdir()
        (root / "config" / "local.toml").write_text(
            f'[kedaibiao]\ndb_url = "sqlite:///{root}/x.db"\n'
            f'session_dir = "{root}/s"\nnotify = "null"\n',
            encoding="utf-8",
        )
        service = ConsoleService(root=root, environ={})
        items = {i["platform"]: i["kind"] for i in service.auto_captcha_platforms()}
        self.assertEqual(items.get("unipus"), "slider")
        self.assertEqual(items.get("itest"), "slider")
        self.assertEqual(items.get("chaoxing"), "image")

    def test_auto_login_rejects_non_slider_platform(self) -> None:
        import tempfile
        from pathlib import Path

        from kedaibiao.api.service import ConsoleError, ConsoleService, Viewer

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "config").mkdir()
        (root / "config" / "local.toml").write_text(
            f'[kedaibiao]\ndb_url = "sqlite:///{root}/x.db"\n'
            f'session_dir = "{root}/s"\nnotify = "null"\n',
            encoding="utf-8",
        )
        service = ConsoleService(root=root, environ={})
        super_viewer = Viewer(user_id=1, is_superadmin=True, username="admin")
        with self.assertRaises(ConsoleError) as ctx:
            service.start_auto_login(
                super_viewer, "neusoft", username="u", password="p"
            )
        self.assertEqual(ctx.exception.status, 501)


class FakeSmsPage:
    """模拟支持短信验证码登录与人机验证/图形码弹窗的页面。"""

    def __init__(
        self,
        *,
        show_verify: bool = False,
        show_captcha: bool = False,
        valid_sms: str = "246810",
        valid_captcha: str = "abcd",
        error_text: str = "",
    ) -> None:
        self.url = ""
        self.show_verify = show_verify
        self.show_captcha = show_captcha
        self.valid_sms = valid_sms
        self.valid_captcha = valid_captcha
        self.error_text = error_text
        self.tab_switched = False
        self.sms_sent = False
        self.fills: list[tuple[str, str]] = []
        self.clicks: list[str] = []
        self.evals: list[str] = []
        self._logged = False
        self._last_sms = ""
        self._last_cap = ""

    async def goto(self, url: str, **_k: object) -> None:
        self.url = url

    async def wait_for(self, selector: str, **_k: object) -> None:
        return None

    async def fill(self, selector: str, value: str) -> None:
        self.fills.append((selector, value))
        if selector in ("#code", "#sms-code", "#vercode"):
            self._last_sms = value
        if selector in ("#vcode", "input[name='captcha']"):
            self._last_cap = value

    async def click(self, selector: str) -> None:
        self.clicks.append(selector)
        if selector == "#rc-tabs-0-tab-2":
            self.tab_switched = True
        elif selector in ("#sendCodeBtn", "span.usso-addon a", "button.get-auth-code"):
            if self.show_captcha and self._last_cap == self.valid_captcha:
                self.show_captcha = False
                self.sms_sent = True
            elif not self.show_captcha and not self.show_verify:
                self.sms_sent = True
        elif selector in ("#loginBtn", "button.usso-btn-primary", "#login"):
            if self._last_sms == self.valid_sms and not self.show_verify:
                self._logged = True
                self.url = "https://uai.unipus.cn/portal/home"

    async def count(self, selector: str) -> int:
        if selector == "#rc-tabs-0-tab-2":
            return 1
        if selector == "#phone":
            return 1 if self.tab_switched or "loginType=2" in self.url else 0
        if selector in ("#code", "span.usso-addon a", "button.usso-btn-primary"):
            return 1 if self.tab_switched else 0
        if selector in ("#vercode", "#sendCodeBtn", "#loginBtn"):
            return 1 if "loginType=2" in self.url else 0
        if selector == ".geetest_panel":
            return 1 if self.show_verify else 0
        if selector in ("#captcha img", "img[src*='captcha']"):
            return 1 if self.show_captcha else 0
        if selector in ("#vcode", "input[name='captcha']"):
            return 1 if self.show_captcha else 0
        if selector == ".err-tip":
            return 1 if self.error_text else 0
        return 0

    async def text(self, selector: str = "body") -> str:
        if selector == ".err-tip":
            return self.error_text
        if selector in ("#sendCodeBtn", "span.usso-addon a", "button.get-auth-code"):
            return "59s后重发" if self.sms_sent else "获取短信验证码"
        return "我的课程 书架" if self._logged else "密码登录 验证码登录 获取短信验证码"

    async def screenshot_bytes(self, selector: str = "", **_k: object) -> bytes:
        return b"\x89PNG\r\n\x1a\nsms"

    async def eval(self, js: str) -> bool:
        self.evals.append(js)
        return True


class SmsLoginFlowTest(unittest.TestCase):
    def test_sms_platform_catalog_matches_verified_platforms(self) -> None:
        from kedaibiao.browser.login_session import (
            SPECS,
            sms_platform_catalog,
            sms_supported_platforms,
        )

        self.assertEqual(set(sms_supported_platforms()), {"chaoxing", "unipus", "itest"})
        for plat in ("chaoxing", "unipus", "itest"):
            spec = SPECS[plat]
            self.assertTrue(spec.sms_supported)
            self.assertTrue(spec.sms_phone_selectors)
            self.assertTrue(spec.sms_code_selectors)
            self.assertTrue(spec.sms_send_selectors)
            self.assertTrue(spec.success_url_excludes)
            self.assertTrue(spec.success_cookie_names)

        catalog = {
            item["platform"]: item
            for item in sms_platform_catalog(
                ["chaoxing", "unipus", "itest", "pinco", "neusoft", "pigai"]
            )
        }
        for supported in ("chaoxing", "unipus", "itest"):
            self.assertTrue(catalog[supported]["supported"])
            self.assertTrue(catalog[supported]["note"])
        for unsupported in ("pinco", "neusoft", "pigai"):
            self.assertFalse(catalog[unsupported]["supported"])
            self.assertTrue(catalog[unsupported]["note"])

    def test_passwordless_sms_login_direct_success(self) -> None:
        from kedaibiao.browser.login_session import SPECS

        page = FakeSmsPage(valid_sms="135790")
        login = InteractiveLogin(
            SPECS["unipus"],
            username="13800138000",
            password="",
            page=page,
            mode="sms",
            settle_timeout=0.05,
            sms_settle_timeout=0.01,
        )
        state = run(login.start())
        self.assertEqual(state.state, "manual_sms")
        self.assertTrue(state.sms_sent)
        self.assertIn(("#phone", "13800138000"), page.fills)

        # 错误验证码停留在 manual_sms
        wrong = run(login.submit_sms("000000"))
        self.assertEqual(wrong.state, "manual_sms")

        # 正确验证码登录成功
        done = run(login.submit_sms("135790"))
        self.assertEqual(done.state, "done")
        self.assertIn(("#code", "135790"), page.fills)

    def test_sms_login_human_verify_then_refresh_to_manual_sms(self) -> None:
        from kedaibiao.browser.login_session import SPECS

        page = FakeSmsPage(show_verify=True, valid_sms="666888")
        login = InteractiveLogin(
            SPECS["unipus"],
            username="13800138000",
            page=page,
            mode="sms",
            settle_timeout=0.05,
            sms_settle_timeout=0.01,
        )
        state = run(login.start())
        self.assertEqual(state.state, "manual_verify")
        self.assertTrue(state.needs_verify)

        # 用户在实时画面手动完成验证后弹窗消失
        page.show_verify = False
        page.sms_sent = True
        refreshed = run(login.refresh_status())
        self.assertEqual(refreshed.state, "manual_sms")
        self.assertFalse(refreshed.needs_verify)
        self.assertTrue(refreshed.sms_sent)

        done = run(login.submit_sms("666888"))
        self.assertEqual(done.state, "done")

    def test_sms_login_image_captcha_before_sms(self) -> None:
        from kedaibiao.browser.login_session import SPECS

        page = FakeSmsPage(show_captcha=True, valid_captcha="xy99", valid_sms="888999")
        login = InteractiveLogin(
            SPECS["chaoxing"],
            username="13800138000",
            page=page,
            mode="sms",
            settle_timeout=0.05,
            sms_settle_timeout=0.01,
        )
        state = run(login.start())
        self.assertEqual(state.state, "manual_captcha")

        after_cap = run(login.submit_captcha("xy99"))
        self.assertEqual(after_cap.state, "manual_sms")
        self.assertTrue(after_cap.sms_sent)

        done = run(login.submit_sms("888999"))
        self.assertEqual(done.state, "done")

    def test_manager_validation_for_sms_mode(self) -> None:
        from kedaibiao.browser.login_session import LoginSessionManager

        mgr = LoginSessionManager()
        with self.assertRaises(LoginSessionError) as bad_plat:
            mgr.start("pinco", username="13800138000", mode="sms")
        self.assertEqual(bad_plat.exception.kind, "not_supported")

        with self.assertRaises(LoginSessionError) as empty_phone:
            mgr.start("unipus", username="", mode="sms")
        self.assertEqual(empty_phone.exception.kind, "bad_request")

    def test_normalize_browser_cookies_and_urllib_load(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        from kedaibiao.browser.login_session import normalize_browser_cookies
        from kedaibiao.net.http import UrllibTransport

        raw = [
            {"name": "jwt", "value": "tok123", "domain": ".unipus.cn", "path": "/", "secure": True, "expires": -1},
            {"name": "iTSsiD", "value": "sid456", "domain": "itestcloud.unipus.cn", "path": "/", "secure": True, "expires": 1893456000.5},
            {"name": "", "value": "ignored", "domain": ".unipus.cn"},
        ]
        norm = normalize_browser_cookies(raw)
        self.assertEqual(len(norm), 2)
        self.assertIsNone(norm[0]["expires"], "Playwright expires=-1 必须转为 None，避免被 CookieJar 立即判过期")
        self.assertEqual(norm[1]["expires"], 1893456000)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "test.cookies.json"
            p.write_text(json.dumps(norm), encoding="utf-8")
            tr = UrllibTransport()
            self.assertEqual(tr.load_cookies(p), 2)
            names = {c.name: c.expires for c in tr.cookies}
            self.assertIn("jwt", names)
            self.assertIsNone(names["jwt"])

            # 也兼容 Playwright storage_state dict
            p2 = Path(tmp) / "storage.json"
            p2.write_text(json.dumps({"cookies": raw, "origins": []}), encoding="utf-8")
            tr2 = UrllibTransport()
            self.assertEqual(tr2.load_cookies(p2), 2)

    def test_service_sms_endpoints_and_account_persistence(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        from kedaibiao.api.service import ConsoleError, ConsoleService, Viewer

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "config").mkdir()
        (root / "config" / "local.toml").write_text(
            f'[kedaibiao]\ndb_url = "sqlite:///{root}/x.db"\n'
            f'session_dir = "{root}/s"\nnotify = "null"\n',
            encoding="utf-8",
        )
        service = ConsoleService(root=root, environ={})
        viewer = Viewer(user_id=1, is_superadmin=True, username="admin")

        # 1) sms_login_platforms 覆盖全部平台
        sms_list = {i["platform"]: i["supported"] for i in service.sms_login_platforms()}
        self.assertTrue(sms_list["chaoxing"])
        self.assertTrue(sms_list["unipus"])
        self.assertTrue(sms_list["itest"])
        self.assertFalse(sms_list["pinco"])
        self.assertFalse(sms_list["neusoft"])
        self.assertFalse(sms_list["pigai"])

        # 2) 不支持的平台返回 501
        with self.assertRaises(ConsoleError) as exc:
            service.start_interactive_login(viewer, "pigai", username="13800138000", mode="sms")
        self.assertEqual(exc.exception.status, 501)

        # 3) 注入假 manager 验证完整免密短信登录 + 自动建号 + cookie 落盘
        class FakeManager:
            def __init__(self) -> None:
                self.closed: list[str] = []
                self.pointers: list[tuple[str, str, float, float]] = []

            def start(self, platform: str, *, username: str, password: str = "", mode: str = "password"):
                return {
                    "session_id": "lg-99",
                    "platform": platform,
                    "mode": mode,
                    "username": username,
                    "state": "manual_verify",
                    "needs_verify": True,
                    "sms_sent": False,
                    "message": "请拖动滑块",
                }

            def snapshot(self, sid: str, *, refresh: bool = False):
                return {
                    "session_id": sid,
                    "platform": "itest",
                    "mode": "sms",
                    "username": "13800138000",
                    "state": "done",
                    "message": "短信验证码登录成功",
                }

            def live_frame(self, sid: str) -> bytes:
                return b"\xff\xd8\xff\xe0fakejpeg"

            def pointer_event(self, sid: str, kind: str, nx: float, ny: float):
                self.pointers.append((sid, kind, nx, ny))
                return {"ok": True, "session": {"session_id": sid, "state": "manual_sms"}}

            def extract_session(self, sid: str):
                return {
                    "platform": "itest",
                    "username": "13800138000",
                    "mode": "sms",
                    "cookies": [
                        {
                            "domain": "itestcloud.unipus.cn",
                            "path": "/",
                            "name": "iTSsiD",
                            "value": "fake-itest-sid",
                            "secure": True,
                            "expires": None,
                        }
                    ],
                    "local_storage": {},
                    "storage_state": {},
                }

            def close(self, sid: str) -> None:
                self.closed.append(sid)

        fake_mgr = FakeManager()
        service._interactive_logins = fake_mgr

        started = service.start_interactive_login(viewer, "itest", username="13800138000", mode="sms")
        self.assertEqual(started["mode"], "sms")
        self.assertEqual(started["state"], "manual_verify")

        self.assertEqual(service.login_session_frame("lg-99"), b"\xff\xd8\xff\xe0fakejpeg")
        ptr = service.login_session_pointer("lg-99", "down", 0.35, 0.52)
        self.assertTrue(ptr["ok"])
        self.assertEqual(fake_mgr.pointers, [("lg-99", "down", 0.35, 0.52)])

        finished = service.finish_interactive_login(viewer, "lg-99", label="短信主力号")
        self.assertTrue(finished["ok"])
        self.assertTrue(finished["verified"], "itest 有 iTSsiD cookie 应直接验证通过")
        self.assertEqual(finished["account"]["username"], "13800138000")
        self.assertEqual(finished["account"]["label"], "短信主力号")
        self.assertEqual(finished["account"]["last_login_note"], "短信验证码登录")
        self.assertIn("lg-99", fake_mgr.closed)

        saved_cookies = json.loads(Path(finished["path"]).read_text("utf-8"))
        self.assertIsInstance(saved_cookies, list)
        self.assertEqual(saved_cookies[0]["name"], "iTSsiD")

    def test_cropped_coordinate_mapping_and_ordered_drag_replay(self) -> None:
        import asyncio
        import threading

        from kedaibiao.browser.login_session import LoginSessionManager, SessionState, _Holder

        events: list[tuple[str, float, float]] = []

        class FakeMouse:
            async def move(self, x: float, y: float) -> None:
                events.append(("move", round(x, 1), round(y, 1)))

            async def down(self) -> None:
                events.append(("down", 0.0, 0.0))

            async def up(self) -> None:
                events.append(("up", 0.0, 0.0))

            async def click(self, x: float, y: float) -> None:
                events.append(("click", round(x, 1), round(y, 1)))

        class FakeRaw:
            viewport_size = {"width": 1280, "height": 800}
            mouse = FakeMouse()

        class FakePwPage:
            raw = FakeRaw()

        class FakeLogin:
            page = FakePwPage()

            async def refresh_status(self):
                return SessionState(session_id="lg-clip", platform="unipus", mode="sms", state="manual_sms")

        mgr = LoginSessionManager()
        holder = _Holder()
        holder.platform = "unipus"
        holder.mode = "sms"
        holder.login = FakeLogin()  # type: ignore[assignment]
        holder.state = SessionState(session_id="lg-clip", platform="unipus", mode="sms", state="manual_verify")
        holder.frame_clip = {"x": 400.0, "y": 200.0, "width": 300.0, "height": 200.0}

        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def run_loop() -> None:
            asyncio.set_event_loop(loop)
            ready.set()
            loop.run_forever()

        t = threading.Thread(target=run_loop, daemon=True)
        t.start()
        ready.wait(timeout=5)
        self.addCleanup(lambda: (loop.call_soon_threadsafe(loop.stop), t.join(timeout=5), loop.close()))

        holder.loop = loop
        mgr._holders["lg-clip"] = holder

        # 1) 完整拖动轨迹按裁剪区精确映射且顺序回放
        res = mgr.replay_drag(
            "lg-clip",
            [
                {"nx": 0.1, "ny": 0.8, "t": 0},
                {"nx": 0.5, "ny": 0.8, "t": 30},
                {"nx": 0.7, "ny": 0.8, "t": 60},
            ],
        )
        self.assertTrue(res["ok"])
        self.assertEqual(
            events,
            [
                ("move", 430.0, 360.0),
                ("down", 0.0, 0.0),
                ("move", 550.0, 360.0),
                ("move", 610.0, 360.0),
                ("up", 0.0, 0.0),
            ],
        )

        # 2) 位移极小按点击处理
        events.clear()
        mgr.replay_drag("lg-clip", [{"nx": 0.5, "ny": 0.5, "t": 0}, {"nx": 0.5, "ny": 0.5, "t": 20}])
        self.assertEqual(events, [("click", 550.0, 300.0)])
