"""控制台服务层测试（完全离线）。

服务层是与 HTTP 框架无关的那一半，所以这里不碰 socket —— HTTP 外壳的测试
在 tests/test_api_server.py。
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest import mock

from kedaibiao import adapters
from kedaibiao.api.service import ConsoleError, ConsoleService, _jsonable, _parse_kinds
from kedaibiao.core.models import (
    Answer,
    AnswerSource,
    Assignment,
    Course,
    Credentials,
    Question,
    QuestionType,
    RunStatus,
    SubmissionResult,
    TaskKind,
)
from kedaibiao.platforms.base import Capabilities, PlatformAdapter

GOOD = "apifake"
NOSUBMIT = "apinosubmit"
SLOW = "apislow"
NOCAPS = "apinocaps"
NATIVE = "apinative"


class FakeAdapter(PlatformAdapter):
    name = GOOD
    display_name = "接口假平台"
    capabilities = Capabilities()

    async def login(self, credentials: Credentials) -> bool:
        return True

    async def is_logged_in(self) -> bool:
        return True

    async def list_courses(self) -> list[Course]:
        return [Course(remote_id="c1", name="课程")]

    async def list_assignments(
        self, course: Course, *, with_state: bool = False
    ) -> list[Assignment]:
        item = Assignment(remote_id="a1", title="作业", kind=TaskKind.HOMEWORK)
        # 目录本身没有完成度；只有显式回读时才填 —— 和 U校园 的语义一致
        item.finished = bool(with_state)
        return [item]

    async def fetch_questions(self, assignment: Assignment) -> list[Question]:
        return [Question(stem="已知题", type=QuestionType.SINGLE,
                         options=["甲", "乙"], remote_id="q1")]

    async def submit(self, assignment: Assignment, answers: list[Answer]) -> SubmissionResult:
        return SubmissionResult(assignment_id=assignment.remote_id, ok=True, score=90.0)


class NoSubmitAdapter(FakeAdapter):
    name = NOSUBMIT
    display_name = "不能提交的平台"
    capabilities = Capabilities(submit=False)


class SlowAdapter(FakeAdapter):
    name = SLOW
    display_name = "慢平台"

    async def list_courses(self) -> list[Course]:
        await asyncio.sleep(0.8)
        return await super().list_courses()


#: 凭据值故意取「有辨识度」的字面量：既方便断言「没有泄漏」，
#: 也避免像 "pw" 这种两字符值被路径 / 键名误命中（曾经让这条测试间歇性假红）。
CRED_USER = "user-under-test"
CRED_PASS = "pass-under-test-should-never-leak"


def _creds(platform: str) -> dict[str, str]:
    up = platform.upper()
    return {f"KEDAIBIAO_{up}_USER": CRED_USER, f"KEDAIBIAO_{up}_PASS": CRED_PASS}


class NativeBatchAdapter(FakeAdapter):
    """带「原生提交链路」的假平台：用来离线验证一键批量提交的后台任务。

    三个任务分别覆盖三种分支：a1 已满分（跳过）、a2 可提交、a3 本地校验被拦。
    """

    name = NATIVE
    display_name = "原生批量假平台"
    capabilities = Capabilities(submit=True)
    native_submit_flow = True
    submitted: list[str] = []

    async def list_assignments(self, course: Course) -> list[Assignment]:
        return [
            Assignment(remote_id=f"a{i}", title=f"任务{i}", kind=TaskKind.HOMEWORK)
            for i in (1, 2, 3)
        ]

    async def native_assignment_state(self, assignment_id: str) -> dict[str, Any]:
        # a1：逐项全对 → 跳过；a2：做过但没全对 → 重交；a3：被拦
        if assignment_id == "a1":
            return {
                "finished": True, "score_pct": 1.0,
                "total_items": 2, "correct_items": 2, "full_marks": True,
            }
        if assignment_id == "a2":
            return {
                "finished": True, "score_pct": 1.0,   # 平台 score_pct 不可信（只对一半）
                "total_items": 2, "correct_items": 1, "full_marks": False,
            }
        return {"finished": False, "score_pct": None,
                "total_items": 0, "correct_items": 0, "full_marks": False}

    async def native_plan(self, assignment_id: str) -> dict[str, Any]:
        if assignment_id == "a3":
            return {
                "can_submit": False,
                "blockers": ["子题数不一致"],
                "question_count": 1,
                "item_count": 1,
                "submit_type": 1,
            }
        return {
            "can_submit": True,
            "question_count": 1,
            "item_count": 2,
            "submit_type": 1,
            "blockers": [],
        }

    async def native_submit(self, assignment_id: str) -> dict[str, Any]:
        type(self).submitted.append(assignment_id)
        return {
            "ok": True,
            "code": 0,
            "score_pct": 1.0,
            "server_finish": True,
        }


class NoCapsAdapter(FakeAdapter):
    """连课程都读不了的平台 —— 验证「能力缺失 -> 400 而不是 502」。"""

    name = NOCAPS
    display_name = "啥都不支持的平台"
    capabilities = Capabilities(list_courses=False, list_assignments=False)


class ServiceTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        (self.root / "config" / "local.toml").write_text(
            "[kedaibiao]\n"
            f'db_url = "sqlite:///{self.root}/api.db"\n'
            f'session_dir = "{self.root}/sessions"\n'
            'notify = "null"\n',
            encoding="utf-8",
        )
        for cls in (FakeAdapter, NoSubmitAdapter, SlowAdapter, NoCapsAdapter,
                    NativeBatchAdapter):
            adapters.register(cls.name, cls, override=True)
            self.addCleanup(adapters.unregister, cls.name)
        self.service = ConsoleService(root=self.root)
        # 凭据只来自账号库：给每个假平台绑一个号
        for cls in (FakeAdapter, NoSubmitAdapter, SlowAdapter, NoCapsAdapter,
                    NativeBatchAdapter):
            self.bind_account(cls.name)

    def bind_account(self, platform: str, username: str = "stu") -> int:
        """给某平台绑定一个账号 —— 现在凭据**只**来自账号库，不再读 .env。"""
        from kedaibiao.security.accounts import AccountStore

        store = AccountStore(self.root / ("api.db"))
        try:
            account = store.add(0, platform, label="测试号", username=username)
            return account.id
        finally:
            store.close()

    def unbind_all(self, platform: str) -> None:
        from kedaibiao.security.accounts import AccountStore

        store = AccountStore(self.root / ("api.db"))
        try:
            for acc in store.list_for(None, platform):
                store.delete(acc.id)
        finally:
            store.close()


    def seed_bank(self) -> None:
        """往题库塞一条答案，好让流水线走到「干跑」而不是「一题都没答出来」。"""
        from kedaibiao.bank.store import QuestionBank

        bank = QuestionBank(self.root / "api.db")
        q = Question(stem="已知题", options=["甲", "乙"], remote_id="q1")
        bank.upsert(q, Answer(question=q, choices=[0],
                              source=AnswerSource.BANK_HIT, confidence=1.0))
        bank.close()

    def wait(self) -> None:
        self.assertTrue(self.service.wait_for_idle(timeout=20), "任务没有在超时内结束")


class TestOverview(ServiceTestBase):
    def test_empty_state_reports_zeros(self) -> None:
        # 注意：setUp 会为假平台绑定账号，所以库文件本来就存在；
        # 这里断言的是「没有任何题库与跑批数据」。
        data = self.service.overview()
        self.assertEqual(data["bank"]["total"], 0)
        self.assertIsNone(data["bank"]["accuracy"])
        self.assertEqual(data["runs"]["total"], 0)

    def test_reports_env_and_settings(self) -> None:
        data = self.service.overview()
        self.assertEqual(data["env"], "dev")
        self.assertTrue(data["dry_run"])
        self.assertIn("version", data)
        self.assertIn("python", data)
        self.assertIn(data["platform_count"], range(0, 50))

    def test_optional_deps_are_booleans(self) -> None:
        for value in self.service.overview()["optional_deps"].values():
            self.assertIsInstance(value, bool)

    def test_no_credentials_leaked(self) -> None:
        """overview 里不能出现凭据值（键名可以，值不行）。"""
        blob = repr(self.service.overview())
        self.assertNotIn(CRED_PASS, blob)
        self.assertNotIn(CRED_USER, blob)

    def test_after_a_run_counts_appear(self) -> None:
        self.seed_bank()
        with mock.patch.dict(os.environ, _creds(GOOD), clear=True):
            self.service.start_run(GOOD)
            self.wait()
        data = self.service.overview()
        self.assertTrue(data["db_exists"])
        self.assertGreaterEqual(data["runs"]["total"], 1)


class TestPlatforms(ServiceTestBase):
    def test_lists_registered_adapters_with_capabilities(self) -> None:
        names = {p["name"]: p for p in self.service.platforms()["platforms"]}
        self.assertIn(GOOD, names)
        self.assertEqual(names[GOOD]["display_name"], "接口假平台")
        self.assertTrue(names[GOOD]["capabilities"]["submit"])
        self.assertFalse(names[NOSUBMIT]["capabilities"]["submit"])

    def test_has_credentials_flag(self) -> None:
        """「有凭据」= 账号库里绑了该平台的号（不再看 .env）。"""
        self.unbind_all(NOSUBMIT)
        names = {p["name"]: p for p in self.service.platforms()["platforms"]}
        self.assertTrue(names[GOOD]["has_credentials"])
        self.assertFalse(names[NOSUBMIT]["has_credentials"], "没绑账号就不算有凭据")


class TestBankAndHistory(ServiceTestBase):
    def test_bank_is_flat_with_db_path(self) -> None:
        data = self.service.bank()
        for key in ("total", "graded", "correct", "accuracy", "ungraded", "by_source", "db_path"):
            self.assertIn(key, data)
        self.assertNotIn("bank", data)

    def test_runs_and_submissions_empty(self) -> None:
        self.assertEqual(self.service.runs()["runs"], [])
        self.assertEqual(self.service.submissions()["submissions"], [])

    def test_submissions_recorded_after_live_run(self) -> None:
        self.seed_bank()
        with mock.patch.dict(os.environ, _creds(GOOD), clear=True):
            self.service.start_run(GOOD, live=True)
            self.wait()

        subs = self.service.submissions()["submissions"]
        self.assertEqual(len(subs), 1)
        self.assertTrue(subs[0]["ok"])
        self.assertEqual(subs[0]["score"], 90.0)

    def test_runs_status_vocabulary(self) -> None:
        self.seed_bank()
        with mock.patch.dict(os.environ, _creds(GOOD), clear=True):
            self.service.start_run(GOOD)
            self.wait()
        runs = self.service.runs()["runs"]
        self.assertTrue(runs)
        self.assertEqual(runs[0]["status"], RunStatus.SKIPPED.value)


class TestStartRunValidation(ServiceTestBase):
    def test_unknown_platform(self) -> None:
        with self.assertRaises(ConsoleError) as cm:
            self.service.start_run("ghost")
        self.assertEqual(cm.exception.kind, "unknown_platform")
        self.assertEqual(cm.exception.status, 404)

    def test_live_on_platform_without_submit(self) -> None:
        with mock.patch.dict(os.environ, _creds(NOSUBMIT), clear=True):
            with self.assertRaises(ConsoleError) as cm:
                self.service.start_run(NOSUBMIT, live=True)
        self.assertEqual(cm.exception.kind, "bad_request")
        self.assertIn("不支持提交", str(cm.exception))

    def test_missing_credentials_blocks_even_dry_run(self) -> None:
        self.unbind_all(GOOD)  # 凭据只来自账号库
        with self.assertRaises(ConsoleError) as cm:
            self.service.start_run(GOOD)
        self.assertEqual(cm.exception.kind, "no_credentials")
        self.assertIn("账号", str(cm.exception))

    def test_bad_kind(self) -> None:
        with mock.patch.dict(os.environ, _creds(GOOD), clear=True):
            with self.assertRaises(ConsoleError) as cm:
                self.service.start_run(GOOD, kinds=["bogus"])
        self.assertEqual(cm.exception.kind, "bad_request")

    def test_job_not_found(self) -> None:
        with self.assertRaises(ConsoleError) as cm:
            self.service.job("j-999")
        self.assertEqual(cm.exception.kind, "not_found")
        self.assertEqual(cm.exception.status, 404)


class TestRunLifecycle(ServiceTestBase):
    def test_dry_run_job_skips_without_writing(self) -> None:
        self.seed_bank()
        with mock.patch.dict(os.environ, _creds(GOOD), clear=True):
            started = self.service.start_run(GOOD)
            self.assertEqual(started["status"], "running")
            self.assertFalse(started["live"])
            self.wait()

        job = self.service.job(started["job_id"])
        self.assertEqual(job["status"], "succeeded")
        self.assertTrue(job["finished_at"])
        self.assertEqual(job["records"][0]["status"], "skipped")
        self.assertIn("dry_run", job["records"][0]["note"])
        self.assertEqual(self.service.submissions()["submissions"], [])

    def test_job_status_has_no_aborted(self) -> None:
        self.seed_bank()
        with mock.patch.dict(os.environ, _creds(GOOD), clear=True):
            self.service.start_run(GOOD)
            self.wait()
        self.assertIn(self.service.jobs()["jobs"][0]["status"],
                      {"running", "succeeded", "failed"})

    def test_busy(self) -> None:
        with mock.patch.dict(os.environ, _creds(SLOW), clear=True):
            self.service.start_run(SLOW)
            with self.assertRaises(ConsoleError) as cm:
                self.service.start_run(SLOW)
            self.assertEqual(cm.exception.kind, "busy")
            self.assertEqual(cm.exception.status, 409)
            self.wait()

    def test_jobs_newest_first(self) -> None:
        self.seed_bank()
        with mock.patch.dict(os.environ, _creds(GOOD), clear=True):
            first = self.service.start_run(GOOD)
            self.wait()
            second = self.service.start_run(GOOD)
            self.wait()
        ids = [j["job_id"] for j in self.service.jobs()["jobs"]]
        self.assertEqual(ids[0], second["job_id"])
        self.assertIn(first["job_id"], ids)

    def test_events_are_recorded(self) -> None:
        self.seed_bank()
        with mock.patch.dict(os.environ, _creds(GOOD), clear=True):
            self.service.start_run(GOOD)
            self.wait()
        events = self.service.events()["events"]
        names = {e["name"] for e in events}
        self.assertIn("assignment.done", names)
        # 事件载荷里是 datetime/Enum，必须已被转成可 JSON 化的值
        for event in events:
            self.assertIsInstance(event["at"], str)
            self.assertIsInstance(event["payload"], dict)

    def test_failure_is_captured_not_swallowed(self) -> None:
        """适配器抛错时，任务必须变成 failed 并带上原因，不能静默死掉。"""
        class Boom(FakeAdapter):
            name = "apiboom"

            async def list_courses(self) -> list[Course]:
                raise RuntimeError("接口炸了")

        adapters.register(Boom.name, Boom, override=True)
        self.addCleanup(adapters.unregister, Boom.name)
        self.bind_account(Boom.name)
        with mock.patch.dict(os.environ, _creds(Boom.name), clear=True):
            started = self.service.start_run(Boom.name)
            self.wait()
        job = self.service.job(started["job_id"])
        self.assertEqual(job["status"], "failed")
        self.assertIn("接口炸了", job["error"])

    def test_events_ring_buffer_is_capped(self) -> None:
        from kedaibiao.api import service as svc

        original = svc.EVENT_HISTORY
        svc.EVENT_HISTORY = 5
        try:
            for i in range(20):
                self.service._record_event(  # noqa: SLF001
                    type("E", (), {"at": datetime.now(), "name": f"e{i}", "payload": {}})()
                )
            self.assertEqual(len(self.service.events(limit=100)["events"]), 5)
        finally:
            svc.EVENT_HISTORY = original


class TestJsonable(unittest.TestCase):
    def test_datetime_and_enum(self) -> None:
        self.assertEqual(_jsonable(datetime(2026, 10, 19, 11, 20)), "2026-10-19T11:20:00")
        self.assertEqual(_jsonable(TaskKind.EXAM), "exam")

    def test_nested(self) -> None:
        out = _jsonable({"a": [TaskKind.COURSE], "b": {"c": datetime(2026, 1, 2, 3, 4, 5)}})
        self.assertEqual(out, {"a": ["course"], "b": {"c": "2026-01-02T03:04:05"}})

    def test_dataclass(self) -> None:
        out = _jsonable(SubmissionResult(assignment_id="a", ok=True))
        self.assertEqual(out["assignment_id"], "a")
        self.assertTrue(out["ok"])

    def test_scalars_pass_through(self) -> None:
        for value in (None, True, 1, 1.5, "x"):
            self.assertEqual(_jsonable(value), value)

    def test_unknown_becomes_str(self) -> None:
        self.assertIsInstance(_jsonable(object()), str)


class TestParseKinds(unittest.TestCase):
    def test_empty(self) -> None:
        self.assertEqual(_parse_kinds([]), frozenset())

    def test_valid(self) -> None:
        self.assertEqual(_parse_kinds(["exam", "homework"]),
                         frozenset({TaskKind.EXAM, TaskKind.HOMEWORK}))

    def test_invalid(self) -> None:
        with self.assertRaises(ConsoleError):
            _parse_kinds(["nope"])


class TestPlatformScoping(ServiceTestBase):
    """`?platform=` 的过滤语义。"""

    def _seed_runs(self) -> None:
        from kedaibiao.bank.store import ProgressStore
        from kedaibiao.core.models import RunRecord, RunStatus

        store = ProgressStore(self.root / "api.db")
        for platform, status in ((GOOD, RunStatus.SUCCEEDED), (GOOD, RunStatus.FAILED),
                                 (NOSUBMIT, RunStatus.SUCCEEDED)):
            run_id = store.start_run(
                RunRecord(platform=platform, assignment_id=f"{platform}-x")
            )
            store.finish_run(run_id, status)
        store.close()

    def test_overview_scoped(self) -> None:
        self._seed_runs()
        allp = self.service.overview()
        scoped = self.service.overview(GOOD)
        self.assertIsNone(allp["platform"])
        self.assertEqual(scoped["platform"], GOOD)
        self.assertEqual(allp["runs"]["total"], 3)
        self.assertEqual(scoped["runs"]["total"], 2)
        self.assertEqual(scoped["runs"]["failed"], 1)

    def test_runs_scoped(self) -> None:
        self._seed_runs()
        rows = self.service.runs(platform=GOOD)["runs"]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["platform"] == GOOD for r in rows))
        self.assertEqual(len(self.service.runs()["runs"]), 3)

    def test_bank_scoped(self) -> None:
        from kedaibiao.bank.store import QuestionBank

        bank = QuestionBank(self.root / "api.db")
        q = Question(stem="题", options=["甲"], remote_id="q1")
        bank.upsert(q, Answer(question=q, choices=[0], source=AnswerSource.BANK_HIT),
                    platform=GOOD)
        bank.close()

        self.assertEqual(self.service.bank(GOOD)["total"], 1)
        self.assertEqual(self.service.bank(NOSUBMIT)["total"], 0)
        self.assertEqual(self.service.bank()["total"], 1)

    def test_unknown_platform_is_404_not_empty(self) -> None:
        for call in (
            lambda: self.service.overview("ghost"),
            lambda: self.service.runs(platform="ghost"),
            lambda: self.service.bank("ghost"),
            lambda: self.service.jobs("ghost"),
        ):
            with self.subTest(call=call):
                with self.assertRaises(ConsoleError) as cm:
                    call()
                self.assertEqual(cm.exception.kind, "unknown_platform")
                self.assertEqual(cm.exception.status, 404)

    def test_blank_platform_means_all(self) -> None:
        self.assertIsNone(self.service.overview("")["platform"])
        self.assertIsNone(self.service.overview("   ")["platform"])

    def test_jobs_scoped(self) -> None:
        self.seed_bank()
        with mock.patch.dict(os.environ, _creds(GOOD), clear=True):
            self.service.start_run(GOOD)
            self.wait()
        self.assertEqual(len(self.service.jobs(GOOD)["jobs"]), 1)
        self.assertEqual(len(self.service.jobs(NOSUBMIT)["jobs"]), 0)


class TestStatistics(ServiceTestBase):
    def test_empty_state_lists_all_registered_platforms(self) -> None:
        data = self.service.statistics()
        names = {r["platform"] for r in data["platforms"]}
        self.assertIn(GOOD, names)
        self.assertIn(NOSUBMIT, names, "没有数据的平台也要出现，否则对比表缺行")
        self.assertEqual(data["platforms"][0]["questions"], 0)
        self.assertIsNone(data["platforms"][0]["accuracy"])

    def test_merges_runs_and_questions(self) -> None:
        from kedaibiao.bank.store import ProgressStore, QuestionBank
        from kedaibiao.core.models import RunRecord, RunStatus

        bank = QuestionBank(self.root / "api.db")
        q = Question(stem="题", options=["甲"], remote_id="q1")
        bank.upsert(q, Answer(question=q, choices=[0], source=AnswerSource.BANK_HIT),
                    correct=True, platform=GOOD)
        bank.close()

        store = ProgressStore(self.root / "api.db")
        run_id = store.start_run(RunRecord(platform=GOOD, assignment_id="a"))
        store.finish_run(run_id, RunStatus.SUCCEEDED)
        store.record_submission(GOOD, SubmissionResult(assignment_id="a", ok=True))
        store.close()

        rows = {r["platform"]: r for r in self.service.statistics()["platforms"]}
        self.assertEqual(rows[GOOD]["succeeded"], 1)
        self.assertEqual(rows[GOOD]["questions"], 1)
        self.assertEqual(rows[GOOD]["accuracy"], 1.0)
        self.assertEqual(rows[GOOD]["submissions"], 1)

    def test_statistics_and_overview_sync_runs_jobs_and_submission_only_platforms(self) -> None:
        from kedaibiao.bank.store import ProgressStore
        from kedaibiao.core.models import RunRecord, RunStatus

        store = ProgressStore(self.root / "api.db")
        # 平台 GOOD 只有 1 条 skipped run，没有 submission
        r1 = store.start_run(RunRecord(platform=GOOD, assignment_id="a1"), owner_id=1)
        store.finish_run(r1, RunStatus.SKIPPED)
        # 平台 NOSUBMIT 没有 run，但有 2 条 submission（1 成功 1 失败）
        store.record_submission(NOSUBMIT, SubmissionResult(assignment_id="s1", ok=True), owner_id=1)
        store.record_submission(NOSUBMIT, SubmissionResult(assignment_id="s2", ok=False), owner_id=1)
        store.close()

        # jobs 表写入 2 条控制台后台任务（done 与 succeeded 均应归为 succeeded）
        # 以及 1 条 pipeline.run（已在 runs 表计数，不应双重计数）
        jstore = self.service.job_supervisor.store
        for jid, plat, jtype, final_status in (
            ("job-u1", GOOD, "unipus.auto_complete_all", "done"),
            ("job-i1", NOSUBMIT, "itest.auto", "succeeded"),
            ("job-p1", GOOD, "pipeline.run", "succeeded"),
        ):
            jstore.create_job(
                job_id=jid,
                module_id=plat,
                job_type=jtype,
                module_generation=1,
                module_version="v1",
                platform=plat,
                owner_id=1,
                account_id=None,
                slot_key=f"slot-{jid}",
                title=jid,
                entrypoint="dummy:fn",
                meta={},
            )
            jstore.finish_job(jid, status=final_status)

        ov = self.service.overview()
        st = self.service.statistics()
        act = ov["activity"]
        summary = st["summary"]

        # 工作台概览 activity 与跨平台统计 summary 必须完全一致
        for key in ("total", "succeeded", "failed", "skipped", "cancelled", "running", "submissions", "submit_ok"):
            self.assertEqual(act[key], summary[key], f"overview vs statistics 不一致: {key}")

        # 1 条 run (skipped) + 2 条非 pipeline job (done + succeeded) = 3
        self.assertEqual(act["total"], 3)
        self.assertEqual(act["succeeded"], 2)
        self.assertEqual(act["skipped"], 1)
        self.assertEqual(act["failed"], 0)
        self.assertEqual(act["submissions"], 2)
        self.assertEqual(act["submit_ok"], 1)
        self.assertEqual(
            act["succeeded"] + act["failed"] + act["skipped"] + act["cancelled"] + act["running"],
            act["total"],
        )

        rows = {r["platform"]: r for r in st["platforms"]}
        # 无跑批记录的平台也必须完整保留提交数与后台任务数
        self.assertEqual(rows[NOSUBMIT]["submissions"], 2)
        self.assertEqual(rows[NOSUBMIT]["submit_ok"], 1)
        self.assertEqual(rows[NOSUBMIT]["jobs_total"], 1)
        self.assertEqual(rows[NOSUBMIT]["succeeded"], 1)
        self.assertEqual(rows[GOOD]["runs_total"], 1)
        self.assertEqual(rows[GOOD]["jobs_total"], 1)
        self.assertEqual(rows[GOOD]["total"], 2)

        # 超管按 owner_id 筛选 jobs 必须与其他统计接口一致
        from kedaibiao.api.service import Viewer
        super_viewer = Viewer(user_id=1, is_superadmin=True, username="admin")
        self.assertEqual(len(self.service.jobs(owner_id=1, viewer=super_viewer)["jobs"]), 3)
        self.assertEqual(len(self.service.jobs(owner_id=999, viewer=super_viewer)["jobs"]), 0)


class TestSettingsView(ServiceTestBase):
    def test_shape_and_no_secrets(self) -> None:
        with mock.patch.dict(
            os.environ,
            {f"KEDAIBIAO_{GOOD.upper()}_USER": "stu",
             f"KEDAIBIAO_{GOOD.upper()}_PASS": "topsecret"},
            clear=True,
        ):
            data = self.service.settings_view()

        for key in ("dry_run", "max_concurrency", "db_path", "dotenv_present",
                    "env_keys_seen", "optional_deps", "platforms"):
            self.assertIn(key, data)

        blob = repr(data)
        self.assertNotIn("topsecret", blob, "设置页绝不能带出凭据值")
        self.assertNotIn("stu", blob, "用户名也不该带出")

    def test_env_keys_seen_lists_names_only(self) -> None:
        with mock.patch.dict(
            os.environ, {f"KEDAIBIAO_{GOOD.upper()}_PASS": "secret"}, clear=True
        ):
            keys = self.service.settings_view()["env_keys_seen"]
        self.assertIn(f"KEDAIBIAO_{GOOD.upper()}_PASS", keys)

    def test_credentials_hint_shows_expected_keys(self) -> None:
        rows = {p["name"]: p for p in self.service.settings_view()["platforms"]}
        self.assertIn(f"KEDAIBIAO_{GOOD.upper()}_USER", rows[GOOD]["credentials_hint"])

    def test_dotenv_present_flag(self) -> None:
        self.assertFalse(self.service.settings_view()["dotenv_present"])
        (self.root / ".env").write_text("X=1\n", encoding="utf-8")
        service = ConsoleService(root=self.root)
        self.assertTrue(service.settings_view()["dotenv_present"])


class TestActions(ServiceTestBase):
    def setUp(self) -> None:
        super().setUp()
        from kedaibiao.api.actions import ActionParam, ActionSpec, message, register

        async def _ping(adapter: Any, params: dict) -> dict:
            return message(platform=GOOD, action="ping", label="测试动作",
                           message=f"pong:{params.get('who', '')}")

        register(
            ActionSpec(platform=GOOD, name="ping", label="测试动作",
                       params=(ActionParam("who", "对象", required=True),)),
            _ping,
        )

    def test_list_actions(self) -> None:
        data = self.service.actions(GOOD)
        self.assertEqual(data["platform"], GOOD)
        names = [a["name"] for a in data["actions"]]
        self.assertIn("ping", names)
        ping = next(a for a in data["actions"] if a["name"] == "ping")
        self.assertTrue(ping["params"][0]["required"])

    def test_every_platform_gets_generic_actions(self) -> None:
        """课程/作业是框架契约里就有的能力，所有平台都该有。"""
        for name in (GOOD, NOSUBMIT):
            names = {a["name"] for a in self.service.actions(name)["actions"]}
            self.assertLessEqual({"courses", "assignments"}, names, name)

    def test_courses_action_returns_table(self) -> None:
        with mock.patch.dict(os.environ, _creds(GOOD), clear=True):
            out = self.service.run_action(GOOD, "courses", {})
        self.assertEqual(out["kind"], "table")
        self.assertEqual(out["rows"][0]["name"], "课程")
        self.assertEqual(out["platform"], GOOD)

    def test_assignments_action_returns_table(self) -> None:
        with mock.patch.dict(os.environ, _creds(GOOD), clear=True):
            out = self.service.run_action(GOOD, "assignments", {})
        self.assertEqual(out["kind"], "table")
        self.assertEqual(out["rows"][0]["id"], "a1")
        # 默认不回读完成度：显示「—」，不能把「没核对」写成「未完成」
        self.assertEqual(out["rows"][0]["state"], "—")

    def test_assignments_with_state_reads_completion(self) -> None:
        with mock.patch.dict(os.environ, _creds(GOOD), clear=True):
            out = self.service.run_action(GOOD, "assignments", {"with_state": 1})
        self.assertEqual(out["rows"][0]["state"], "已完成")

    def test_assignment_state_uses_deadline_when_platform_status_is_numeric(self) -> None:
        """平台只给数字 status 时，用截止时间判「已过期」比猜数字含义可靠。"""
        from datetime import datetime, timedelta
        from types import SimpleNamespace

        from kedaibiao.api.actions import _assignment_state

        past = SimpleNamespace(
            finished=False, raw={"status": 4}, deadline=datetime.now() - timedelta(days=1)
        )
        future = SimpleNamespace(
            finished=False, raw={"status": 3}, deadline=datetime.now() + timedelta(days=1)
        )
        done = SimpleNamespace(finished=True, raw={}, deadline=None)
        unknown = SimpleNamespace(finished=False, raw={}, deadline=None)

        self.assertEqual(_assignment_state(past, with_state=False), "已过期")
        self.assertEqual(_assignment_state(future, with_state=False), "未完成")
        self.assertEqual(_assignment_state(done, with_state=False), "已完成")
        self.assertEqual(_assignment_state(unknown, with_state=False), "—")
        # 学习通那种语义化状态优先于截止时间推断
        self.assertEqual(
            _assignment_state(
                SimpleNamespace(finished=False, raw={"status": "todo"},
                                deadline=datetime.now() - timedelta(days=1)),
                with_state=False,
            ),
            "未完成",
        )

    def test_assignments_courses_only_phase_lists_courses(self) -> None:
        """两阶段读取的第一阶段：只读课程清单（给前端算进度分母）。"""
        with mock.patch.dict(os.environ, _creds(GOOD), clear=True):
            out = self.service.run_action(GOOD, "assignments", {"courses_only": 1})
        self.assertEqual(out["kind"], "table")
        self.assertEqual(out["rows"][0]["id"], "c1", "只回课程号，不回作业")
        self.assertIn("课程清单", out["title"])
        self.assertEqual(out["meta"]["phase"], "courses_only")
        self.assertEqual(out["meta"]["courses"], 1)

    def test_assignments_full_payload_carries_course_count(self) -> None:
        """第二阶段每门读一次；meta.courses 让前端显示「已读 X/N 门」。"""
        with mock.patch.dict(os.environ, _creds(GOOD), clear=True):
            out = self.service.run_action(GOOD, "assignments", {"course": "c1"})
        self.assertEqual(out["meta"]["courses"], 1)
        self.assertEqual(out["meta"]["failures"], 0)

    def test_assignments_unknown_course_is_bad_request(self) -> None:
        with mock.patch.dict(os.environ, _creds(GOOD), clear=True):
            with self.assertRaises(ConsoleError) as cm:
                self.service.run_action(GOOD, "assignments", {"course": "nope"})
        self.assertEqual(cm.exception.kind, "bad_request")
        self.assertIn("nope", str(cm.exception))

    def test_unsupported_capability_is_bad_request_not_502(self) -> None:
        """平台不支持某项读能力 -> 400（用户选错了），不是 502（平台故障）。"""
        with mock.patch.dict(os.environ, _creds(NOCAPS), clear=True):
            with self.assertRaises(ConsoleError) as cm:
                self.service.run_action(NOCAPS, "courses", {})
        self.assertEqual(cm.exception.kind, "bad_request")
        self.assertEqual(cm.exception.status, 400)

    def test_actions_unknown_platform(self) -> None:
        with self.assertRaises(ConsoleError) as cm:
            self.service.actions("ghost")
        self.assertEqual(cm.exception.kind, "unknown_platform")

    def test_unknown_action(self) -> None:
        with self.assertRaises(ConsoleError) as cm:
            self.service.run_action(GOOD, "nope", {})
        self.assertEqual(cm.exception.kind, "unknown_action")
        self.assertEqual(cm.exception.status, 404)

    def test_missing_required_param(self) -> None:
        with self.assertRaises(ConsoleError) as cm:
            self.service.run_action(GOOD, "ping", {})
        self.assertEqual(cm.exception.kind, "bad_request")
        self.assertIn("对象", str(cm.exception))

    def test_missing_credentials(self) -> None:
        self.unbind_all(GOOD)
        with self.assertRaises(ConsoleError) as cm:
            self.service.run_action(GOOD, "ping", {"who": "x"})
        self.assertEqual(cm.exception.kind, "no_credentials")

    def test_success(self) -> None:
        with mock.patch.dict(os.environ, _creds(GOOD), clear=True):
            out = self.service.run_action(GOOD, "ping", {"who": "world"})
        self.assertEqual(out["kind"], "message")
        self.assertEqual(out["message"], "pong:world")

    def test_platform_exception_becomes_platform_error(self) -> None:
        from kedaibiao.api.actions import ActionSpec, register

        async def _boom(adapter: Any, params: dict) -> dict:
            raise RuntimeError("平台炸了")

        register(ActionSpec(platform=GOOD, name="boom", label="炸"), _boom)
        with mock.patch.dict(os.environ, _creds(GOOD), clear=True):
            with self.assertRaises(ConsoleError) as cm:
                self.service.run_action(GOOD, "boom", {})
        self.assertEqual(cm.exception.kind, "platform_error")
        self.assertEqual(cm.exception.status, 502)
        self.assertIn("平台炸了", str(cm.exception))


class TestAssignmentDetailAndSubmit(ServiceTestBase):
    """单个作业：详情（双击）与提交（目前所有平台都未实现，必须明确拒绝）。"""

    def test_detail_returns_envelope(self) -> None:
        out = self.service.assignment_detail(GOOD, "a1")
        self.assertEqual(out["kind"], "detail")
        self.assertEqual(out["action"], "detail")
        labels = [f["label"] for f in out["fields"]]
        self.assertIn("任务号", labels)
        self.assertIn("题目数", labels)

    def test_detail_unknown_assignment(self) -> None:
        with self.assertRaises(ConsoleError) as cm:
            self.service.assignment_detail(GOOD, "nope")
        self.assertEqual(cm.exception.kind, "bad_request")
        self.assertIn("找不到", str(cm.exception))

    def test_detail_requires_id(self) -> None:
        with self.assertRaises(ConsoleError) as cm:
            self.service.assignment_detail(GOOD, "  ")
        self.assertEqual(cm.exception.kind, "bad_request")

    def test_submit_refused_when_platform_lacks_capability(self) -> None:
        """pigai / unipus 都是 submit=False —— 必须 501 明确拒绝，不能假装成功。"""
        with self.assertRaises(ConsoleError) as cm:
            self.service.submit_assignment(NOSUBMIT, "a1")
        self.assertEqual(cm.exception.kind, "not_supported")
        self.assertEqual(cm.exception.status, 501)
        self.assertIn("尚未实现提交", str(cm.exception))


class SubmitCapableAdapter(FakeAdapter):
    """假想一个「已实现提交」的平台，用来验证提交链路的接线是否正确。"""

    name = "apisubmit"
    display_name = "能提交的假平台"

    def __init__(self, ctx=None, **kw) -> None:
        super().__init__(ctx, **kw)
        self.submitted: list[tuple] = []

    async def submit(self, assignment, answers):
        self.submitted.append((assignment.remote_id, list(answers)))
        return SubmissionResult(assignment_id=assignment.remote_id, ok=True,
                                score=88.0, message="交卷成功")


class TestSubmitPipeline(unittest.IsolatedAsyncioTestCase):
    """提交链路的接线测试：用「能提交的假平台」跑通，证明平台一实现就能用。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        (self.root / "config" / "local.toml").write_text(
            "[kedaibiao]\n"
            f'db_url = "sqlite:///{self.root}/x.db"\n'
            f'session_dir = "{self.root}/s"\n'
            'min_confidence = 0.5\n',
            encoding="utf-8",
        )
        adapters.register(SubmitCapableAdapter.name, SubmitCapableAdapter, override=True)
        self.addCleanup(adapters.unregister, SubmitCapableAdapter.name)

        from kedaibiao.security.accounts import AccountStore

        store = AccountStore(self.root / "x.db")
        self.account = store.add(0, SubmitCapableAdapter.name, username="stu")
        store.close()

        # 题库里预置答案，让作答链有货
        from kedaibiao.bank.store import QuestionBank
        bank = QuestionBank(self.root / "x.db")
        q = Question(stem="已知题", options=["甲", "乙"], remote_id="q1")
        bank.upsert(q, Answer(question=q, choices=[0],
                              source=AnswerSource.BANK_HIT, confidence=1.0))
        bank.close()
        self.service = ConsoleService(root=self.root)

    def test_dry_run_does_not_submit(self) -> None:
        out = self.service.submit_assignment(SubmitCapableAdapter.name, "a1")
        self.assertFalse(out["submitted"])
        self.assertTrue(out["dry_run"])
        self.assertEqual(out["answered"], 1)
        self.assertIn("干跑", out["note"])

    def test_dry_run_attaches_display_envelope(self) -> None:
        """控制台的提交抽屉按展示信封渲染：干跑结果必须带 kind=detail + 逐题表。

        回归：抽屉曾显示「这个动作没有返回结构化内容」—— 后端只回了
        ``answers`` 机器字段，前端 renderEnvelope 认不出。
        """
        out = self.service.submit_assignment(SubmitCapableAdapter.name, "a1")
        self.assertEqual(out["kind"], "detail")
        self.assertEqual(out["label"], "干跑")
        # 机器字段原样保留：CLI / 流水线 / 老控制台仍在消费
        self.assertFalse(out["submitted"])
        self.assertTrue(out["dry_run"])
        self.assertEqual(out["answered"], 1)
        labels = [field["label"] for field in out["fields"]]
        self.assertIn("题目数", labels)
        self.assertIn("已答", labels)
        self.assertIn("最低置信度", labels)
        table = next(section for section in out["sections"] if section["kind"] == "table")
        self.assertEqual(len(table["rows"]), 1)
        row = table["rows"][0]
        self.assertEqual(row["stem"], "已知题")
        self.assertEqual(row["answer"], "A. 甲")   # 不显示裸下标 0
        self.assertEqual(row["confidence"], "1.000")
        self.assertEqual(row["mark"], "—")

    def test_confirm_submits(self) -> None:
        out = self.service.submit_assignment(
            SubmitCapableAdapter.name, "a1", confirm=True
        )
        self.assertTrue(out["submitted"])
        self.assertTrue(out["ok"])
        self.assertEqual(out["score"], 88.0)

    def test_dry_run_plan_is_editable_with_options(self) -> None:
        """干跑计划要带上题型/选项，控制台才能让人逐题改答案。"""
        out = self.service.submit_assignment(SubmitCapableAdapter.name, "a1")
        self.assertTrue(out["editable"])
        answer = out["answers"][0]
        self.assertEqual(answer["index"], 1)
        self.assertEqual(answer["options"], ["甲", "乙"])
        self.assertIn("type", answer)
        # 人读的答案（字母 + 选项原文），机器字段 choices 仍是下标
        self.assertEqual(answer["choices"], [0])
        self.assertEqual(answer["answer_text"], "A. 甲")

    def test_confirm_applies_manual_override(self) -> None:
        """人工改过的答案要真的提交上去，并标记为 manual / 置信度 1.0。"""
        out = self.service.submit_assignment(
            SubmitCapableAdapter.name,
            "a1",
            confirm=True,
            overrides=[{"index": 1, "choices": [1], "text": ""}],
        )
        self.assertTrue(out["submitted"])
        answer = out["answers"][0]
        self.assertEqual(answer["choices"], [1])
        self.assertEqual(answer["source"], "manual")
        self.assertEqual(answer["confidence"], 1.0)
        self.assertFalse(answer["needs_human"])

    def test_override_index_out_of_range_rejected(self) -> None:
        with self.assertRaises(ConsoleError) as cm:
            self.service.submit_assignment(
                SubmitCapableAdapter.name, "a1", confirm=True,
                overrides=[{"index": 2, "choices": [0]}],
            )
        self.assertEqual(cm.exception.status, 400)
        self.assertEqual(cm.exception.kind, "bad_request")
        self.assertIn("超出范围", str(cm.exception))

    def test_override_bad_shape_rejected(self) -> None:
        with self.assertRaises(ConsoleError) as cm:
            self.service.submit_assignment(
                SubmitCapableAdapter.name, "a1", confirm=True,
                overrides=[{"index": "一"}],
            )
        self.assertEqual(cm.exception.status, 400)

    def test_override_choice_out_of_range_rejected(self) -> None:
        with self.assertRaises(ConsoleError) as cm:
            self.service.submit_assignment(
                SubmitCapableAdapter.name, "a1", confirm=True,
                overrides=[{"index": 1, "choices": [5]}],
            )
        self.assertEqual(cm.exception.status, 400)
        self.assertIn("选项下标", str(cm.exception))

    def test_low_confidence_blocks_confirm(self) -> None:
        """置信度不够时，即使 confirm=true 也拒绝提交。"""
        from kedaibiao.bank.store import QuestionBank

        bank = QuestionBank(self.root / "x.db")
        for row in bank.fetchall("SELECT owner_id, fingerprint FROM questions"):
            bank.execute("DELETE FROM questions WHERE fingerprint=?",
                         (row["fingerprint"],))
        bank.close()
        out = self.service.submit_assignment(
            SubmitCapableAdapter.name, "a1", confirm=True
        ) if False else None  # noqa: F841 - 下面用异常断言
        with self.assertRaises(ConsoleError) as cm:
            self.service.submit_assignment(
                SubmitCapableAdapter.name, "a1", confirm=True
            )
        self.assertEqual(cm.exception.status, 400)


