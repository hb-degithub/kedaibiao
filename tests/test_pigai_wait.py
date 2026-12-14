"""批改网「等分出超时」的补救逻辑（离线）。

用户要求：取不到分数时，能选「手动获取」或「继续等待 N 秒」。
这里锁后端的两半：
- 评分循环把 AnalysisTimeout 单独标成 stop_reason=timeout（不是 error，也不是失败）；
- wait_essay_grade 可重复等待：超时返回 timed_out=True（HTTP 200），出分返回快照。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kedaibiao.api.service import ConsoleError, ConsoleService, Viewer
from kedaibiao.platforms.pigai import grading
from kedaibiao.platforms.pigai.grade_loop import STOP_TIMEOUT

SUPER = Viewer(user_id=1, is_superadmin=True, username="admin")


def make_service(root: Path) -> ConsoleService:
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "local.toml").write_text(
        "[kedaibiao]\n"
        f'db_url = "sqlite:///{root}/w.db"\n'
        f'session_dir = "{root}/sessions"\n'
        'notify = "null"\n',
        encoding="utf-8",
    )
    return ConsoleService(root=root)


class FakeSnapshot:
    def __init__(self, score: float | None, graded: bool, state: str = "") -> None:
        self._score = score
        self.graded = graded
        self.raw_state = state

    def to_dict(self) -> dict:
        return {
            "score": self._score, "graded": self.graded,
            "raw_state": self.raw_state, "feedback_lines": [],
        }


class TestWaitEssayGrade(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.service = make_service(Path(self.tmp.name))
        # 绕开真实登录：_essay_http 返回假 adapter/runtime
        from types import SimpleNamespace

        adapter = SimpleNamespace(
            ctx=SimpleNamespace(client=lambda: object()),
            close=mock.AsyncMock(),
        )
        runtime = SimpleNamespace(close=lambda: None)
        patcher = mock.patch.object(
            ConsoleService, "_essay_http", lambda *a, **k: (adapter, runtime, None)
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_timeout_returns_timed_out_not_error(self) -> None:
        with mock.patch.object(
            grading, "wait_for_grade",
            side_effect=grading.AnalysisTimeout("等待分析超时（120s）"),
        ):
            out = self.service.wait_essay_grade("1000001", "9000001", timeout=120,
                                                viewer=SUPER)
        self.assertTrue(out["timed_out"])
        self.assertFalse(out["graded"])
        self.assertIn("等待分析超时", out["message"])
        self.assertIn("可以再等", out["message"])

    def test_success_returns_snapshot(self) -> None:
        async def fake_wait(*a, **k):
            return FakeSnapshot(92.0, True, "已批改")

        with mock.patch.object(grading, "wait_for_grade", fake_wait):
            out = self.service.wait_essay_grade("1000001", "9000001", timeout=60,
                                                viewer=SUPER)
        self.assertFalse(out["timed_out"])
        self.assertEqual(out["score"], 92.0)
        self.assertTrue(out["graded"])

    def test_not_graded_is_not_an_error(self) -> None:
        async def fake_wait(*a, **k):
            return FakeSnapshot(None, False, "分析中")

        with mock.patch.object(grading, "wait_for_grade", fake_wait):
            out = self.service.wait_essay_grade("1000001", "", timeout=30, viewer=SUPER)
        self.assertFalse(out["timed_out"])
        self.assertFalse(out["graded"])
        self.assertEqual(out["raw_state"], "分析中")

    def test_bounds_and_required(self) -> None:
        with self.assertRaises(ConsoleError):
            self.service.wait_essay_grade("", "", viewer=SUPER)
        with self.assertRaises(ConsoleError):
            self.service.wait_essay_grade("1", "", timeout=1, viewer=SUPER)
        with self.assertRaises(ConsoleError):
            self.service.wait_essay_grade("1", "", timeout=99999, viewer=SUPER)

    def test_only_pigai_supported(self) -> None:
        with self.assertRaises(ConsoleError) as ctx:
            self.service.wait_essay_grade("1", platform="itest", viewer=SUPER)
        self.assertEqual(ctx.exception.status, 501)


class TestGradeLoopTimeout(unittest.TestCase):
    def test_timeout_reason_is_distinct(self) -> None:
        """AnalysisTimeout 必须落到 STOP_TIMEOUT，而不是 STOP_ERROR。"""

        from kedaibiao.platforms.pigai import grade_loop as gl

        self.assertEqual(STOP_TIMEOUT, "timeout")
        self.assertNotEqual(gl.STOP_TIMEOUT, gl.STOP_ERROR)


class TestStartGradeLoopTimeoutParam(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.service = make_service(Path(self.tmp.name))

    def test_bad_timeout_rejected(self) -> None:
        with self.assertRaises(ConsoleError) as ctx:
            self.service.start_grade_loop(
                "pigai", "1000001", target_score=90, analysis_timeout=5, viewer=SUPER
            )
        self.assertEqual(ctx.exception.status, 400)

    def test_job_records_timeout(self) -> None:
        with mock.patch.object(ConsoleService, "_resolve_login",
                               lambda *a, **k: (None, None)), \
             mock.patch.object(ConsoleService, "_run_grade_loop", autospec=True):
            job = self.service.start_grade_loop(
                "pigai", "1000001", target_score=90, analysis_timeout=300, viewer=SUPER
            )
        self.assertEqual(job["analysis_timeout"], 300.0)


if __name__ == "__main__":
    unittest.main()


class _Text:
    def __init__(self, text: str) -> None:
        self._text = text

    def text(self) -> str:
        return self._text


class _PollHTTP:
    """假 HTTP：``process`` 一直回「分析中 + sleep 12000ms」。"""

    def __init__(self, states: list[str] | None = None) -> None:
        self.calls = 0
        self.states = list(states or [])

    async def request(self, method: str, path: str, **kwargs: object) -> _Text:
        self.calls += 1
        state = self.states.pop(0) if self.states else "doing"
        if state in ("ok", "done"):
            return _Text('{"s":"ok"}')
        return _Text('{"s":"' + state + '","sleep":12000}')


class TestFastEarlyPolling(unittest.IsolatedAsyncioTestCase):
    """平台建议 12 秒一轮，但头几次探密一点能更早拿到分。"""

    async def test_first_polls_are_capped_then_follow_server(self) -> None:
        sleeps: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        # 第 6 次轮询才完成：足够看到「前 3 次提速 + 之后回落到 12s」
        http = _PollHTTP(states=["doing"] * 5 + ["ok"])
        with mock.patch.object(grading.asyncio, "sleep", fake_sleep):
            await grading.poll_analysis(http, base="https://www.pigai.org",
                                        rid="R", key="K", timeout=999)

        self.assertTrue(sleeps, "至少要睡一次")
        fast = sleeps[: grading.FAST_POLLS]
        self.assertTrue(all(s <= grading.FAST_POLL_CAP for s in fast),
                        f"前 {grading.FAST_POLLS} 次该被压到 {grading.FAST_POLL_CAP}s：{fast}")
        if len(sleeps) > grading.FAST_POLLS:
            self.assertEqual(sleeps[grading.FAST_POLLS], 12.0,
                             "之后回到服务端建议的节奏")

    async def test_fast_polls_can_be_disabled(self) -> None:
        sleeps: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        http = _PollHTTP(states=["doing", "ok"])
        with mock.patch.object(grading.asyncio, "sleep", fake_sleep), \
             mock.patch.object(grading, "FAST_POLLS", 0):
            await grading.poll_analysis(http, base="", rid="R", key="K", timeout=999)

        self.assertEqual(sleeps[0], 12.0, "关掉提速后完全按服务端节奏")


class TestResumeKeySkipsTrigger(unittest.IsolatedAsyncioTestCase):
    """超时延长时用旧 key 续等，不重复触发分析。"""

    async def test_resume_key_does_not_call_start_analysis(self) -> None:
        http = _PollHTTP(states=["ok"])
        triggered: list[str] = []

        async def fake_start(*a: object, **k: object) -> str:
            triggered.append("start")
            return "K-NEW"

        class _Adapter:
            async def list_finished_essays(self) -> list[object]:
                return []

        async def fake_fetch(*a: object, **k: object) -> object:
            return FakeSnapshot(91.0, True, "已批改")

        with mock.patch.object(grading, "start_analysis", fake_start), \
             mock.patch.object(grading, "fetch_snapshot", fake_fetch):
            snap = await grading.wait_for_grade(
                _Adapter(), http, base="", rid="R", eid="E", timeout=5,
                resume_key="K-OLD",
            )

        self.assertEqual(triggered, [], "续等不该再触发 processStartIcomet")
        self.assertTrue(snap.graded)


class TestAutoExtendAfterTimeout(unittest.IsolatedAsyncioTestCase):
    """等分超时后自动再等一轮；延长期间出分就按正常结果继续。"""

    async def test_extends_once_then_succeeds(self) -> None:
        from kedaibiao.platforms.pigai.grade_loop import GradeLoop
        calls: list[float] = []

        async def wait(*a: object, **k: object) -> object:
            calls.append(float(k.get("timeout") or 0))
            if len(calls) == 1:
                raise grading.AnalysisTimeout("等待分析超时（180s）")
            snap = FakeSnapshot(93.0, True, "已批改")
            snap.raw_state = "已批改"
            return snap

        async def no_score(*a: object, **k: object) -> object:
            return FakeSnapshot(None, False, "分析中")

        async def fetch(*a: object, **k: object) -> object:
            return FakeSnapshot(None, False, "分析中")

        class _Adapter:
            submits = 0

            async def submit(self, assignment: object, answers: object) -> object:
                from types import SimpleNamespace
                self.submits += 1
                return SimpleNamespace(ok=True, message="ok", raw={"eid": "E-OLD"})

            async def list_finished_essays(self) -> list[object]:
                # 没有旧稿：直接进「提交初始正文 → 等分」的分支，
                # 这才是超时延长要覆盖的路径（旧稿取分是另一条路）
                return []

            async def list_pending_assignments(self) -> list[object]:
                from kedaibiao.core.models import Assignment
                return [Assignment(remote_id="R", title="T")]

        async def rewrite(snap: object, essay: str, n: int) -> str:
            return "v1"

        loop = GradeLoop(adapter=_Adapter(), http=object(), base="",
                         target_score=90, max_attempts=1, rewrite=rewrite)
        events: list[dict] = []
        loop.on_event = events.append

        with mock.patch.object(grading, "wait_for_grade", wait), \
             mock.patch.object(grading, "fetch_snapshot", fetch):
            result = await loop.run(rid="R", topic="T", initial_essay="v0")

        kinds = [e["kind"] for e in events]
        self.assertIn("attempt.extending", kinds, "超时后应当自动延长一轮")
        self.assertEqual(result.stop_reason, "reached", "延长期间拿到分就不算超时")
        self.assertEqual(result.best_score, 93.0, f"calls={calls}")


class TestExistingEssayAlsoExtends(unittest.IsolatedAsyncioTestCase):
    """旧稿取分超时也走「抢救 + 自动延长」，不要一超时就整轮结束。"""

    async def test_existing_pending_extends_then_scores(self) -> None:
        from kedaibiao.platforms.pigai.grade_loop import GradeLoop
        from kedaibiao.platforms.pigai.protocol import EssayRow

        calls = {"wait": 0}

        async def wait(*a: object, **k: object) -> object:
            calls["wait"] += 1
            if calls["wait"] == 1:
                raise grading.AnalysisTimeout("等待分析超时（180s）")
            return FakeSnapshot(96.0, True, "已批改")

        async def fetch(*a: object, **k: object) -> object:
            return FakeSnapshot(None, False, "分析中")

        class _Adapter:
            async def submit(self, assignment: object, answers: object) -> object:
                raise AssertionError("拿到分之前不该提交")

            async def list_finished_essays(self) -> list[object]:
                return [EssayRow(rid="R", eid="E-OLD", title="T", score_raw="未截止")]

        loop = GradeLoop(adapter=_Adapter(), http=object(), base="",
                         target_score=90, max_attempts=1, rewrite=None)
        events: list[dict] = []
        loop.on_event = events.append

        with mock.patch.object(grading, "wait_for_grade", wait), \
             mock.patch.object(grading, "fetch_snapshot", fetch):
            result = await loop.run(rid="R", topic="T", initial_essay="v0")

        kinds = [e["kind"] for e in events]
        self.assertIn("attempt.extending", kinds)
        self.assertEqual(result.stop_reason, "reached", "延长后拿到 96 分")
        self.assertEqual(result.best_score, 96.0)


class TestPigaiLookupByRid(unittest.TestCase):
    """验证批改网按作文号搜索（含未添加到列表的新作文号）与提交透传标题。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.service = make_service(Path(self.tmp.name))

    def test_lookup_unadded_rid_and_url_normalization(self) -> None:
        from types import SimpleNamespace
        from kedaibiao.platforms.pigai.protocol import WritePage

        seen: list[str] = []

        class _Adapter:
            async def fetch_assignment_by_rid(self, rid: str) -> WritePage:
                seen.append(rid)
                return WritePage(
                    rid=rid,
                    eid="",
                    title="新学期自由练习作文",
                    requirement="Write an essay of 120-180 words on AI in education.",
                    word_range="120~180",
                    full_marks=100.0,
                    deadline="2026-12-30 23:59",
                    server_time="2026-12-09 17:40:00",
                    essay_text="",
                    no_paste=True,
                )

            async def list_finished_essays(self) -> list[object]:
                return []

            async def list_pending_assignments(self) -> list[object]:
                return []

            async def close(self) -> None:
                pass

        runtime = SimpleNamespace(close=lambda: None)
        with mock.patch.object(
            ConsoleService, "_essay_http", lambda *a, **k: (_Adapter(), runtime, None)
        ):
            out = self.service.lookup_essay(
                "https://www.pigai.org/index.php?c=write&a=searchReq&rid=3475878",
                viewer=SUPER,
            )

        self.assertEqual(seen, ["3475878"])
        self.assertEqual(out["rid"], "3475878")
        self.assertEqual(out["title"], "新学期自由练习作文")
        self.assertEqual(out["in_list"], "unadded")
        self.assertEqual(out["word_range"], "120~180")
        self.assertFalse(out["done"])
        self.assertIn("AI in education", out["requirement"])

    def test_lookup_missing_rid_returns_404(self) -> None:
        from types import SimpleNamespace
        from kedaibiao.platforms.pigai.parse import EssayNotFoundError

        class _Adapter:
            async def fetch_assignment_by_rid(self, rid: str) -> object:
                raise EssayNotFoundError("批改网提示：未找到该作文")

            async def close(self) -> None:
                pass

        runtime = SimpleNamespace(close=lambda: None)
        with mock.patch.object(
            ConsoleService, "_essay_http", lambda *a, **k: (_Adapter(), runtime, None)
        ):
            with self.assertRaises(ConsoleError) as ctx:
                self.service.lookup_essay("9999999999", viewer=SUPER)
        self.assertEqual(ctx.exception.status, 404)
        self.assertEqual(ctx.exception.kind, "not_found")
        self.assertIn("9999999999", str(ctx.exception))

    def test_grade_loop_preserves_title_for_unadded_rid(self) -> None:
        import asyncio
        from kedaibiao.core.models import SubmissionResult
        from kedaibiao.platforms.pigai.grade_loop import GradeLoop

        submitted_titles: list[str] = []

        class _Adapter:
            async def list_pending_assignments(self) -> list[object]:
                return []

            async def list_finished_essays(self) -> list[object]:
                return []

            async def submit(self, assignment: object, answers: object) -> SubmissionResult:
                submitted_titles.append(str(getattr(assignment, "title", "")))
                return SubmissionResult(
                    assignment_id=str(getattr(assignment, "remote_id", "")),
                    ok=True,
                    message="ok",
                    raw={"eid": "E-UNADDED"},
                )

        async def fake_wait(*a: object, **k: object) -> object:
            return FakeSnapshot(93.5, True, "已批改")

        loop = GradeLoop(
            adapter=_Adapter(), http=object(), base="",
            target_score=90, max_attempts=1, rewrite=None,
        )
        with mock.patch.object(grading, "wait_for_grade", fake_wait):
            res = asyncio.run(
                loop.run(rid="3475878", topic="未添加作文标题", initial_essay="Hello world essay text.")
            )
        self.assertEqual(res.stop_reason, "reached")
        self.assertEqual(submitted_titles, ["未添加作文标题"])


