"""东软选课助手（xk.neusoft.edu.cn）离线单测。"""

from __future__ import annotations

import base64
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from kedaibiao.net.http import Response
from kedaibiao.platforms.neusoft.xk import (
    DEFAULT_XK_AES_KEY,
    NeusoftXkClient,
    NeusoftXkError,
    NeusoftXkSessionExpired,
    NeusoftXkSessionManager,
    NeusoftXkVpnRequired,
    aes128_ecb_pkcs7_b64,
    build_course_list_payload,
    expand_and_normalize_course,
    parse_xk_json,
)


class XkProtocolAndModelTest(unittest.TestCase):
    def test_aes128_ecb_pkcs7_encryption(self) -> None:
        cipher_b64 = aes128_ecb_pkcs7_b64("password123", DEFAULT_XK_AES_KEY)
        raw = base64.b64decode(cipher_b64)
        self.assertEqual(len(raw), 16)
        # 确定性加密（ECB 模式无 IV）
        self.assertEqual(cipher_b64, aes128_ecb_pkcs7_b64("password123", DEFAULT_XK_AES_KEY))

    def test_course_list_payload_sfym_flag(self) -> None:
        p_all = build_course_list_payload("TJKC", page=1, page_size=20, campus="1", only_available=False)
        self.assertNotIn("SFYM", p_all)
        p_avail = build_course_list_payload("TJKC", page=2, page_size=20, campus="1", only_available=True)
        self.assertEqual(p_avail["SFYM"], "0")
        self.assertEqual(p_avail["pageNumber"], 2)

    def test_expand_tclist_and_seat_availability(self) -> None:
        rows = expand_and_normalize_course(
            {
                "KCH": "C100",
                "KCM": "羽毛球俱乐部",
                "XF": "1",
                "tcList": [
                    {
                        "JXBID": "J1",
                        "KXH": "001",
                        "SKJS": "张老师",
                        "KRL": "30",
                        "YXRS": "28",
                        "SFKT": "1",
                        "SFCT": "0",
                        "secretVal": "sec-1",
                        "SKSJ": [
                            {"SKZCMC": "1-16周", "SKXQ": "3", "KSJC": "5", "JSJC": "6", "YPSJDD": "体育馆"},
                            {"SKZCMC": "1-16周", "SKXQ": "5", "KSJC": "5", "JSJC": "6", "YPSJDD": "体育馆"},
                        ],
                    },
                    {
                        "JXBID": "J2",
                        "KXH": "002",
                        "QXKCKRL": "30/30",
                        "SFKT": "1",
                        "SFCT": "1",
                        "secretVal": "sec-2",
                    },
                ],
            }
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["course_name"], "羽毛球俱乐部")
        self.assertEqual(rows[0]["remaining"], 2)
        self.assertTrue(rows[0]["has_seat"])
        self.assertTrue(rows[0]["selectable"])
        self.assertEqual(rows[0]["class_time"], "1-16周 周三 第5-6节；1-16周 周五 第5-6节")
        self.assertEqual(rows[0]["location"], "体育馆")
        self.assertEqual(
            rows[0]["slots"],
            [
                {"day": 3, "start_sec": 5, "end_sec": 6, "weeks": "1-16周", "location": "体育馆"},
                {"day": 5, "start_sec": 5, "end_sec": 6, "weeks": "1-16周", "location": "体育馆"},
            ],
        )

        self.assertEqual(rows[1]["remaining"], 0)
        self.assertFalse(rows[1]["has_seat"])
        self.assertTrue(rows[1]["conflict"])
        self.assertFalse(rows[1]["selectable"])

    def test_parse_xk_json_guards(self) -> None:
        with self.assertRaises(NeusoftXkSessionExpired):
            parse_xk_json(
                "<html><script>var loginVue = {};</script></html>",
                stage="选课接口",
                status=200,
                url="https://xk.neusoft.edu.cn/xsxk/profile/index.html",
            )
        with self.assertRaises(NeusoftXkVpnRequired):
            parse_xk_json(
                "<html>redirect vpn.neuedu.com</html>",
                stage="验证码接口",
                status=200,
                url="https://vpn.neuedu.com/login",
            )
        with self.assertRaises(NeusoftXkError):
            parse_xk_json(
                "<html>请求过于频繁</html>",
                stage="课程列表",
                status=200,
                url="https://xk.neusoft.edu.cn/xsxk/elective/clazz/list",
            )