class TestAnswerDisplay(unittest.TestCase):
    """选择题答案给人看时不能是裸下标（``0``）—— 统一翻成「A. 选项原文」。"""

    def test_answer_letters(self) -> None:
        from kedaibiao.api.service import answer_letters

        self.assertEqual(answer_letters([0], ["甲", "乙"]), "A. 甲")
        self.assertEqual(answer_letters([1, 0], ["甲", "乙"]), "B. 乙 / A. 甲")
        self.assertEqual(answer_letters([1], None), "B")
        self.assertEqual(answer_letters([], ["甲"]), "")
        self.assertEqual(answer_letters([2], ["甲", "乙"]), "C")  # 下标越界只给字母
        self.assertEqual(answer_letters([True], ["甲"]), "True")  # 布尔不是下标


class LowConfidenceAdapter(FakeAdapter):
    """题不在题库里：只剩规则兜底（置信度 0.35，低于阈值 0.5）。"""

    name = "apilowconf"
    display_name = "低置信度假平台"
    capabilities = Capabilities(submit=True)

    async def fetch_questions(self, assignment: Assignment) -> list[Question]:
        return [Question(stem="题库里没有的题", type=QuestionType.SINGLE,
                         options=["甲", "乙"], remote_id="q9")]

    async def submit(self, assignment: Assignment, answers: list[Answer]) -> SubmissionResult:
        return SubmissionResult(assignment_id=assignment.remote_id, ok=False,
                                message="已保存草稿，未交卷")