class TestPigaiFeedbackAndForceAnalysis(unittest.TestCase):
    """验证真实批注筛选、空 eid 保护、force_analysis 与题目要求注入。"""

    def test_feedback_lines_prioritize_errors_and_filter_confusion_noise(self) -> None:
        anns = [
            grading.Annotation(
                level="error_trp",
                cate="confusion",
                message=f"易混词汇: place{i}, position, post 均有“职位”之意。",
                sentence=f"Sentence {i}.",
            )
            for i in range(15)
        ] + [
            grading.Annotation(
                level="error_trp",
                cate="i_tip.also",
                message="动名搭配 understand...culture 在语料库中出现过",
                sentence="We understand culture.",
            ),
            grading.Annotation(
                level="warn",
                cate="w_pron.case.prp_to_prp$",
                message="人称代词有主宾格之分，注意<b>us</b>的&nbsp;格。",
                sentence="\u200bTravel does not show us differences.",
            ),
            grading.Annotation(
                level="error",
                cate="e_trp.von",
                message="请检查<b>pointing mistakes</b>。",
                sentence="Instead of pointing mistakes.",
            ),
            grading.Annotation(
                level="error_trp",
                cate="i_suggest.word",
                message="convention/tradition与<b>custom</b>意思相近，可参考学习。",
                sentence="Local custom matters.",
            ),
        ]
        snap = grading.EssaySnapshot(rid="3475878", eid="239127473", annotations=anns)
        lines = snap.feedback_lines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith("[e_trp.von]"))
        self.assertIn("Instead of pointing mistakes.", lines[0])
        self.assertTrue(lines[1].startswith("[w_pron.case.prp_to_prp$]"))
        self.assertNotIn("&nbsp;", lines[1])
        self.assertNotIn("\u200b", lines[1])
        self.assertTrue(lines[2].startswith("[i_suggest.word]"))
        joined = "\n".join(lines)
        self.assertNotIn("confusion", joined)
        self.assertNotIn("i_tip.also", joined)

    def test_empty_eid_short_circuits_without_hitting_adapter(self) -> None:
        import asyncio

        class _BoomAdapter:
            async def list_finished_essays(self) -> list[object]:
                raise AssertionError("空 eid 不应读列表")

            async def fetch_essay_detail(self, rid: str, eid: str) -> object:
                raise AssertionError("空 eid 不应读详情")

        snap1 = asyncio.run(grading.fetch_snapshot(_BoomAdapter(), rid="3475878", eid=""))
        snap2 = asyncio.run(
            grading.wait_for_grade(_BoomAdapter(), object(), base="", rid="3475878", eid="")
        )
        self.assertFalse(snap1.graded)
        self.assertEqual(snap1.raw_state, "未提交")
        self.assertFalse(snap2.graded)
        self.assertIn("尚未提交", snap2.analysis_error)

    def test_force_analysis_skips_stale_graded_shortcut_and_loop_passes_it(self) -> None:
        import asyncio
        from kedaibiao.core.models import SubmissionResult
        from kedaibiao.platforms.pigai.grade_loop import GradeLoop

        fetch_calls: list[str] = []
        started: list[str] = []

        async def fake_fetch(adapter: object, *, rid: str, eid: str) -> grading.EssaySnapshot:
            fetch_calls.append(eid)
            # 第一次本来已经有旧分（如果没开 force_analysis 会误短路返回 70）
            score = 70.0 if len(fetch_calls) == 1 and not started else 92.0
            return grading.EssaySnapshot(rid=rid, eid=eid, score=score, full_marks=100.0)

        async def fake_start(http: object, *, base: str, rid: str, eid: str) -> str:
            started.append(eid)
            return "K-NEW"

        async def fake_poll(*a: object, **k: object) -> bool:
            return True

        with (
            mock.patch.object(grading, "fetch_snapshot", fake_fetch),
            mock.patch.object(grading, "start_analysis", fake_start),
            mock.patch.object(grading, "poll_analysis", fake_poll),
            mock.patch.object(asyncio, "sleep", mock.AsyncMock()),
        ):
            snap = asyncio.run(
                grading.wait_for_grade(
                    object(), object(), base="", rid="R1", eid="E1", force_analysis=True
                )
            )
        self.assertEqual(started, ["E1"])
        self.assertEqual(snap.score, 92.0)

        # 验证 GradeLoop 提交后传 force_analysis=True 并发出带 record 的 attempt.graded 事件
        seen_force: list[bool] = []
        events: list[dict[str, object]] = []

        class _Adapter:
            async def list_pending_assignments(self) -> list[object]:
                return []

            async def list_finished_essays(self) -> list[object]:
                return []

            async def submit(self, assignment: object, answers: object) -> SubmissionResult:
                return SubmissionResult(
                    assignment_id="R1", ok=True, message="ok", raw={"eid": "E1"}
                )

        async def capture_wait(*a: object, **k: object) -> grading.EssaySnapshot:
            seen_force.append(bool(k.get("force_analysis")))
            return grading.EssaySnapshot(rid="R1", eid="E1", score=94.0, full_marks=100.0)

        loop = GradeLoop(
            adapter=_Adapter(), http=object(), base="",
            target_score=90, max_attempts=1, on_event=events.append,
        )
        with mock.patch.object(grading, "wait_for_grade", capture_wait):
            res = asyncio.run(loop.run(rid="R1", topic="T", initial_essay="Hello world essay."))
        self.assertEqual(seen_force, [True])
        self.assertEqual(res.stop_reason, "reached")
        graded_ev = [e for e in events if e.get("kind") == "attempt.graded"]
        self.assertEqual(len(graded_ev), 1)
        self.assertIsInstance(graded_ev[0].get("record"), dict)

    def test_rewrite_prompt_includes_requirement_and_latest_eid_fallback(self) -> None:
        from kedaibiao.platforms.pigai.grade_loop import build_rewrite_prompt
        from kedaibiao.platforms.pigai.protocol import WritePage

        snap = grading.EssaySnapshot(rid="900001", eid="90000001", score=83.0, full_marks=100.0)
        prompt = build_rewrite_prompt(
            topic="大学英语写作练习 - Unit 2",
            requirement="Directions: How Traveling Broadens Our Understanding of Different Cultures. 120-150 words.",
            word_range="100~300",
            essay="Short draft.",
            snapshot=snap,
            attempt=2,
        )
        self.assertIn("题目要求：Directions: How Traveling Broadens", prompt)

        class _PageOnlyAdapter:
            async def list_finished_essays(self) -> list[object]:
                return []

            async def fetch_assignment_by_rid(self, rid: str) -> WritePage:
                return WritePage(rid=rid, eid="E-PAGE-FALLBACK", title="T", requirement="R")

        self.assertEqual(ConsoleService._latest_eid(_PageOnlyAdapter(), "900001"), "E-PAGE-FALLBACK")
