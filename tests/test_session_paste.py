"""「粘贴会话」登录：用户自己登，我们只存会话。

这条路径存在的理由：有些平台的登录验证码（极验滑块）在无头环境里过不去。
与其硬闯，不如让用户在自己浏览器里登一次、把 Cookie 粘回来 —— 不接触密码、
不碰验证码。本文件锁住三件事：

1. 粘进来的三种形态都要吃得下（整行 / 带 ``Cookie:`` 前缀 / 只有令牌值）；
2. 缺关键 cookie 时**明确 400**，不要拿去试；
3. 存盘之后**必须真打一次只读接口**才算成功（匿名 cookie 会骗过纯字符串检查）。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kedaibiao.browser.capture import (
    CaptureError,
    missing_required,
    normalize_session_input,
)


class NormalizeSessionInputTest(unittest.TestCase):
    def test_accepts_full_cookie_line(self) -> None:
        out = normalize_session_input("unipus", "a=1; jwt=abc")
        self.assertEqual(out, "a=1; jwt=abc")

    def test_strips_cookie_prefix_and_newlines(self) -> None:
        out = normalize_session_input("unipus", "Cookie: a=1;\n jwt=abc")
        self.assertIn("jwt=abc", out)
        self.assertNotIn("Cookie:", out)
        self.assertNotIn("\n", out)

    def test_bare_token_is_wrapped_per_platform(self) -> None:
        out = normalize_session_input("unipus", "eyJhbGciOiJIUzI1NiJ9" + "x" * 20)
        self.assertTrue(out.startswith("jwt="), out)

    def test_bare_token_without_mapping_is_rejected(self) -> None:
        with self.assertRaises(CaptureError):
            normalize_session_input("ghost", "abcd" * 10)

    def test_empty_is_rejected(self) -> None:
        with self.assertRaises(CaptureError):
            normalize_session_input("unipus", "   ")


class MissingRequiredTest(unittest.TestCase):
    def test_reports_missing_required_cookie(self) -> None:
        self.assertEqual(missing_required("unipus", "a=1"), ["jwt"])
        self.assertEqual(missing_required("unipus", "jwt=x"), [])

    def test_platform_without_requirements_is_always_ok(self) -> None:
        self.assertEqual(missing_required("neusoft", "anything=1"), [])


class _FakeAdapter:
    def __init__(self, *, logged_in: bool) -> None:
        self._logged_in = logged_in

    async def is_logged_in(self) -> bool:
        return self._logged_in

    async def list_courses(self) -> list[object]:
        if not self._logged_in:
            raise ValueError("拿到的是登录页")
        return []

    async def close(self) -> None:
        return None


class VerifySessionTest(unittest.TestCase):
    def setUp(self) -> None:
        from kedaibiao.api.service import ConsoleService

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / "config").mkdir()
        (root / "config" / "local.toml").write_text(
            f"[kedaibiao]\ndb_url = \"sqlite:///{root}/s.db\"\n"
            f"session_dir = \"{root}/sessions\"\nnotify = \"null\"\n",
            encoding="utf-8",
        )
        self.service = ConsoleService(root=root)

    def _patch_runtime(self, adapter: _FakeAdapter) -> None:
        runtime = mock.Mock()
        runtime.make_adapter.return_value = adapter
        patcher = mock.patch("kedaibiao.api.service.build_runtime", return_value=runtime)
        patcher.start()
        self.addCleanup(patcher.stop)
        restore = mock.patch("kedaibiao.api.service.restore_adapter_session")
        restore.start()
        self.addCleanup(restore.stop)

    def test_anonymous_session_fails_verification(self) -> None:
        self._patch_runtime(_FakeAdapter(logged_in=False))
        ok, note = self.service._verify_session("unipus", "/tmp/none.json")
        self.assertFalse(ok)
        self.assertIn("未被识别为已登录", note)

    def test_login_page_content_becomes_readable_message(self) -> None:
        class _Page(_FakeAdapter):
            async def is_logged_in(self) -> bool:
                return True

            async def list_courses(self) -> list[object]:
                raise ValueError("登录页")

        self._patch_runtime(_Page(logged_in=True))
        ok, note = self.service._verify_session("unipus", "/tmp/none.json")
        self.assertFalse(ok)
        self.assertIn("非预期内容", note)

    def test_good_session_passes(self) -> None:
        self._patch_runtime(_FakeAdapter(logged_in=True))
        ok, note = self.service._verify_session("unipus", "/tmp/none.json")
        self.assertTrue(ok, note)


if __name__ == "__main__":
    unittest.main()