class TestSubmitReviewFlow(unittest.TestCase):
    """控制台复核链路：低置信度答案要留下来给人看，不能被 ChainAnswerer 丢掉。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        (self.root / "config" / "local.toml").write_text(
            "[kedaibiao]\n"
            f'db_url = "sqlite:///{self.root}/x.db"\n'
            f'session_dir = "{self.root}/s"\n'
            'min_confidence = 0.5\n',
            encoding="utf-8",
        )
        adapters.register(LowConfidenceAdapter.name, LowConfidenceAdapter, override=True)
        self.addCleanup(adapters.unregister, LowConfidenceAdapter.name)
        from kedaibiao.security.accounts import AccountStore

        store = AccountStore(self.root / "x.db")
        store.add(0, LowConfidenceAdapter.name, username="stu")
        store.close()
        self.service = ConsoleService(root=self.root)

    def test_dry_run_keeps_low_confidence_candidate(self) -> None:
        """回归：低于阈值的候选曾整条被丢，界面显示「置信度 0.00 · 来源 unknown」。"""
        out = self.service.submit_assignment(LowConfidenceAdapter.name, "a1")
        answer = out["answers"][0]
        self.assertEqual(out["answered"], 1)
        self.assertGreater(answer["confidence"], 0.0)
        self.assertNotEqual(answer["source"], "unknown")
        self.assertTrue(answer["needs_human"], "低置信度必须标需人工")
        self.assertEqual(answer["choices"], [0], "规则兜底的选择要保留下来")

    def test_unconfirmed_low_confidence_is_blocked(self) -> None:
        with self.assertRaises(ConsoleError) as cm:
            self.service.submit_assignment(
                LowConfidenceAdapter.name, "a1", confirm=True
            )
        self.assertEqual(cm.exception.status, 400)
        self.assertIn("需人工确认", str(cm.exception))

    def test_confirming_the_question_unblocks_submit(self) -> None:
        """勾了「我确认」的题按人工答案提交，越过阈值门槛。"""
        out = self.service.submit_assignment(
            LowConfidenceAdapter.name, "a1", confirm=True,
            overrides=[{"index": 1, "choices": [0], "text": ""}],
        )
        self.assertEqual(out["answers"][0]["source"], "manual")
        # 平台只存了草稿：信封必须说清「没有交卷」
        self.assertEqual(out["kind"], "detail")
        self.assertEqual(out["label"], "未交卷")
        fields = {f["label"]: f["value"] for f in out["fields"]}
        self.assertEqual(fields["已交卷"], "否")
        self.assertEqual(fields["平台受理"], "否")


class PlanCacheAdapter(FakeAdapter):
    """用来验证「确认时复用复核过的那份计划」。

    题库里预置 `choice 0`，而规则兜底会挑最长选项（`choice 1`）——
    于是「提交时到底重算了没有」可以被答案区分出来。
    """

    name = "apiplancache"
    display_name = "计划缓存假平台"
    capabilities = Capabilities(submit=True)
    stem = "计划缓存题"
    submitted: list[list[Answer]] = []

    async def fetch_questions(self, assignment: Assignment) -> list[Question]:
        return [
            Question(
                stem=type(self).stem,
                type=QuestionType.SINGLE,
                options=["短", "明显更长的选项"],
                remote_id="q1",
            )
        ]

    async def submit(self, assignment: Assignment, answers: list[Answer]) -> SubmissionResult:
        type(self).submitted.append(list(answers))
        return SubmissionResult(assignment_id=assignment.remote_id, ok=True, score=100.0)


class TestReviewedPlanReuse(unittest.TestCase):
    """干跑与真提交之间不重新生成答案：人确认过的东西必须原样提交。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        (self.root / "config" / "local.toml").write_text(
            "[kedaibiao]\n"
            f'db_url = "sqlite:///{self.root}/x.db"\n'
            f'session_dir = "{self.root}/s"\n'
            'min_confidence = 0.5\n',
            encoding="utf-8",
        )
        adapters.register(PlanCacheAdapter.name, PlanCacheAdapter, override=True)
        self.addCleanup(adapters.unregister, PlanCacheAdapter.name)
        PlanCacheAdapter.submitted.clear()
        PlanCacheAdapter.stem = "计划缓存题"

        from kedaibiao.security.accounts import AccountStore

        store = AccountStore(self.root / "x.db")
        store.add(0, PlanCacheAdapter.name, username="stu")
        store.close()

        from kedaibiao.bank.store import QuestionBank

        bank = QuestionBank(self.root / "x.db")
        question = Question(
            stem=PlanCacheAdapter.stem, options=["短", "明显更长的选项"], remote_id="q1"
        )
        bank.upsert(
            question,
            Answer(question=question, choices=[0], source=AnswerSource.BANK_HIT,
                   confidence=1.0),
        )
        bank.close()
        self.service = ConsoleService(root=self.root)

    def _drop_bank(self) -> None:
        from kedaibiao.bank.store import QuestionBank

        bank = QuestionBank(self.root / "x.db")
        for row in bank.fetchall("SELECT fingerprint FROM questions"):
            bank.execute("DELETE FROM questions WHERE fingerprint=?", (row["fingerprint"],))
        bank.close()

    def test_confirm_reuses_reviewed_answers(self) -> None:
        plan = self.service.submit_assignment(PlanCacheAdapter.name, "a1")
        self.assertEqual(plan["answers"][0]["choices"], [0])  # 题库命中
        self._drop_bank()   # 若提交时重算，规则兜底会改选「最长选项」= choice 1
        result = self.service.submit_assignment(PlanCacheAdapter.name, "a1", confirm=True)
        self.assertTrue(result["submitted"])
        self.assertEqual(len(PlanCacheAdapter.submitted), 1)
        answer = PlanCacheAdapter.submitted[0][0]
        self.assertEqual(answer.choices, [0], "提交的必须是复核时看到的那份答案")
        self.assertEqual(answer.source, AnswerSource.BANK_HIT)

    def test_cache_is_dropped_when_questions_change(self) -> None:
        self.service.submit_assignment(PlanCacheAdapter.name, "a1")
        PlanCacheAdapter.stem = "换了一道题"   # 题干变了 → 计划不该被复用
        with self.assertRaises(ConsoleError) as cm:
            self.service.submit_assignment(PlanCacheAdapter.name, "a1", confirm=True)
        self.assertEqual(cm.exception.status, 400, "题库已删，重算后规则兜底 0.35 低于阈值")
        self.assertEqual(PlanCacheAdapter.submitted, [])

    def test_expired_plan_is_not_used(self) -> None:
        from kedaibiao.api import service as service_mod

        self.service.submit_assignment(PlanCacheAdapter.name, "a1")
        self._drop_bank()
        with mock.patch.object(service_mod, "SUBMIT_PLAN_TTL_SECONDS", 0):
            with self.assertRaises(ConsoleError):
                self.service.submit_assignment(PlanCacheAdapter.name, "a1", confirm=True)
        self.assertEqual(PlanCacheAdapter.submitted, [])


