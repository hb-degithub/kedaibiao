"""学习通已完成考试成绩、iTEST 历史记录与成绩、批改网成绩透出回归测试（全离线）。"""

from __future__ import annotations

import asyncio
import json
import unittest
from typing import Any

from kedaibiao.api import actions as api_actions
from kedaibiao.core.models import Course, Credentials
from kedaibiao.net.http import HttpClient, Response
from kedaibiao.platforms.base import AdapterContext
from kedaibiao.platforms.chaoxing import ChaoxingAdapter, endpoints as cx_endpoints, quiz as cx_quiz
from kedaibiao.platforms.itest.adapter import ItestAdapter
from kedaibiao.platforms.itest.client import parse_exam_list
from kedaibiao.platforms.pigai import protocol as pigai_protocol
from kedaibiao.platforms.pigai.adapter import PigaiAdapter
from tests.test_chaoxing_adapter import FakeTransport as CxFakeTransport
from tests.test_itest_adapter import _json as itest_json
from tests.test_itest_adapter import make_adapter as make_itest_adapter
from tests.test_net import FakeTransport as NetFakeTransport


class TestChaoxingExamLookAndScores(unittest.TestCase):
    def test_parse_exam_look_scores_and_meta(self) -> None:
        html = (
            "<html><body><div>交卷成功 本次成绩88.5分 最终成绩95.0分 "
            "领取时间：2026-06-07 14:26 提交时间：2026-06-07 14:38 "
            "考试用时：12 分钟 提交方式：学生交卷 "
            "本次考试允许重考9次，已重考2次</div></body></html>"
        )
        info = cx_quiz.parse_exam_look(html)
        self.assertEqual(info["score"], 95.0)
        self.assertEqual(info["final_score"], 95.0)
        self.assertEqual(info["attempt_score"], 88.5)
        self.assertEqual(info["score_text"], "95 分")
        self.assertEqual(info["score_note"], "")
        self.assertEqual(info["receive_time"], "2026-06-07 14:26")
        self.assertEqual(info["submit_time"], "2026-06-07 14:38")
        self.assertEqual(info["used_time"], "12 分钟")
        self.assertEqual(info["attempts_remaining"], 7)

    def test_parse_exam_look_hidden_score_reason(self) -> None:
        html = (
            "<html><body><div>交卷成功 领取时间：2026-05-06 08:08 "
            "提交时间：2026-05-06 08:16 考试用时：7 分钟 本试卷考后不允许查看</div></body></html>"
        )
        info = cx_quiz.parse_exam_look(html)
        self.assertIsNone(info["score"])
        self.assertEqual(info["score_text"], "")
        self.assertEqual(info["score_note"], "考后不允许查看")
        self.assertEqual(info["submit_time"], "2026-05-06 08:16")

    def test_parse_exam_list_total_pages(self) -> None:
        html = '<script>$("#page").paging({currentPage: 1, pageNum: 3});</script>'
        self.assertEqual(cx_quiz.parse_exam_list_total_pages(html), 3)
        self.assertEqual(cx_quiz.parse_exam_list_total_pages("<div>no pager</div>"), 1)

    def test_http_exam_list_pagination_and_look_enrichment(self) -> None:
        page1 = (
            '<script>var loginUrl="/login";</script>'
            '<div class="bottomList"><ul>'
            '<li><div onclick="viewExamAnswer(\'101\',\'901\')">'
            '<p class="overHidden2">第一场测验</p><p class="status">已完成</p></div></li>'
            '<li><div onclick="viewExamAnswer(\'102\',\'902\')">'
            '<p class="overHidden2">第二场测验</p><p class="status">已完成</p></div></li>'
            "</ul></div>"
            '<script>$("#page").paging({currentPage: 1, pageNum: 2});</script>'
        )
        page2 = (
            '<div class="bottomList"><ul>'
            '<li><div onclick="viewExamAnswer(\'103\',\'903\')">'
            '<p class="overHidden2">第三场测验</p><p class="status">已完成</p></div></li>'
            "</ul></div>"
        )
        look_901 = "<html><script>var login=0;</script><body>本次成绩92.0分 最终成绩92.0分 提交时间：2026-06-01 10:00</body></html>"
        look_902 = "<html><body>提交时间：2026-06-02 10:00 本试卷考后不允许查看</body></html>"
        look_903 = "<html><body>本次成绩100.0分 最终成绩100.0分</body></html>"

        transport = CxFakeTransport(
            {
                "pageNum=1": (200, page1),
                "pageNum=2": (200, page2),
                "examAnswerId=901": (200, look_901),
                "examAnswerId=902": (200, look_902),
                "examAnswerId=903": (200, look_903),
            }
        )
        adapter = ChaoxingAdapter(AdapterContext(http=HttpClient(transport)))
        course = Course(
            remote_id="200:300",
            name="高等数学",
            raw={"courseid": "200", "clazzid": "300", "cpi": "400", "enc": ""},
        )
        items = asyncio.run(adapter.list_course_exams(course, enrich_scores=True))
        self.assertEqual([it.title for it in items], ["第一场测验", "第二场测验", "第三场测验"])
        self.assertEqual(items[0].score, 92.0)
        self.assertEqual(items[0].score_text, "92 分")
        self.assertEqual(items[0].submit_time, "2026-06-01 10:00")
        self.assertIsNone(items[1].score)
        self.assertEqual(items[1].score_note, "考后不允许查看")
        self.assertEqual(items[2].score, 100.0)


