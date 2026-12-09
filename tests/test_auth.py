"""认证、角色、账号与**数据隔离**测试。

隔离是这个项目最不能出错的地方：普通用户之间串台等于把别人账号里的作业、
作文、题库全暴露出去。所以这里既测存储层也测服务层的越权路径。
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from kedaibiao.api.service import ConsoleError, ConsoleService, Viewer
from kedaibiao.bank.store import ProgressStore, QuestionBank
from kedaibiao.core.models import (
    Answer,
    AnswerSource,
    Question,
    RunRecord,
    RunStatus,
    SubmissionResult,
)
from kedaibiao.security.accounts import AccountError, AccountStore
from kedaibiao.security.auth import (
    ROLE_SUPERADMIN,
    ROLE_USER,
    AuthError,
    AuthStore,
    hash_password,
    validate_password,
    verify_password,
)


class TestPassword(unittest.TestCase):
    def test_roundtrip(self) -> None:
        stored = hash_password("correct horse")
        self.assertTrue(verify_password("correct horse", stored))
        self.assertFalse(verify_password("wrong horse", stored))

    def test_salt_is_random(self) -> None:
        self.assertNotEqual(hash_password("same"), hash_password("same"))

    def test_format(self) -> None:
        stored = hash_password("abcdefgh")
        self.assertTrue(stored.startswith("scrypt$"))
        self.assertEqual(len(stored.split("$")), 6)

    def test_malformed_stored_returns_false(self) -> None:
        for bad in ("", "garbage", "scrypt$1$2", "md5$$$$$", "scrypt$x$y$z$q$w"):
            self.assertFalse(verify_password("x", bad), bad)

    def test_empty_password_rejected(self) -> None:
        with self.assertRaises(ValueError):
            hash_password("")

    def test_min_length(self) -> None:
        with self.assertRaises(AuthError):
            validate_password("short")
        validate_password("longenough")


class AuthStoreTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.store = AuthStore(":memory:")
        self.addCleanup(self.store.close)


class TestAuthStore(AuthStoreTestBase):
    def test_create_and_fetch(self) -> None:
        user = self.store.create_user("alice", "password123")
        self.assertEqual(user.username, "alice")
        self.assertEqual(user.role, ROLE_USER)
        self.assertIsNotNone(self.store.get_user_by_name("alice"))
        self.assertIsNotNone(self.store.get_user_by_id(user.id))

    def test_duplicate_username(self) -> None:
        self.store.create_user("alice", "password123")
        with self.assertRaises(AuthError) as cm:
            self.store.create_user("alice", "password123")
        self.assertEqual(cm.exception.status, 409)

    def test_blank_username(self) -> None:
        with self.assertRaises(AuthError):
            self.store.create_user("  ", "password123")

    def test_bad_role(self) -> None:
        with self.assertRaises(AuthError):
            self.store.create_user("bob", "password123", role="root")

    def test_verify_login(self) -> None:
        self.store.create_user("alice", "password123")
        self.assertIsNotNone(self.store.verify_login("alice", "password123"))
        self.assertIsNone(self.store.verify_login("alice", "nope"))
        self.assertIsNone(self.store.verify_login("nobody", "password123"))

    def test_disabled_cannot_login(self) -> None:
        user = self.store.create_user("alice", "password123")
        self.store.set_disabled(user.id, True)
        self.assertIsNone(self.store.verify_login("alice", "password123"))

    def test_public_has_no_hash(self) -> None:
        user = self.store.create_user("alice", "password123")
        self.assertNotIn("password", repr(user.public()))
        self.assertNotIn("scrypt", repr(user.public()))

    def test_set_password_invalidates_sessions(self) -> None:
        user = self.store.create_user("alice", "password123")
        self.store.create_session(user.id)
        self.assertEqual(self.store.session_count(), 1)
        self.store.set_password(user.id, "newpassword")
        self.assertEqual(self.store.session_count(), 0)

    def test_rename_conflict(self) -> None:
        a = self.store.create_user("alice", "password123")
        self.store.create_user("bob", "password123")
        with self.assertRaises(AuthError):
            self.store.rename_user(a.id, "bob")

    def test_cannot_delete_last_superadmin(self) -> None:
        admin = self.store.create_user("admin", "password123", role=ROLE_SUPERADMIN)
        self.store.create_user("alice", "password123")
        # 有两个超管时可以删
        other = self.store.create_user("admin2", "password123", role=ROLE_SUPERADMIN)
        self.store.delete_user(admin.id)
        # 只剩 admin2 时不能删
        with self.assertRaises(AuthError):
            self.store.delete_user(other.id)

    def test_bootstrap_creates_one_admin_only(self) -> None:
        user, generated = self.store.ensure_bootstrap_admin()
        assert user is not None and generated
        self.assertEqual(user.role, ROLE_SUPERADMIN)
        again, again_pw = self.store.ensure_bootstrap_admin()
        self.assertIsNone(again)
        self.assertIsNone(again_pw)
        self.assertEqual(self.store.count_users(), 1)


class TestSessions(AuthStoreTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.user = self.store.create_user("alice", "password123")

    def test_create_and_lookup(self) -> None:
        session = self.store.create_session(self.user.id)
        found = self.store.get_session(session.token)
        assert found is not None
        self.assertEqual(found.user_id, self.user.id)

    def test_unknown_token(self) -> None:
        self.assertIsNone(self.store.get_session("nope"))
        self.assertIsNone(self.store.get_session(""))

    def test_expired_session_rejected_and_purged(self) -> None:
        session = self.store.create_session(self.user.id, ttl=timedelta(seconds=-1))
        self.assertIsNone(self.store.get_session(session.token))
        self.assertEqual(self.store.session_count(), 0)

    def test_logout(self) -> None:
        session = self.store.create_session(self.user.id)
        self.store.delete_session(session.token)
        self.assertIsNone(self.store.get_session(session.token))

    def test_disabling_user_kills_sessions(self) -> None:
        self.store.create_session(self.user.id)
        self.store.set_disabled(self.user.id, True)
        self.assertEqual(self.store.session_count(), 0)


class TestAccountStore(unittest.TestCase):
    def setUp(self) -> None:
        self.store = AccountStore(":memory:")
        self.addCleanup(self.store.close)

    def test_add_and_list(self) -> None:
        acc = self.store.add(1, "pigai", label="我的号", username="u1")
        self.assertEqual(acc.label, "我的号")
        self.assertEqual(len(self.store.list_for(1, "pigai")), 1)
        self.assertEqual(self.store.list_for(2), [], "别人的账号看不到")

    def test_first_account_becomes_active(self) -> None:
        acc = self.store.add(1, "pigai", username="u1")
        self.assertTrue(self.store.get(acc.id).is_active)
        active = self.store.active_for(1, "pigai")
        assert active is not None
        self.assertEqual(active.id, acc.id)

    def test_switch_active(self) -> None:
        a1 = self.store.add(1, "pigai", username="u1")
        a2 = self.store.add(1, "pigai", username="u2")
        self.store.set_active(1, "pigai", a2.id)
        active = self.store.active_for(1, "pigai")
        assert active is not None
        self.assertEqual(active.id, a2.id)
        self.assertFalse(self.store.get(a1.id).is_active)

    def test_cannot_activate_others_account(self) -> None:
        acc = self.store.add(1, "pigai", username="u1")
        with self.assertRaises(AccountError):
            self.store.set_active(2, "pigai", acc.id)

    def test_cookie_paths_are_distinct(self) -> None:
        a1 = self.store.add(1, "pigai", username="u1")
        a2 = self.store.add(1, "pigai", username="u2")
        self.assertNotEqual(
            a1.cookie_path("/tmp/s"), a2.cookie_path("/tmp/s"),
            "两个号的 cookie 必须分开存，否则切号等于没切",
        )

    def test_record_login(self) -> None:
        acc = self.store.add(1, "pigai", username="u1")
        self.store.record_login(acc.id, ok=False, note="密码不对")
        fresh = self.store.get(acc.id)
        assert fresh is not None
        self.assertFalse(fresh.last_login_ok)
        self.assertEqual(fresh.last_login_note, "密码不对")
        self.assertTrue(fresh.last_login_at)

    def test_delete(self) -> None:
        acc = self.store.add(1, "pigai", username="u1")
        self.store.delete(acc.id)
        self.assertIsNone(self.store.get(acc.id))
        self.assertIsNone(self.store.active_for(1, "pigai"))

    def test_public_has_no_secret(self) -> None:
        acc = self.store.add(1, "pigai", label="x", username="u1")
        blob = repr(acc.public())
        self.assertNotIn("password", blob)
        self.assertNotIn("cookie", blob)


class TestDataIsolation(unittest.TestCase):
    """**最关键的一组**：两个用户的数据必须互不可见。"""

    def setUp(self) -> None:
        self.bank = QuestionBank(":memory:")
        self.addCleanup(self.bank.close)
        self.q = Question(stem="同一道题", remote_id="q1")

    def test_same_question_isolated_per_owner(self) -> None:
        self.bank.upsert(self.q, Answer(question=self.q, choices=[0],
                                        source=AnswerSource.BANK_HIT), owner_id=1)
        self.bank.upsert(self.q, Answer(question=self.q, choices=[1],
                                        source=AnswerSource.BANK_HIT), owner_id=2)
        a1 = self.bank.lookup(self.q, owner_id=1)
        a2 = self.bank.lookup(self.q, owner_id=2)
        assert a1 is not None and a2 is not None
        self.assertEqual(a1.choices, [0])
        self.assertEqual(a2.choices, [1], "两个用户的答案不能互相覆盖")

    def test_user_cannot_see_others_bank(self) -> None:
        self.bank.upsert(self.q, Answer(question=self.q, choices=[0],
                                        source=AnswerSource.BANK_HIT), owner_id=1)
        self.assertIsNone(self.bank.lookup(self.q, owner_id=2))
        self.assertEqual(self.bank.stats(owner_id=2)["total"], 0)
        self.assertEqual(self.bank.stats(owner_id=1)["total"], 1)

    def test_other_owner_does_not_increment_hits(self) -> None:
        self.bank.upsert(self.q, Answer(question=self.q, choices=[0],
                                        source=AnswerSource.BANK_HIT), owner_id=1)
        self.bank.lookup(self.q, owner_id=2)
        row = self.bank.fetchone(
            "SELECT hits FROM questions WHERE owner_id=1 AND fingerprint=?",
            (self.q.fingerprint,),
        )
        self.assertEqual(row["hits"], 0, "别人查不能算到我头上")

    def test_runs_isolated(self) -> None:
        store = ProgressStore(":memory:")
        self.addCleanup(store.close)
        for owner in (1, 2):
            run_id = store.start_run(
                RunRecord(platform="p", assignment_id=f"a-{owner}"), owner_id=owner
            )
            store.finish_run(run_id, RunStatus.SUCCEEDED)
        self.assertEqual(len(store.recent_runs(owner_id=1)), 1)
        self.assertEqual(store.recent_runs(owner_id=1)[0]["assignment_id"], "a-1")
        self.assertEqual(len(store.recent_runs(owner_id=None)), 2, "超管看全部")

    def test_already_done_is_per_owner(self) -> None:
        store = ProgressStore(":memory:")
        self.addCleanup(store.close)
        run_id = store.start_run(RunRecord(platform="p", assignment_id="a1"), owner_id=1)
        store.finish_run(run_id, RunStatus.SUCCEEDED)
        self.assertTrue(store.already_done("p", "a1", owner_id=1))
        self.assertFalse(store.already_done("p", "a1", owner_id=2),
                         "别人跑过不该让我跳过")

    def test_submissions_isolated(self) -> None:
        store = ProgressStore(":memory:")
        self.addCleanup(store.close)
        store.record_submission("p", SubmissionResult(assignment_id="x", ok=True), owner_id=1)
        self.assertEqual(len(store.recent_submissions(owner_id=2)), 0)

    def test_claim_ownerless(self) -> None:
        self.bank.upsert(self.q, Answer(question=self.q, choices=[0],
                                        source=AnswerSource.BANK_HIT), owner_id=0)
        self.assertGreater(self.bank.ownerless_count(), 0)
        claimed = self.bank.claim_ownerless(7)
        self.assertEqual(claimed, 1)
        self.assertEqual(self.bank.stats(owner_id=7)["total"], 1)
        self.assertEqual(self.bank.ownerless_count(), 0)


class TestViewer(unittest.TestCase):
    def test_anonymous_passthrough(self) -> None:
        self.assertIsNone(Viewer().owner_filter(None))
        self.assertEqual(Viewer().owner_filter(7), 7)

    def test_user_pinned_to_self(self) -> None:
        viewer = Viewer(user_id=3)
        self.assertEqual(viewer.owner_filter(None), 3)
        self.assertEqual(viewer.owner_filter(3), 3)
        with self.assertRaises(ConsoleError) as cm:
            viewer.owner_filter(9)
        self.assertEqual(cm.exception.status, 403)

    def test_superadmin_can_pick(self) -> None:
        viewer = Viewer(user_id=1, is_superadmin=True)
        self.assertIsNone(viewer.owner_filter(None))
        self.assertEqual(viewer.owner_filter(9), 9)

    def test_superadmin_required(self) -> None:
        Viewer(user_id=1, is_superadmin=True).require_superadmin()  # 不抛
        with self.assertRaises(ConsoleError):
            Viewer(user_id=1).require_superadmin()


class TestServicePermission(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        (self.root / "config" / "local.toml").write_text(
            "[kedaibiao]\n"
            f'db_url = "sqlite:///{self.root}/x.db"\n'
            f'session_dir = "{self.root}/s"\n',
            encoding="utf-8",
        )
        self.service = ConsoleService(root=self.root)

    def test_non_superadmin_cannot_list_users(self) -> None:
        with self.assertRaises(ConsoleError) as cm:
            self.service.users(Viewer(user_id=2))
        self.assertEqual(cm.exception.status, 403)

    def test_superadmin_can_list_users(self) -> None:
        _user, generated = self.service.bootstrap_admin()
        assert generated
        admin = Viewer(user_id=_user["id"], is_superadmin=True)
        data = self.service.users(admin)
        self.assertEqual(len(data["users"]), 1)
        self.assertNotIn("scrypt", repr(data))

    def test_bootstrap_claims_legacy_data(self) -> None:
        """升级前 owner_id=0 的数据必须认领给首个超管，否则升级后「数据全没了」。"""
        bank = QuestionBank(self.root / "x.db")
        q = Question(stem="老数据", remote_id="q")
        bank.upsert(q, Answer(question=q, choices=[0], source=AnswerSource.BANK_HIT))
        bank.close()

        user, _pw = self.service.bootstrap_admin()
        assert user is not None
        self.assertEqual(self.service.bank(owner_id=user["id"])["total"], 1)

    def test_login_wrong_password(self) -> None:
        self.service.bootstrap_admin()
        with self.assertRaises(ConsoleError) as cm:
            self.service.login("admin", "wrong")
        self.assertEqual(cm.exception.kind, "unauthorized")

    def test_account_ownership(self) -> None:
        store = AccountStore(self.root / "x.db")
        acc = store.add(1, "pigai", username="u1")
        store.close()
        with self.assertRaises(ConsoleError) as cm:
            self.service._require_account(Viewer(user_id=2), acc.id)  # noqa: SLF001
        self.assertEqual(cm.exception.status, 403)
        # 超管可以
        self.service._require_account(  # noqa: SLF001
            Viewer(user_id=9, is_superadmin=True), acc.id
        )


class TestAccountLoginPath(unittest.TestCase):
    """平台账号的真正登录路径。

    回归背景：``_login_account`` 里用了 ``Credentials`` 但 service.py 漏了导入，
    结果「添加账号」永远返回 502 NameError。因为没有测试真正跑过这条路径，
    这个 bug 一直没被发现 —— 功能看着做了，实际用不了。
    """

    PLATFORM = "authfake"

    def setUp(self) -> None:
        from kedaibiao import adapters
        from kedaibiao.platforms.base import Capabilities, PlatformAdapter

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        (self.root / "config" / "local.toml").write_text(
            "[kedaibiao]\n"
            f'db_url = "sqlite:///{self.root}/x.db"\n'
            f'session_dir = "{self.root}/s"\n',
            encoding="utf-8",
        )

        class FakeLoginAdapter(PlatformAdapter):
            name = TestAccountLoginPath.PLATFORM
            display_name = "登录假平台"
            capabilities = Capabilities()
            seen_password = None

            async def login(self, credentials):  # noqa: ANN001
                FakeLoginAdapter.seen_password = credentials.password
                return credentials.username == "good" and credentials.password == "pw123456"

            async def is_logged_in(self) -> bool:
                return False

            async def close(self) -> None:
                return None

        self.adapter_cls = FakeLoginAdapter
        adapters.register(self.PLATFORM, FakeLoginAdapter, override=True)
        self.addCleanup(adapters.unregister, self.PLATFORM)
        self.service = ConsoleService(root=self.root)

    def _admin(self) -> Viewer:
        user, _pw = self.service.bootstrap_admin()
        assert user is not None
        return Viewer(user_id=user["id"], is_superadmin=True, username="admin")

    def test_add_account_with_login_now(self) -> None:
        """添加账号并立即登录 —— 这条路径必须真的能跑通。"""
        viewer = self._admin()
        account = self.service.add_account(
            viewer, self.PLATFORM, label="我的号", username="good",
            password="pw123456", login_now=True,
        )
        self.assertTrue(account["last_login_ok"], account.get("last_login_note"))
        self.assertEqual(account["username"], "good")
        # 密码确实被传给了适配器（说明整条链路是通的）
        self.assertEqual(self.adapter_cls.seen_password, "pw123456")

    def test_password_is_never_persisted(self) -> None:
        viewer = self._admin()
        self.service.add_account(
            viewer, self.PLATFORM, username="good", password="pw123456", login_now=True,
        )
        # 库里任何地方都不该出现明文密码
        db_bytes = (self.root / "x.db").read_bytes()
        self.assertNotIn(b"pw123456", db_bytes, "平台密码绝不能落盘")

    def test_wrong_password_reports_platform_error(self) -> None:
        viewer = self._admin()
        with self.assertRaises(ConsoleError) as cm:
            self.service.add_account(
                viewer, self.PLATFORM, username="good", password="wrong-pass", login_now=True,
            )
        self.assertEqual(cm.exception.kind, "platform_error")

    def test_login_account_after_add(self) -> None:
        viewer = self._admin()
        account = self.service.add_account(
            viewer, self.PLATFORM, username="good", password="pw123456", login_now=False,
        )
        self.assertIsNone(account["last_login_ok"], "没登录过就不该有结果")
        fresh = self.service.login_account(viewer, account["id"], "pw123456")
        self.assertTrue(fresh["last_login_ok"])

    def test_resolve_login_prefers_bound_account(self) -> None:
        """绑定了账号就用账号；没绑定才回退到 .env。"""
        viewer = self._admin()
        self.service.add_account(
            viewer, self.PLATFORM, username="good", password="pw123456", login_now=True,
        )
        creds, cookie_file = self.service._resolve_login(self.PLATFORM, viewer)  # noqa: SLF001
        self.assertEqual(creds.username, "good")
        self.assertIsNotNone(cookie_file, "必须用账号自己的 cookie 文件")
        self.assertIn("accounts", str(cookie_file))

    def test_delete_account_removes_cookie_file(self) -> None:
        viewer = self._admin()
        account = self.service.add_account(
            viewer, self.PLATFORM, username="good", password="pw123456", login_now=True,
        )
        _creds, cookie_file = self.service._resolve_login(self.PLATFORM, viewer)  # noqa: SLF001
        Path(cookie_file).parent.mkdir(parents=True, exist_ok=True)
        Path(cookie_file).write_text("{}", encoding="utf-8")
        self.service.delete_account(viewer, account["id"])
        self.assertFalse(Path(cookie_file).exists(), "删账号要连带删掉它的会话文件")


class TestAccountDedupe(unittest.TestCase):
    """同平台同用户名不能重复创建。

    真实场景：用户反复点「新增」失败，库里堆了三条一模一样的号；
    再点一次又会多一条。所以 add 要按 (归属, 平台, 用户名) 去重，
    并用唯一索引兜底。
    """

    def setUp(self) -> None:
        self.store = AccountStore(":memory:")
        self.addCleanup(self.store.close)

    def test_same_username_not_duplicated(self) -> None:
        first = self.store.add(1, "pigai", username="13800138000")
        again = self.store.add(1, "pigai", username="13800138000")
        self.assertEqual(first.id, again.id, "重复添加应返回同一个账号")
        self.assertEqual(len(self.store.list_for(1, "pigai")), 1)

    def test_whitespace_and_case_insensitive(self) -> None:
        first = self.store.add(1, "pigai", username="13800138000")
        again = self.store.add(1, "pigai", username="  13800138000  ")
        self.assertEqual(first.id, again.id)

    def test_different_username_is_separate(self) -> None:
        a = self.store.add(1, "pigai", username="111")
        b = self.store.add(1, "pigai", username="222")
        self.assertNotEqual(a.id, b.id)
        self.assertEqual(len(self.store.list_for(1, "pigai")), 2)

    def test_same_username_different_owner_is_separate(self) -> None:
        a = self.store.add(1, "pigai", username="111")
        b = self.store.add(2, "pigai", username="111")
        self.assertNotEqual(a.id, b.id, "不同用户的同名账号互不影响")

    def test_same_username_different_platform_is_separate(self) -> None:
        a = self.store.add(1, "pigai", username="111")
        b = self.store.add(1, "pinco", username="111")
        self.assertNotEqual(a.id, b.id)

    def test_repeat_add_updates_label_without_duplicating(self) -> None:
        first = self.store.add(1, "pigai", label="旧标签", username="111")
        again = self.store.add(1, "pigai", label="新标签", username="111")
        self.assertEqual(first.id, again.id)
        self.assertEqual(again.label, "新标签")
        self.assertEqual(len(self.store.list_for(1, "pigai")), 1)

    def test_empty_username_rejected(self) -> None:
        with self.assertRaises(AccountError):
            self.store.add(1, "pigai", username="   ")

    def test_legacy_duplicates_are_cleaned_on_open(self) -> None:
        """旧库里的重复记录在开库时被清掉，且当前号指向保留的那条。"""
        import sqlite3
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dup.db"
            conn = sqlite3.connect(path)
            conn.executescript(AccountStore.SCHEMA)
            # 手工塞三条重复（绕过 add 的去重），并让「当前号」指向要被删的那条
            for _ in range(3):
                conn.execute(
                    "INSERT INTO platform_accounts "
                    "(owner_id, platform, label, username, is_active, created_at, "
                    "last_login_note) VALUES (1,'pigai','','111',0,'2026-01-01','')"
                )
            ids = [r[0] for r in conn.execute("SELECT id FROM platform_accounts")]
            conn.execute(
                "INSERT INTO active_accounts (owner_id, platform, account_id) VALUES (1,'pigai',?)",
                (ids[-1],),
            )
            conn.commit()
            conn.close()

            store = AccountStore(path)
            try:
                rows = store.list_for(1, "pigai")
                self.assertEqual(len(rows), 1, "重复记录应被清理到一条")
                self.assertEqual(rows[0].id, ids[0], "保留最早那条")
                active = store.active_for(1, "pigai")
                assert active is not None
                self.assertEqual(active.id, ids[0], "当前号要改指到保留下来的那条")
            finally:
                store.close()


class TestSessionPersistence(unittest.TestCase):
    """会话要落盘 —— 否则「密码登录成功过」也会在下次调用时报「需要账号密码」。

    背景：账号库刻意不存密码。有的平台会话不只在 cookie 里（bearer token /
    平台自己的登录态载荷），只落盘 cookie 的话进程一重启就只剩空密码。
    """

    PLATFORM = "sessionfake"

    def setUp(self) -> None:
        from kedaibiao import adapters
        from kedaibiao.platforms.base import Capabilities, PlatformAdapter

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        (self.root / "config" / "local.toml").write_text(
            "[kedaibiao]\n"
            f'db_url = "sqlite:///{self.root}/x.db"\n'
            f'session_dir = "{self.root}/s"\n',
            encoding="utf-8",
        )

        class SessionAdapter(PlatformAdapter):
            name = TestSessionPersistence.PLATFORM
            display_name = "会话假平台"
            capabilities = Capabilities()
            restored = None
            login_calls = 0

            async def login(self, credentials):  # noqa: ANN001
                if not credentials.password:
                    # 就是真实平台那句「需要账号密码」
                    raise RuntimeError("需要账号密码或注入的会话")
                SessionAdapter.login_calls += 1
                return True

            async def is_logged_in(self) -> bool:
                return SessionAdapter.restored is not None

            def export_session(self):
                return {"token": "T-1"} if SessionAdapter.login_calls else None

            def import_session(self, data) -> bool:
                SessionAdapter.restored = data
                return bool(data.get("token"))

            async def close(self) -> None:
                return None

        self.adapter_cls = SessionAdapter
        adapters.register(self.PLATFORM, SessionAdapter, override=True)
        self.addCleanup(adapters.unregister, self.PLATFORM)
        self.service = ConsoleService(root=self.root)

    def _viewer(self) -> Viewer:
        user, _pw = self.service.bootstrap_admin()
        assert user is not None
        return Viewer(user_id=user["id"], is_superadmin=True, username="admin")

    def test_session_written_after_login(self) -> None:
        from kedaibiao.runtime import session_path

        viewer = self._viewer()
        account = self.service.add_account(
            viewer, self.PLATFORM, username="u1", password="pw", login_now=True
        )
        self.assertTrue(account["last_login_ok"])
        settings = self.service.settings
        store_path = Path(settings.session_dir) / "accounts"
        files = list(store_path.glob("*.session.json"))
        self.assertEqual(len(files), 1, f"应当写出一个会话快照，实际: {files}")

    def test_later_call_uses_restored_session(self) -> None:
        """第一次用密码登录；其后不带密码的调用必须靠恢复的会话通过。"""
        viewer = self._viewer()
        self.service.add_account(
            viewer, self.PLATFORM, username="u1", password="pw", login_now=True
        )
        self.assertEqual(self.adapter_cls.login_calls, 1)

        # 模拟新进程：清掉内存里的恢复标记，靠磁盘快照恢复
        self.adapter_cls.restored = None
        from kedaibiao.api.actions import ActionSpec, register
        from kedaibiao.api import actions as actions_mod

        async def _ping(adapter, params):  # noqa: ANN001
            return actions_mod.message(platform=self.PLATFORM, action="ping",
                                       label="pong", message="ok")

        register(ActionSpec(platform=self.PLATFORM, name="ping", label="pong"), _ping)
        out = self.service.run_action(self.PLATFORM, "ping", {})
        self.assertEqual(out["kind"], "message")
        self.assertEqual(self.adapter_cls.login_calls, 1, "不该再登录一次")


class TestUnipusSessionPersistence(unittest.TestCase):
    """U校园的会话也要能导出/恢复（它原先的约定是「只存内存」）。"""

    def test_export_requires_portal_token(self) -> None:
        from kedaibiao.platforms.unipus.adapter import UnipusAdapter
        from kedaibiao.platforms.base import AdapterContext

        adapter = UnipusAdapter(AdapterContext())
        self.assertIsNone(adapter.export_session(), "还没登录就不该导出")

    def _adapter(self):
        from kedaibiao.net.http import HttpClient, UrllibTransport
        from kedaibiao.platforms.base import AdapterContext
        from kedaibiao.platforms.unipus.adapter import UnipusAdapter

        return UnipusAdapter(AdapterContext(http=HttpClient(UrllibTransport())))

    def test_import_then_export_roundtrip(self) -> None:
        adapter = self._adapter()
        ok = adapter.import_session({
            "portal_token": "T-1", "open_id": "open-1",
            "display_name": "张三", "school": "某校", "app_user_id": "u1",
        })
        self.assertTrue(ok)
        exported = adapter.export_session()
        self.assertEqual(exported["portal_token"], "T-1")
        self.assertEqual(exported["open_id"], "open-1")
        self.assertEqual(exported["school"], "某校")

    def test_import_rejects_incomplete(self) -> None:
        adapter = self._adapter()
        self.assertFalse(adapter.import_session({"portal_token": "T"}))
        self.assertFalse(adapter.import_session({}))


class TestMultiAccountIndependentProgress(unittest.TestCase):
    """同平台绑多个账号时，每个账号可以独立同步、持久化和展示自己的进度，互不干扰。"""

    PLATFORM = "multiprogfake"

    def setUp(self) -> None:
        from kedaibiao import adapters
        from kedaibiao.core.models import Assignment, Course
        from kedaibiao.platforms.base import Capabilities, PlatformAdapter

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        (self.root / "config" / "local.toml").write_text(
            "[kedaibiao]\n"
            f'db_url = "sqlite:///{self.root}/x.db"\n'
            f'session_dir = "{self.root}/s"\n',
            encoding="utf-8",
        )

        # 用不同用户名模拟不同账号的独立课程与完成度
        class FakeMultiAdapter(PlatformAdapter):
            name = TestMultiAccountIndependentProgress.PLATFORM
            display_name = "多号进度假平台"
            capabilities = Capabilities(list_courses=True, list_assignments=True)

            def __init__(self, ctx):  # noqa: ANN001
                super().__init__(ctx)
                self._user = ""

            async def login(self, credentials):  # noqa: ANN001
                self._user = credentials.username
                return True

            async def refresh_session(self, credentials):  # noqa: ANN001
                self._user = credentials.username
                return self._user in ("alice", "bob")

            async def is_logged_in(self) -> bool:
                return self._user in ("alice", "bob")

            async def list_courses(self):
                if self._user == "alice":
                    return [Course(remote_id="c1", name="英语A")]
                return [Course(remote_id="c2", name="英语B"), Course(remote_id="c3", name="高数B")]

            async def list_assignments(self, course):  # noqa: ANN001
                if self._user == "alice":
                    return [
                        Assignment(remote_id="a1", title="作业1", course_name="英语A", finished=True),
                        Assignment(remote_id="a2", title="作业2", course_name="英语A", finished=False),
                    ]
                if course.remote_id == "c2":
                    return [
                        Assignment(remote_id="b1", title="测验1", course_name="英语B", finished=True),
                        Assignment(remote_id="b2", title="测验2", course_name="英语B", finished=True),
                    ]
                return [
                    Assignment(remote_id="b3", title="练习1", course_name="高数B", finished=True),
                    Assignment(remote_id="b4", title="练习2", course_name="高数B", finished=False),
                ]

            async def close(self) -> None:
                return None

        adapters.register(self.PLATFORM, FakeMultiAdapter, override=True)
        self.addCleanup(adapters.unregister, self.PLATFORM)
        self.service = ConsoleService(root=self.root)
        user, _ = self.service.bootstrap_admin()
        assert user is not None
        self.viewer = Viewer(user_id=user["id"], is_superadmin=True, username="admin")

    def test_sync_each_account_independently_without_changing_active(self) -> None:
        a1 = self.service.add_account(
            self.viewer, self.PLATFORM, label="张三", username="alice", login_now=False
        )
        a2 = self.service.add_account(
            self.viewer, self.PLATFORM, label="李四", username="bob", login_now=False
        )
        self.assertTrue(a1["is_active"])
        self.assertFalse(a2["is_active"])

        # 同步非当前号 bob —— 不应把当前号改成 bob
        r2 = self.service.sync_account_progress(self.viewer, a2["id"])
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["progress"]["course_count"], 2)
        self.assertEqual(r2["progress"]["assignment_done"], 3)
        self.assertEqual(r2["progress"]["assignment_total"], 4)
        self.assertEqual(r2["progress"]["progress_pct"], 75)

        # 同步当前号 alice
        r1 = self.service.sync_account_progress(self.viewer, a1["id"])
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["progress"]["course_count"], 1)
        self.assertEqual(r1["progress"]["assignment_done"], 1)
        self.assertEqual(r1["progress"]["assignment_total"], 2)
        self.assertEqual(r1["progress"]["progress_pct"], 50)

        # 列表回读：两个号各自持久化独立进度，且当前号仍是 alice
        listed = {a["username"]: a for a in self.service.accounts(self.viewer)["accounts"]}
        self.assertTrue(listed["alice"]["is_active"])
        self.assertFalse(listed["bob"]["is_active"])
        self.assertEqual(listed["alice"]["progress"]["progress_pct"], 50)
        self.assertEqual(listed["bob"]["progress"]["progress_pct"], 75)
        self.assertEqual(listed["alice"]["progress"]["courses"][0]["name"], "英语A")
        self.assertEqual(len(listed["bob"]["progress"]["courses"]), 2)

    def test_expired_account_records_error_snapshot(self) -> None:
        a3 = self.service.add_account(
            self.viewer, self.PLATFORM, label="过期号", username="charlie", login_now=False
        )
        res = self.service.sync_account_progress(self.viewer, a3["id"])
        self.assertFalse(res["ok"])
        self.assertFalse(res["account"]["last_login_ok"])
        self.assertFalse(res["account"]["progress"]["ok"])


if __name__ == "__main__":
    unittest.main()