class TestParamValidation(unittest.TestCase):
    def _spec(self):
        from kedaibiao.api.actions import ActionParam, ActionSpec

        return ActionSpec(
            platform="x", name="a", label="A",
            params=(
                ActionParam("rid", "编号", required=True),
                ActionParam("n", "数量", type="int"),
            ),
        )

    def test_int_coercion(self) -> None:
        out = ConsoleService._validate_params(self._spec(), {"rid": "1", "n": "7"})
        self.assertEqual(out, {"rid": "1", "n": 7})

    def test_bad_int(self) -> None:
        with self.assertRaises(ConsoleError):
            ConsoleService._validate_params(self._spec(), {"rid": "1", "n": "abc"})

    def test_optional_param_skipped_when_blank(self) -> None:
        out = ConsoleService._validate_params(self._spec(), {"rid": "1", "n": "  "})
        self.assertEqual(out, {"rid": "1"})

    def test_required_whitespace_rejected(self) -> None:
        with self.assertRaises(ConsoleError):
            ConsoleService._validate_params(self._spec(), {"rid": "   "})

    def test_non_dict_rejected(self) -> None:
        with self.assertRaises(ConsoleError):
            ConsoleService._validate_params(self._spec(), ["nope"])  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# 品课：计划 → 人工复核 → 提交
# --------------------------------------------------------------------------

PINCO = "pinco"


class FakePincoAdapter(PlatformAdapter):
    """假的品课适配器：只实现这条链路要用的 plan / confirm_plan / submit。

    刻意**照抄真适配器的守卫流程**（没有复核计划就拒、内容哈希对不上就拒、
    报文结构未确认就拒）。这样「服务层还原出来的答案对不对」不是靠测试自己
    说了算 —— 哈希一致才可能走到下一步。

    ``plan_calls`` 让每次 plan 的 ``created_at`` 都不同，用来证明服务层比对的
    是**内容哈希**而不是计划自身的盖章哈希（后者含时间戳）。
    """

    name = PINCO
    display_name = "假品课"
    capabilities = Capabilities(submit=True)
    #: 提交报文结构是否已确认 —— 真适配器默认 False，这里也一样
    submit_payload_confirmed = False
    #: 每次 plan 递增：既驱动 created_at，也用来模拟「复核之后内容变了」
    plan_calls = 0
    drift = False
    needs_human_item = False

    def __init__(self, ctx=None, **kw) -> None:
        super().__init__(ctx, **kw)
        self.reviewed = None
        self.submitted: list[tuple[str, list[Any]]] = []

    async def login(self, credentials: Credentials) -> bool:
        return True

    async def is_logged_in(self) -> bool:
        return True

    async def plan(self, *, max_assignments: int = 0, kinds: Any = frozenset()):
        from kedaibiao.platforms.pinco.models import PlanState
        from kedaibiao.platforms.pinco.plan import (
            PincoAssignmentPlan,
            PincoPlan,
            PincoQuestionPlan,
        )

        type(self).plan_calls += 1
        choices = [1] if (type(self).drift and type(self).plan_calls > 1) else [0]
        state = PlanState.NEEDS_HUMAN if type(self).needs_human_item else PlanState.PLANNED
        question = PincoQuestionPlan(
            index=0,
            stem="已知题",
            type=QuestionType.SINGLE,
            options=["甲", "乙"],
            remote_id="q1",
            choices=[] if state is PlanState.NEEDS_HUMAN else choices,
            source=AnswerSource.BANK_HIT if state is PlanState.PLANNED else AnswerSource.UNKNOWN,
            confidence=1.0 if state is PlanState.PLANNED else 0.0,
            needs_human=state is PlanState.NEEDS_HUMAN,
            reason="题库与规则都没答出来" if state is PlanState.NEEDS_HUMAN else "",
        )
        item = PincoAssignmentPlan(
            platform=PINCO,
            assignment_id="a1",
            title="作业",
            course_name="课程",
            kind=TaskKind.HOMEWORK,
            state=state,
            questions=[question],
        )
        plan = PincoPlan(
            platform=PINCO,
            display_name=self.display_name,
            # 每次 plan 都晚一秒：盖章哈希会变，内容哈希不该变
            created_at=datetime(2026, 1, 1, 0, 0, type(self).plan_calls % 60),
            assignments=[item],
        )
        return plan.seal()

    def confirm_plan(self, plan):
        from kedaibiao.platforms.pinco import guard

        self.reviewed = guard.review(plan)
        return self.reviewed

    async def submit(self, assignment, answers):
        """照真适配器的顺序走守卫；任何一条不过就抛，绝不记「已提交」。"""
        from kedaibiao.platforms.pinco import guard
        from kedaibiao.platforms.pinco.errors import PincoError
        from kedaibiao.platforms.pinco.plan import submission_digest

        if self.reviewed is None:
            raise guard.SubmissionRefused(
                guard.REFUSAL_NO_REVIEWED_PLAN, "没有人工复核过的计划"
            )
        planned = guard.check_reviewed(
            self.reviewed,
            platform=self.name,
            assignment_id=assignment.remote_id,
            actual_digest=submission_digest(assignment, answers),
        )
        guard.check_questions(planned, answers, min_confidence=0.75)
        if not self.submit_payload_confirmed:
            raise PincoError(
                "提交请求体的结构尚未由真实样本确认（TODO(endpoint)），拒绝发出写请求。"
            )
        self.submitted.append((assignment.remote_id, list(answers)))
        return SubmissionResult(
            assignment_id=assignment.remote_id, ok=True, score=95.0, message="交卷成功"
        )


class _FakePincoRuntime:
    """替代 ``build_runtime``：每次 ``make_adapter`` 都给一个新的假品课适配器。

    「新实例」很重要 —— 生产里 plan 与 submit-reviewed 是两次独立请求，
    复核凭证只活在各自那个适配器里，复用同一个会把「重新 plan」这件事藏起来。
    """

    def __init__(self) -> None:
        self.adapters: list[FakePincoAdapter] = []
        self.store = None

    def make_adapter(self, platform: str) -> FakePincoAdapter:
        adapter = FakePincoAdapter()
        self.adapters.append(adapter)
        return adapter

    def close(self) -> None:
        pass


class TestPincoReviewChain(ServiceTestBase):
    """品课「计划 → 人工复核 → 提交」：全部用假适配器，不碰网络。"""

    def setUp(self) -> None:
        super().setUp()
        # 覆盖注册表里的真品课适配器（ConsoleService 建好之后再覆盖，否则会被
        # load_builtin_adapters() 又换回真的）
        adapters.register(FakePincoAdapter.name, FakePincoAdapter, override=True)
        self.addCleanup(adapters.unregister, FakePincoAdapter.name)
        self.bind_account(PINCO)
        FakePincoAdapter.plan_calls = 0
        FakePincoAdapter.drift = False
        FakePincoAdapter.needs_human_item = False
        FakePincoAdapter.submit_payload_confirmed = False
        self.runtime = _FakePincoRuntime()

    def _with_runtime(self, fn, *args, **kwargs):
        """把 build_runtime 换成假运行时，再调服务方法。"""
        from kedaibiao.api import service as service_mod

        with mock.patch.object(service_mod, "build_runtime", return_value=self.runtime):
            return fn(*args, **kwargs)

    def plan(self, **kwargs) -> dict[str, Any]:
        return self._with_runtime(self.service.pinco_plan, **kwargs)

    def submit(self, assignment_id: str, plan_digest: str, **kwargs) -> dict[str, Any]:
        # 签名是 (viewer, assignment_id, plan_digest, *, ...)：viewer 放第一位，
        # 测试里不登录（None），凭据靠账号库 owner_id=0 那条兜底。
        return self._with_runtime(
            self.service.pinco_submit_reviewed, None, assignment_id, plan_digest, **kwargs
        )

    # -- 计划信封 ---------------------------------------------------------

    def test_plan_envelope_has_rows_and_full_digest(self) -> None:
        out = self.plan()
        self.assertEqual(out["kind"], "table")
        self.assertEqual(out["platform"], PINCO)
        self.assertEqual(out["action"], "pinco-plan")
        self.assertEqual(len(out["digest"]), 32, "顶层必须是完整的内容哈希")
        self.assertIn("sealed_digest", out, "盖章哈希单独留一份供排查")
        self.assertTrue(out["rows"], "计划表格不能是空的")
        row = out["rows"][0]
        self.assertEqual(row["assignment_id"], "a1")
        self.assertEqual(row["state"], "planned")
        self.assertEqual(row["state_label"], "可提交")
        self.assertEqual(row["question_count"], 1)
        self.assertEqual(len(row["digest"]), 8, "行里放内容哈希短码")
        self.assertEqual(out["counts"]["planned"], 1)
        # 只读：一次 plan 不该有任何写动作
        self.assertEqual(self.runtime.adapters[0].submitted, [])

    def test_content_digest_ignores_generation_time(self) -> None:
        """同一份内容、不同生成时间 → 内容哈希相同，盖章哈希不同。

        这条是整条链路成立的前提：复核要花几十秒，若拿含时间戳的
        ``plan.digest`` 去比对，每次提交都会被误判成「计划已变化」。
        """
        first = self.plan()
        second = self.plan()
        self.assertEqual(first["digest"], second["digest"])
        self.assertNotEqual(first["sealed_digest"], second["sealed_digest"])

    def test_sealed_digest_is_not_accepted_for_submit(self) -> None:
        """拿盖章哈希（含时间戳）来提交必须被拒 —— 前端要带的是内容哈希。"""
        out = self.plan()
        with self.assertRaises(ConsoleError) as cm:
            self.submit("a1", out["sealed_digest"])
        self.assertEqual(cm.exception.kind, "bad_request")
        self.assertIn("计划已变化", str(cm.exception))

    # -- digest 校验 ------------------------------------------------------

    def test_stale_digest_is_rejected(self) -> None:
        self.plan()
        with self.assertRaises(ConsoleError) as cm:
            self.submit("a1", "0" * 32)
        self.assertEqual(cm.exception.kind, "bad_request")
        self.assertEqual(cm.exception.status, 400)
        self.assertIn("计划已变化，请重新生成并复核", str(cm.exception))
        # 被拒的这次绝不能发出写请求
        self.assertEqual(self.runtime.adapters[-1].submitted, [])

    def test_plan_changed_between_review_and_submit_is_rejected(self) -> None:
        """复核之后平台上答案变了 → 重新 plan 内容对不上 → 整份拒绝。"""
        out = self.plan()
        FakePincoAdapter.drift = True
        with self.assertRaises(ConsoleError) as cm:
            self.submit("a1", out["digest"])
        self.assertEqual(cm.exception.kind, "bad_request")
        self.assertIn("计划已变化", str(cm.exception))
        self.assertEqual(self.runtime.adapters[-1].submitted, [])

    def test_missing_digest_or_assignment_is_400(self) -> None:
        with self.assertRaises(ConsoleError) as cm:
            self.submit("a1", "")
        self.assertEqual(cm.exception.kind, "bad_request")
        self.assertIn("缺少计划 digest", str(cm.exception))
        with self.assertRaises(ConsoleError) as cm:
            self.submit("", "0" * 32)
        self.assertIn("缺少任务号", str(cm.exception))

    def test_assignment_not_in_plan_is_400(self) -> None:
        out = self.plan()
        with self.assertRaises(ConsoleError) as cm:
            self.submit("a2", out["digest"])
        self.assertEqual(cm.exception.kind, "bad_request")
        self.assertIn("不在复核过的计划里", str(cm.exception))

    def test_needs_human_assignment_is_400(self) -> None:
        FakePincoAdapter.needs_human_item = True
        out = self.plan()
        self.assertEqual(out["counts"]["needs_human"], 1)
        with self.assertRaises(ConsoleError) as cm:
            self.submit("a1", out["digest"])
        self.assertEqual(cm.exception.kind, "bad_request")
        self.assertIn("需要人工", str(cm.exception))

    # -- 提交闸门 ---------------------------------------------------------

    def test_disabled_gate_becomes_not_supported(self) -> None:
        """显式关闭闸门（保守模式）时，必须是清楚的中文 not_supported。

        协议本身已于 2026-10-28 确认并跑通；这道开关留着是为了保守场景
        （例如某天平台改了提交形状），关掉时仍然要给出可读原因。
        """
        FakePincoAdapter.submit_payload_confirmed = False
        self.addCleanup(setattr, FakePincoAdapter, "submit_payload_confirmed", True)
        out = self.plan()
        with self.assertRaises(ConsoleError) as cm:
            self.submit("a1", out["digest"])
        exc = cm.exception
        self.assertEqual(exc.kind, "not_supported")
        self.assertEqual(exc.status, 501)
        self.assertIn("submit_payload_confirmed", str(exc))
        self.assertEqual(self.runtime.adapters[-1].submitted, [], "闸门必须挡住写请求")

    def test_submits_when_payload_is_confirmed(self) -> None:
        """把闸门打开 → 真的走完 confirm_plan → submit。

        这条同时证明服务层还原出的「作业 + 答案」与复核过的计划内容哈希一致：
        哈希对不上会先在守卫那里被拒，根本走不到 submit。
        """
        FakePincoAdapter.submit_payload_confirmed = True
        out = self.plan()
        result = self.submit("a1", out["digest"])
        self.assertTrue(result["submitted"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["score"], 95.0)
        self.assertEqual(result["digest"], out["digest"])
        self.assertEqual(result["question_count"], 1)
        self.assertEqual(result["answered"], 1)
        self.assertEqual(result["assignment_id"], "a1")
        submitted = self.runtime.adapters[-1].submitted
        self.assertEqual(len(submitted), 1, "只交一次")
        self.assertEqual(submitted[0][0], "a1")
        self.assertEqual(submitted[0][1][0].choices, [0])

    def test_course_filter_keeps_digest_comparable(self) -> None:
        """带课程过滤时计划重新盖章，且同一过滤条件下 digest 仍然稳定。"""
        first = self.plan(course="课程")
        second = self.plan(course="课程")
        self.assertEqual(len(first["rows"]), 1)
        self.assertEqual(first["digest"], second["digest"])
        with self.assertRaises(ConsoleError) as cm:
            self.plan(course="不存在的课")
        self.assertEqual(cm.exception.kind, "bad_request")
        self.assertIn("没有匹配的课程", str(cm.exception))


if __name__ == "__main__":
    unittest.main()


class TestBatchSubmit(ServiceTestBase):
    """一键全部提交（原生提交链路平台）的后台任务。"""

    def _wait(self, job: dict[str, Any]) -> dict[str, Any]:
        self.assertTrue(
            self.service.wait_for_idle(timeout=30), "批量任务没有在 30s 内结束"
        )
        return self.service.job(job["job_id"])

    def test_dry_run_counts_and_never_submits(self) -> None:
        NativeBatchAdapter.submitted = []
        job = self.service.start_batch_submit(NATIVE, confirm=False, interval=0.5)
        self.assertEqual(job["kind"], "batch-submit")
        done = self._wait(job)
        self.assertEqual(done["status"], "done", done)
        self.assertEqual(
            done["counts"],
            {"planned": 0, "submitted": 0, "skipped": 2, "blocked": 1, "failed": 0},
        )
        self.assertEqual(NativeBatchAdapter.submitted, [], "干跑绝不能真交")
        self.assertIn("可提交 0", done["summary"])

    def test_live_submits_only_not_started(self) -> None:
        """已完成（哪怕没全对）默认跳过：平台留存首条记录，重交不改分。"""
        NativeBatchAdapter.submitted = []
        job = self.service.start_batch_submit(NATIVE, confirm=True, interval=0.5)
        done = self._wait(job)
        self.assertEqual(done["status"], "done", done)
        self.assertEqual(done["counts"]["submitted"], 0)
        self.assertEqual(done["counts"]["skipped"], 2)
        self.assertEqual(done["counts"]["blocked"], 1)
        self.assertEqual(NativeBatchAdapter.submitted, [])

    def test_skip_done_false_resubmits(self) -> None:
        """显式关掉 skip_done 才会重交已完成但没全对的组。"""
        NativeBatchAdapter.submitted = []
        job = self.service.start_batch_submit(
            NATIVE, confirm=True, interval=0.5, skip_done=False
        )
        done = self._wait(job)
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["counts"]["submitted"], 2)
        self.assertEqual(sorted(NativeBatchAdapter.submitted), ["a1", "a2"])

    def test_course_filter_mismatch_fails_softly(self) -> None:
        job = self.service.start_batch_submit(NATIVE, course="不存在的课", interval=0.5)
        done = self._wait(job)
        self.assertEqual(done["status"], "failed")
        self.assertIn("没有匹配的课程", done["error"])

    def test_limit_caps_processed_tasks(self) -> None:
        NativeBatchAdapter.submitted = []
        job = self.service.start_batch_submit(NATIVE, limit=1, interval=0.5)
        done = self._wait(job)
        self.assertEqual(done["status"], "done")
        # limit=1 → 只处理第一个任务（a1 已满分 → 跳过）
        self.assertEqual(done["counts"]["skipped"], 1)
        self.assertEqual(done["counts"]["planned"], 0)
        self.assertEqual(NativeBatchAdapter.submitted, [])

    def test_score_pct_one_but_not_all_correct_is_still_skipped(self) -> None:
        """平台 score_pct=1 不代表全对（实测语义不可靠）→ 未全对时日志要写明。"""
        NativeBatchAdapter.submitted = []
        job = self.service.start_batch_submit(NATIVE, confirm=False, interval=0.5)
        done = self._wait(job)
        texts = " ".join(line["text"] for line in done["logs"])
        self.assertIn("已完成但未全对", texts)

    def test_platform_without_native_flow_is_501(self) -> None:
        with self.assertRaises(ConsoleError) as ctx:
            self.service.start_batch_submit(GOOD)
        self.assertEqual(ctx.exception.status, 501)
        self.assertEqual(ctx.exception.kind, "not_supported")

    def test_platform_without_submit_is_501(self) -> None:
        with self.assertRaises(ConsoleError) as ctx:
            self.service.start_batch_submit(NOSUBMIT)
        self.assertEqual(ctx.exception.status, 501)

    def test_unknown_platform_is_404(self) -> None:
        with self.assertRaises(ConsoleError) as ctx:
            self.service.start_batch_submit("ghost")
        self.assertEqual(ctx.exception.status, 404)


