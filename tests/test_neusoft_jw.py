"""东软教务系统（teach.neusoft.edu.cn）离线单测。

覆盖：
1. 纯 Python RSA SPKI 解析与 PKCS#1 v1.5 加密；
2. 企微长轮询 JSONP / JSON 解析；
3. 成绩明细归一化与有效成绩加权 GPA / 均分 / 学分汇总（跳过无效初修记录）；
4. 离线模拟登录与全量概览拉取。
"""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from kedaibiao.net.http import Response
from kedaibiao.platforms.neusoft.jw import (
    NeusoftJwClient,
    normalize_grade_row,
    parse_jsonp_or_json,
    parse_rsa_spki,
    rsa_encrypt_spki_b64,
    summarize_grades,
)

# 测试用 1024-bit RSA 公钥（公开非敏感 DER 结构，仅用于算法自检）
_SAMPLE_SPKI_B64 = (
    "MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQCLMR0Ab69V/mRhIrWYOT4iSiVv"
    "o5iv5ta/P44tSxeRLeo+eLvXkDb/8LSaRotH4inXC2QLojO6FhsVAVtVorVap8IU"
    "DPcY5ohfoIPKON4NkVe3PbMWXDHYp5aO/N0QMPLr3NhzRlJfDLmlO8DbUpFaY15z"
    "30xaNjdD2IKC1Z9jNQIDAQAB"
)


class RsaAndJsonpTest(unittest.TestCase):
    def test_parse_rsa_spki_and_encrypt(self) -> None:
        n, e = parse_rsa_spki(_SAMPLE_SPKI_B64)
        self.assertEqual(e, 65537)
        self.assertGreaterEqual(n.bit_length(), 1020)
        c1 = rsa_encrypt_spki_b64("student123", _SAMPLE_SPKI_B64)
        c2 = rsa_encrypt_spki_b64("student123", _SAMPLE_SPKI_B64)
        self.assertEqual(len(base64.b64decode(c1)), 128)
        # PKCS#1 v1.5 随机填充，两次密文不同
        self.assertNotEqual(c1, c2)

    def test_parse_jsonp_or_json(self) -> None:
        self.assertEqual(
            parse_jsonp_or_json('jsonpCallback({"status":"QRCODE_SCAN_SUCC","auth_code":"abc"})'),
            {"status": "QRCODE_SCAN_SUCC", "auth_code": "abc"},
        )
        self.assertEqual(
            parse_jsonp_or_json('{"status":"QRCODE_SCAN_ING"}'),
            {"status": "QRCODE_SCAN_ING"},
        )
        self.assertEqual(parse_jsonp_or_json("not json"), {})


class GradeSummaryTest(unittest.TestCase):
    def test_normalize_and_summarize_skips_invalid_rows(self) -> None:
        raw_rows = [
            {
                "XNXQDM": "2026-2027-1",
                "XNXQDM_DISPLAY": "2026-2027-1学期",
                "KCH": "C001",
                "KCM": "美学概论",
                "KKDWDM_DISPLAY": "艺术中心",
                "XSZCJMC": "89",
                "ZCJ": 89.0,
                "XFJD": 3.9,
                "XF": 2.0,
                "XS": 32.0,
                "PSCJ_DISPLAY": "48",
                "PSCJXS": "50",
                "QMCJ_DISPLAY": "81",
                "QMCJXS": "50",
                "KCXZDM_DISPLAY": "公共课",
                "CXCKDM_DISPLAY": "初修",
                "SFJG": "1",
                "SFYX": "1",
                "KSSJ": "2026-11-16",
            },
            {
                "XNXQDM": "2025-2026-2",
                "XNXQDM_DISPLAY": "2025-2026-2学期",
                "KCH": "C002",
                "KCM": "大学英语",
                "XSZCJMC": "54",
                "ZCJ": 54.0,
                "XFJD": 0.4,
                "XF": 2.0,
                "SFJG": "0",
                "SFYX": "0",  # 无效记录（已被补考覆盖）
            },
            {
                "XNXQDM": "2025-2026-2",
                "XNXQDM_DISPLAY": "2025-2026-2学期",
                "KCH": "C002",
                "KCM": "大学英语",
                "XSZCJMC": "70",
                "ZCJ": 70.0,
                "XFJD": 2.0,
                "XF": 2.0,
                "SFJG": "1",
                "SFYX": "1",
            },
        ]
        grades = [normalize_grade_row(r) for r in raw_rows]
        self.assertEqual(grades[0]["detail_text"], "平时 48(50%) / 期末 81(50%)")
        stats = summarize_grades(grades)
        self.assertEqual(stats["total_courses"], 2)
        self.assertEqual(stats["all_rows_count"], 3)
        self.assertEqual(stats["passed_courses"], 2)
        self.assertEqual(stats["failed_courses"], 0)
        self.assertEqual(stats["earned_credits"], 4.0)
        # (2*3.9 + 2*2.0) / 4 = 2.95
        self.assertEqual(stats["weighted_gpa"], 2.95)
        # (2*89 + 2*70) / 4 = 79.5
        self.assertEqual(stats["weighted_avg"], 79.5)
        self.assertEqual(len(stats["terms"]), 2)


