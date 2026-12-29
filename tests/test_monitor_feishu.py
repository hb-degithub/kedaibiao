"""作业/课程智能提醒轮询与飞书远程控制单测（完全离线）。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

from kedaibiao.config.overrides import OverrideStore
from kedaibiao.notify.feishu import (
    FeishuConfig,
    build_reminder_card,
    parse_feishu_command,
    sign_webhook,
)
from kedaibiao.tasks.monitor import (
    MonitorConfig,
    MonitorStateStore,
    SmartMonitor,
    in_quiet_hours,
    save_monitor_config,
)


class FeishuProtocolTest(unittest.TestCase):
    def test_sign_webhook_matches_feishu_spec(self) -> None:
        ts = 1700000000
        secret = "my-secret-key"
        expected = base64.b64encode(
            hmac.new(f"{ts}\n{secret}".encode("utf-8"), b"", hashlib.sha256).digest()
        ).decode("ascii")
        self.assertEqual(sign_webhook(ts, secret), expected)

    def test_parse_feishu_command_variants_and_ignores_chatter(self) -> None:
        c1 = parse_feishu_command("@_user_1 完成 A1")
        assert c1 is not None
        self.assertEqual((c1.action, c1.args), ("complete", ["A1"]))

        c2 = parse_feishu_command("刷课C2 5")
        assert c2 is not None
        self.assertEqual((c2.action, c2.args), ("brush", ["C2", "5"]))

        c3 = parse_feishu_command("/干跑 #A3")
        assert c3 is not None
        self.assertEqual((c3.action, c3.args), ("dry_run", ["A3"]))

        c4 = parse_feishu_command("巡检")
        assert c4 is not None
        self.assertEqual(c4.action, "scan")

        c5 = parse_feishu_command("绑定我")
        assert c5 is not None
        self.assertEqual((c5.action, c5.args), ("bind", ["me"]))

        c6 = parse_feishu_command("我的id")
        assert c6 is not None
        self.assertEqual(c6.action, "whoami")

        # 群里普通聊天不能误触发
        self.assertIsNone(parse_feishu_command("今天晚饭吃什么"))
        self.assertIsNone(parse_feishu_command("@_user_1 哈哈哈"))

    def test_in_quiet_hours_overnight_and_daytime(self) -> None:
        self.assertTrue(in_quiet_hours("23:00-07:30", datetime(2026, 12, 29, 23, 30)))
        self.assertTrue(in_quiet_hours("23:00-07:30", datetime(2026, 12, 29, 6, 45)))
        self.assertFalse(in_quiet_hours("23:00-07:30", datetime(2026, 12, 29, 10, 0)))
        self.assertTrue(in_quiet_hours("12:00-14:00", datetime(2026, 12, 29, 13, 0)))
        self.assertFalse(in_quiet_hours("", datetime(2026, 12, 29, 23, 30)))

    def test_build_reminder_card_contains_codes_and_buttons(self) -> None:
        card = build_reminder_card(
            title="提醒",
            summary="摘要",
            assignments=[
                {
                    "code": "A1",
                    "platform_label": "东软智慧教育",
                    "course_name": "大学物理",
                    "title": "第一章测验",
                    "hours_left": 3.5,
                    "stage": "urgent",
                }
            ],
            courses=[
                {
                    "code": "C1",
                    "platform_label": "东软智慧教育",
                    "title": "沟通与演讲",
                    "progress_text": "24/26 (92%)",
                    "pending": 2,
                }
            ],
            urgent=True,
            console_base_url="http://192.168.100.115:8765",
            allow_remote_submit=True,
            include_buttons=True,
        )
        self.assertEqual(card["header"]["template"], "red")
        action_blocks = [e for e in card["elements"] if e.get("tag") == "action"]
        self.assertEqual(len(action_blocks), 1)
        cmds = [b.get("value", {}).get("cmd") for b in action_blocks[0]["actions"] if "value" in b]
        self.assertIn("complete A1", cmds)
        self.assertIn("brush C1", cmds)
        self.assertIn("scan", cmds)
        # 验证不包含飞书移动端会显示为字面反引号的 `A1` 和 “无截止时间” 噪音
        all_md = "\n".join(
            (e.get("text") or {}).get("content", "")
            for e in card["elements"]
            if e.get("tag") == "div"
        )
        self.assertIn("**[A1]**", all_md)
        self.assertIn("**[C1]**", all_md)
        self.assertNotIn("`A1`", all_md)
        self.assertNotIn("无截止时间", all_md)


class MonitorStoreAndConfigTest(unittest.TestCase):
    def test_alert_dedup_escalation_and_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            st = MonitorStateStore(Path(tmp) / "test.db")
            t0 = 1_700_000_000.0
            self.assertTrue(st.should_notify("k1", "new", cooldown_seconds=3600, now=t0))
            st.record_notified([("k1", "new", {"title": "hw"})], now=t0)
            # 冷却期内同级别不重复推
            self.assertFalse(st.should_notify("k1", "new", cooldown_seconds=3600, now=t0 + 600))
            # 升级为 urgent 立即穿透冷却
            self.assertTrue(st.should_notify("k1", "urgent", cooldown_seconds=3600, now=t0 + 600))
            st.record_notified([("k1", "urgent", {"title": "hw"})], now=t0 + 600)
            self.assertFalse(st.should_notify("k1", "urgent", cooldown_seconds=3600, now=t0 + 1200))
            # 过冷却期后可再次提醒
            self.assertTrue(st.should_notify("k1", "urgent", cooldown_seconds=3600, now=t0 + 5000))

    def test_config_save_preserves_and_masks_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OverrideStore(Path(tmp) / "test.db")
            save_monitor_config(
                store,
                {
                    "enabled": True,
                    "interval_minutes": 15,
                    "platforms": ["neusoft", "unipus"],
                    "feishu": {
                        "app_id": "cli_123",
                        "app_secret": "super-secret-value",
                        "receive_id": "oc_abc",
                        "remote_control_enabled": True,
                    },
                },
            )
            cfg = MonitorConfig.load(store.all("monitor."))
            self.assertTrue(cfg.enabled)
            self.assertEqual(cfg.interval_minutes, 15)
            self.assertEqual(cfg.platforms, ("neusoft", "unipus"))
            self.assertEqual(cfg.feishu.app_secret, "super-secret-value")
            pub = cfg.to_public_dict()
            self.assertNotIn("app_secret", pub["feishu"])
            self.assertTrue(pub["feishu"]["app_secret_configured"])
            self.assertTrue(pub["feishu"]["long_connection_enabled"])
            self.assertEqual(
                pub["feishu"]["can_long_connect"],
                pub["feishu"]["lark_oapi_available"],
            )

            # 可关闭长连接，且空字符串不覆盖原密钥
            save_monitor_config(
                store,
                {
                    "feishu": {
                        "app_secret": "",
                        "allow_remote_submit": True,
                        "long_connection_enabled": False,
                    }
                },
            )
            cfg2 = MonitorConfig.load(store.all("monitor."))
            self.assertEqual(cfg2.feishu.app_secret, "super-secret-value")
            self.assertTrue(cfg2.feishu.allow_remote_submit)
            self.assertFalse(cfg2.feishu.long_connection_enabled)
            self.assertFalse(cfg2.feishu.can_long_connect)

            # clear_app_secret 显式清除
            save_monitor_config(store, {"feishu": {"clear_app_secret": True}})
            cfg3 = MonitorConfig.load(store.all("monitor."))
            self.assertEqual(cfg3.feishu.app_secret, "")


class _FakeConsoleService:
    def __init__(self) -> None:
        self.environ: dict[str, str] = {}
        self.submit_calls: list[tuple[str, str, bool]] = []
        self.action_calls: list[tuple[str, str, dict[str, Any]]] = []
        self.auto_all_calls: list[dict[str, Any]] = []
        self._urgent_dl = (datetime.now() + timedelta(hours=3)).isoformat(timespec="minutes")

    def accounts(self, viewer: Any) -> dict[str, Any]:
        return {
            "accounts": [
                {"id": 1, "platform": "neusoft", "username": "u1", "label": "东软号", "is_active": True},
                {"id": 2, "platform": "unipus", "username": "u2", "label": "U校园号", "is_active": True},
            ]
        }

    def sync_account_progress(self, viewer: Any, account_id: int) -> dict[str, Any]:
        if account_id == 1:
            return {
                "ok": True,
                "progress": {
                    "ok": True,
                    "pending_assignments": [
                        {
                            "id": "hw-1",
                            "title": "第一章测验",
                            "course_name": "大学物理",
                            "course_id": "c-phy",
                            "kind": "homework",
                            "deadline": self._urgent_dl,
                        }
                    ],
                    "courses": [
                        {
                            "id": "c-speech",
                            "name": "沟通与演讲",
                            "done": 24,
                            "total": 26,
                            "supported_pending": 2,
                        },
                        {
                            "id": "c-img-only",
                            "name": "体育",
                            "done": 0,
                            "total": 3,
                            "supported_pending": 0,
                        },
                    ],
                },
            }
        return {
            "ok": True,
            "progress": {
                "ok": True,
                "pending_assignments": [],
                "courses": [
                    {"id": "u-book-1", "name": "视听说教程", "done": 10, "total": 20},
                ],
            },
        }

    def submit_assignment(
        self, platform: str, assignment_id: str, *, viewer: Any = None, confirm: bool = False
    ) -> dict[str, Any]:
        self.submit_calls.append((platform, assignment_id, confirm))
        return {"ok": True, "summary": f"submitted={confirm}"}

    def run_action(
        self, platform: str, action: str, params: dict[str, Any], *, viewer: Any = None
    ) -> dict[str, Any]:
        self.action_calls.append((platform, action, dict(params)))
        return {"title": "ok", "fields": [{"label": "完成", "value": params.get("limit", 1)}]}

    def start_unipus_auto_complete_all(self, **kwargs: Any) -> dict[str, Any]:
        self.auto_all_calls.append(kwargs)
        return {"job_id": "j-all-1", "status": "succeeded", "summary": "done"}

    def job(self, job_id: str) -> dict[str, Any]:
        return {"job_id": job_id, "status": "succeeded", "summary": "done", "logs": []}

    def jobs(self, viewer: Any = None) -> dict[str, Any]:
        return {"jobs": [{"job_id": "j-1", "title": "示例任务", "status": "succeeded", "summary": "OK"}]}


class SmartMonitorWorkflowTest(unittest.TestCase):
    def test_scan_push_dedup_and_remote_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = _FakeConsoleService()
            mon = SmartMonitor(svc, Path(tmp) / "kdb.db")
            mon.save_config(
                {
                    "feishu": {
                        "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/test",
                        "verification_token": "tok-xyz",
                        "remote_control_enabled": True,
                        "allow_remote_submit": False,
                    }
                }
            )
            sent_cards: list[dict[str, Any]] = []

            def fake_send(card: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
                sent_cards.append(card)
                return {"ok": True, "channels": ["webhook"], "message_id": "m1", "error": ""}

            with patch.object(mon.feishu_client(), "send_card", side_effect=fake_send):
                r1 = mon.scan_once(force_notify=False)
                self.assertTrue(r1["ok"])
                self.assertTrue(r1["pushed"])
                self.assertEqual(r1["assignments_total"], 1)
                # 仅剩图片的体育课不计入待刷课程
                self.assertEqual(r1["courses_total"], 2)
                self.assertEqual(len(sent_cards), 1)
                self.assertEqual(sent_cards[0]["header"]["template"], "red")

                # 第二轮在冷却期内不再重复推
                r2 = mon.scan_once(force_notify=False)
                self.assertFalse(r2["pushed"])
                self.assertEqual(len(sent_cards), 1)

                # 默认关闭 allow_remote_submit：执行「完成 A1」走干跑保护
                cmd_dry = mon.execute_command_text("完成 A1")
                self.assertTrue(cmd_dry["ok"])
                self.assertEqual(svc.submit_calls[-1], ("neusoft", "hw-1", False))

                # 开启远程真提交后再执行「完成 A1」与「刷课 C2」
                mon.save_config({"feishu": {"allow_remote_submit": True}})
                cmd_live = mon.execute_command_text("完成 A1")
                self.assertTrue(cmd_live["ok"])
                self.assertEqual(svc.submit_calls[-1], ("neusoft", "hw-1", True))

                # 找到东软课程编号并刷课
                neu_code = next(c["code"] for c in r1["courses"] if c["platform"] == "neusoft")
                cmd_brush = mon.execute_command_text(f"刷课 {neu_code}")
                self.assertTrue(cmd_brush["ok"])
                self.assertEqual(svc.action_calls[-1], ("neusoft", "study", {"course": "c-speech", "limit": 2}))

                # 平台级一键刷 U校园
                cmd_u = mon.execute_command_text("刷课 U校园")
                self.assertTrue(cmd_u["ok"])
                self.assertEqual(len(svc.auto_all_calls), 1)
                self.assertTrue(svc.auto_all_calls[0]["confirm"])

    def test_feishu_callbacks_challenge_and_token_guard(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc = _FakeConsoleService()
            mon = SmartMonitor(svc, Path(tmp) / "kdb.db")
            mon.save_config(
                {
                    "feishu": {
                        "verification_token": "sec-token",
                        "remote_control_enabled": True,
                    }
                }
            )
            # 错误 token 拒绝
            bad = mon.handle_feishu_event({"type": "url_verification", "token": "wrong", "challenge": "abc"})
            self.assertEqual(bad.get("status"), 403)
            # 正确 token 回显 challenge
            ok = mon.handle_feishu_event({"type": "url_verification", "token": "sec-token", "challenge": "abc"})
            self.assertEqual(ok, {"challenge": "abc"})
            # 卡片回调返回即时 toast
            card_res = mon.handle_feishu_card_action(
                {
                    "token": "sec-token",
                    "open_id": "ou_1",
                    "action": {"value": {"cmd": "help"}},
                }
            )
            self.assertIn("toast", card_res)
            self.assertEqual(card_res["toast"]["type"], "info")

    def test_first_message_auto_binds_and_autodiscover_fills_config(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            svc = _FakeConsoleService()
            mon = SmartMonitor(svc, Path(tmp) / "kdb.db")
            mon.save_config(
                {
                    "feishu": {
                        "remote_control_enabled": True,
                        "long_connection_enabled": False,
                    }
                }
            )
            # 1. 未配置 receive_id 时，私聊发任意一句“你好”自动识别并绑定 open_id
            with patch.object(mon, "_send_reply_card") as mock_reply:
                ev_res = mon.handle_feishu_event(
                    {
                        "header": {"event_type": "im.message.receive_v1"},
                        "event": {
                            "sender": {"sender_id": {"open_id": "ou_auto_user"}},
                            "message": {
                                "message_id": "om_auto_1",
                                "chat_id": "oc_p2p_1",
                                "chat_type": "p2p",
                                "message_type": "text",
                                "content": '{"text":"你好"}',
                            },
                        },
                    }
                )
            self.assertTrue(ev_res.get("auto_bound"))
            cfg = mon.config()
            self.assertEqual(cfg.feishu.receive_id_type, "open_id")
            self.assertEqual(cfg.feishu.receive_id, "ou_auto_user")
            self.assertEqual(cfg.feishu.allowed_open_ids, ("ou_auto_user",))

            # 2. 一键自动识别：重置 receive_id 后模拟单群 + 单成员自动填入
            mon.save_config(
                {
                    "feishu": {
                        "app_id": "cli_demo",
                        "app_secret": "sec_demo",
                        "receive_id": "",
                        "allowed_open_ids": "",
                        "long_connection_enabled": False,
                    }
                }
            )
            mon._last_seen_sender = {}
            client = mon.feishu_client()
            with (
                patch.object(client, "get_tenant_access_token", return_value="t-1"),
                patch.object(client, "get_bot_info", return_value={"app_name": "课代表助手", "open_id": "ou_bot"}),
                patch.object(client, "list_chats", return_value=[{"chat_id": "oc_only", "name": "我的提醒群"}]),
                patch.object(
                    client,
                    "list_chat_members",
                    return_value=[{"open_id": "ou_member_1", "name": "张三", "chat_id": "oc_only"}],
                ),
            ):
                disc = mon.autodiscover_feishu({"auto_enable": False, "auto_apply": True})
            self.assertTrue(disc["ok"])
            self.assertEqual(disc["bot"]["app_name"], "课代表助手")
            self.assertEqual(disc["applied"]["receive_id"], "oc_only")
            self.assertEqual(disc["applied"]["receive_id_type"], "chat_id")
            self.assertEqual(disc["applied"]["allowed_open_ids"], "ou_member_1")
            cfg2 = mon.config()
            self.assertEqual(cfg2.feishu.receive_id, "oc_only")
            self.assertEqual(cfg2.feishu.allowed_open_ids, ("ou_member_1",))


if __name__ == "__main__":
    unittest.main()