class TestBrush(ServiceTestBase):
    """刷课（按教材组织）：只对原生链路平台开放，默认干跑。"""

    def test_unsupported_platform_is_501(self) -> None:
        with self.assertRaises(ConsoleError) as ctx:
            self.service.start_brush(GOOD, course="c1")
        self.assertEqual(ctx.exception.status, 501)

    def test_missing_course_is_400(self) -> None:
        with self.assertRaises(ConsoleError) as ctx:
            self.service.start_brush(NATIVE, course="")
        self.assertEqual(ctx.exception.status, 400)

    def test_bad_minutes_is_400(self) -> None:
        with self.assertRaises(ConsoleError) as ctx:
            self.service.start_brush(NATIVE, course="c1", minutes=9999)
        self.assertEqual(ctx.exception.status, 400)

    def test_course_tree_without_capability_is_501(self) -> None:
        """假适配器没有 native_course_tree → 501（而不是假装返回空树）。"""
        with self.assertRaises(ConsoleError) as ctx:
            self.service.course_tree(NATIVE, "no-such-course")
        self.assertEqual(ctx.exception.status, 501)
        self.assertEqual(ctx.exception.kind, "not_supported")

    def test_duration_mode_skips_tree_and_streams_live_progress_and_logs(self) -> None:
        """纯刷时长模式：不扫描教材树、初始即有标题/进度/日志、运行中实时更新进度与记账。"""
        import time
        from unittest import mock
        from kedaibiao.platforms.unipus import duration as duration_mod
        from kedaibiao.platforms.unipus import endpoints as unipus_endpoints

        tree_called = False
        mid_snapshot_seen: dict[str, Any] = {}

        class FakeSession:
            open_id = "fake-open-id"

        class FakeClient:
            session = FakeSession()

            def auth_headers(self, app):
                return {unipus_endpoints.UCONTENT_AUTH_HEADER: "fake-ucontent-token"}

        async def boom_tree(self_adapter, course, *, with_state=False):
            nonlocal tree_called
            tree_called = True
            raise AssertionError("纯刷时长模式不应调用耗时的 native_course_tree")

        def fake_pool(
            open_id, token, *, seconds, rooms=6, confirm=False,
            on_progress=None, on_snapshot=None, should_stop=None, **kwargs
        ):
            plan = duration_mod.plan_duration_pool(open_id, token, seconds=seconds, rooms=rooms)
            if on_snapshot:
                on_snapshot({
                    "rooms_total": len(plan.rooms),
                    "rooms_connected": 2,
                    "rooms_kicked": 2,
                    "rooms_failed": 0,
                    "credited_seconds": 0.0,
                    "r_set_updates": 0,
                    "elapsed": 10.0,
                    "total": seconds,
                    "alive_rooms": len(plan.rooms),
                    "event": "kicked",
                    "detail": {"room": "cmgt/h5"},
                })
                on_snapshot({
                    "rooms_total": len(plan.rooms),
                    "rooms_connected": len(plan.rooms),
                    "rooms_kicked": len(plan.rooms),
                    "rooms_failed": 0,
                    "credited_seconds": 85.0,
                    "r_set_updates": 2,
                    "elapsed": seconds * 0.5,
                    "total": seconds,
                    "alive_rooms": len(plan.rooms),
                    "event": "r_set",
                    "detail": {"room": "cmgt/h5", "delta": 45.0},
                })
                # 在任务仍在 running 期间抓一份状态快照，确认 UI 轮询能看到实时进度与记账
                cur_id = self.service._active_job_id
                if cur_id:
                    mid_snapshot_seen.update(self.service.job(cur_id))
            if on_progress:
                on_progress(seconds * 0.5, seconds, len(plan.rooms))
            return duration_mod.DurationPoolReport(
                plan=plan,
                dry_run=not confirm,
                rooms_connected=len(plan.rooms),
                rooms_kicked=len(plan.rooms),
                credited_seconds=170.0,
                r_set_updates=4,
                per_room={"cmgt/h5": 170.0},
            )

        with (
            mock.patch.object(NativeBatchAdapter, "client", lambda self_a: FakeClient(), create=True),
            mock.patch.object(NativeBatchAdapter, "native_course_tree", boom_tree, create=True),
            mock.patch.object(duration_mod, "run_duration_pool", side_effect=fake_pool),
        ):
            initial = self.service.start_brush(
                NATIVE, course="c1", minutes=2.0, rooms=4, mode="duration",
                duration_strategy="pool", confirm=True,
            )
            job_id = initial["job_id"]
            self.assertIn("U校园刷时长", initial["title"])
            self.assertEqual(initial["counts"]["total_seconds"], 120)
            self.assertTrue(initial["logs"], "创建任务时应立即写入首条日志")

            deadline = time.monotonic() + 5.0
            final = self.service.job(job_id)
            while (final["status"] == "running" or self.service._active_job_id is not None) and time.monotonic() < deadline:
                time.sleep(0.05)
                final = self.service.job(job_id)

        self.assertFalse(tree_called, "纯刷时长模式不得触发 native_course_tree")
        self.assertGreater(mid_snapshot_seen.get("progress", 0), 30)
        self.assertEqual(mid_snapshot_seen["counts"]["credited_seconds"], 85)
        self.assertEqual(mid_snapshot_seen["counts"]["r_set"], 2)
        self.assertIn("已挂", mid_snapshot_seen["summary"])

        self.assertEqual(final["status"], "done")
        self.assertEqual(final["progress"], 100)
        self.assertEqual(final["counts"]["credited_seconds"], 170)
        self.assertEqual(final["counts"]["r_set"], 4)
        self.assertIn("累计记账 170 秒", final["summary"])
        self.assertNotIn("提交 0", final["summary"])
        log_text = "\n".join(entry["text"] for entry in final["logs"])
        self.assertIn("跳过教材树扫描", log_text)
        self.assertIn("房间池已入房并开始计时", log_text)
        self.assertIn("实时记账 +45s", log_text)
        self.assertIn("刷时长进行中", log_text)

    def test_default_task_duration_mode_credits_course_and_verifies_readback(self) -> None:
        """默认真实任务模式：轻量读目录(with_state=False)、取真实 micro、跑 start/stop 并回读核验门户实增。"""
        import time
        from unittest import mock
        from kedaibiao.api import actions as api_actions
        from kedaibiao.platforms.unipus import duration as duration_mod
        from kedaibiao.platforms.unipus import endpoints as unipus_endpoints

        tree_calls: list[bool] = []
        readback_calls = {"n": 0}
        mid_snapshot: dict[str, Any] = {}

        class FakeSession:
            open_id = "fake-open-id"
            app_user_id = "fake-app-user-id"

        class FakeClient:
            session = FakeSession()

            def auth_headers(self, app):
                return {unipus_endpoints.UCONTENT_AUTH_HEADER: "fake-ucontent-token"}

        async def fake_courses(self_adapter):
            return [
                Course(
                    remote_id="c1",
                    name="新标准大学英语视听说教程2",
                    raw={"course_resource_id": "res-999"},
                )
            ]

        async def fast_tree(self_adapter, course, *, with_state=True, state_scope="required"):
            tree_calls.append(bool(with_state))
            return {
                "course_id": "c1",
                "course_name": course.name,
                "instance_id": "inst-42",
                "page_base": "https://ucontent.unipus.cn/_explorationpc_default/pc.html?cid=1&cloudCurriculaId=2&courseResourceId=res-999",
                "units": [
                    {
                        "id": "u1",
                        "name": "Unit 1",
                        "groups": [
                            {
                                "id": "g1",
                                "unit_id": "u1",
                                "unit_name": "Unit 1",
                                "name": "Listening 1",
                                "required": True,
                                "is_study": True,
                                "type": "listening",
                            }
                        ],
                    }
                ],
            }

        async def fake_unit_micros(client, instance_id, unit_id, open_id, cache, warnings):
            return ["micro-real-001"]

        async def fake_readback(client, *, resource_id, unit_ids, app_user_id, open_id, warnings):
            readback_calls["n"] += 1
            if readback_calls["n"] == 1:
                return {"g1": {"id": "g1", "duration": 60.0}}
            return {"g1": {"id": "g1", "duration": 180.0}}

        def fake_task_run(
            open_id, token, targets, *, seconds, page_base, confirm=False,
            should_stop=None, on_event=None, tick_interval=2.0, **kwargs
        ):
            plan = duration_mod.plan_task_duration(
                open_id, token, targets, seconds=seconds, page_base=page_base
            )
            rec = duration_mod.TaskTargetRecord(
                index=0,
                target=targets[0],
                start_timer_ms=1000,
                stop_timer_ms=121000,
                held_seconds=120.0,
                start_ack=duration_mod.TaskAck(index=0, code=0, msg="ok", ok=True),
                stop_ack=duration_mod.TaskAck(index=1, code=0, msg="ok", ok=True),
            )
            if on_event:
                on_event("joined", {"joined": True, "targets_total": len(targets), "total": seconds * len(targets)})
                on_event("target_start", {
                    "index": 0, "total": len(targets), "name": targets[0].name,
                    "ok": True, "skipped": "", "code": 0, "msg": "ok",
                    "elapsed": 0.0, "total_seconds": seconds * len(targets),
                })
                on_event("tick", {
                    "target_index": 0, "targets_total": len(targets), "target_name": targets[0].name,
                    "elapsed": 60.0, "total": seconds * len(targets),
                    "completed_targets": 0, "pings_sent": 3, "pongs_received": 3,
                })
                cur_id = self.service._active_job_id
                if cur_id:
                    mid_snapshot.update(self.service.job(cur_id))
                on_event("target_stop", {
                    "index": 0, "total": len(targets), "name": targets[0].name,
                    "held_seconds": 120.0, "timed_seconds": 120.0,
                    "cumulative_timed_seconds": 120.0, "ok": True, "code": 0,
                    "completed_targets": 1, "elapsed": 120.0, "total_seconds": seconds * len(targets),
                })
            return duration_mod.TaskDurationReport(
                plan=plan,
                dry_run=not confirm,
                connected=True,
                joined=True,
                starts_sent=1,
                stops_sent=1,
                elapsed_seconds=120.0,
                records=[rec],
            )

        with (
            mock.patch.object(NativeBatchAdapter, "client", lambda self_a: FakeClient(), create=True),
            mock.patch.object(NativeBatchAdapter, "list_courses", fake_courses),
            mock.patch.object(NativeBatchAdapter, "native_course_tree", fast_tree, create=True),
            mock.patch.object(api_actions, "_unipus_unit_micros", side_effect=fake_unit_micros),
            mock.patch.object(api_actions, "_unipus_study_unit_records", side_effect=fake_readback),
            mock.patch.object(duration_mod, "run_task_duration", side_effect=fake_task_run),
        ):
            initial = self.service.start_brush(
                NATIVE, course="c1", minutes=2.0, mode="duration", confirm=True
            )
            job_id = initial["job_id"]
            self.assertEqual(initial["duration_strategy"], "task")
            deadline = time.monotonic() + 5.0
            final = self.service.job(job_id)
            while (final["status"] == "running" or self.service._active_job_id is not None) and time.monotonic() < deadline:
                time.sleep(0.05)
                final = self.service.job(job_id)

        self.assertEqual(tree_calls, [False], "纯刷时长应以 with_state=False 快速读取教材目录，不扫描 60 组状态")
        self.assertGreater(mid_snapshot.get("progress", 0), 30)
        self.assertIn("任务模式计时", mid_snapshot.get("summary", ""))
        self.assertEqual(final["status"], "done")
        self.assertEqual(final["progress"], 100)
        self.assertEqual(final["counts"]["duration_strategy"], "task")
        self.assertEqual(final["counts"]["timed_seconds"], 120)
        self.assertEqual(final["counts"]["verified_seconds"], 120)
        self.assertIn("门户实增 +120 秒", final["summary"])
        log_text = "\n".join(entry["text"] for entry in final["logs"])
        self.assertIn("计时前门户基线", log_text)
        self.assertIn("已结算：Listening 1", log_text)
        self.assertIn("门户入账核验通过：本教材必修组实增 +120 秒", log_text)

    def test_duration_mode_cancelled_marks_cancelled(self) -> None:
        """刷时长中途被停止时，状态应为 cancelled 且保留已收到的记账数。"""
        import time
        from unittest import mock
        from kedaibiao.platforms.unipus import duration as duration_mod
        from kedaibiao.platforms.unipus import endpoints as unipus_endpoints

        class FakeSession:
            open_id = "fake-open-id"

        class FakeClient:
            session = FakeSession()

            def auth_headers(self, app):
                return {unipus_endpoints.UCONTENT_AUTH_HEADER: "fake-ucontent-token"}

        def cancelled_pool(open_id, token, *, seconds, rooms=6, confirm=False, on_snapshot=None, **kwargs):
            plan = duration_mod.plan_duration_pool(open_id, token, seconds=seconds, rooms=rooms)
            if on_snapshot:
                on_snapshot({
                    "rooms_total": len(plan.rooms),
                    "rooms_connected": 2,
                    "rooms_kicked": 2,
                    "rooms_failed": 0,
                    "credited_seconds": 40.0,
                    "r_set_updates": 1,
                    "elapsed": 30.0,
                    "total": seconds,
                    "alive_rooms": 2,
                    "event": "tick",
                    "detail": {},
                })
            return duration_mod.DurationPoolReport(
                plan=plan,
                dry_run=False,
                rooms_connected=2,
                rooms_kicked=2,
                credited_seconds=40.0,
                r_set_updates=1,
                stopped="cancelled",
            )

        with (
            mock.patch.object(NativeBatchAdapter, "client", lambda self_a: FakeClient(), create=True),
            mock.patch.object(duration_mod, "run_duration_pool", side_effect=cancelled_pool),
        ):
            initial = self.service.start_brush(
                NATIVE, course="c1", minutes=2.0, rooms=4, mode="duration",
                duration_strategy="pool", confirm=True,
            )
            job_id = initial["job_id"]
            deadline = time.monotonic() + 5.0
            final = self.service.job(job_id)
            while (final["status"] == "running" or self.service._active_job_id is not None) and time.monotonic() < deadline:
                time.sleep(0.05)
                final = self.service.job(job_id)

        self.assertEqual(final["status"], "cancelled")
        self.assertLess(final["progress"], 100)
        self.assertEqual(final["counts"]["credited_seconds"], 40)
        self.assertIn("已停止", final["summary"])


