"""Phase 3 迁移验证：chaoxing / itest 模块化、UDS 实时控制透传与动态工作区。"""

from __future__ import annotations

import http.client
import json
import os
import signal
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from kedaibiao import adapters
from kedaibiao.api import actions as api_actions
from kedaibiao.api.server import make_server
from kedaibiao.api.service import ConsoleError, ConsoleService, Viewer
from kedaibiao.core.models import Credentials


class TestPhase3ChaoxingAndItestModules(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        (self.root / "config" / "local.toml").write_text(
            "[kedaibiao]\n"
            f'db_url = "sqlite:///{self.root}/phase3.db"\n'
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
        _, admin_pass = self.service.bootstrap_admin()
        assert admin_pass is not None
        self.admin_pass = admin_pass
        self.admin = Viewer(user_id=1, is_superadmin=True, username="admin")
        self.spawned_pids: list[int] = []
        self.addCleanup(self._cleanup_pids)

    def _cleanup_pids(self) -> None:
        for pid in self.spawned_pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    def _start_http(self, svc: ConsoleService) -> tuple[int, str]:
        server = make_server(svc, host="127.0.0.1", port=0)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        port = server.server_address[1]
        cookie = self._login_cookie(port)
        return port, cookie

    def _login_cookie(self, port: int) -> str:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            body = json.dumps({"username": "admin", "password": self.admin_pass})
            conn.request(
                "POST",
                "/api/auth/login",
                body=body,
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 200)
            cookie_hdr = resp.getheader("Set-Cookie") or ""
            return cookie_hdr.split(";", 1)[0]
        finally:
            conn.close()

    def test_chaoxing_and_itest_manifests_reload_and_rebind(self) -> None:
        mgr = self.service.module_manager
        cx_st = mgr.get_status("chaoxing")
        it_st = mgr.get_status("itest")
        self.assertEqual(cx_st["ui_entry"], "workspaces/chaoxing.js")
        self.assertEqual(it_st["ui_entry"], "workspaces/itest.js")
        self.assertEqual(cx_st["state"], "active")
        self.assertEqual(it_st["state"], "active")

        with mgr.acquire("chaoxing") as cx_gen:
            self.assertEqual(len(cx_gen.bundle.actions), 5)
            self.assertEqual(
                [h.job_type for h in cx_gen.bundle.job_handlers],
                ["chaoxing.exam", "chaoxing.quiz", "chaoxing.study"],
            )
        with mgr.acquire("itest") as it_gen:
            self.assertEqual(len(it_gen.bundle.actions), 6)
            self.assertEqual(
                [h.job_type for h in it_gen.bundle.job_handlers],
                ["itest.auto"],
            )

        r_cx = self.service.reload_module(self.admin, "chaoxing")
        r_it = self.service.reload_module(self.admin, "itest")
        self.assertTrue(r_cx["ok"])
        self.assertTrue(r_it["ok"])
        self.assertEqual(r_cx["generation"], 2)
        self.assertEqual(r_it["generation"], 2)
        self.assertIn("chaoxing", adapters)
        self.assertIn("itest", adapters)
        for name in ("tasks", "study", "exams", "exam", "quiz"):
            self.assertTrue(api_actions.has_action("chaoxing", name))
        for name in ("exams", "entry", "paper", "answers", "fill", "submit"):
            self.assertTrue(api_actions.has_action("itest", name))

    def test_disable_gates_chaoxing_and_itest_with_503(self) -> None:
        self.service.disable_module(self.admin, "chaoxing")
        for fn in (
            lambda: self.service.actions("chaoxing"),
            lambda: self.service.chaoxing_meta({"action": "exam", "course": "c1"}, viewer=self.admin),
            lambda: self.service.chaoxing_meta_batch(
                {"course": "c1", "items": [{"action": "exam", "exam_id": "e1"}]},
                viewer=self.admin,
            ),
            lambda: self.service.start_chaoxing_job(
                "exam", {"course": "c1", "exam_id": "e1"}, viewer=self.admin
            ),
        ):
            with self.assertRaises(ConsoleError) as cm:
                fn()
            self.assertEqual(cm.exception.status, 503)
            self.assertEqual(cm.exception.kind, "module_disabled")

        # itest 此时仍完全可用
        self.assertEqual(self.service.actions("itest")["platform"], "itest")

        self.service.disable_module(self.admin, "itest")
        for fn in (
            lambda: self.service.actions("itest"),
            lambda: self.service.start_itest_auto("1099", viewer=self.admin),
            lambda: self.service.save_itest_manual("1099", {"q1": "A"}, viewer=self.admin),
        ):
            with self.assertRaises(ConsoleError) as cm:
                fn()
            self.assertEqual(cm.exception.status, 503)
            self.assertEqual(cm.exception.kind, "module_disabled")

        self.service.enable_module(self.admin, "chaoxing")
        self.service.enable_module(self.admin, "itest")
        self.assertEqual(self.service.actions("chaoxing")["platform"], "chaoxing")

    def test_detached_chaoxing_worker_uds_live_control_survives_reload_drain_and_restart(self) -> None:
        worker_mod = self.root / "chaoxing_dummy_worker.py"
        worker_mod.write_text(
            "import threading\n"
            "\n"
            "def run_dummy_cx(ctx):\n"
            "    done = threading.Event()\n"
            "    pointers = []\n"
            "    ctx.register_command('chaoxing.live', lambda _p: ({'ok': True}, b'\\xff\\xd8JPEGFRAME'))\n"
            "    ctx.register_command('chaoxing.captcha', lambda _p: ({'ok': True, 'captcha': {'gap_px': 42, 'bg_width': 320}}, b''))\n"
            "    def on_ptr(p):\n"
            "        pointers.append((p.get('kind'), p.get('nx'), p.get('ny')))\n"
            "        return ({'ok': True, 'count': len(pointers), 'last': pointers[-1]}, b'')\n"
            "    ctx.register_command('chaoxing.pointer', on_ptr)\n"
            "    def on_human(_p):\n"
            "        done.set()\n"
            "        return ({'ok': True}, b'')\n"
            "    ctx.register_command('chaoxing.human', on_human)\n"
            "    ctx.update(summary='等待滑块验证', meta={'has_live': True, 'human': '请拖动滑块后点继续'})\n"
            "    ctx.log('warn', '等待人工接管')\n"
            "    while not ctx.is_cancelled() and not done.wait(0.05):\n"
            "        pass\n"
            "    ctx.update(summary='已通过验证', meta={'has_live': False, 'human': '', 'submitted': True, 'score_text': '95分'})\n"
            "    ctx.log('ok', '任务完成')\n"
            "    return {'status': 'succeeded', 'summary': '95分'}\n",
            encoding="utf-8",
        )

        job = self.service.job_supervisor.spawn(
            job_type="chaoxing.exam",
            entrypoint="chaoxing_dummy_worker:run_dummy_cx",
            module_id="chaoxing",
            module_generation=1,
            module_version="cxv1",
            platform="chaoxing",
            owner_id=1,
            account_id=1,
            slot_key="chaoxing|acct:1",
            title="超星隔离实时控制测试",
            credentials=Credentials(username="cx1", password="pw1"),
            root=self.root,
            extra_sys_path=[str(self.root)],
        )
        jid = job["job_id"]
        pid = int(job["pid"])
        self.spawned_pids.append(pid)

        # 等 Worker 就绪并在 SQLite 写入 has_live=True
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            snap = self.service.job(jid)
            if snap.get("has_live") and Path(str(snap.get("socket_path") or "")).exists():
                break
            time.sleep(0.05)
        self.assertTrue(self.service.job(jid).get("has_live"))

        # 1) 热重载 chaoxing (v1 -> v2) 并禁用 (draining)，旧控制面透传应仍可用
        rel = self.service.reload_module(self.admin, "chaoxing")
        self.assertEqual(rel["generation"], 2)
        dis = self.service.disable_module(self.admin, "chaoxing")
        self.assertEqual(dis["module"]["state"], "draining")

        self.assertEqual(self.service.chaoxing_live(jid), b"\xff\xd8JPEGFRAME")
        cap = self.service.chaoxing_captcha(jid)
        self.assertIsNotNone(cap)
        self.assertEqual(cap["gap_px"], 42)
        ptr = self.service.chaoxing_pointer(jid, "move", 0.3, 0.4)
        self.assertTrue(ptr["ok"])
        self.assertEqual(ptr["count"], 1)

        # 2) detach 关闭旧控制面，重启新控制面 svc2，并通过 HTTP 端口验证透传 + 放行
        shut = self.service.shutdown_jobs(wait_seconds=1.0, detach_workers=True)
        self.assertTrue(shut["detached"])
        os.kill(pid, 0)

        svc2 = ConsoleService(root=self.root, environ={})
        self.addCleanup(lambda: svc2.shutdown_jobs(wait_seconds=2.0, detach_workers=False))
        dis2 = svc2.disable_module(self.admin, "chaoxing")
        self.assertEqual(dis2["module"]["state"], "draining")
        port, cookie = self._start_http(svc2)

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request(
                "GET",
                f"/api/platforms/chaoxing/live?job={jid}",
                headers={"Cookie": cookie},
            )
            r_live = conn.getresponse()
            live_bytes = r_live.read()
            self.assertEqual(r_live.status, 200)
            self.assertEqual(r_live.getheader("Content-Type"), "image/jpeg")
            self.assertEqual(live_bytes, b"\xff\xd8JPEGFRAME")

            conn.request(
                "GET",
                f"/api/platforms/chaoxing/captcha?job={jid}",
                headers={"Cookie": cookie},
            )
            r_cap = conn.getresponse()
            cap_json = json.loads(r_cap.read().decode("utf-8"))
            self.assertEqual(r_cap.status, 200)
            self.assertTrue(cap_json["ok"])
            self.assertEqual(cap_json["gap_px"], 42)

            conn.request(
                "POST",
                "/api/platforms/chaoxing/pointer",
                body=json.dumps({"job": jid, "type": "down", "nx": 0.25, "ny": 0.5}),
                headers={"Cookie": cookie, "Content-Type": "application/json"},
            )
            r_ptr = conn.getresponse()
            ptr_json = json.loads(r_ptr.read().decode("utf-8"))
            self.assertEqual(r_ptr.status, 200)
            self.assertTrue(ptr_json["ok"])
            self.assertEqual(ptr_json["count"], 2)

            # 3) 通过 HTTP 发送 /human 唤醒 Worker 完成任务，模块随后自动排水到 disabled
            conn.request(
                "POST",
                f"/api/jobs/{jid}/human",
                body="{}",
                headers={"Cookie": cookie, "Content-Type": "application/json"},
            )
            r_human = conn.getresponse()
            human_json = json.loads(r_human.read().decode("utf-8"))
            self.assertEqual(r_human.status, 200)
            self.assertTrue(human_json["ok"])
        finally:
            conn.close()

        self.assertTrue(svc2.wait_for_idle(timeout=5.0))
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if svc2.module_manager.get_status("chaoxing")["state"] == "disabled":
                break
            time.sleep(0.05)
        self.assertEqual(svc2.module_manager.get_status("chaoxing")["state"], "disabled")
        done = svc2.job(jid)
        self.assertEqual(done["status"], "succeeded")
        self.assertTrue(done.get("submitted"))
        self.assertEqual(done.get("score_text"), "95分")

    def test_static_dynamic_chaoxing_and_itest_workspaces_served(self) -> None:
        port, _ = self._start_http(self.service)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            for path, needle in (
                ("/static/v3/workspaces/chaoxing.js?v=28", "openChaoxingDrawer"),
                ("/static/v3/workspaces/itest.js?v=28", "openItestAutoDrawer"),
                ("/static/v3/workspaces.js?v=28", "workspaces/chaoxing.js"),
            ):
                conn.request("GET", path)
                resp = conn.getresponse()
                text = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200, path)
                self.assertIn(needle, text)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
