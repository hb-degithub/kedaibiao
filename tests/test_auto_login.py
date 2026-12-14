"""「记住密码 + 会话过期自动重登」。

边界先写清楚（也写进代码注释）：这是**本机混淆**，不是密码保险箱 ——
防的是误把数据库拷进仓库/截图，防不住有本机读权限的人。所以：

- 默认关闭，必须用户显式勾选；
- 打开时**必须当场登录成功**才保存（否则存进去的是个错密码，
  下次会静默失败，用户还以为自己开着自动重登）；
- 关掉时立刻清除密文。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from kedaibiao.security.vault import VaultError, decrypt, encrypt, load_or_create_key


class VaultTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.key = load_or_create_key(Path(self.tmp.name))

    def test_roundtrip(self) -> None:
        token = encrypt(self.key, "s3cret-密码")
        self.assertTrue(token.startswith("v1:"))
        self.assertEqual(decrypt(self.key, token), "s3cret-密码")

    def test_same_plaintext_gives_different_tokens(self) -> None:
        a = encrypt(self.key, "pw")
        b = encrypt(self.key, "pw")
        self.assertNotEqual(a, b, "每次都要换 salt/nonce")

    def test_tampered_ciphertext_is_rejected(self) -> None:
        token = encrypt(self.key, "pw")
        parts = token.split(":")
        parts[3] = ("0" if parts[3][0] != "0" else "1") + parts[3][1:]
        with self.assertRaises(VaultError):
            decrypt(self.key, ":".join(parts))

    def test_wrong_key_is_rejected(self) -> None:
        token = encrypt(self.key, "pw")
        other = load_or_create_key(Path(self.tmp.name) / "other")
        with self.assertRaises(VaultError):
            decrypt(other, token)

    def test_bad_shapes_are_rejected(self) -> None:
        for bad in ("", "v1", "v2:a:b:c:d", "v1:zz:b:c:d"):
            with self.subTest(bad=bad), self.assertRaises(VaultError):
                decrypt(self.key, bad)

    def test_key_file_is_persistent(self) -> None:
        again = load_or_create_key(Path(self.tmp.name))
        self.assertEqual(self.key, again, "同一目录重复读必须拿到同一把钥匙")

    def test_key_ending_in_whitespace_byte_is_not_stripped(self) -> None:
        """密钥是**随机字节**：末尾可能就是 0x20/0x0A，strip 会让它变短 → 误报「损坏」。

        这是真实发生过的偶发失败（生成 32 字节密钥时约 4.5% 命中），所以用一个
        确定性的密钥文件把行为钉住：32 字节必须原样读回，哪怕最后一个是换行。
        """
        raw = b"A" * 31 + b"\n"
        (Path(self.tmp.name) / ".vault-key").write_bytes(raw)
        self.assertEqual(load_or_create_key(Path(self.tmp.name)), raw)

    def test_key_file_with_trailing_newline_still_works(self) -> None:
        """兼容手工/echo 写入（多一个换行、长度不够）的旧文件。"""
        raw = b"B" * 32 + b"\n"
        (Path(self.tmp.name) / ".vault-key").write_bytes(raw)
        self.assertEqual(load_or_create_key(Path(self.tmp.name)), b"B" * 32)


class AutoLoginServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        from kedaibiao.api.service import ConsoleService
        from kedaibiao.config.settings import load_settings
        from kedaibiao.security.accounts import AccountStore

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        (self.root / "config" / "local.toml").write_text(
            f"[kedaibiao]\ndb_url = \"sqlite:///{self.root}/a.db\"\n"
            f"session_dir = \"{self.root}/sessions\"\nnotify = \"null\"\n",
            encoding="utf-8",
        )
        self.settings = load_settings(root=self.root)
        self.service = ConsoleService(root=self.root)
        store = AccountStore(self.settings.db_path)
        try:
            self.account = store.add(1, "unipus", username="demo")
        finally:
            store.close()

    def _viewer(self):
        from kedaibiao.api.service import Viewer

        return Viewer(user_id=1, is_superadmin=True, username="admin")

    def test_disable_clears_secret(self) -> None:
        out = self.service.set_auto_login(self._viewer(), self.account.id, enabled=False)
        self.assertFalse(out["auto_login"])

    def test_enable_requires_password(self) -> None:
        from kedaibiao.api.service import ConsoleError

        with self.assertRaises(ConsoleError):
            self.service.set_auto_login(self._viewer(), self.account.id, enabled=True)

    def test_enable_stores_encrypted_secret_after_successful_login(self) -> None:
        from unittest import mock

        from kedaibiao.security.accounts import AccountStore

        with mock.patch.object(
            type(self.service), "_login_account", return_value=(True, "")
        ):
            out = self.service.set_auto_login(
                self._viewer(), self.account.id, enabled=True, password="pw-123456"
            )
        self.assertTrue(out["auto_login"])
        store = AccountStore(self.settings.db_path)
        try:
            token = store.login_secret(self.account.id)
            fresh = store.get(self.account.id)
        finally:
            store.close()
        self.assertTrue(token.startswith("v1:"), "库里必须是密文")
        self.assertNotIn("pw-123456", token)
        self.assertTrue(fresh.auto_login)

    def test_failed_login_does_not_store(self) -> None:
        from unittest import mock

        from kedaibiao.api.service import ConsoleError
        from kedaibiao.security.accounts import AccountStore

        with mock.patch.object(
            type(self.service), "_login_account", return_value=(False, "密码错")
        ), self.assertRaises(ConsoleError):
            self.service.set_auto_login(
                self._viewer(), self.account.id, enabled=True, password="bad"
            )
        store = AccountStore(self.settings.db_path)
        try:
            self.assertEqual(store.login_secret(self.account.id), "")
            self.assertFalse(store.get(self.account.id).auto_login)
        finally:
            store.close()

    def test_auto_login_skips_when_disabled(self) -> None:
        from kedaibiao.security.accounts import AccountStore

        store = AccountStore(self.settings.db_path)
        try:
            account = store.get(self.account.id)
        finally:
            store.close()
        self.assertFalse(self.service._auto_login(account))

    def test_login_account_propagates_adapter_last_session_error_and_runs_inside_loop(self) -> None:
        import asyncio
        from types import SimpleNamespace
        from unittest import mock

        class _FakeAdapter:
            last_session_error = "平台要求极验滑块验证码，自动求解没通过"

            async def login(self, creds) -> bool:  # noqa: ANN001
                return False

            async def close(self) -> None:
                pass

        fake_rt = SimpleNamespace(
            make_adapter=lambda p: _FakeAdapter(),
            close=lambda: None,
        )
        with mock.patch("kedaibiao.api.service.build_runtime", return_value=fake_rt):
            async def _inside_loop():
                return self.service._login_account(self.account, "secret-pw")

            ok, note = asyncio.run(_inside_loop())

        self.assertFalse(ok)
        self.assertIn("极验滑块验证码", note)

    def test_unipus_adapter_login_forwards_api_error_and_uses_to_thread_on_1506(self) -> None:
        import asyncio
        from unittest import mock
        from kedaibiao.core.models import Credentials
        from kedaibiao.net.http import HttpClient, UrllibTransport
        from kedaibiao.platforms.base import AdapterContext
        from kedaibiao.platforms.unipus.adapter import UnipusAdapter
        from kedaibiao.platforms.unipus.client import UnipusClient
        from kedaibiao.platforms.unipus.errors import UnipusApiError, UnipusCaptchaRequired
        from kedaibiao.platforms.unipus.geetest.browser import SsoLoginResult

        adapter = UnipusAdapter(AdapterContext(http=HttpClient(UrllibTransport())))

        async def _api_err(*a, **k):  # noqa: ANN001
            raise UnipusApiError(app="sso", url="u", message="用户名或者密码错误", code="2012")

        with mock.patch.object(UnipusClient, "request", _api_err):
            ok1 = asyncio.run(adapter.login(Credentials("u", "p")))
        self.assertFalse(ok1)
        self.assertIn("2012", adapter.last_session_error)
        self.assertIn("用户名或者密码错误", adapter.last_session_error)

        calls: list[str] = []

        def _fake_browser(**kw):  # noqa: ANN001
            calls.append(str(kw.get("platform")))
            return SsoLoginResult(ok=False, message="mock-fail")

        with (
            mock.patch.object(
                UnipusClient, "login",
                side_effect=UnipusCaptchaRequired(app="sso", url="u", message="captcha", code="1506"),
            ),
            mock.patch("kedaibiao.platforms.unipus.geetest.browser.login_via_browser", _fake_browser),
        ):
            ok2 = asyncio.run(adapter.login(Credentials("u", "p")))
        self.assertFalse(ok2)
        self.assertEqual(calls, ["unipus"])
        self.assertIn("mock-fail", adapter.last_session_error)


if __name__ == "__main__":
    unittest.main()