class _FakeJwHttp:
    def __init__(self) -> None:
        self.saved = False
        self.requests: list[tuple[str, str]] = []

    def load_cookies(self, path: Path) -> None:
        pass

    def save_cookies(self, path: Path) -> None:
        self.saved = True
        path.write_text("[]", encoding="utf-8")

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout: float = 15.0,
    ) -> Response:
        self.requests.append((method, url))
        if "funauth-login.do" in url:
            html = f'var rsaPublicKey = "{_SAMPLE_SPKI_B64}";'
            return Response(status=200, url=url, body=html.encode("utf-8"))
        if "loginValidate.do" in url:
            return Response(status=200, url=url, body=b'{"validate":"success"}')
        if "currentUser.do" in url:
            payload = {
                "code": "0",
                "datas": {
                    "userId": "25000000001",
                    "userName": "测试同学",
                    "userType": "student",
                    "userGroups": [{"roleName": "学生组"}],
                    "welcomeInfo": {"xnxqdm": "2026-2027-1", "xnxqmc": "2026-2027-1学期", "classWeek": 18},
                },
            }
            return Response(status=200, url=url, body=json.dumps(payload).encode("utf-8"))
        if "xscjcx.do" in url:
            payload = {
                "code": "0",
                "datas": {
                    "xscjcx": {
                        "rows": [
                            {
                                "XNXQDM": "2026-2027-1",
                                "XNXQDM_DISPLAY": "2026-2027-1学期",
                                "KCH": "11001",
                                "KCM": "高等数学",
                                "XSZCJMC": "90",
                                "ZCJ": 90.0,
                                "XFJD": 4.0,
                                "XF": 4.0,
                                "SFJG": "1",
                                "SFYX": "1",
                            }
                        ]
                    }
                },
            }
            return Response(status=200, url=url, body=json.dumps(payload).encode("utf-8"))
        if "student/courses.do" in url:
            payload = {"code": "0", "datas": [{"courseNo": "11001", "courseName": "高等数学", "credit": 4}]}
            return Response(status=200, url=url, body=json.dumps(payload).encode("utf-8"))
        if "student/exams.do" in url:
            payload = {"code": "0", "datas": [{"courseNo": "11001", "courseName": "高等数学", "examPlace": "A1-101"}]}
            return Response(status=200, url=url, body=json.dumps(payload).encode("utf-8"))
        return Response(status=200, url=url, body=b'{"code":"0","datas":{}}')


class NeusoftJwClientFlowTest(unittest.IsolatedAsyncioTestCase):
    async def test_login_and_fetch_overview(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_http = _FakeJwHttp()
            cookie_file = Path(tmp) / "jw.cookies.json"
            client = NeusoftJwClient(fake_http, cookie_file=cookie_file)  # type: ignore[arg-type]
            res = await client.login_password("25000000001", "dummy-pass")
            self.assertTrue(res["ok"])
            self.assertEqual(res["profile"]["name"], "测试同学")
            self.assertTrue(fake_http.saved)

            ov = await client.fetch_overview()
            self.assertTrue(ov["logged_in"])
            self.assertEqual(ov["stats"]["weighted_gpa"], 4.0)
            self.assertEqual(len(ov["grades"]), 1)
            self.assertEqual(len(ov["courses"]), 1)
            self.assertEqual(len(ov["exams"]), 1)


if __name__ == "__main__":
    unittest.main()
