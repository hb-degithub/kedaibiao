"""问卷星（wjx）解析、多题型作答校验、人工接管策略与 API 路由测试（全离线）。"""

from __future__ import annotations

import asyncio
import json
import unittest
from typing import Any

from kedaibiao.platforms.wjx.parser import (
    WjxUrlError,
    parse_survey_html,
    validate_wjx_url,
)
from kedaibiao.platforms.wjx.runner import build_fill_js
from kedaibiao.platforms.wjx.solver import (
    merge_human_answers,
    plan_answers,
    validate_answer_for_question,
)

SAMPLE_WJX_HTML = """<!DOCTYPE html>
<html>
<head><title>校园生活调查 - 问卷星</title></head>
<body>
<div id="htitle">校园生活调查</div>
<div id="divDesc">请如实填写以下问题</div>
<fieldset id="fieldset1">
  <div class="field" id="div1" topic="1" type="3" req="1">
    <div class="field-label">1. 你的年级是？<span class="req">*</span></div>
    <div class="ui-radio"><input type="radio" name="q1" value="1"><div class="label">大一</div></div>
    <div class="ui-radio"><input type="radio" name="q1" value="2"><div class="label">大二</div></div>
    <div class="ui-radio"><input type="radio" name="q1" value="3"><div class="label">其他</div><input type="text"></div>
  </div>
  <div class="field" id="div2" topic="2" type="4" req="1" minvalue="1" maxvalue="2">
    <div class="field-label">2. 常去的校园场所（最多选2项）</div>
    <div class="ui-checkbox"><input type="checkbox" name="q2" value="1"><div class="label">图书馆</div></div>
    <div class="ui-checkbox"><input type="checkbox" name="q2" value="2"><div class="label">操场</div></div>
    <div class="ui-checkbox"><input type="checkbox" name="q2" value="3"><div class="label">食堂</div></div>
  </div>
  <div class="field" id="div3" topic="3" type="1" req="1">
    <div class="field-label">3. 请输入您的姓名与学号</div>
    <input type="text" name="q3" id="q3">
  </div>
  <div class="field" id="div4" topic="4" type="2">
    <div class="field-label">4. 你对学校食堂有什么改进建议？</div>
    <textarea name="q4" id="q4"></textarea>
  </div>
  <div class="field" id="div5" topic="5" type="5" req="1">
    <div class="field-label">5. 校园网络满意度评分</div>
    <span class="scale-title">非常不满意</span>
    <div class="scale-rating">
      <a class="rate-off" val="1">1</a>
      <a class="rate-off" val="2">2</a>
      <a class="rate-off" val="3">3</a>
      <a class="rate-off" val="4">4</a>
      <a class="rate-off" val="5">5</a>
    </div>
    <span class="scale-title">非常满意</span>
  </div>
  <div class="field" id="div6" topic="6" type="6" req="1">
    <div class="field-label">6. 请评价以下服务</div>
    <table>
      <tr><th></th><th>不满意</th><th>一般</th><th>满意</th></tr>
      <tr rowindex="0"><td>宿管服务</td><td><input type="radio" name="q6_1" value="1"></td><td><input type="radio" name="q6_1" value="2"></td><td><input type="radio" name="q6_1" value="3"></td></tr>
      <tr rowindex="1"><td>图书馆服务</td><td><input type="radio" name="q6_2" value="1"></td><td><input type="radio" name="q6_2" value="2"></td><td><input type="radio" name="q6_2" value="3"></td></tr>
    </table>
  </div>
  <div class="field" id="div7" topic="7" type="7">
    <div class="field-label">7. 所在校区</div>
    <select id="q7"><option value="">请选择</option><option value="1">南校区</option><option value="2">北校区</option></select>
  </div>
  <div class="field" id="div8" topic="8" type="8">
    <div class="field-label">8. 每日自习意愿（0-100）</div>
    <input type="range" min="0" max="100" step="5" id="q8">
  </div>
  <div class="field" id="div9" topic="9" type="11">
    <div class="field-label">9. 按重要程度排序</div>
    <ul class="sort-list">
      <li itemvalue="1">价格</li>
      <li itemvalue="2">口味</li>
      <li itemvalue="3">卫生</li>
    </ul>
  </div>
</fieldset>
<fieldset id="fieldset2">
  <div class="field" id="div10" topic="10" type="13" req="1">
    <div class="field-label">10. 请上传学生证照片</div>
    <input type="file" id="q10">
  </div>
  <div class="field" id="div11" topic="11" type="1" req="1">
    <div class="field-label">11. 请在下方手写签名</div>
    <canvas width="300" height="120"></canvas>
  </div>
</fieldset>
</body>
</html>
"""