class TestMultiAccountConcurrency(ServiceTestBase):
    """多账号并发任务隔离、同账号防重入、删除自动补位与运行中删号保护。"""

    def test_parallel_brush_on_two_accounts_same_platform(self) -> None:
        import threading
        from unittest import mock
        from kedaibiao.api.service import Viewer
        from kedaibiao.platforms.unipus import duration as duration_mod
        from kedaibiao.platforms.unipus import endpoints as unipus_endpoints
        from kedaibiao.security.accounts import AccountStore

        store = AccountStore(self.root / "api.db")
        try:
            accts = store.list_for(0, NATIVE)
            acct_a = accts[0]
            acct_b = store.add(0, NATIVE, label="小号B", username="stu_b")
        finally:
            store.close()

        viewer = Viewer(user_id=0, is_superadmin=True)
        both_started = threading.Barrier(2, timeout=5.0)
        release = threading.Event()

        class FakeSession:
            open_id = "oid-parallel"

        class FakeClient:
            session = FakeSession()

            def auth_headers(self, app):
                return {unipus_endpoints.UCONTENT_AUTH_HEADER: "tok-parallel"}

        def blocking_pool(open_id, token, *, seconds, rooms=6, confirm=False, **kwargs):
            plan = duration_mod.plan_duration_pool(open_id, token, seconds=seconds, rooms=rooms)
            try:
                both_started.wait()
            except threading.BrokenBarrierError:
                pass
            release.wait(timeout=5.0)
            return duration_mod.DurationPoolReport(
                plan=plan, dry_run=False, rooms_connected=2, rooms_kicked=2,
                credited_seconds=60.0, r_set_updates=1,
            )

        with (
            mock.patch.object(NativeBatchAdapter, "client", lambda self_a: FakeClient(), create=True),
            mock.patch.object(duration_mod, "run_duration_pool", side_effect=blocking_pool),
        ):
            try:
                job_a = self.service.start_brush(
                    NATIVE, course="c1", minutes=2.0, rooms=2, mode="duration",
                    duration_strategy="pool", confirm=True, account_id=acct_a.id, viewer=viewer,
                )
                # 同一账号再次启动应被 409 拦截
                with self.assertRaises(ConsoleError) as ctx_dup:
                    self.service.start_brush(
                        NATIVE, course="c1", minutes=2.0, rooms=2, mode="duration",
                        duration_strategy="pool", confirm=True, account_id=acct_a.id, viewer=viewer,
                    )
                self.assertEqual(ctx_dup.exception.status, 409)
                self.assertEqual(ctx_dup.exception.kind, "busy")

                # 另一个账号应能立即并发启动（无需等待账号 A 完成）
                job_b = self.service.start_brush(
                    NATIVE, course="c1", minutes=2.0, rooms=2, mode="duration",
                    duration_strategy="pool", confirm=True, account_id=acct_b.id, viewer=viewer,
                )
                self.assertEqual(job_a["account_id"], acct_a.id)
                self.assertEqual(job_b["account_id"], acct_b.id)
                self.assertNotEqual(job_a["job_id"], job_b["job_id"])

                listing = self.service.jobs()
                self.assertEqual(listing["active_count"], 2)
                self.assertIn(job_a["job_id"], listing["running_job_ids"])
                self.assertIn(job_b["job_id"], listing["running_job_ids"])

                # 运行中的账号不允许直接删除
                with self.assertRaises(ConsoleError) as ctx_del:
                    self.service.delete_account(viewer, acct_a.id)
                self.assertEqual(ctx_del.exception.status, 409)
            finally:
                release.set()
                self.assertTrue(self.service.wait_for_idle(timeout=5.0))

        self.assertEqual(self.service.job(job_a["job_id"])["status"], "done")
        self.assertEqual(self.service.job(job_b["job_id"])["status"], "done")

    def test_cross_platform_concurrent_start_run(self) -> None:
        job_slow = self.service.start_run(SLOW)
        job_good = self.service.start_run(GOOD)
        self.assertNotEqual(job_slow["job_id"], job_good["job_id"])
        self.assertTrue(self.service.wait_for_idle(timeout=8.0))
        self.assertEqual(self.service.job(job_slow["job_id"])["status"], "succeeded")
        self.assertEqual(self.service.job(job_good["job_id"])["status"], "succeeded")

    def test_delete_active_account_promotes_next_account(self) -> None:
        from kedaibiao.security.accounts import AccountStore

        store = AccountStore(self.root / "api.db")
        try:
            acct_a = store.list_for(0, GOOD)[0]
            acct_b = store.add(0, GOOD, label="备选号B", username="stu_b2")
            self.assertTrue(acct_a.is_active)
            self.assertFalse(acct_b.is_active)
            store.delete(acct_a.id)
            remaining = store.list_for(0, GOOD)
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0].id, acct_b.id)
            self.assertTrue(remaining[0].is_active, "删除当前活跃号后应自动将下一个号设为活跃")
        finally:
            store.close()


class TestBrushAndBatchLlmSubjective(ServiceTestBase):
    """验证 U校园刷课/批量提交的主观题判定与大模型默认生效逻辑。"""

    def test_brush_submits_standard_translation_discussion_and_llm_short_answer(self) -> None:
        """真实三类主观标签题组：
        1) discussion（study/0 计分点）不需 LLM 直接提交；
        2) translation（服务端自带标准答案）不需 LLM 直接提交；
        3) short_answer（无标准答案、4 小题、>200 字完整题干）自动走 LLM，且不截断题干。
        """
        from kedaibiao.tasks.llm import LLMAnswerer

        long_stem = (
            "1. At the beginning of the video, Janet introduces London. What does she say?\n"
            "2. Speaking of her job, Janet says she is shadowing Andy. What does she mean?\n"
            "3. When Joe argues that New York is the greatest city, what does Andy say?\n"
            "4. What does Janet say about London towards the end of the video and why?"
        )
        self.assertGreater(len(long_stem), 200)

        submitted_calls: list[tuple[str, dict[str, list[str]] | None]] = []
        llm_prompts: list[tuple[str, str]] = []

        async def fake_tree(adapter_self: Any, course: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "course": course.name,
                "group_count": 3,
                "required_count": 3,
                "units": [
                    {
                        "id": "u1",
                        "name": "Unit 1",
                        "groups": [
                            {
                                "id": "g-disc", "name": "Before you read", "unit_name": "Unit 1",
                                "required": True, "finished": False, "full_marks": False,
                                "needs_answer": True, "type_label": "讨论",
                                "assignment_id": "c1/g-disc",
                            },
                            {
                                "id": "g-trans", "name": "Exercise 3", "unit_name": "Unit 1",
                                "required": True, "finished": False, "full_marks": False,
                                "needs_answer": True, "type_label": "翻译",
                                "assignment_id": "c1/g-trans",
                            },
                            {
                                "id": "g-short", "name": "Exercise 2", "unit_name": "Unit 1",
                                "required": True, "finished": False, "full_marks": False,
                                "needs_answer": True, "type_label": "简答/翻译",
                                "assignment_id": "c1/g-short",
                            },
                        ],
                    }
                ],
            }

        async def fake_plan(adapter_self: Any, assignment_id: str) -> dict[str, Any]:
            if assignment_id == "c1/g-disc":
                return {
                    "can_submit": True, "blockers": [],
                    "questions": [{
                        "instanceId": "1001", "kind": "study", "child_count": 1,
                        "has_standard_answer": False, "needs_answer": False, "wants_text": False,
                        "stem": "Share on discussion board.", "full_stem": "Share on discussion board.",
                    }],
                }
            if assignment_id == "c1/g-trans":
                return {
                    "can_submit": True, "blockers": [],
                    "questions": [{
                        "instanceId": "1002", "kind": "subjective", "child_count": 1,
                        "has_standard_answer": True, "needs_answer": True, "wants_text": True,
                        "stem": "青年人不可避免地会面临许多选择。", "full_stem": "青年人不可避免地会面临许多选择。",
                    }],
                }
            return {
                "can_submit": True, "blockers": [],
                "questions": [{
                    "instanceId": "1003", "kind": "subjective", "child_count": 4,
                    "has_standard_answer": False, "needs_answer": True, "wants_text": True,
                    "stem": long_stem[:200], "full_stem": long_stem,
                }],
            }

        async def fake_submit(
            adapter_self: Any, assignment_id: str, *, answer_overrides: dict[str, list[str]] | None = None
        ) -> dict[str, Any]:
            submitted_calls.append((assignment_id, answer_overrides))
            return {"code": 0, "ok": True, "server_finish": True, "score_pct": 1.0}

        async def fake_complete(llm_self: Any, system: str, user: str, *, max_tokens: int = 1200) -> str:
            llm_prompts.append((system, user))
            return (
                "1. She introduces London as vibrant and historic.\n"
                "2. She means she is observing Andy at work to learn.\n"
                "3. Andy says London has richer history and culture.\n"
                "4. She says it is probably the best city to leave room for other views."
            )

        from kedaibiao.api.service import Viewer
        self.addCleanup(self.service.wait_for_idle, 5.0)
        self.service.update_llm_config(
            Viewer(user_id=1, is_superadmin=True, username="admin"),
            {
                "base_url": "https://example.invalid/v1",
                "model": "demo-llm",
                "api_key": "sk-test",
            },
        )
        with (
            mock.patch.object(NativeBatchAdapter, "native_course_tree", fake_tree, create=True),
            mock.patch.object(NativeBatchAdapter, "native_plan", fake_plan),
            mock.patch.object(NativeBatchAdapter, "native_submit", fake_submit),
            mock.patch.object(LLMAnswerer, "complete", fake_complete),
            mock.patch.object(self.service, "_sleep_interruptible", return_value=False),
        ):
            job = self.service.start_brush(
                NATIVE, course="c1", mode="submit", confirm=True, llm_subjective=None,
            )
            self.assertTrue(job["llm_subjective"], "已配置大模型且未显式关闭时应默认开启")
            self.assertTrue(self.service.wait_for_idle(timeout=5.0))

        done = self.service.job(job["job_id"])
        self.assertEqual(done["status"], "done", done)
        self.assertEqual(done["counts"]["submitted"], 3)
        self.assertEqual(done["counts"]["failed"], 0)
        # 仅无标准答案的 short_answer 调了一次 LLM，且拿到了完整 >200 字题干与 4 行要求
        self.assertEqual(len(llm_prompts), 1)
        self.assertIn("4. What does Janet say about London towards the end", llm_prompts[0][1])
        self.assertIn("共 4 行", llm_prompts[0][1])
        # 三组都成功提交；short_answer 带上了 4 条去序号的答案覆盖
        by_id = dict(submitted_calls)
        self.assertEqual(set(by_id.keys()), {"c1/g-disc", "c1/g-trans", "c1/g-short"})
        self.assertIsNone(by_id["c1/g-disc"])
        self.assertIsNone(by_id["c1/g-trans"])
        self.assertEqual(len(by_id["c1/g-short"]["1003"]), 4)
        self.assertTrue(all(x and not x.startswith("1.") for x in by_id["c1/g-short"]["1003"]))

    def test_brush_explicit_llm_false_keeps_standard_groups_and_explains_missing(self) -> None:
        """显式关闭 llm_subjective=False 时：有标准答案的翻译与纯学习讨论组照常提交，
        真正缺标准答案的主观题准确提示「未开启大模型开关」。
        """
        submitted_ids: list[str] = []

        async def fake_tree(adapter_self: Any, course: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "course": course.name, "group_count": 3, "required_count": 3,
                "units": [{
                    "id": "u1", "name": "Unit 1",
                    "groups": [
                        {"id": "g-disc", "name": "Before you read", "unit_name": "Unit 1",
                         "required": True, "finished": False, "full_marks": False,
                         "needs_answer": True, "assignment_id": "c1/g-disc"},
                        {"id": "g-trans", "name": "Exercise 3", "unit_name": "Unit 1",
                         "required": True, "finished": False, "full_marks": False,
                         "needs_answer": True, "assignment_id": "c1/g-trans"},
                        {"id": "g-short", "name": "Exercise 2", "unit_name": "Unit 1",
                         "required": True, "finished": False, "full_marks": False,
                         "needs_answer": True, "assignment_id": "c1/g-short"},
                    ],
                }],
            }

        async def fake_plan(adapter_self: Any, assignment_id: str) -> dict[str, Any]:
            if assignment_id == "c1/g-disc":
                return {"can_submit": True, "blockers": [], "questions": [
                    {"instanceId": "1", "kind": "study", "has_standard_answer": False,
                     "needs_answer": False, "wants_text": False, "stem": "Discuss"}
                ]}
            if assignment_id == "c1/g-trans":
                return {"can_submit": True, "blockers": [], "questions": [
                    {"instanceId": "2", "kind": "subjective", "has_standard_answer": True,
                     "needs_answer": True, "wants_text": True, "stem": "翻译题"}
                ]}
            return {"can_submit": True, "blockers": [], "questions": [
                {"instanceId": "3", "kind": "subjective", "has_standard_answer": False,
                 "needs_answer": True, "wants_text": True, "stem": "Answer this."}
            ]}

        async def fake_submit(adapter_self: Any, assignment_id: str, **kwargs: Any) -> dict[str, Any]:
            submitted_ids.append(assignment_id)
            return {"code": 0, "ok": True}

        from kedaibiao.api.service import Viewer
        self.addCleanup(self.service.wait_for_idle, 5.0)
        self.service.update_llm_config(
            Viewer(user_id=1, is_superadmin=True, username="admin"),
            {
                "base_url": "https://example.invalid/v1",
                "model": "demo-llm",
                "api_key": "sk-test",
            },
        )
        with (
            mock.patch.object(NativeBatchAdapter, "native_course_tree", fake_tree, create=True),
            mock.patch.object(NativeBatchAdapter, "native_plan", fake_plan),
            mock.patch.object(NativeBatchAdapter, "native_submit", fake_submit),
            mock.patch.object(self.service, "_sleep_interruptible", return_value=False),
        ):
            job = self.service.start_brush(
                NATIVE, course="c1", mode="submit", confirm=True, llm_subjective=False,
            )
            self.assertFalse(job["llm_subjective"])
            self.assertTrue(self.service.wait_for_idle(timeout=5.0))

        done = self.service.job(job["job_id"])
        self.assertEqual(done["counts"]["submitted"], 2)
        self.assertEqual(done["counts"]["failed"], 1)
        self.assertEqual(submitted_ids, ["c1/g-disc", "c1/g-trans"])
        logs_text = " ".join(x["text"] for x in done["logs"])
        self.assertIn("未开启「主观题用大模型作答」开关", logs_text)

    def test_batch_submit_uses_llm_for_missing_subjective(self) -> None:
        """一键批量提交遇到无标准答案主观题时，若已配置大模型应默认自动补答再提交。"""
        from kedaibiao.tasks.llm import LLMAnswerer

        submitted_calls: list[tuple[str, dict[str, list[str]] | None]] = []

        async def fake_state(adapter_self: Any, assignment_id: str) -> dict[str, Any]:
            return {"finished": False, "total_items": 1, "correct_items": 0}

        async def fake_plan(adapter_self: Any, assignment_id: str) -> dict[str, Any]:
            return {
                "can_submit": True, "blockers": [], "question_count": 1, "item_count": 1, "submit_type": 1,
                "questions": [{
                    "instanceId": "9001", "kind": "subjective", "child_count": 1,
                    "has_standard_answer": False, "needs_answer": True, "wants_text": True,
                    "stem": "Why do people travel?", "full_stem": "Why do people travel?",
                }],
            }

        async def fake_submit(
            adapter_self: Any, assignment_id: str, *, answer_overrides: dict[str, list[str]] | None = None
        ) -> dict[str, Any]:
            submitted_calls.append((assignment_id, answer_overrides))
            return {"code": 0, "ok": True, "score_pct": 1.0, "server_finish": True}

        async def fake_complete(llm_self: Any, system: str, user: str, *, max_tokens: int = 1200) -> str:
            return "People travel to explore new cultures and broaden their horizons."

        from kedaibiao.api.service import Viewer
        self.addCleanup(self.service.wait_for_idle, 5.0)
        self.service.update_llm_config(
            Viewer(user_id=1, is_superadmin=True, username="admin"),
            {
                "base_url": "https://example.invalid/v1",
                "model": "demo-llm",
                "api_key": "sk-test",
            },
        )
        with (
            mock.patch.object(NativeBatchAdapter, "native_assignment_state", fake_state),
            mock.patch.object(NativeBatchAdapter, "native_plan", fake_plan),
            mock.patch.object(NativeBatchAdapter, "native_submit", fake_submit),
            mock.patch.object(LLMAnswerer, "complete", fake_complete),
        ):
            job = self.service.start_batch_submit(NATIVE, confirm=True, limit=1, interval=0.5)
            self.assertTrue(job["llm_subjective"])
            self.assertTrue(self.service.wait_for_idle(timeout=5.0))

        done = self.service.job(job["job_id"])
        self.assertEqual(done["status"], "done", done)
        self.assertEqual(done["counts"]["submitted"], 1)
        self.assertEqual(len(submitted_calls), 1)
        self.assertEqual(
            submitted_calls[0][1],
            {"9001": ["People travel to explore new cultures and broaden their horizons."]},
        )


