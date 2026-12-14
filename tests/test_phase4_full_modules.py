"""Phase 4 迁移验证：全平台（neusoft / pinco）与核心模块（answerer / notify / scheduler）热插拔。"""

from __future__ import annotations

import asyncio
import http.client
import tempfile
import threading
import unittest
from pathlib import Path

from kedaibiao import adapters, answerers, notifiers
from kedaibiao.api import actions as api_actions
from kedaibiao.api.server import make_server
from kedaibiao.api.service import ConsoleError, ConsoleService, Viewer
from kedaibiao.config.settings import load_settings
from kedaibiao.core.models import AnswerSource, Question, QuestionType
from kedaibiao.notify.base import ConsoleNotifier, NullNotifier, WebhookNotifier
from kedaibiao.runtime import build_notifier, build_runtime


class TestPhase4FullModules(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        (self.root / "config" / "local.toml").write_text(
            "[kedaibiao]\n"
            f'db_url = "sqlite:///{self.root}/phase4.db"\n'
            f'session_dir = "{self.root}/sessions"\n'
            'notify = "null"\n'
            "[hotplug]\n"
            'worker_mode = "subprocess"\n',
            encoding="utf-8",
        )
        self.service = ConsoleService(root=self.root, environ={})
        self.addCleanup(
            lambda: self.service.shutdown_jobs(wait_seconds=2.0, detach_workers=False)
        )
        self.addCleanup(self.service.stop_schedule)
        self.service.bootstrap_admin()
        self.admin = Viewer(user_id=1, is_superadmin=True, username="admin")

    def test_all_six_platforms_and_core_modules_discovered_and_reloaded(self) -> None:
        mgr = self.service.module_manager
        for pid in ("unipus", "chaoxing", "pigai", "itest", "neusoft", "pinco"):
            st = mgr.get_status(pid)
            self.assertEqual(st["ui_entry"], f"workspaces/{pid}.js")
            self.assertEqual(st["state"], "active")

        with mgr.acquire("neusoft") as neu_gen:
            self.assertEqual(len(neu_gen.bundle.actions), 5)
        with mgr.acquire("pinco") as pin_gen:
            self.assertEqual(len(pin_gen.bundle.actions), 7)

        for core_id in (
            "answerer.bank",
            "answerer.llm",
            "answerer.rule",
            "notify.console",
            "notify.webhook",
            "notify.email",
            "scheduler.core",
        ):
            self.assertEqual(mgr.get_status(core_id)["state"], "active")

        for mid in ("neusoft", "pinco", "answerer.llm", "scheduler.core"):
            res = self.service.reload_module(self.admin, mid)
            self.assertTrue(res["ok"], mid)
            self.assertEqual(res["generation"], 2, mid)

        self.assertIn("neusoft", adapters)
        self.assertIn("pinco", adapters)
        for name in ("resources", "study", "attendance", "score", "sign"):
            self.assertTrue(api_actions.has_action("neusoft", name))
        for name in ("learning", "material", "answers", "connection", "progress", "submit", "signin"):
            self.assertTrue(api_actions.has_action("pinco", name))
        for name in ("bank", "llm", "rule"):
            self.assertIn(name, answerers)
        for name in ("console", "webhook", "email"):
            self.assertIn(name, notifiers)

    def test_disable_gates_neusoft_and_pinco_with_503(self) -> None:
        self.service.disable_module(self.admin, "neusoft")
        for fn in (
            lambda: self.service.actions("neusoft"),
            lambda: self.service.run_action("neusoft", "courses", {}, viewer=self.admin),
        ):
            with self.assertRaises(ConsoleError) as cm:
                fn()
            self.assertEqual(cm.exception.status, 503)
            self.assertEqual(cm.exception.kind, "module_disabled")

        # pinco 仍不受影响
        self.assertEqual(self.service.actions("pinco")["platform"], "pinco")

        self.service.disable_module(self.admin, "pinco")
        for fn in (
            lambda: self.service.actions("pinco"),
            lambda: self.service.pinco_plan(viewer=self.admin),
            lambda: self.service.pinco_submit_reviewed(
                viewer=self.admin, assignment_id="a1", plan_digest="d1"
            ),
        ):
            with self.assertRaises(ConsoleError) as cm:
                fn()
            self.assertEqual(cm.exception.status, 503)
            self.assertEqual(cm.exception.kind, "module_disabled")

        self.service.enable_module(self.admin, "neusoft")
        self.service.enable_module(self.admin, "pinco")
        self.assertEqual(self.service.actions("neusoft")["platform"], "neusoft")

    def test_answerer_and_notifier_hotplug_disable_effects(self) -> None:
        mgr = self.service.module_manager
        q = Question(
            remote_id="q-judge-1",
            type=QuestionType.JUDGE,
            stem="以下说法是否正确？",
            options=["正确", "错误"],
        )

        # 默认启用 RuleAnswerer（min_confidence=0.1 使启发式答案保留用于断言）
        rt1 = build_runtime(
            root=self.root,
            settings=self.service.settings.merged({"min_confidence": 0.1}),
            environ={},
            module_manager=mgr,
        )
        self.addCleanup(rt1.close)
        ans1 = asyncio.run(rt1.pipeline.answerer.answer([q]))[0]
        self.assertEqual(ans1.source, AnswerSource.HEURISTIC)

        # 禁用 answerer.rule -> 不再有启发式兜底答案
        self.service.disable_module(self.admin, "answerer.rule")
        rt2 = build_runtime(
            root=self.root,
            settings=self.service.settings.merged({"min_confidence": 0.1}),
            environ={},
            module_manager=mgr,
        )
        self.addCleanup(rt2.close)
        ans2 = asyncio.run(rt2.pipeline.answerer.answer([q]))[0]
        self.assertEqual(ans2.source, AnswerSource.UNKNOWN)
        self.assertEqual(ans2.confidence, 0.0)

        # 禁用全部答题器也不会抛空链异常
        self.service.disable_module(self.admin, "answerer.bank")
        self.service.disable_module(self.admin, "answerer.llm")
        rt3 = build_runtime(root=self.root, environ={}, module_manager=mgr)
        self.addCleanup(rt3.close)
        ans3 = asyncio.run(rt3.pipeline.answerer.answer([q]))[0]
        self.assertEqual(ans3.source, AnswerSource.UNKNOWN)

        self.service.enable_module(self.admin, "answerer.bank")
        self.service.enable_module(self.admin, "answerer.llm")
        self.service.enable_module(self.admin, "answerer.rule")

        # 通知模块降级验证
        wh_env = {"KEDAIBIAO_NOTIFY_WEBHOOK_URL": "http://127.0.0.1:9/hook"}
        wh_settings = load_settings(root=self.root, environ={"KEDAIBIAO_NOTIFY": "webhook"})
        n1 = build_notifier(wh_settings, environ=wh_env, module_manager=mgr)
        self.assertIsInstance(n1, WebhookNotifier)

        self.service.disable_module(self.admin, "notify.webhook")
        n2 = build_notifier(wh_settings, environ=wh_env, module_manager=mgr)
        self.assertIsInstance(n2, ConsoleNotifier)

        self.service.disable_module(self.admin, "notify.console")
        n3 = build_notifier(wh_settings, environ=wh_env, module_manager=mgr)
        self.assertIsInstance(n3, NullNotifier)

        self.service.enable_module(self.admin, "notify.webhook")
        self.service.enable_module(self.admin, "notify.console")

    def test_scheduler_hotplug_disable_and_reload_lifecycle(self) -> None:
        cfg = self.root / "config" / "local.toml"
        base_toml = (
            "[kedaibiao]\n"
            f'db_url = "sqlite:///{self.root}/phase4.db"\n'
            f'session_dir = "{self.root}/sessions"\n'
            'notify = "null"\n'
            "[hotplug]\n"
            'worker_mode = "subprocess"\n'
            "[schedule]\n"
            "enabled = true\n"
            "tick = {tick}\n"
            "[[schedule.jobs]]\n"
            'name = "daily-check"\n'
            'platform = "unipus"\n'
            'every = "1h"\n'
            "live = false\n"
        )
        cfg.write_text(base_toml.format(tick="10.0"), encoding="utf-8")

        st1 = self.service.start_schedule()
        self.assertTrue(st1["started"])
        self.assertTrue(st1["running"])
        self.assertEqual(st1["tick"], 10.0)

        # 修改定时配置后重载 scheduler.core：自动重启且应用新 tick
        cfg.write_text(base_toml.format(tick="2.0"), encoding="utf-8")
        rel = self.service.reload_module(self.admin, "scheduler.core")
        self.assertTrue(rel["ok"])
        self.assertEqual(rel["generation"], 2)
        st2 = self.service.schedule_status()
        self.assertTrue(st2["running"])
        self.assertEqual(st2["tick"], 2.0)

        # 禁用 scheduler.core -> 自动停机，且拒绝再启
        dis = self.service.disable_module(self.admin, "scheduler.core")
        self.assertEqual(dis["module"]["state"], "disabled")
        st3 = self.service.schedule_status()
        self.assertFalse(st3["running"])
        st4 = self.service.start_schedule()
        self.assertFalse(st4["started"])

        self.service.enable_module(self.admin, "scheduler.core")
        st5 = self.service.start_schedule()
        self.assertTrue(st5["started"])
        self.assertTrue(st5["running"])

    def test_static_all_six_workspace_modules_served(self) -> None:
        httpd = make_server(self.service, host="127.0.0.1", port=0)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close()))

        checks = (
            ("/static/v3/workspaces/registry.js", "loadWorkspace"),
            ("/static/v3/workspaces/unipus.js", "openUnipusBrushDrawer"),
            ("/static/v3/workspaces/pigai.js", "openPigaiDrawer"),
            ("/static/v3/workspaces/chaoxing.js", "openChaoxingDrawer"),
            ("/static/v3/workspaces/itest.js", "openItestAutoDrawer"),
            ("/static/v3/workspaces/neusoft.js", "openNeusoftStudyDrawer"),
            ("/static/v3/workspaces/pinco.js", "openPincoPlanDrawer"),
            ("/static/v3/workspaces.js", "workspaces/pinco.js"),
        )
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            for path, needle in checks:
                conn.request("GET", path)
                resp = conn.getresponse()
                text = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200, path)
                self.assertIn(needle, text, path)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