class XkTaskModesTest(unittest.TestCase):
    def test_any_available_stops_after_first_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = NeusoftXkSessionManager(Path(tmp))
            mgr.save_session(
                1,
                {
                    "token": "tok-1",
                    "username": "u1",
                    "campus": "1",
                    "active_batch_id": "B1",
                    "menus": [{"type": "TJKC", "name": "推荐课程"}],
                },
            )
            select_calls: list[str] = []

            async def fake_fetch(self_c: Any, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                self.assertTrue(kwargs.get("only_available"))
                return [
                    {"clazz_id": "J1", "secret_val": "s1", "course_name": "课A", "teacher": "T1", "class_time": "周一", "enrolled": False, "selectable": True, "has_seat": True},
                    {"clazz_id": "J2", "secret_val": "s2", "course_name": "课B", "teacher": "T2", "class_time": "周二", "enrolled": False, "selectable": True, "has_seat": True},
                ]

            async def fake_select(self_c: Any, batch_id: str, tct: str, cid: str, sec: str) -> dict[str, Any]:
                select_calls.append(cid)
                return {"ok": True, "code": 200, "msg": "选课成功"}

            with (
                patch.object(NeusoftXkClient, "fetch_courses", fake_fetch),
                patch.object(NeusoftXkClient, "select_course", fake_select),
            ):
                mgr.start_task(
                    1,
                    {
                        "mode": "any_available",
                        "batch_id": "B1",
                        "teaching_class_type": "TJKC",
                        "max_rounds": 3,
                        "keep_alive": False,
                    },
                )
                for _ in range(40):
                    st = mgr.status(1)["task"]
                    if st["status"] not in ("running", "paused"):
                        break
                    time.sleep(0.05)
                st = mgr.status(1)["task"]
                self.assertEqual(st["status"], "succeeded")
                # 只选中第一门课即停止，防止多选
                self.assertEqual(select_calls, ["J1"])

    def test_swap_aborts_without_replaying_drop_on_uncertain_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = NeusoftXkSessionManager(Path(tmp))
            mgr.save_session(
                1,
                {"token": "tok-1", "username": "u1", "campus": "1", "active_batch_id": "B1"},
            )
            drop_calls = 0

            async def fake_fetch(self_c: Any, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                return [{"clazz_id": "JB", "secret_val": "sb", "course_name": "目标B", "has_seat": True, "remaining": 1}]

            async def fake_drop(self_c: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
                nonlocal drop_calls
                drop_calls += 1
                raise RuntimeError("socket timeout after write")

            with (
                patch.object(NeusoftXkClient, "fetch_courses", fake_fetch),
                patch.object(NeusoftXkClient, "drop_course", fake_drop),
            ):
                mgr.start_task(
                    1,
                    {
                        "mode": "swap",
                        "batch_id": "B1",
                        "teaching_class_type": "TJKC",
                        "swap_from": {"clazz_id": "JA", "secret_val": "sa", "course_name": "原课A"},
                        "swap_to": {"clazz_id": "JB", "secret_val": "sb", "course_name": "目标B"},
                        "max_rounds": 3,
                        "keep_alive": False,
                    },
                )
                for _ in range(40):
                    st = mgr.status(1)["task"]
                    if st["status"] not in ("running", "paused"):
                        break
                    time.sleep(0.05)
                st = mgr.status(1)["task"]
                self.assertEqual(st["status"], "failed")
                # 退 A 不确定时绝不重放
                self.assertEqual(drop_calls, 1)

    def test_until_success_keeps_retrying_beyond_default_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = NeusoftXkSessionManager(Path(tmp))
            mgr.save_session(
                1,
                {"token": "tok-1", "username": "u1", "campus": "1", "active_batch_id": "B1"},
            )
            calls = 0

            async def fake_select(self_c: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
                nonlocal calls
                calls += 1
                if calls < 4:
                    return {"ok": False, "code": 500, "msg": "名额已满"}
                return {"ok": True, "code": 200, "msg": "选课成功"}

            async def fake_bind(self_c: Any, bid: str) -> str:
                return "1"

            with (
                patch.object(NeusoftXkClient, "bind_batch", fake_bind),
                patch.object(NeusoftXkClient, "select_course", fake_select),
            ):
                mgr.start_task(
                    1,
                    {
                        "mode": "targeted",
                        "batch_id": "B1",
                        "teaching_class_type": "TJKC",
                        "until_success": True,
                        "max_rounds": 1,  # until_success=True 时忽略轮次上限
                        "click_interval_ms": 250,
                        "keep_alive": False,
                        "targets": [{"clazz_id": "J1", "secret_val": "s1", "course_name": "热门课"}],
                    },
                )
                for _ in range(60):
                    st = mgr.status(1)["task"]
                    if st["status"] not in ("running", "paused"):
                        break
                    time.sleep(0.05)
                st = mgr.status(1)["task"]
                self.assertEqual(st["status"], "succeeded")
                self.assertEqual(calls, 4)

    def test_chain_mode_switches_from_batch_a_to_batch_b(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = NeusoftXkSessionManager(Path(tmp))
            mgr.save_session(
                1,
                {
                    "token": "tok-1",
                    "username": "u1",
                    "campus": "1",
                    "batches": [
                        {"code": "BA", "name": "轮次A"},
                        {"code": "BB", "name": "轮次B"},
                    ],
                },
            )
            bound_batches: list[str] = []
            selected_pairs: list[tuple[str, str]] = []

            async def fake_bind(self_c: Any, bid: str) -> str:
                bound_batches.append(bid)
                return "1"

            async def fake_menus(self_c: Any, bid: str) -> list[dict[str, str]]:
                return [{"type": "TJKC", "name": "推荐课程"}]

            async def fake_fetch(self_c: Any, bid: str, tct: str, **kwargs: Any) -> list[dict[str, Any]]:
                if tct == "YXKC":
                    return []
                if bid == "BB":
                    return [
                        {
                            "clazz_id": "JB-1",
                            "secret_val": "sec-b",
                            "course_name": "羽毛球俱乐部",
                            "course_no": "PE01",
                            "teacher": "李老师",
                            "class_time": "周三 5-6节",
                            "enrolled": False,
                            "selectable": True,
                            "has_seat": True,
                        }
                    ]
                return []

            async def fake_select(self_c: Any, bid: str, tct: str, cid: str, sec: str) -> dict[str, Any]:
                selected_pairs.append((bid, cid))
                if bid == "BA":
                    return {"ok": False, "code": 500, "msg": "该轮次已结束，不在选课时间范围内"}
                return {"ok": True, "code": 200, "msg": "选课成功"}

            with (
                patch.object(NeusoftXkClient, "bind_batch", fake_bind),
                patch.object(NeusoftXkClient, "discover_menus", fake_menus),
                patch.object(NeusoftXkClient, "fetch_courses", fake_fetch),
                patch.object(NeusoftXkClient, "select_course", fake_select),
            ):
                mgr.start_task(
                    1,
                    {
                        "mode": "chain",
                        "chain_strategy": "serial",
                        "click_interval_ms": 250,
                        "keep_alive": False,
                        "stages": [
                            {
                                "batch_id": "BA",
                                "batch_name": "轮次A",
                                "teaching_class_type": "TJKC",
                                "mode": "targeted",
                                "until_success": True,
                                "targets": [{"clazz_id": "JA-1", "secret_val": "sec-a", "course_name": "专业选修A"}],
                            },
                            {
                                "batch_id": "BB",
                                "batch_name": "轮次B",
                                "mode": "targeted",
                                "until_success": True,
                                "targets": [{"clazz_id": "JB-1", "secret_val": "", "course_name": "羽毛球俱乐部"}],
                            },
                        ],
                    },
                )
                for _ in range(60):
                    st = mgr.status(1)["task"]
                    if st["status"] not in ("running", "paused"):
                        break
                    time.sleep(0.05)
                st = mgr.status(1)["task"]
                self.assertEqual(st["status"], "succeeded")
                # 先绑轮次A，轮次A结束后自动切换到轮次B并完成选课
                self.assertEqual(bound_batches[:2], ["BA", "BB"])
                self.assertEqual(selected_pairs, [("BA", "JA-1"), ("BB", "JB-1")])
                self.assertIn("[轮次B] 羽毛球俱乐部", st["succeeded_courses"])

    def test_fetch_enrolled_aggregates_all_batches_independently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = NeusoftXkSessionManager(Path(tmp))
            mgr.save_session(
                1,
                {
                    "token": "tok-1",
                    "username": "u1",
                    "campus": "1",
                    "active_batch_id": "BA",
                    "batches": [
                        {"code": "BA", "name": "轮次A"},
                        {"code": "BB", "name": "轮次B"},
                    ],
                },
            )
            bound: list[str] = []

            async def fake_bind(self_c: Any, bid: str) -> str:
                bound.append(bid)
                return "1"

            async def fake_enrolled(self_c: Any, bid: str, **kwargs: Any) -> list[dict[str, Any]]:
                if bid == "BA":
                    return [{"clazz_id": "J1", "course_name": "高等数学", "credit": "4"}]
                return [
                    {"clazz_id": "J1", "course_name": "高等数学", "credit": "4"},  # 重复课自动去重
                    {"clazz_id": "J2", "course_name": "羽毛球", "credit": "1"},
                ]

            with (
                patch.object(NeusoftXkClient, "bind_batch", fake_bind),
                patch.object(NeusoftXkClient, "fetch_enrolled_in_batch", fake_enrolled),
            ):
                rows = mgr.fetch_enrolled(1, all_batches=True)
                self.assertEqual(len(rows), 2)
                self.assertEqual([r["clazz_id"] for r in rows], ["J1", "J2"])
                self.assertEqual(rows[0]["batch_name"], "轮次A")
                self.assertEqual(rows[1]["batch_name"], "轮次B")
                # 聚合完后恢复原工作轮次 BA
                self.assertEqual(bound[-1], "BA")

    def test_elective_select_multi_slot_schedule_parsing(self) -> None:
        raw = {
            "JXBID": "52001CC0A1016",
            "KCH": "52001CC0A1",
            "KXH": "016",
            "KCM": "离散数学",
            "SKJS": "[gaozhijun]高志君",
            "XF": "2",
            "KCLB": "必修课",
            "KCXZ": "专业基础课",
            "XQMC": "软件园校区",
            "YPSJDD": (
                "1-8周[讲授]/星期二/第1节-第2节/[gaozhijun]高志君[主讲]/教学楼A7-209, "
                "1-8周[讲授]/星期五/第5节-第6节/[gaozhijun]高志君[主讲]/教学楼A7-209"
            ),
        }
        rows = expand_and_normalize_course(raw)
        self.assertEqual(len(rows), 1)
        slots = rows[0]["slots"]
        self.assertEqual(len(slots), 2)
        self.assertEqual((slots[0]["day"], slots[0]["start_sec"], slots[0]["end_sec"]), (2, 1, 2))
        self.assertEqual(slots[0]["location"], "教学楼A7-209")
        self.assertEqual((slots[1]["day"], slots[1]["start_sec"], slots[1]["end_sec"]), (5, 5, 6))
        self.assertEqual(slots[1]["weeks"], "1-8周")

    def test_interleave_multi_batch_rapid_switch_with_fallback_backups(self) -> None:
        """同时间段双轮次（跨专业选修课 + 体育俱乐部）自动交替快速切换，且备选志愿 1 满后立刻命中备选 2。"""
        with tempfile.TemporaryDirectory() as tmp:
            mgr = NeusoftXkSessionManager(Path(tmp))
            mgr.save_session(
                1,
                {
                    "token": "tok-1",
                    "username": "u1",
                    "campus": "1",
                    "batches": [
                        {"code": "CROSS", "name": "跨专业选修课选课"},
                        {"code": "PE", "name": "体育俱乐部选课"},
                    ],
                },
            )
            bound_seq: list[str] = []
            select_seq: list[tuple[str, str]] = []

            async def fake_bind(self_c: Any, bid: str) -> str:
                bound_seq.append(bid)
                return "1"

            async def fake_select(self_c: Any, bid: str, tct: str, cid: str, sec: str) -> dict[str, Any]:
                select_seq.append((bid, cid))
                # 跨专业轮次：志愿1(C1)一直满，志愿2(C2)第2次才抢到
                if bid == "CROSS" and cid == "C1":
                    return {"ok": False, "code": 500, "msg": "课容量已满"}
                if bid == "CROSS" and cid == "C2":
                    hits = sum(1 for b, c in select_seq if b == "CROSS" and c == "C2")
                    if hits >= 2:
                        return {"ok": True, "code": 200, "msg": "选课成功"}
                    return {"ok": False, "code": 500, "msg": "系统繁忙"}
                # 体育轮次：志愿1(P1)冲突，立刻尝试志愿2(P2)直接抢中！
                if bid == "PE" and cid == "P1":
                    return {"ok": False, "code": 500, "msg": "上课时间冲突"}
                if bid == "PE" and cid == "P2":
                    return {"ok": True, "code": 200, "msg": "选课成功"}
                return {"ok": False, "code": 500, "msg": "失败"}

            async def fake_enrolled(self_c: Any, bid: str, **kwargs: Any) -> list[dict[str, Any]]:
                return []

            with (
                patch.object(NeusoftXkClient, "bind_batch", fake_bind),
                patch.object(NeusoftXkClient, "select_course", fake_select),
                patch.object(NeusoftXkClient, "fetch_enrolled_in_batch", fake_enrolled),
            ):
                mgr.start_task(
                    1,
                    {
                        "mode": "chain",
                        "chain_strategy": "interleave",
                        "until_success": True,
                        "click_interval_ms": 250,
                        "keep_alive": False,
                        "stages": [
                            {
                                "batch_id": "CROSS",
                                "batch_name": "跨专业选修课选课",
                                "teaching_class_type": "KZY",
                                "mode": "targeted",
                                "target_count": 1,
                                "targets": [
                                    {"clazz_id": "C1", "secret_val": "s1", "course_name": "跨专业志愿1"},
                                    {"clazz_id": "C2", "secret_val": "s2", "course_name": "跨专业志愿2"},
                                ],
                            },
                            {
                                "batch_id": "PE",
                                "batch_name": "体育俱乐部选课",
                                "teaching_class_type": "TY",
                                "mode": "targeted",
                                "target_count": 1,
                                "targets": [
                                    {"clazz_id": "P1", "secret_val": "sp1", "course_name": "体育志愿1"},
                                    {"clazz_id": "P2", "secret_val": "sp2", "course_name": "体育志愿2"},
                                ],
                            },
                        ],
                    },
                )
                for _ in range(80):
                    st = mgr.status(1)["task"]
                    if st["status"] not in ("running", "paused"):
                        break
                    time.sleep(0.05)
                st = mgr.status(1)["task"]
                self.assertEqual(st["status"], "succeeded")
                # 第1轮先抢 CROSS(未中) -> 立刻切 PE(志愿1冲突，志愿2直接抢中并达标!) -> 再切回 CROSS(第2轮命中志愿2!)
                self.assertEqual(bound_seq[:3], ["CROSS", "PE", "CROSS"])
                self.assertIn("[体育俱乐部选课] 体育志愿2", st["succeeded_courses"])
                self.assertIn("[跨专业选修课选课] 跨专业志愿2", st["succeeded_courses"])
                self.assertEqual(len(st["succeeded_courses"]), 2)

    def test_early_open_probing_does_not_abort_and_grabs_when_opened(self) -> None:
        """提前开始探测时遇到『不在选课时间范围内』不会中止，一开放立即命中。"""
        with tempfile.TemporaryDirectory() as tmp:
            mgr = NeusoftXkSessionManager(Path(tmp))
            mgr.save_session(
                1,
                {
                    "token": "tok-1",
                    "username": "u1",
                    "campus": "1",
                    "batches": [{"code": "PE", "name": "体育俱乐部选课", "end_time": "2027-01-04 13:00:00"}],
                },
            )
            calls = 0

            async def fake_bind(self_c: Any, bid: str) -> str:
                return "1"

            async def fake_select(self_c: Any, bid: str, tct: str, cid: str, sec: str) -> dict[str, Any]:
                nonlocal calls
                calls += 1
                if calls <= 2:
                    return {"ok": False, "code": 500, "msg": "不在选课时间范围内"}
                return {"ok": True, "code": 200, "msg": "选课成功"}

            async def fake_enrolled(self_c: Any, bid: str, **kwargs: Any) -> list[dict[str, Any]]:
                return []

            with (
                patch.object(NeusoftXkClient, "bind_batch", fake_bind),
                patch.object(NeusoftXkClient, "select_course", fake_select),
                patch.object(NeusoftXkClient, "fetch_enrolled_in_batch", fake_enrolled),
                patch.object(NeusoftXkSessionManager, "_wait_or_pause", lambda self_m, s, se, pe: se.is_set()),
            ):
                mgr.start_task(
                    1,
                    {
                        "mode": "chain",
                        "chain_strategy": "interleave",
                        "until_success": True,
                        "click_interval_ms": 250,
                        "poll_interval_ms": 1500,
                        "keep_alive": False,
                        "stages": [
                            {
                                "batch_id": "PE",
                                "batch_name": "体育俱乐部选课",
                                "teaching_class_type": "TYKC",
                                "mode": "targeted",
                                "target_count": 1,
                                "targets": [{"clazz_id": "P1", "secret_val": "s1", "course_name": "羽毛球"}],
                            }
                        ],
                    },
                )
                for _ in range(80):
                    st = mgr.status(1)["task"]
                    if st["status"] not in ("running", "paused"):
                        break
                    time.sleep(0.05)
                st = mgr.status(1)["task"]
                self.assertEqual(st["status"], "succeeded")
                self.assertEqual(calls, 3)
                self.assertIn("[体育俱乐部选课] 羽毛球", st["succeeded_courses"])

    def test_session_expired_pauses_alerts_and_resumes_after_relogin(self) -> None:
        """中途掉线时挂起并推飞书告警，重登注入新 token 后无需重选课程自动续抢成功。"""
        with tempfile.TemporaryDirectory() as tmp:
            notified: list[tuple[str, str]] = []
            mgr = NeusoftXkSessionManager(Path(tmp), on_notify=lambda t, b, tpl: notified.append((t, tpl)))
            mgr.save_session(
                1,
                {
                    "token": "old-tok",
                    "username": "u1",
                    "campus": "1",
                    "batches": [{"code": "PE", "name": "体育俱乐部选课"}],
                },
            )

            async def fake_bind(self_c: Any, bid: str) -> str:
                return "1"

            async def fake_fetch_courses(self_c: Any, bid: str, tct: str, **kwargs: Any) -> list[dict[str, Any]]:
                return [
                    {
                        "clazz_id": "P1",
                        "secret_val": "s1-fresh",
                        "course_name": "羽毛球",
                        "course_no": "PE01",
                        "teacher": "张老师",
                        "class_time": "周四",
                        "enrolled": False,
                        "selectable": True,
                        "has_seat": True,
                    }
                ]

            seen_secrets: list[str] = []

            async def fake_select(self_c: Any, bid: str, tct: str, cid: str, sec: str) -> dict[str, Any]:
                seen_secrets.append(sec)
                if self_c.token == "old-tok":
                    raise NeusoftXkSessionExpired("选课登录会话已失效")
                return {"ok": True, "code": 200, "msg": "选课成功"}

            async def fake_enrolled(self_c: Any, bid: str, **kwargs: Any) -> list[dict[str, Any]]:
                return []

            with (
                patch.object(NeusoftXkClient, "bind_batch", fake_bind),
                patch.object(NeusoftXkClient, "fetch_courses", fake_fetch_courses),
                patch.object(NeusoftXkClient, "select_course", fake_select),
                patch.object(NeusoftXkClient, "fetch_enrolled_in_batch", fake_enrolled),
                patch.object(NeusoftXkSessionManager, "_wait_or_pause", lambda self_m, s, se, pe: se.is_set()),
            ):
                mgr.start_task(
                    1,
                    {
                        "mode": "chain",
                        "chain_strategy": "interleave",
                        "until_success": True,
                        "keep_alive": False,
                        "stages": [
                            {
                                "batch_id": "PE",
                                "batch_name": "体育俱乐部选课",
                                "teaching_class_type": "TYKC",
                                "mode": "targeted",
                                "target_count": 1,
                                "targets": [{"clazz_id": "P1", "secret_val": "s1", "course_name": "羽毛球"}],
                            }
                        ],
                    },
                )
                # 等待进入 need_relogin 状态
                for _ in range(60):
                    if mgr.status(1)["task"]["status"] == "need_relogin":
                        break
                    time.sleep(0.05)
                self.assertEqual(mgr.status(1)["task"]["status"], "need_relogin")
                self.assertTrue(any("掉线" in t and tpl == "red" for t, tpl in notified))

                # 模拟用户输入验证码重登，热注入新 token 自动无缝续抢
                self.assertTrue(mgr._resume_waiting_relogin(1, "fresh-tok"))
                for _ in range(60):
                    st = mgr.status(1)["task"]
                    if st["status"] not in ("running", "need_relogin"):
                        break
                    time.sleep(0.05)
                st = mgr.status(1)["task"]
                self.assertEqual(st["status"], "succeeded")
                self.assertIn("[体育俱乐部选课] 羽毛球", st["succeeded_courses"])

    def test_plan_persists_across_logout_and_relogin(self) -> None:
        """选课方案独立保存到磁盘，即使退出登录或刷新页面也不会被清空。"""
        with tempfile.TemporaryDirectory() as tmp:
            mgr = NeusoftXkSessionManager(Path(tmp))
            mgr.save_session(1, {"token": "tok-1", "username": "u1"})
            plan = {
                "mode": "chain",
                "chain_strategy": "interleave",
                "stages": [
                    {
                        "batch_id": "PE",
                        "batch_name": "体育俱乐部选课",
                        "target_count": 1,
                        "targets": [{"clazz_id": "P1", "course_name": "羽毛球"}],
                    }
                ],
            }
            saved = mgr.save_plan(1, plan)
            self.assertIn("saved_at", saved)
            # 模拟退出登录（清空会话文件）
            mgr.clear_session(1)
            st = mgr.status(1)
            self.assertFalse(st["logged_in"])
            self.assertEqual(st["plan"]["mode"], "chain")
            self.assertEqual(st["plan"]["stages"][0]["targets"][0]["course_name"], "羽毛球")

    def test_rate_switch_before_and_after_timestamp(self) -> None:
        """分时段变频轮询：在时间点 X 之前使用 X 前间隔，到点 X 之后自动切换为 X 后间隔。"""
        from datetime import datetime, timedelta

        with tempfile.TemporaryDirectory() as tmp:
            mgr = NeusoftXkSessionManager(Path(tmp))
            mgr.save_session(
                1,
                {
                    "token": "tok-1",
                    "username": "u1",
                    "campus": "1",
                    "batches": [{"code": "PE", "name": "体育俱乐部选课"}],
                },
            )
            waits: list[float] = []
            calls = 0

            async def fake_bind(self_c: Any, bid: str) -> str:
                return "1"

            async def fake_select(self_c: Any, bid: str, tct: str, cid: str, sec: str) -> dict[str, Any]:
                nonlocal calls
                calls += 1
                if calls <= 2:
                    return {"ok": False, "code": 500, "msg": "不在选课时间范围内"}
                return {"ok": True, "code": 200, "msg": "选课成功"}

            async def fake_enrolled(self_c: Any, bid: str, **kwargs: Any) -> list[dict[str, Any]]:
                return []

            def fake_wait(self_m: Any, sec: float, se: Any, pe: Any) -> bool:
                waits.append(sec)
                return se.is_set()

            # 1. 未来时间点（+120s）：应按 before=0.8s 轮询（日志明确记录「每 0.8 秒轮询一次」）
            future_x = (datetime.now() + timedelta(seconds=120)).strftime("%Y-%m-%d %H:%M:%S")
            with (
                patch.object(NeusoftXkClient, "bind_batch", fake_bind),
                patch.object(NeusoftXkClient, "select_course", fake_select),
                patch.object(NeusoftXkClient, "fetch_enrolled_in_batch", fake_enrolled),
            ):
                mgr.start_task(
                    1,
                    {
                        "mode": "chain",
                        "chain_strategy": "interleave",
                        "until_success": True,
                        "keep_alive": False,
                        "rate_switch_at": future_x,
                        "rate_before_seconds": 0.8,
                        "rate_after_seconds": 0.3,
                        "stages": [
                            {
                                "batch_id": "PE",
                                "batch_name": "体育俱乐部选课",
                                "teaching_class_type": "TYKC",
                                "mode": "targeted",
                                "target_count": 0,
                                "targets": [{"clazz_id": "P1", "secret_val": "s1", "course_name": "羽毛球"}],
                            }
                        ],
                    },
                )
                for _ in range(100):
                    st = mgr.status(1)["task"]
                    if st["status"] not in ("running", "paused"):
                        break
                    time.sleep(0.05)
                st = mgr.status(1)["task"]
                self.assertEqual(st["status"], "succeeded")
                all_logs = "\n".join(x["text"] for x in st["logs"])
                self.assertIn("每 0.8 秒轮询一次", all_logs)

            # 2. 已到达的时间点（-5s）：应立即切为 after=0.3s
            calls = 0
            waits.clear()
            past_x = (datetime.now() - timedelta(seconds=5)).strftime("%Y-%m-%d %H:%M:%S")
            with (
                patch.object(NeusoftXkClient, "bind_batch", fake_bind),
                patch.object(NeusoftXkClient, "select_course", fake_select),
                patch.object(NeusoftXkClient, "fetch_enrolled_in_batch", fake_enrolled),
                patch.object(NeusoftXkSessionManager, "_wait_or_pause", fake_wait),
            ):
                mgr.start_task(
                    1,
                    {
                        "mode": "chain",
                        "chain_strategy": "interleave",
                        "until_success": True,
                        "keep_alive": False,
                        "rate_switch_at": past_x,
                        "rate_before_seconds": 25,
                        "rate_after_seconds": 0.3,
                        "stages": [
                            {
                                "batch_id": "PE",
                                "batch_name": "体育俱乐部选课",
                                "teaching_class_type": "TYKC",
                                "mode": "targeted",
                                "target_count": 0,
                                "targets": [{"clazz_id": "P1", "secret_val": "s1", "course_name": "羽毛球"}],
                            }
                        ],
                    },
                )
                for _ in range(100):
                    st = mgr.status(1)["task"]
                    if st["status"] not in ("running", "paused"):
                        break
                    time.sleep(0.05)
                st = mgr.status(1)["task"]
                self.assertEqual(st["status"], "succeeded")
                all_logs = "\n".join(x["text"] for x in st["logs"])
                self.assertIn("自动切换为每 0.3 秒轮询一次", all_logs)
                self.assertTrue(any(abs(w - 0.3) < 0.05 for w in waits))

    def test_same_course_sections_and_transient_network_error_resilience(self) -> None:
        """模拟真实场景：同一课程 3 个平行班（001/002/003）+ 8 点高峰网络超时，不崩盘且选完即止不重复通知。"""
        with tempfile.TemporaryDirectory() as tmp:
            notified: list[str] = []
            mgr = NeusoftXkSessionManager(Path(tmp), on_notify=lambda t, b, tpl: notified.append(t))
            mgr.save_session(
                1,
                {
                    "token": "tok-1",
                    "username": "u1",
                    "campus": "1",
                    "batches": [{"code": "B1", "name": "专业选修课（限选课）选课"}],
                },
            )
            calls = 0

            async def fake_bind(self_c: Any, bid: str) -> str:
                return "1"

            async def fake_select(self_c: Any, bid: str, tct: str, cid: str, sec: str) -> dict[str, Any]:
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise TimeoutError("模拟 8 点高峰瞬时超时")
                if cid == "PY001":
                    return {"ok": False, "code": 500, "msg": "课容量已满"}
                if cid == "PY002":
                    return {"ok": True, "code": 200, "msg": "选课成功"}
                # PY002 已选成功后，PY003 返回同门课不能重复选
                return {"ok": False, "code": 500, "msg": "不能重复选择同一门课程"}

            async def fake_enrolled(self_c: Any, bid: str, **kwargs: Any) -> list[dict[str, Any]]:
                return []

            with (
                patch.object(NeusoftXkClient, "bind_batch", fake_bind),
                patch.object(NeusoftXkClient, "select_course", fake_select),
                patch.object(NeusoftXkClient, "fetch_enrolled_in_batch", fake_enrolled),
                patch.object(NeusoftXkSessionManager, "_wait_or_pause", lambda self_m, s, se, pe: se.is_set()),
            ):
                mgr.start_task(
                    1,
                    {
                        "mode": "chain",
                        "chain_strategy": "interleave",
                        "until_success": True,
                        "keep_alive": False,
                        "stages": [
                            {
                                "batch_id": "B1",
                                "batch_name": "专业选修课（限选课）选课",
                                "teaching_class_type": "TJKC",
                                "mode": "targeted",
                                "target_count": 0,
                                "targets": [
                                    {"clazz_id": "PY001", "secret_val": "s1", "course_name": "Python(001)"},
                                    {"clazz_id": "PY002", "secret_val": "s2", "course_name": "Python(002)"},
                                    {"clazz_id": "PY003", "secret_val": "s3", "course_name": "Python(003)"},
                                ],
                            }
                        ],
                    },
                )
                for _ in range(80):
                    st = mgr.status(1)["task"]
                    if st["status"] not in ("running", "paused"):
                        break
                    time.sleep(0.05)
                # PY001 还在队列中持续尝试（因为只报满员），手动停后验证已成功拿到 PY002 且未因超时崩盘、未对 PY003 发假成功通知
                if mgr.status(1)["task"]["status"] == "running":
                    mgr.stop_task(1)
                st = mgr.status(1)["task"]
                self.assertIn("[专业选修课（限选课）选课] Python(002)", st["succeeded_courses"])
                self.assertNotIn("[专业选修课（限选课）选课] Python(003)", st["succeeded_courses"])
                self.assertEqual(len(st["succeeded_courses"]), 1)

    def test_feishu_two_stage_status_report_and_immediate_error_alerts(self) -> None:
        """验证：到达时间点 X 时自动推送整体战报（含尝试/成功/未成功/原因），且任何报错无视间隔立即告警。"""
        from datetime import datetime, timedelta

        with tempfile.TemporaryDirectory() as tmp:
            cards: list[tuple[str, str, str]] = []
            mgr = NeusoftXkSessionManager(Path(tmp), on_notify=lambda t, b, tpl: cards.append((t, b, tpl)))
            mgr.save_session(
                1,
                {
                    "token": "tok-1",
                    "username": "u1",
                    "campus": "1",
                    "batches": [{"code": "PE", "name": "体育俱乐部选课"}],
                },
            )
            calls = 0

            async def fake_bind(self_c: Any, bid: str) -> str:
                return "1"

            async def fake_select(self_c: Any, bid: str, tct: str, cid: str, sec: str) -> dict[str, Any]:
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise RuntimeError("HTTP 504 Gateway Timeout")
                if calls == 2:
                    return {"ok": False, "code": 500, "msg": "本轮次选课暂未开始"}
                if datetime.now() < switch_dt:
                    return {"ok": False, "code": 500, "msg": "本轮次选课暂未开始"}
                return {"ok": True, "code": 200, "msg": "选课成功"}

            async def fake_enrolled(self_c: Any, bid: str, **kwargs: Any) -> list[dict[str, Any]]:
                return []

            switch_dt = (datetime.now() + timedelta(seconds=4)).replace(microsecond=0)
            soon_x = switch_dt.strftime("%Y-%m-%d %H:%M:%S")
            with (
                patch.object(NeusoftXkClient, "bind_batch", fake_bind),
                patch.object(NeusoftXkClient, "select_course", fake_select),
                patch.object(NeusoftXkClient, "fetch_enrolled_in_batch", fake_enrolled),
            ):
                mgr.start_task(
                    1,
                    {
                        "mode": "chain",
                        "chain_strategy": "interleave",
                        "until_success": True,
                        "keep_alive": False,
                        "rate_switch_at": soon_x,
                        "rate_before_seconds": 0.3,
                        "rate_after_seconds": 0.3,
                        "feishu_report_enabled": True,
                        "feishu_report_before_minutes": 60,
                        "feishu_report_after_minutes": 5,
                        "stages": [
                            {
                                "batch_id": "PE",
                                "batch_name": "体育俱乐部选课",
                                "teaching_class_type": "TYKC",
                                "mode": "targeted",
                                "target_count": 0,
                                "targets": [{"clazz_id": "P1", "secret_val": "s1", "course_name": "羽毛球"}],
                            }
                        ],
                    },
                )
                for _ in range(160):
                    st = mgr.status(1)["task"]
                    if st["status"] not in ("running", "paused"):
                        break
                    time.sleep(0.05)
                self.assertEqual(mgr.status(1)["task"]["status"], "succeeded")
                # 1. HTTP 504 异常立刻触发了橙色告警卡片
                self.assertTrue(any("异常提醒" in t and "504" in b for t, b, _ in cards))
                # 2. 到达时间点 X 时自动推送了包含尝试/成功/未成功与整体原因的战报卡片
                report_cards = [b for t, b, _ in cards if "整体状态战报" in t]
                self.assertEqual(len(report_cards), 1)
                self.assertIn("累计尝试", report_cards[0])
                self.assertIn("整体原因", report_cards[0])
                self.assertIn("本轮次选课暂未开始", report_cards[0])

    def test_early_open_before_x_accelerates_and_prunes_sibling_sections(self) -> None:
        """验证：早于时间点 X 提前开选时立刻加速不睡 60s，且选上同门课 001 后自动剪除 002/003 不浪费黄金时间。"""
        from datetime import datetime, timedelta

        with tempfile.TemporaryDirectory() as tmp:
            mgr = NeusoftXkSessionManager(Path(tmp))
            mgr.save_session(
                1,
                {
                    "token": "tok-1",
                    "username": "u1",
                    "campus": "1",
                    "batches": [
                        {"code": "MAJOR", "name": "专业选修课（限选课）选课"},
                        {"code": "PE", "name": "体育俱乐部选课"},
                    ],
                },
            )
            selected_cids: list[str] = []
            fetch_calls = 0

            async def fake_bind(self_c: Any, bid: str) -> str:
                return "1"

            async def fake_fetch(self_c: Any, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                nonlocal fetch_calls
                fetch_calls += 1
                return []

            pe_tries = 0

            async def fake_select(self_c: Any, bid: str, tct: str, cid: str, sec: str) -> dict[str, Any]:
                nonlocal pe_tries
                selected_cids.append(cid)
                if cid == "PY001":
                    return {"ok": True, "code": 200, "msg": "选课成功"}
                if cid == "NET002":
                    return {"ok": True, "code": 200, "msg": "选课成功"}
                if cid == "PE058":
                    pe_tries += 1
                    if pe_tries == 1:
                        return {"ok": False, "code": 500, "msg": "本班人数已满"}
                    return {"ok": True, "code": 200, "msg": "选课成功"}
                return {"ok": False, "code": 500, "msg": "不应浪费请求到同课平行班"}

            async def fake_enrolled(self_c: Any, bid: str, **kwargs: Any) -> list[dict[str, Any]]:
                return []

            future_x = (datetime.now() + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
            t0 = time.monotonic()
            with (
                patch.object(NeusoftXkClient, "bind_batch", fake_bind),
                patch.object(NeusoftXkClient, "fetch_courses", fake_fetch),
                patch.object(NeusoftXkClient, "select_course", fake_select),
                patch.object(NeusoftXkClient, "fetch_enrolled_in_batch", fake_enrolled),
            ):
                mgr.start_task(
                    1,
                    {
                        "mode": "chain",
                        "chain_strategy": "interleave",
                        "until_success": True,
                        "keep_alive": False,
                        "click_interval_ms": 250,
                        "batch_switch_interval_ms": 250,
                        "rate_switch_at": future_x,
                        "rate_before_seconds": 60,
                        "rate_after_seconds": 0.25,
                        "stages": [
                            {
                                "batch_id": "MAJOR",
                                "batch_name": "专业选修课（限选课）选课",
                                "teaching_class_type": "TJKC",
                                "mode": "targeted",
                                "target_count": 0,
                                "targets": [
                                    {"clazz_id": "PY001", "secret_val": "s1", "course_no": "C_PY", "course_name": "Python", "class_no": "001"},
                                    {"clazz_id": "PY002", "secret_val": "s2", "course_no": "C_PY", "course_name": "Python", "class_no": "002"},
                                    {"clazz_id": "PY003", "secret_val": "s3", "course_no": "C_PY", "course_name": "Python", "class_no": "003"},
                                ],
                            },
                            {
                                "batch_id": "MAJOR",
                                "batch_name": "专业选修课（限选课）选课",
                                "teaching_class_type": "TJKC",
                                "mode": "targeted",
                                "target_count": 0,
                                "targets": [
                                    {"clazz_id": "NET002", "secret_val": "s4", "course_no": "C_NET", "course_name": "互联网应用开发技术", "class_no": "002"},
                                    {"clazz_id": "NET003", "secret_val": "s5", "course_no": "C_NET", "course_name": "互联网应用开发技术", "class_no": "003"},
                                ],
                            },
                            {
                                "batch_id": "PE",
                                "batch_name": "体育俱乐部选课",
                                "teaching_class_type": "TYKC",
                                "mode": "targeted",
                                "target_count": 0,
                                "targets": [
                                    {"clazz_id": "PE058", "secret_val": "s6", "course_no": "C_PE", "course_name": "体育（四）", "class_no": "058"},
                                ],
                            },
                        ],
                    },
                )
                for _ in range(120):
                    st = mgr.status(1)["task"]
                    if st["status"] not in ("running", "paused"):
                        break
                    time.sleep(0.05)
                elapsed = time.monotonic() - t0
                st = mgr.status(1)["task"]
                self.assertEqual(st["status"], "succeeded")
                self.assertEqual(len(st["succeeded_courses"]), 3)
                # 绝不能因 future_x 而白睡 60 秒！
                self.assertLess(elapsed, 5.0)
                # 选上 PY001 和 NET002 后，绝不能再浪费请求打 PY002/PY003/NET003！
                self.assertNotIn("PY002", selected_cids)
                self.assertNotIn("PY003", selected_cids)
                self.assertNotIn("NET003", selected_cids)
                # 开选瞬间绝不能触发重型全表 fetch_courses
                self.assertEqual(fetch_calls, 0)

    def test_cross_stage_course_no_prune_and_live_config_hot_reload(self) -> None:
        """验证：自选轮1命中后跨轮同步剪除自选轮3的同课号兜底班，且运行中 save_plan 可热更新变频参数。"""
        from datetime import datetime, timedelta

        with tempfile.TemporaryDirectory() as tmp:
            mgr = NeusoftXkSessionManager(Path(tmp))
            mgr.save_session(
                1,
                {
                    "token": "tok-1",
                    "username": "u1",
                    "campus": "1",
                    "batches": [{"code": "MAJOR", "name": "专业选修课（限选课）选课"}],
                },
            )
            selected_cids: list[str] = []
            tries = 0

            async def fake_bind(self_c: Any, bid: str) -> str:
                return "1"

            async def fake_select(self_c: Any, bid: str, tct: str, cid: str, sec: str) -> dict[str, Any]:
                nonlocal tries
                tries += 1
                selected_cids.append(cid)
                if tries == 1:
                    return {"ok": False, "code": 500, "msg": "本轮次选课暂未开始"}
                return {"ok": True, "code": 200, "msg": "选课成功"}

            async def fake_enrolled(self_c: Any, bid: str, **kwargs: Any) -> list[dict[str, Any]]:
                return []

            far_x = (datetime.now() + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
            past_x = (datetime.now() - timedelta(seconds=5)).strftime("%Y-%m-%d %H:%M:%S")
            with (
                patch.object(NeusoftXkClient, "bind_batch", fake_bind),
                patch.object(NeusoftXkClient, "select_course", fake_select),
                patch.object(NeusoftXkClient, "fetch_enrolled_in_batch", fake_enrolled),
            ):
                mgr.start_task(
                    1,
                    {
                        "mode": "chain",
                        "chain_strategy": "interleave",
                        "until_success": True,
                        "keep_alive": False,
                        "rate_switch_at": far_x,
                        "rate_before_seconds": 60,
                        "rate_after_seconds": 0.25,
                        "stages": [
                            {
                                "batch_id": "MAJOR",
                                "batch_name": "专业选修课（限选课）选课",
                                "teaching_class_type": "TJKC",
                                "mode": "targeted",
                                "target_count": 0,
                                "targets": [
                                    {"clazz_id": "PY001", "secret_val": "s1", "course_no": "C_PY", "course_name": "Python", "class_no": "001"},
                                ],
                            },
                            {
                                "batch_id": "MAJOR",
                                "batch_name": "专业选修课（限选课）选课",
                                "teaching_class_type": "TJKC",
                                "mode": "targeted",
                                "target_count": 0,
                                "targets": [
                                    {"clazz_id": "PY002", "secret_val": "s2", "course_no": "C_PY", "course_name": "Python", "class_no": "002"},
                                    {"clazz_id": "PY003", "secret_val": "s3", "course_no": "C_PY", "course_name": "Python", "class_no": "003"},
                                ],
                            },
                        ],
                    },
                )
                # 等待进入 60 秒休眠后，在线热更新 rate_switch_at 到已过期时间，应立刻唤醒并命中 PY001
                time.sleep(0.35)
                t0 = time.monotonic()
                mgr.save_plan(1, {"rate_switch_at": past_x, "rate_before_seconds": 60, "rate_after_seconds": 0.25}, silent=True)
                for _ in range(100):
                    st = mgr.status(1)["task"]
                    if st["status"] not in ("running", "paused"):
                        break
                    time.sleep(0.05)
                elapsed = time.monotonic() - t0
                st = mgr.status(1)["task"]
                self.assertEqual(st["status"], "succeeded")
                # 热更新立刻唤醒，无需等满 60 秒！
                self.assertLess(elapsed, 4.0)
                # 自选轮1 命中 PY001 后，自选轮2 的同课号兜底 PY002/PY003 同步剪除，零浪费！
                self.assertNotIn("PY002", selected_cids)
                self.assertNotIn("PY003", selected_cids)
                self.assertTrue(any("已热更新运行参数" in l["text"] for l in st["logs"]))


if __name__ == "__main__":
    unittest.main()