class TestBrushUntilTarget(ServiceTestBase):
    """验证 U校园「自动刷时长到完成目标为止」多轮续跑、达标即停与异常处理。"""

    def _make_fake_client(self) -> Any:
        from kedaibiao.platforms.unipus import endpoints as unipus_endpoints

        class FakeSession:
            open_id = "open-target-1"
            app_user_id = "10000001"

        class FakeClient:
            session = FakeSession()

            def auth_headers(self, app: Any) -> dict[str, str]:
                return {unipus_endpoints.UCONTENT_AUTH_HEADER: "tok-target"}

        return FakeClient()

    def _make_tree(self, *, required_seconds: float, max_hours: float = 10.0) -> dict[str, Any]:
        return {
            "course": "测试班 · 视听说教程3",
            "instance_id": "course-v2:demo+nsce_3_vls_3+20240227",
            "page_base": "https://uai.unipus.cn/course/demo",
            "group_count": 2,
            "required_count": 2,
            "study_record": {
                "realtime": True,
                "required_seconds": required_seconds,
                "total_seconds": required_seconds,
                "summary_seconds": required_seconds,
            },
            "grade": {
                "items": [],
                "plan": {
                    "name": "系统默认方案",
                    "children": [{
                        "name": "必修学习时长",
                        "item": 30,
                        "config": {
                            "maxHours": 20,
                            "detailConfig": {
                                "course-v2:Unipus+nsce_3_vls_3+20240227": {
                                    "minHours": 0,
                                    "maxHours": max_hours,
                                    "percent": 20,
                                },
                            },
                        },
                    }],
                },
            },
            "units": [{
                "id": "u1",
                "name": "Unit 1",
                "groups": [
                    {"id": "g1", "unit_id": "u1", "name": "Learning objectives", "required": True, "is_study": True, "type": "text-learn"},
                    {"id": "g2", "unit_id": "u1", "name": "Exercise 1", "required": True, "is_study": True, "type": "video-point-read"},
                ],
            }],
        }

    def test_until_target_validation_guards(self) -> None:
        with self.assertRaises(ConsoleError) as ctx_pool:
            self.service.start_brush(
                NATIVE, course="c1", mode="duration", duration_strategy="pool", until_target=True
            )
        self.assertEqual(ctx_pool.exception.status, 400)
        self.assertIn("真实任务模式", str(ctx_pool.exception))

        with self.assertRaises(ConsoleError) as ctx_sub:
            self.service.start_brush(
                NATIVE, course="c1", mode="submit", until_target=True
            )
        self.assertEqual(ctx_sub.exception.status, 400)

        with self.assertRaises(ConsoleError) as ctx_hours:
            self.service.start_brush(
                NATIVE, course="c1", mode="duration", until_target=True, target_hours=99
            )
        self.assertEqual(ctx_hours.exception.status, 400)

    def test_until_target_multi_round_runs_until_portal_reaches_goal(self) -> None:
        from kedaibiao.api import actions as api_actions
        from kedaibiao.platforms.unipus import duration as duration_mod

        self.addCleanup(self.service.wait_for_idle, 5.0)
        portal_state = {"seconds": 30000.0}  # 距 10 小时 (36000s) 还差 6000s (100 分钟)
        round_calls: list[dict[str, Any]] = []
        fake_client = self._make_fake_client()

        async def fake_tree(adapter_self: Any, course: Any, **kwargs: Any) -> dict[str, Any]:
            return self._make_tree(required_seconds=portal_state["seconds"], max_hours=10.0)

        async def fake_fetch_sr(adapter_self: Any, course: Any, units: Any) -> dict[str, Any]:
            return {"realtime": True, "required_seconds": portal_state["seconds"], "summary_seconds": portal_state["seconds"]}

        async def fake_micros(client: Any, inst: str, uid: str, oid: str, cache: dict[str, Any], warns: list[str]) -> list[str]:
            return ["micro-1"]

        def fake_run_task(
            open_id: str, token: str, targets: Any, *, seconds: float, page_base: str,
            confirm: bool = False, should_stop: Any = None, on_event: Any = None, **kwargs: Any
        ) -> Any:
            planned_total = int(round(seconds * len(targets)))
            round_calls.append({"targets": len(targets), "seconds": seconds, "planned_total": planned_total})
            if on_event:
                on_event("joined", {"joined": True})
                on_event("target_start", {"index": 0, "total": len(targets), "name": targets[0].name, "ok": True, "code": 0})
                on_event("tick", {"target_index": 0, "targets_total": len(targets), "target_name": targets[0].name, "elapsed": planned_total / 2, "pings_sent": 1, "pongs_received": 1})
                on_event("target_stop", {"index": len(targets) - 1, "total": len(targets), "name": targets[-1].name, "held_seconds": planned_total, "cumulative_timed_seconds": planned_total, "completed_targets": len(targets), "ok": True, "code": 0})
            portal_state["seconds"] += planned_total
            rec = duration_mod.TaskTargetRecord(
                index=0,
                target=targets[0],
                held_seconds=float(planned_total),
                start_timer_ms=1000,
                stop_timer_ms=1000 + planned_total * 1000,
                start_ack=duration_mod.TaskAck(index=1, code=0, ok=True),
                stop_ack=duration_mod.TaskAck(index=2, code=0, ok=True),
            )
            return duration_mod.TaskDurationReport(
                plan=duration_mod.plan_task_duration(open_id, token, targets, seconds=seconds, page_base=page_base),
                dry_run=False,
                connected=True,
                joined=True,
                records=[rec],
            )

        with (
            mock.patch.object(NativeBatchAdapter, "client", return_value=fake_client, create=True),
            mock.patch.object(NativeBatchAdapter, "native_course_tree", fake_tree, create=True),
            mock.patch.object(NativeBatchAdapter, "_fetch_study_record", fake_fetch_sr, create=True),
            mock.patch.object(api_actions, "_unipus_unit_micros", fake_micros),
            mock.patch.object(duration_mod, "run_task_duration", fake_run_task),
        ):
            job = self.service.start_brush(
                NATIVE, course="c1", mode="duration", confirm=True,
                until_target=True, round_minutes=60.0,
            )
            self.assertTrue(job["until_target"])
            self.assertTrue(self.service.wait_for_idle(timeout=5.0))

        done = self.service.job(job["job_id"])
        self.assertEqual(done["status"], "done", done)
        self.assertEqual(done["progress"], 100)
        self.assertEqual(len(round_calls), 2, f"100 分钟按 60 分钟/轮应跑 2 轮，实际 {round_calls}")
        self.assertEqual(round_calls[0]["planned_total"], 3600)
        self.assertEqual(round_calls[1]["planned_total"], 2430)  # 余 2400s + 30s 安全缓冲
        self.assertEqual(done["counts"]["round"], 2)
        self.assertGreaterEqual(done["counts"]["current_seconds"], 36000)
        self.assertEqual(done["counts"]["remaining_seconds"], 0)
        self.assertIn("已刷满目标", done["summary"])

    def test_until_target_already_reached_finishes_immediately(self) -> None:
        from kedaibiao.platforms.unipus import duration as duration_mod

        self.addCleanup(self.service.wait_for_idle, 5.0)
        fake_client = self._make_fake_client()

        async def fake_tree(adapter_self: Any, course: Any, **kwargs: Any) -> dict[str, Any]:
            return self._make_tree(required_seconds=36500.0, max_hours=10.0)

        with (
            mock.patch.object(NativeBatchAdapter, "client", return_value=fake_client, create=True),
            mock.patch.object(NativeBatchAdapter, "native_course_tree", fake_tree, create=True),
            mock.patch.object(duration_mod, "run_task_duration", side_effect=AssertionError("已达标不应建立计时连接")),
        ):
            job = self.service.start_brush(
                NATIVE, course="c1", mode="duration", confirm=True, until_target=True,
            )
            self.assertTrue(self.service.wait_for_idle(timeout=5.0))

        done = self.service.job(job["job_id"])
        self.assertEqual(done["status"], "done", done)
        self.assertEqual(done["progress"], 100)
        self.assertIn("已达到目标时长", done["summary"])

    def test_until_target_dry_run_previews_rounds(self) -> None:
        from kedaibiao.api import actions as api_actions
        from kedaibiao.platforms.unipus import duration as duration_mod

        self.addCleanup(self.service.wait_for_idle, 5.0)
        fake_client = self._make_fake_client()

        async def fake_tree(adapter_self: Any, course: Any, **kwargs: Any) -> dict[str, Any]:
            return self._make_tree(required_seconds=30000.0, max_hours=10.0)

        async def fake_micros(client: Any, inst: str, uid: str, oid: str, cache: dict[str, Any], warns: list[str]) -> list[str]:
            return ["micro-1"]

        with (
            mock.patch.object(NativeBatchAdapter, "client", return_value=fake_client, create=True),
            mock.patch.object(NativeBatchAdapter, "native_course_tree", fake_tree, create=True),
            mock.patch.object(api_actions, "_unipus_unit_micros", fake_micros),
            mock.patch.object(duration_mod, "run_task_duration", side_effect=AssertionError("干跑不应连 WS")),
        ):
            job = self.service.start_brush(
                NATIVE, course="c1", mode="duration", confirm=False, until_target=True, round_minutes=60.0,
            )
            self.assertTrue(self.service.wait_for_idle(timeout=5.0))

        done = self.service.job(job["job_id"])
        self.assertEqual(done["status"], "done", done)
        self.assertIn("预计分 2 轮", done["summary"])

    def test_until_target_aborts_after_three_consecutive_stalls(self) -> None:
        from kedaibiao.api import actions as api_actions
        from kedaibiao.platforms.unipus import duration as duration_mod

        self.addCleanup(self.service.wait_for_idle, 5.0)
        fake_client = self._make_fake_client()

        async def fake_tree(adapter_self: Any, course: Any, **kwargs: Any) -> dict[str, Any]:
            return self._make_tree(required_seconds=1000.0, max_hours=10.0)

        async def fake_micros(client: Any, inst: str, uid: str, oid: str, cache: dict[str, Any], warns: list[str]) -> list[str]:
            return ["micro-1"]

        def fake_fail_task(open_id: str, token: str, targets: Any, *, seconds: float, page_base: str, **kwargs: Any) -> Any:
            return duration_mod.TaskDurationReport(
                plan=duration_mod.plan_task_duration(open_id, token, targets, seconds=seconds, page_base=page_base),
                dry_run=False,
                records=[],
                error="ws disconnected",
            )

        with (
            mock.patch.object(NativeBatchAdapter, "client", return_value=fake_client, create=True),
            mock.patch.object(NativeBatchAdapter, "native_course_tree", fake_tree, create=True),
            mock.patch.object(api_actions, "_unipus_unit_micros", fake_micros),
            mock.patch.object(duration_mod, "run_task_duration", fake_fail_task),
            mock.patch.object(self.service, "_sleep_interruptible", return_value=False),
        ):
            job = self.service.start_brush(
                NATIVE, course="c1", mode="duration", confirm=True, until_target=True, round_minutes=60.0,
            )
            self.assertTrue(self.service.wait_for_idle(timeout=5.0))

        done = self.service.job(job["job_id"])
        self.assertEqual(done["status"], "failed", done)
        self.assertIn("连续 3 轮未能结算有效时长", done["error"])