class TestItestHistoryAndScores(unittest.IsolatedAsyncioTestCase):
    def test_parse_exam_list_extracts_score_from_view_bean(self) -> None:
        payload = {
            "code": 0,
            "rs": {
                "data": [
                    {
                        "ksdId": 1103053383,
                        "ksName": "单元作业-B2U6",
                        "finish": 2,
                        "viewScore": True,
                        "score": None,
                        "ansSubmitTimeStr": "2026-11-24 09:55:00",
                        "canKaoshiJudgeBean": {
                            "stuCanEnterKaoshi": False,
                            "kaoshiStatusInfo": "已结束",
                        },
                        "canViewKaojuanJudgeBean": {
                            "stuCanViewScore": True,
                            "scoreText": "107.11",
                            "scoreReason": "成功交卷",
                            "kaojuanReason": '<a href="/utest/itest/biz/exam/papershow/showPaper?epid=1103053383">查看报告</a>',
                        },
                    },
                    {
                        "ksdId": 1109269110,
                        "ksName": "单元作业-B3U2",
                        "finish": 2,
                        "viewScore": False,
                        "score": None,
                        "canKaoshiJudgeBean": {
                            "stuCanEnterKaoshi": False,
                            "kaoshiStatusInfo": "已交卷",
                        },
                        "canViewKaojuanJudgeBean": {
                            "stuCanViewScore": False,
                            "scoreText": "",
                            "scoreReason": "成功交卷",
                        },
                    },
                ]
            },
        }
        entries = parse_exam_list(payload, history=True)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0].score, 107.11)
        self.assertEqual(entries[0].score_text, "107.11 分")
        self.assertEqual(entries[0].submitted_at, "2026-11-24 09:55:00")
        self.assertTrue(entries[0].report_url.endswith("epid=1103053383"))
        self.assertTrue(entries[0].history)
        self.assertIsNone(entries[1].score)
        self.assertEqual(entries[1].score_note, "暂未公布成绩")

    async def test_list_exams_merges_pending_and_paginated_history(self) -> None:
        class PagedItestTransport:
            def __init__(self) -> None:
                self.calls: list[dict[str, Any]] = []
                self.cookies = None

            async def request(
                self,
                method: str,
                url: str,
                *,
                headers: dict[str, str] | None = None,
                body: bytes | None = None,
                timeout: float = 15.0,
            ) -> Response:
                req = json.loads((body or b"{}").decode("utf-8"))
                self.calls.append(req)
                if not req.get("history"):
                    data = [{"ksdId": "2001", "ksName": "待考单元", "finish": 0}]
                    return itest_json({"code": 0, "rs": {"totalPage": 1, "data": data}})
                page = int(req.get("curPage") or 1)
                if page == 1:
                    data = [
                        {
                            "ksdId": "1001",
                            "ksName": "历史单元1",
                            "finish": 2,
                            "canViewKaojuanJudgeBean": {"scoreText": "85.5"},
                        }
                    ]
                    return itest_json({"code": 0, "rs": {"totalPage": 2, "data": data}})
                data = [
                    {
                        "ksdId": "1002",
                        "ksName": "历史单元2",
                        "finish": 2,
                        "canViewKaojuanJudgeBean": {"scoreText": "92"},
                    }
                ]
                return itest_json({"code": 0, "rs": {"totalPage": 2, "data": data}})

        transport = PagedItestTransport()
        adapter = ItestAdapter(AdapterContext(http=HttpClient(transport)))
        course = (await adapter.list_courses())[0]
        items = await adapter.list_assignments(course)
        self.assertEqual([a.remote_id for a in items], ["2001", "1001", "1002"])
        self.assertEqual(items[1].raw.get("score_text"), "85.5 分")
        self.assertEqual(items[2].raw.get("score_text"), "92 分")

        # 通用作业行应直接带出成绩，且 detail 不触发 fetch_questions 报错
        table_res = await api_actions._generic_assignments(adapter, {})
        scores_by_id = {r["id"]: r["score"] for r in table_res["rows"]}
        self.assertEqual(scores_by_id["1001"], "85.5 分")
        self.assertEqual(scores_by_id["1002"], "92 分")

        detail_res = await api_actions._generic_assignment_detail(
            adapter, {"assignment_id": "1001"}
        )
        score_field = next(f for f in detail_res["fields"] if f["label"] == "成绩")
        self.assertEqual(score_field["value"], "85.5 分")

    async def test_itest_history_action_registered_and_runs(self) -> None:
        api_actions.load_builtin_actions()
        self.assertTrue(api_actions.has_action("itest", "history"))
        adapter, _ = make_itest_adapter(
            {
                "/student/exam/list": itest_json(
                    {
                        "code": 0,
                        "rs": {
                            "totalPage": 1,
                            "data": [
                                {
                                    "ksdId": "9001",
                                    "ksName": "期中测试",
                                    "finish": 2,
                                    "ansSubmitTimeStr": "2026-10-19 21:00:00",
                                    "canViewKaojuanJudgeBean": {"scoreText": "88"},
                                }
                            ],
                        },
                    }
                )
            }
        )
        from kedaibiao.platforms.itest.actions import _itest_history

        res = await _itest_history(adapter, {})
        self.assertEqual(len(res["rows"]), 1)
        self.assertEqual(res["rows"][0]["score"], "88 分")
        self.assertEqual(res["rows"][0]["submitted_at"], "2026-10-19 21:00:00")