class TestWjxParser(unittest.TestCase):
    def test_validate_wjx_url(self) -> None:
        self.assertEqual(
            validate_wjx_url("https://www.wjx.cn/vm/abc123.aspx"),
            "https://www.wjx.cn/vm/abc123.aspx",
        )
        self.assertEqual(
            validate_wjx_url("https://ks.wjx.com/vm/eFZZ7wt.aspx#"),
            "https://ks.wjx.com/vm/eFZZ7wt.aspx#",
        )
        self.assertEqual(
            validate_wjx_url("ks.wjx.top/vj/xyz.aspx"),
            "https://ks.wjx.top/vj/xyz.aspx",
        )
        with self.assertRaises(WjxUrlError):
            validate_wjx_url("https://example.com/form")
        with self.assertRaises(WjxUrlError):
            validate_wjx_url("http://127.0.0.1:8765/api/overview")

    def test_parse_all_question_types_and_human_policy(self) -> None:
        survey = parse_survey_html(SAMPLE_WJX_HTML, url="https://www.wjx.cn/vm/test.aspx")
        self.assertEqual(survey.title, "校园生活调查")
        self.assertEqual(survey.page_count, 2)
        self.assertEqual(len(survey.questions), 11)

        by_topic = {q.topic: q for q in survey.questions}
        self.assertEqual(by_topic[1].kind, "single")
        self.assertTrue(by_topic[1].options[2].has_other_input)

        self.assertEqual(by_topic[2].kind, "multiple")
        self.assertEqual(by_topic[2].min_choices, 1)
        self.assertEqual(by_topic[2].max_choices, 2)

        # 个人隐私题（姓名+学号）必须自动交给用户
        self.assertEqual(by_topic[3].kind, "text")
        self.assertTrue(by_topic[3].needs_human)
        self.assertFalse(by_topic[3].page_manual)
        self.assertIn("个人", by_topic[3].human_reason)

        self.assertEqual(by_topic[4].kind, "textarea")
        self.assertFalse(by_topic[4].needs_human)

        self.assertEqual(by_topic[5].kind, "scale")
        self.assertEqual(len(by_topic[5].options), 5)
        self.assertEqual(by_topic[5].scale_min_label, "非常不满意")
        self.assertEqual(by_topic[5].scale_max_label, "非常满意")

        self.assertEqual(by_topic[6].kind, "matrix_single")
        self.assertEqual(len(by_topic[6].matrix_rows), 2)
        self.assertEqual(len(by_topic[6].options), 3)

        self.assertEqual(by_topic[7].kind, "select")
        self.assertEqual([o.label for o in by_topic[7].options], ["南校区", "北校区"])

        self.assertEqual(by_topic[8].kind, "slider")
        self.assertEqual(by_topic[8].min_value, 0.0)
        self.assertEqual(by_topic[8].max_value, 100.0)

        self.assertEqual(by_topic[9].kind, "sort")
        self.assertEqual(len(by_topic[9].options), 3)

        # 上传与手写签名必须标 page_manual=True
        self.assertEqual(by_topic[10].kind, "upload")
        self.assertTrue(by_topic[10].page_manual)
        self.assertEqual(by_topic[10].page, 2)

        self.assertEqual(by_topic[11].kind, "signature")
        self.assertTrue(by_topic[11].page_manual)

    def test_detect_closed_survey(self) -> None:
        s = parse_survey_html("<html><body><div>抱歉，该问卷已停止收集</div></body></html>")
        self.assertEqual(s.questions, [])
        self.assertIn("停止收集", s.blocked_reason)

    def test_parse_real_type9_multi_fill_table_labels(self) -> None:
        html = (
            "<div class='field' topic='1' id='div1' req='1' type='9'>"
            "<div class='field-label'><div class='topichtml'>基本信息：</div></div>"
            "<table class='matrix-rating'><tbody>"
            "<tr id='drv1_1t'><td><span class='itemTitleSpan'>姓名：</span></td></tr>"
            "<tr id='drv1_1'><td><span class='itemTitleSpan'>姓名：</span></td>"
            "<td><textarea id='q1_0' name='q1_0'></textarea></td></tr>"
            "<tr id='drv1_2'><td><span class='itemTitleSpan'>部门：</span></td>"
            "<td><textarea id='q1_1' name='q1_1'></textarea></td></tr>"
            "<tr id='drv1_3'><td><span class='itemTitleSpan'>员工编号:</span></td>"
            "<td><textarea id='q1_2' name='q1_2'></textarea></td></tr>"
            "</tbody></table></div>"
        )
        s = parse_survey_html(html, url="https://ks.wjx.com/vm/test.aspx")
        self.assertEqual(len(s.questions), 1)
        q = s.questions[0]
        self.assertEqual(q.kind, "multi_fill")
        self.assertEqual(q.blanks, ["姓名", "部门", "员工编号"])
        self.assertTrue(q.needs_human)
        self.assertFalse(q.page_manual)

    def test_parse_protocol_relative_images_and_ssrf_guard(self) -> None:
        from kedaibiao.platforms.wjx.solver import fetch_wjx_image_bytes

        html = (
            "<div class='field' topic='1' id='div1' type='3'>"
            "<div class='field-label'><div class='topichtml'>看图回答"
            "<img src='//pubnew.paperol.cn/2026/fig1.png'></div></div>"
            "<div class='ui-radio'><input type='radio' value='1'>"
            "<div class='label'><img src='/upload/optA.png'></div></div>"
            "</div>"
        )
        s = parse_survey_html(html, url="https://ks.wjx.com/vm/test.aspx")
        q = s.questions[0]
        self.assertIn("https://pubnew.paperol.cn/2026/fig1.png", q.images)
        self.assertEqual(q.options[0].images, ["https://ks.wjx.com/upload/optA.png"])
        # 内网/回环图片地址必须被代理拦截
        self.assertIsNone(fetch_wjx_image_bytes("http://127.0.0.1:8765/secret.png"))
        self.assertIsNone(fetch_wjx_image_bytes("http://localhost/secret.png"))