class TestAccountPendingAndAutoCompleteAll(ServiceTestBase):
    """验证 U校园账号级一键统计未完成（任务 + 时长 + 考试）与一键按序全清。"""

    def _setup_mock_courses(self) -> tuple[list[Course], dict[str, dict[str, Any]], dict[str, float]]:
        import time as _t
        now_ms = int(_t.time() * 1000)
        future_ms = now_ms + 30 * 86400 * 1000
        past_ms = now_ms - 30 * 86400 * 1000

        courses = [
            Course(
                remote_id="c-book-a",
                name="测试班 · 视听说教程2",
                raw={
                    "class_name": "测试班", "class_id": "cls-1",
                    "course_instance_id": "course-v2:demo+nsce_3_vls_2+20240227",
                    "course_resource_id": "res-a", "activated": True,
                    "finish_point_num": 1, "total_point_num": 3,
                },
            ),
            Course(
                remote_id="c-book-b",
                name="测试班 · 视听说教程3",
                raw={
                    "class_name": "测试班", "class_id": "cls-1",
                    "course_instance_id": "course-v2:demo+nsce_3_vls_3+20240227",
                    "course_resource_id": "res-b", "activated": True,
                    "finish_point_num": 20, "total_point_num": 20,
                },
            ),
            Course(
                remote_id="c-old",
                name="上学期班 · 视听说教程1",
                raw={
                    "class_name": "上学期班", "class_id": "cls-0",
                    "course_instance_id": "course-v2:demo+nsce_3_vls_1+20240130",
                    "course_resource_id": "res-old", "activated": True,
                    "finish_point_num": 18, "total_point_num": 18,
                },
            ),
        ]
        ledgers = {
            "测试班": {
                "items": [{
                    "name": "必修学习时长",
                    "finish_process": "17:00:00",
                    "books": [
                        {"name": "视听说教程2", "duration": "09:00:00", "score": 90.0},
                        {"name": "视听说教程3", "duration": "09:30:00", "score": 95.0},
                    ],
                }],
                "plan": {
                    "archived": False, "cycleEnd": future_ms,
                    "children": [{
                        "name": "必修学习时长", "item": 30,
                        "config": {
                            "maxHours": 20,
                            "detailConfig": {
                                "course-v2:Unipus+nsce_3_vls_2+20240227": {"maxHours": 10},
                                "course-v2:Unipus+nsce_3_vls_3+20240227": {"maxHours": 10},
                            },
                        },
                    }],
                },
            },
            "上学期班": {
                "items": [],
                "plan": {"archived": False, "cycleEnd": past_ms, "children": []},
            },
        }
        portal_sec = {
            "c-book-a": 9 * 3600.0,       # 差 1 小时 (3600s)
            "c-book-b": 9.5 * 3600.0,     # 差 0.5 小时 (1800s)
            "c-old": 20 * 3600.0,
        }
        return courses, ledgers, portal_sec

    def _make_fake_client(self) -> Any:
        from kedaibiao.platforms.unipus import endpoints as unipus_endpoints

        class FakeSession:
            open_id = "open-all-1"
            app_user_id = "10000001"

        class FakeClient:
            session = FakeSession()

            def auth_headers(self, app: Any) -> dict[str, str]:
                return {unipus_endpoints.UCONTENT_AUTH_HEADER: "tok-all"}

        return FakeClient()

    def test_pending_summary_aggregates_active_courses_and_exams(self) -> None:
        from kedaibiao.platforms.unipus import duration as duration_mod

        itest_id = self.bind_account("itest", username="stu")
        courses, ledgers, portal_sec = self._setup_mock_courses()
        fake_client = self._make_fake_client()

        async def fake_list_courses(adapter_self: Any) -> list[Course]:
            return courses

        async def fake_ledger(adapter_self: Any, c: Course) -> dict[str, Any]:
            return ledgers[(c.raw or {})["class_name"]]

        async def fake_exams(adapter_self: Any) -> list[dict[str, Any]]:
            return [{"exam_id": "ex-1", "name": "单元测验 B3U2", "status": 2, "end_at": "2026-12-20 23:55"}]

        async def fake_sr_summary(client: Any, resource_id: str, app_user_id: str) -> dict[str, Any]:
            mapping = {"res-a": portal_sec["c-book-a"], "res-b": portal_sec["c-book-b"]}
            return {"duration": mapping.get(resource_id)}

        with (
            mock.patch.object(NativeBatchAdapter, "client", return_value=fake_client, create=True),
            mock.patch.object(NativeBatchAdapter, "list_courses", fake_list_courses),
            mock.patch.object(NativeBatchAdapter, "native_grade_ledger", fake_ledger, create=True),
            mock.patch.object(NativeBatchAdapter, "list_portal_exams", fake_exams, create=True),
            mock.patch.object(duration_mod, "read_study_total", fake_sr_summary),
        ):
            res = self.service.unipus_pending_summary(NATIVE)

        tot = res["totals"]
        self.assertEqual(tot["courses_total"], 3)
        self.assertEqual(tot["active_courses"], 2)
        self.assertEqual(tot["ended_courses"], 1)
        self.assertEqual(tot["pending_tasks"], 2)
        self.assertEqual(tot["courses_with_pending_tasks"], 1)
        self.assertEqual(tot["courses_with_pending_duration"], 2)
        self.assertEqual(tot["remaining_duration_seconds"], 5400)
        self.assertTrue(res["itest_account_matched"])
        self.assertEqual(res["itest_account_id"], itest_id)
        self.assertEqual(tot["pending_exams"], 1)
        self.assertEqual(len(res["exams"]), 1)
        by_id = {c["course_id"]: c for c in res["courses"]}
        self.assertTrue(by_id["c-book-a"]["needs_action"])
        self.assertTrue(by_id["c-book-b"]["needs_action"])
        self.assertFalse(by_id["c-old"]["needs_action"])

    def test_pending_summary_hides_portal_exams_when_itest_account_differs(self) -> None:
        from kedaibiao.platforms.unipus import duration as duration_mod

        courses, ledgers, portal_sec = self._setup_mock_courses()
        fake_client = self._make_fake_client()
        exam_calls: list[int] = []

        async def fake_list_courses(adapter_self: Any) -> list[Course]:
            return courses

        async def fake_ledger(adapter_self: Any, c: Course) -> dict[str, Any]:
            return ledgers[(c.raw or {})["class_name"]]

        async def fake_exams(adapter_self: Any) -> list[dict[str, Any]]:
            exam_calls.append(1)
            return [{"exam_id": "ex-1", "name": "单元测验 B3U2", "status": 2, "end_at": "2026-12-20 23:55"}]

        async def fake_sr_summary(client: Any, resource_id: str, app_user_id: str) -> dict[str, Any]:
            mapping = {"res-a": portal_sec["c-book-a"], "res-b": portal_sec["c-book-b"]}
            return {"duration": mapping.get(resource_id)}

        # 场景 1：未配置任何 iTEST 账号；场景 2：iTEST 配置的是另一个账号（other_stu != stu）
        for setup_other in (False, True):
            if setup_other:
                self.bind_account("itest", username="other_stu")
            with (
                mock.patch.object(NativeBatchAdapter, "client", return_value=fake_client, create=True),
                mock.patch.object(NativeBatchAdapter, "list_courses", fake_list_courses),
                mock.patch.object(NativeBatchAdapter, "native_grade_ledger", fake_ledger, create=True),
                mock.patch.object(NativeBatchAdapter, "list_portal_exams", fake_exams, create=True),
                mock.patch.object(duration_mod, "read_study_total", fake_sr_summary),
            ):
                res = self.service.unipus_pending_summary(NATIVE)
            self.assertFalse(res["itest_account_matched"])
            self.assertIsNone(res["itest_account_id"])
            self.assertEqual(res["totals"]["pending_exams"], 0)
            self.assertEqual(res["exams"], [])
        self.assertEqual(exam_calls, [])

    def test_auto_complete_all_validation(self) -> None:
        with self.assertRaises(ConsoleError) as ctx:
            self.service.start_unipus_auto_complete_all(
                NATIVE, do_tasks=False, do_duration=False
            )
        self.assertEqual(ctx.exception.status, 400)

    def test_auto_complete_all_dry_run_makes_zero_writes(self) -> None:
        from kedaibiao.platforms.unipus import duration as duration_mod

        self.addCleanup(self.service.wait_for_idle, 5.0)
        courses, ledgers, portal_sec = self._setup_mock_courses()
        fake_client = self._make_fake_client()

        async def fake_list_courses(adapter_self: Any) -> list[Course]:
            return courses

        async def fake_ledger(adapter_self: Any, c: Course) -> dict[str, Any]:
            return ledgers[(c.raw or {})["class_name"]]

        async def fake_sr_summary(client: Any, resource_id: str, app_user_id: str) -> dict[str, Any]:
            return {"duration": {"res-a": portal_sec["c-book-a"], "res-b": portal_sec["c-book-b"]}.get(resource_id)}

        with (
            mock.patch.object(NativeBatchAdapter, "client", return_value=fake_client, create=True),
            mock.patch.object(NativeBatchAdapter, "list_courses", fake_list_courses),
            mock.patch.object(NativeBatchAdapter, "native_grade_ledger", fake_ledger, create=True),
            mock.patch.object(duration_mod, "read_study_total", fake_sr_summary),
            mock.patch.object(NativeBatchAdapter, "native_submit", side_effect=AssertionError("干跑不得提交")),
            mock.patch.object(duration_mod, "run_task_duration", side_effect=AssertionError("干跑不得计时")),
        ):
            job = self.service.start_unipus_auto_complete_all(NATIVE, confirm=False)
            self.assertTrue(self.service.wait_for_idle(timeout=5.0))

        done = self.service.job(job["job_id"])
        self.assertEqual(done["status"], "done", done)
        self.assertIn("待清任务 1 门（2 组）", done["summary"])
        self.assertIn("待刷时长 2 门", done["summary"])

    def test_auto_complete_all_live_runs_tasks_then_duration_across_books(self) -> None:
        from kedaibiao.api import actions as api_actions
        from kedaibiao.api.service import Viewer
        from kedaibiao.platforms.unipus import duration as duration_mod
        from kedaibiao.tasks.llm import LLMAnswerer

        self.addCleanup(self.service.wait_for_idle, 5.0)
        self.service.update_llm_config(
            Viewer(user_id=1, is_superadmin=True, username="admin"),
            {"base_url": "https://example.invalid/v1", "model": "demo-llm", "api_key": "sk-test"},
        )
        courses, ledgers, portal_sec = self._setup_mock_courses()
        fake_client = self._make_fake_client()
        events_order: list[str] = []

        async def fake_list_courses(adapter_self: Any) -> list[Course]:
            return courses

        async def fake_ledger(adapter_self: Any, c: Course) -> dict[str, Any]:
            return ledgers[(c.raw or {})["class_name"]]

        async def fake_sr_summary(client: Any, resource_id: str, app_user_id: str) -> dict[str, Any]:
            return {"duration": {"res-a": portal_sec["c-book-a"], "res-b": portal_sec["c-book-b"]}.get(resource_id)}

        async def fake_tree(adapter_self: Any, c: Course, **kwargs: Any) -> dict[str, Any]:
            cid = str(c.remote_id)
            inst = (c.raw or {})["course_instance_id"]
            groups = [
                {"id": "g-obj", "unit_id": "u1", "name": "Exercise 1", "required": True, "finished": False, "is_study": True, "type": "text-learn", "needs_answer": False, "assignment_id": f"{cid}/g-obj"},
                {"id": "g-subj", "unit_id": "u1", "name": "Exercise 2", "required": True, "finished": False, "is_study": False, "type": "short_answer", "needs_answer": True, "assignment_id": f"{cid}/g-subj"},
            ] if cid == "c-book-a" else [
                {"id": "g-study", "unit_id": "u1", "name": "Learning objectives", "required": True, "finished": True, "is_study": True, "type": "text-learn", "needs_answer": False, "assignment_id": f"{cid}/g-study"},
            ]
            return {
                "course": c.name, "instance_id": inst, "page_base": f"https://uai.unipus.cn/course/{cid}",
                "group_count": len(groups), "required_count": len(groups),
                "study_record": {"realtime": True, "required_seconds": portal_sec[cid], "summary_seconds": portal_sec[cid]},
                "grade": ledgers["测试班"],
                "units": [{"id": "u1", "name": "Unit 1", "groups": groups}],
            }

        async def fake_fetch_sr(adapter_self: Any, c: Course, units: Any) -> dict[str, Any]:
            sec = portal_sec[str(c.remote_id)]
            return {"realtime": True, "required_seconds": sec, "summary_seconds": sec}

        async def fake_plan(adapter_self: Any, aid: str) -> dict[str, Any]:
            return {
                "can_submit": True, "blockers": [],
                "questions": [{
                    "instanceId": "5501", "kind": "subjective", "child_count": 1,
                    "has_standard_answer": False, "needs_answer": True, "wants_text": True,
                    "stem": "Explain why.", "full_stem": "Explain why.",
                }],
            }

        async def fake_submit(adapter_self: Any, aid: str, *, answer_overrides: Any = None) -> dict[str, Any]:
            events_order.append(f"submit:{aid}:{'llm' if answer_overrides else 'std'}")
            return {"code": 0, "ok": True}

        async def fake_complete(llm_self: Any, system: str, user: str, *, max_tokens: int = 1200) -> str:
            return "Because it improves comprehension."

        async def fake_micros(client: Any, inst: str, uid: str, oid: str, cache: dict[str, Any], warns: list[str]) -> list[str]:
            return ["micro-all"]

        def fake_run_task(open_id: str, token: str, targets: Any, *, seconds: float, page_base: str, on_event: Any = None, **kwargs: Any) -> Any:
            cid = page_base.rsplit("/", 1)[-1]
            planned = int(round(seconds * len(targets)))
            events_order.append(f"dur:{cid}:{planned}")
            portal_sec[cid] += planned
            if on_event:
                on_event("tick", {"target_name": targets[0].name, "elapsed": planned / 2})
                on_event("target_stop", {"name": targets[-1].name, "held_seconds": planned, "ok": True, "code": 0})
            rec = duration_mod.TaskTargetRecord(
                index=0, target=targets[0], held_seconds=float(planned),
                start_timer_ms=1000, stop_timer_ms=1000 + planned * 1000,
                start_ack=duration_mod.TaskAck(index=1, code=0, ok=True),
                stop_ack=duration_mod.TaskAck(index=2, code=0, ok=True),
            )
            return duration_mod.TaskDurationReport(
                plan=duration_mod.plan_task_duration(open_id, token, targets, seconds=seconds, page_base=page_base),
                dry_run=False, connected=True, joined=True, records=[rec],
            )

        with (
            mock.patch.object(NativeBatchAdapter, "client", return_value=fake_client, create=True),
            mock.patch.object(NativeBatchAdapter, "list_courses", fake_list_courses),
            mock.patch.object(NativeBatchAdapter, "native_grade_ledger", fake_ledger, create=True),
            mock.patch.object(NativeBatchAdapter, "native_course_tree", fake_tree, create=True),
            mock.patch.object(NativeBatchAdapter, "_fetch_study_record", fake_fetch_sr, create=True),
            mock.patch.object(NativeBatchAdapter, "native_plan", fake_plan),
            mock.patch.object(NativeBatchAdapter, "native_submit", fake_submit),
            mock.patch.object(LLMAnswerer, "complete", fake_complete),
            mock.patch.object(api_actions, "_unipus_unit_micros", fake_micros),
            mock.patch.object(duration_mod, "read_study_total", fake_sr_summary),
            mock.patch.object(duration_mod, "run_task_duration", fake_run_task),
            mock.patch.object(self.service, "_sleep_interruptible", return_value=False),
        ):
            job = self.service.start_unipus_auto_complete_all(
                NATIVE, confirm=True, round_minutes=60.0
            )
            self.assertTrue(self.service.wait_for_idle(timeout=5.0))

        done = self.service.job(job["job_id"])
        self.assertEqual(done["status"], "done", done)
        self.assertEqual(done["progress"], 100)
        self.assertEqual(done["counts"]["submitted"], 2)
        self.assertEqual(done["counts"]["failed"], 0)
        self.assertEqual(done["counts"]["courses_tasks_done"], 1)
        self.assertEqual(done["counts"]["courses_duration_done"], 2)
        # 严格先清任务点，再逐本顺序刷满目标时长
        self.assertEqual(
            events_order,
            [
                "submit:c-book-a/g-obj:std",
                "submit:c-book-a/g-subj:llm",
                "dur:c-book-a:3600",
                "dur:c-book-b:1830",
            ],
        )

    def test_shutdown_jobs_marks_cancel_and_waits_for_finish(self) -> None:
        import threading
        import time

        done_ev = threading.Event()
        with self.service._lock:
            self.service._seq += 1
            jid = f"b-{self.service._seq}"
            job = {
                "job_id": jid, "kind": "brush", "platform": "unipus",
                "title": "测试优雅关闭", "status": "running", "logs": [],
                "started_at": "2026-12-10T15:00:00",
            }
            self.service._jobs.append(job)
            self.service._jobs_by_id[jid] = job

        def _worker() -> None:
            for _ in range(40):
                if self.service._cancelled(jid):
                    self.service._finish_batch_job(jid, "cancelled", summary="已结算退出")
                    done_ev.set()
                    return
                time.sleep(0.05)

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        self.assertEqual(len(self.service.running_jobs()), 1)
        out = self.service.shutdown_jobs(wait_seconds=3.0)
        self.assertEqual(out["cancelled"], [jid])
        self.assertEqual(out["remaining"], [])
        self.assertTrue(done_ev.is_set())
        self.assertEqual(self.service.job(jid)["status"], "cancelled")

    def test_auto_complete_all_handles_basic_scoop_open_ended_fill_blank(self) -> None:
        from types import SimpleNamespace
        from kedaibiao.api.service import Viewer
        from kedaibiao.core.models import Course
        from kedaibiao.platforms.unipus import duration as duration_mod
        from kedaibiao.tasks.llm import LLMAnswerer

        self.service.update_llm_config(
            Viewer(user_id=1, is_superadmin=True, username="admin"),
            {
                "base_url": "https://llm.example.invalid/v1",
                "api_key": "sk-test-fake",
                "model": "test-model",
            },
        )

        submitted_overrides: list[Any] = []
        fake_client = SimpleNamespace(
            session=SimpleNamespace(open_id="open-sa", app_user_id="user-sa"),
            auth_headers=lambda app: {"X-AN": "tok-sa"},
        )

        async def fake_list_courses(adapter_self: Any) -> list[Course]:
            return [Course(
                remote_id="book-sa",
                name="测试班 · 综合教程2",
                raw={
                    "class_name": "测试班",
                    "class_id": "cls-sa",
                    "course_instance_id": "c-sa",
                    "course_resource_id": "1",
                    "activated": True,
                    "finish_point_num": 0,
                    "total_point_num": 1,
                },
            )]

        async def fake_ledger(adapter_self: Any, course: Course) -> dict[str, Any]:
            import time as _t
            return {
                "items": [],
                "plan": {"archived": False, "cycleEnd": int((_t.time() + 86400) * 1000), "children": []},
            }

        async def fake_tree(adapter_self: Any, course: Course, **kwargs: Any) -> dict[str, Any]:
            return {
                "instance_id": "c-sa",
                "page_base": "https://ucontent.unipus.cn/c-sa",
                "activated": True,
                "required_count": 1,
                "group_count": 1,
                "study_record": {"required_seconds": 3600.0},
                "grade": {"course_require_hours": 1.0},
                "units": [{
                    "id": "u1",
                    "name": "U4",
                    "groups": [{
                        "id": "6afff51c9020ec6",
                        "name": "Self-assessment",
                        "unit_id": "u1",
                        "unit_name": "U4",
                        "required": True,
                        "finished": False,
                        "assignment_id": "c-sa/6afff51c9020ec6",
                        "type": "basic-scoop-content",
                        "type_label": "阅读/内容",
                        "needs_answer": False,
                    }],
                }],
            }

        async def fake_plan(adapter_self: Any, aid: str) -> dict[str, Any]:
            return {
                "submittable": True,
                "blockers": [],
                "questions": [{
                    "index": 0,
                    "instanceId": "1189485978540228610",
                    "kind": "fill-blank",
                    "child_count": 2,
                    "has_standard_answer": False,
                    "needs_answer": True,
                    "wants_text": True,
                    "stem": "List major difficulties.",
                    "full_stem": "List major difficulties.\nContent | Commenting | ____1____\nLanguage | Vocab | ____2____",
                }],
            }

        async def fake_submit(adapter_self: Any, aid: str, *, answer_overrides: Any = None) -> dict[str, Any]:
            submitted_overrides.append((aid, answer_overrides))
            return {"code": 0, "ok": True}

        async def fake_complete(llm_self: Any, system: str, user: str, *, max_tokens: int = 1200) -> str:
            return "Organizing ideas\nChoosing accurate words"

        async def fake_sr_summary(*args: Any, **kwargs: Any) -> dict[str, Any]:
            return {"duration": 3600.0, "units": []}

        with (
            mock.patch.object(NativeBatchAdapter, "client", return_value=fake_client, create=True),
            mock.patch.object(NativeBatchAdapter, "list_courses", fake_list_courses),
            mock.patch.object(NativeBatchAdapter, "native_grade_ledger", fake_ledger, create=True),
            mock.patch.object(NativeBatchAdapter, "native_course_tree", fake_tree, create=True),
            mock.patch.object(NativeBatchAdapter, "native_plan", fake_plan),
            mock.patch.object(NativeBatchAdapter, "native_submit", fake_submit),
            mock.patch.object(LLMAnswerer, "complete", fake_complete),
            mock.patch.object(duration_mod, "read_study_total", fake_sr_summary),
        ):
            job = self.service.start_unipus_auto_complete_all(NATIVE, confirm=True)
            self.assertTrue(self.service.wait_for_idle(timeout=5.0))

        done = self.service.job(job["job_id"])
        self.assertEqual(done["status"], "done", done)
        self.assertEqual(done["counts"]["submitted"], 1)
        self.assertEqual(
            submitted_overrides,
            [("c-sa/6afff51c9020ec6", {"1189485978540228610": ["Organizing ideas", "Choosing accurate words"]})],
        )