class TestPigaiScoreExposure(unittest.IsolatedAsyncioTestCase):
    async def test_pigai_finished_score_reaches_assignment_row(self) -> None:
        from pathlib import Path

        fixtures = Path(__file__).resolve().parent / "fixtures" / "pigai"
        pending_html = (fixtures / "assignments_pending_row.html").read_bytes()
        done_html = (fixtures / "essays_done.html").read_bytes()
        detail_html = (fixtures / "essay_detail.html").read_bytes()
        transport = NetFakeTransport(
            Response(status=200, url=pigai_protocol.BASE_URL + "/", body=pending_html),
            Response(status=200, url=pigai_protocol.BASE_URL + "/", body=done_html),
            Response(status=200, url=pigai_protocol.BASE_URL + "/", body=detail_html),
        )
        adapter = PigaiAdapter(AdapterContext(http=HttpClient(transport)))
        course = (await adapter.list_courses())[0]
        items = await adapter.list_assignments(course)
        finished = [a for a in items if a.finished]
        self.assertTrue(finished)
        rows = [
            api_actions._assignment_row(
                a, course_name=course.name, raw=a.raw or {}, with_state=False
            )
            for a in finished
        ]
        self.assertTrue(all(r["score"] for r in rows), f"批改网已完成作文应全部有成绩或状态：{rows}")
        self.assertTrue(any("分" in r["score"] for r in rows))


if __name__ == "__main__":
    unittest.main()