class TestWjxSolverAndFiller(unittest.IsolatedAsyncioTestCase):
    async def test_plan_answers_validates_types_and_hands_uncompletable_to_user(self) -> None:
        survey = parse_survey_html(SAMPLE_WJX_HTML, url="https://www.wjx.cn/vm/test.aspx")

        async def fake_llm(messages: list[dict[str, str]]) -> dict[str, Any]:
            # 故意把 div2 多选超上限（选 3 项，最大 2 项），验证自动退回用户
            return {
                "answers": [
                    {"qid": "div1", "answer": 2, "confidence": 0.95},
                    {"qid": "div2", "answer": [1, 2, 3], "confidence": 0.9},
                    {"qid": "div4", "answer": "增加菜品品类并保持保温", "confidence": 0.88},
                    {"qid": "div5", "answer": 4, "confidence": 0.9},
                    {"qid": "div6", "answer": {"1": 3, "2": 3}, "confidence": 0.9},
                    {"qid": "div7", "answer": 1, "confidence": 0.9},
                    {"qid": "div8", "answer": 75, "confidence": 0.85},
                    {"qid": "div9", "answer": [3, 2, 1], "confidence": 0.85},
                ]
            }

        plan = await plan_answers(survey, llm=fake_llm, mode="survey")
        by_id = {it.qid: it for it in plan.items}

        self.assertFalse(by_id["div1"].needs_human)
        self.assertEqual(by_id["div1"].answer, 2)

        # div2 超出 max_choices=2，应被校验拦截并交用户
        self.assertTrue(by_id["div2"].needs_human)
        self.assertIn("最多只能选择 2 项", by_id["div2"].reason)

        # div3 个人隐私题不送 LLM，直接交用户
        self.assertTrue(by_id["div3"].needs_human)
        self.assertFalse(by_id["div3"].page_manual)

        # div6 矩阵 / div8 滑块 / div9 排序均合法
        self.assertEqual(by_id["div6"].answer, {"1": 3, "2": 3})
        self.assertEqual(by_id["div8"].answer, 75.0)
        self.assertEqual(by_id["div9"].answer, [3, 2, 1])

        # div10 上传 / div11 签名仍为 page_manual
        self.assertTrue(by_id["div10"].page_manual)
        self.assertTrue(by_id["div11"].page_manual)
        self.assertEqual(plan.page_manual_count, 2)

        # 用户补齐 div2 与 div3 后，merge_human_answers 校验通过
        merged = merge_human_answers(
            survey,
            {
                "div1": 2,
                "div2": [1, 3],
                "div3": "测试同学 20250001",
                "div4": "增加菜品",
                "div5": 4,
                "div6": {"1": 3, "2": 3},
                "div7": 1,
                "div8": 75,
                "div9": [3, 2, 1],
            },
        )
        self.assertEqual(merged.required_missing_count, 0)
        self.assertEqual(merged.page_manual_count, 2)

        # 生成的填表 JS 包含对应 qid 与答案
        q_map = {q.qid: q for q in survey.questions}
        js = build_fill_js(merged.items[5], q_map["div6"])
        self.assertIn('"matrix_single"', js)
        self.assertIn('"div6"', js)

    def test_validate_answer_edge_cases(self) -> None:
        survey = parse_survey_html(SAMPLE_WJX_HTML)
        q8 = next(q for q in survey.questions if q.topic == 8)
        ok, _, _, reason = validate_answer_for_question(q8, 150)
        self.assertFalse(ok)
        self.assertIn("超出范围", reason)

    async def test_solver_calls_llm_complete_interface(self) -> None:
        """回归：LLMAnswerer 暴露的是 complete(system, user, max_tokens=...) 而非 _chat。"""
        survey = parse_survey_html(SAMPLE_WJX_HTML, url="https://ks.wjx.com/vm/test.aspx")
        calls: list[tuple[str, str, int]] = []

        class FakeLLMAnswerer:
            async def complete(self, system: str, user: str, *, max_tokens: int = 1200) -> str:
                calls.append((system, user, max_tokens))
                return json.dumps({"answers": [{"qid": "div1", "answer": 1, "confidence": 0.9}]})

        plan = await plan_answers(survey, llm=FakeLLMAnswerer(), mode="exam")
        self.assertTrue(calls)
        self.assertGreaterEqual(calls[0][2], 4000)
        q1 = next(it for it in plan.items if it.qid == "div1")
        self.assertEqual(q1.answer, 1)
        self.assertFalse(q1.needs_human)

    def test_service_start_wjx_job_registers_and_finishes(self) -> None:
        """回归：start_wjx_job 不能出现 NameError(uuid) 且能正常入队、执行并释放槽位。"""
        import tempfile
        import time
        from pathlib import Path
        from unittest.mock import patch

        from kedaibiao.api.service import ConsoleService

        survey = parse_survey_html(SAMPLE_WJX_HTML, url="https://ks.wjx.com/vm/test.aspx")

        async def fake_fill(*args: Any, **kwargs: Any) -> dict[str, Any]:
            emit = kwargs.get("emit")
            if emit:
                emit("ok", "模拟干跑完成")
            return {"ok": True, "submitted": False, "filled": 1, "manual": [], "failed": [], "summary": "干跑完成"}

        with tempfile.TemporaryDirectory() as tmp:
            svc = ConsoleService(root=Path(tmp))
            with patch("kedaibiao.platforms.wjx.runner.run_fill_session", side_effect=fake_fill):
                job = svc.start_wjx_job(
                    {
                        "url": survey.url,
                        "survey": survey.to_dict(),
                        "answers": {"div1": 1},
                        "confirm": False,
                    }
                )
                self.assertTrue(job["job_id"].startswith("w-"))
                for _ in range(40):
                    snap = svc.job(job["job_id"])
                    if snap["status"] != "running":
                        break
                    time.sleep(0.05)
                snap = svc.job(job["job_id"])
                self.assertEqual(snap["status"], "succeeded")
                self.assertEqual(snap["summary"], "干跑完成")

    def test_pointer_down_moves_before_pressing(self) -> None:
        """回归：实时画面单击发送 down/up 时必须先 move 到目标坐标再按下/抬起。"""
        import tempfile
        import threading
        from pathlib import Path
        from types import SimpleNamespace

        from kedaibiao.api.service import ConsoleService

        events: list[tuple[str, float, float]] = []

        class FakeMouse:
            async def move(self, x: float, y: float) -> None:
                events.append(("move", x, y))

            async def down(self) -> None:
                events.append(("down", 0.0, 0.0))

            async def up(self) -> None:
                events.append(("up", 0.0, 0.0))

        loop = asyncio.new_event_loop()
        t = threading.Thread(target=loop.run_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                svc = ConsoleService(root=Path(tmp))
                fake_page = SimpleNamespace(
                    raw=SimpleNamespace(
                        viewport_size={"width": 1000, "height": 500},
                        mouse=FakeMouse(),
                    )
                )
                svc._chaoxing_live["w-1"] = {"page": fake_page, "loop": loop, "frame": None, "at": 0.0}
                self.assertTrue(svc.chaoxing_pointer("w-1", "down", 0.6, 0.4)["ok"])
                self.assertTrue(svc.chaoxing_pointer("w-1", "up", 0.6, 0.4)["ok"])
        finally:
            loop.call_soon_threadsafe(loop.stop)
            t.join(timeout=2)
            loop.close()

        self.assertEqual(
            events,
            [
                ("move", 600.0, 200.0),
                ("down", 0.0, 0.0),
                ("move", 600.0, 200.0),
                ("up", 0.0, 0.0),
            ],
        )


if __name__ == "__main__":
    unittest.main()
