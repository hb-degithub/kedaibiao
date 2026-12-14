"""Phase 2 试点迁移验证：unipus / pigai 模块化、动态前端工作区与零中断热更新/重启。"""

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
from kedaibiao.workers.bridge import run_service_job_in_worker
from kedaibiao.workers.runner import WorkerContext
from kedaibiao.workers.store import JobStore


class TestPhase2PilotModules(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        (self.root / "config" / "local.toml").write_text(
            "[kedaibiao]\n"
            f'db_url = "sqlite:///{self.root}/pilot.db"\n'
            f'session_dir = "{self.root}/sessions"\n'
            'notify = "null"\n'
            "[hotplug]\n"
            'worker_mode = "subprocess"\n',
            encoding="utf-8",
        )
        self.service = ConsoleService(root=self.root, environ={})
        self.addCleanup(lambda: self.service.shutdown_jobs(wait_seconds=2.0, detach_workers=False))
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

    def test_unipus_and_pigai_manifests_reload_and_rebind(self) -> None:
        mgr = self.service.module_manager
        u_status = mgr.get_status("unipus")
        p_status = mgr.get_status("pigai")
        self.assertEqual(u_status["ui_entry"], "workspaces/unipus.js")
        self.assertEqual(p_status["ui_entry"], "workspaces/pigai.js")
        self.assertEqual(u_status["state"], "active")
        self.assertEqual(p_status["state"], "active")

        with mgr.acquire("unipus") as u_gen:
            self.assertEqual(len(u_gen.bundle.actions), 7)
            self.assertEqual(
                [h.job_type for h in u_gen.bundle.job_handlers],
                ["unipus.brush", "unipus.auto_complete_all", "unipus.batch_submit"],
            )
        with mgr.acquire("pigai") as p_gen:
            self.assertEqual(len(p_gen.bundle.actions), 4)
            self.assertEqual(
                [h.job_type for h in p_gen.bundle.job_handlers],
                ["pigai.grade_loop"],
            )

        # 热重载后代次递增，且适配器与动作注册表依然完整
        r_u = self.service.reload_module(self.admin, "unipus")
        r_p = self.service.reload_module(self.admin, "pigai")
        self.assertTrue(r_u["ok"])
        self.assertTrue(r_p["ok"])
        self.assertEqual(r_u["generation"], 2)
        self.assertEqual(r_p["generation"], 2)
        self.assertIn("unipus", adapters)
        self.assertIn("pigai", adapters)
        self.assertTrue(api_actions.has_action("unipus", "study"))
        self.assertTrue(api_actions.has_action("pigai", "lookup"))

    def test_disable_gates_all_pilot_entrypoints_with_503(self) -> None:
        self.service.disable_module(self.admin, "unipus")
        for fn in (
            lambda: self.service.actions("unipus"),
            lambda: self.service.course_tree("unipus", "c1"),
            lambda: self.service.unipus_pending_summary("unipus"),
            lambda: self.service.start_brush("unipus", course="c1"),
            lambda: self.service.start_unipus_auto_complete_all("unipus"),
            lambda: self.service.start_batch_submit("unipus"),
        ):
            with self.assertRaises(ConsoleError) as cm:
                fn()
            self.assertEqual(cm.exception.status, 503)
            self.assertEqual(cm.exception.kind, "module_disabled")

        # pigai 此时仍完全可用
        self.assertEqual(self.service.actions("pigai")["platform"], "pigai")

        self.service.disable_module(self.admin, "pigai")
        for fn in (
            lambda: self.service.lookup_essay("123456"),
            lambda: self.service.start_grade_loop("pigai", "123456", target_score=90),
        ):
            with self.assertRaises(ConsoleError) as cm:
                fn()
            self.assertEqual(cm.exception.status, 503)
            self.assertEqual(cm.exception.kind, "module_disabled")

        # 只读任务视图在禁用后仍可读
        self.assertIn("jobs", self.service.jobs(viewer=self.admin))

        self.service.enable_module(self.admin, "unipus")
        self.service.enable_module(self.admin, "pigai")
        self.assertEqual(self.service.actions("unipus")["platform"], "unipus")

    def test_zero_disruption_reload_drain_and_control_plane_restart(self) -> None:
        worker_mod = self.root / "pilot_dummy_worker.py"
        worker_mod.write_text(
            "def run_v1_task(ctx):\n"
            "    ctx.log('info', 'v1-worker-online')\n"
            "    ctx.update(summary='v1 刷时长中', meta={'counts': {'credited_seconds': 42}})\n"
            "    while not ctx.is_cancelled():\n"
            "        if ctx.sleep_interruptible(0.05):\n"
            "            break\n"
            "    ctx.log('ok', 'v1-worker-done')\n"
            "    return {'status': 'cancelled', 'summary': 'v1 已安全结算'}\n",
            encoding="utf-8",
        )

        job = self.service.job_supervisor.spawn(
            job_type="unipus.brush",
            entrypoint="pilot_dummy_worker:run_v1_task",
            module_id="unipus",
            module_generation=1,
            module_version="v1hash",
            platform="unipus",
            owner_id=1,
            account_id=1,
            slot_key="unipus|acct:1",
            title="U校园试点隔离任务",
            credentials=Credentials(username="u1", password="pw1"),
            root=self.root,
            extra_sys_path=[str(self.root)],
        )
        jid = job["job_id"]
        pid = int(job["pid"])
        self.spawned_pids.append(pid)

        sock = Path(job["socket_path"])
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not sock.exists():
            time.sleep(0.05)
        self.assertTrue(sock.exists())

        # 1) 运行中热重载 unipus：v1 -> v2
        rel = self.service.reload_module(self.admin, "unipus")
        self.assertTrue(rel["ok"])
        self.assertEqual(rel["generation"], 2)
        self.assertEqual(rel["module"]["active_jobs"], {"1": 1})

        # 2) 禁用 unipus：因有 v1 在跑，进入 draining 而非直接 disabled
        dis = self.service.disable_module(self.admin, "unipus")
        self.assertEqual(dis["module"]["state"], "draining")

        # 3) 关闭旧控制面（detach 模式）并重启新控制面，验证重连与零中断
        shut = self.service.shutdown_jobs(wait_seconds=1.0, detach_workers=True)
        self.assertTrue(shut["detached"])
        os.kill(pid, 0)

        svc2 = ConsoleService(root=self.root, environ={})
        self.addCleanup(lambda: svc2.shutdown_jobs(wait_seconds=2.0, detach_workers=False))
        # 新服务再禁用 unipus，同样检测到存活 v1 Worker 并进入 draining
        dis2 = svc2.disable_module(self.admin, "unipus")
        self.assertEqual(dis2["module"]["state"], "draining")
        self.assertIn(jid, [j["job_id"] for j in svc2.running_jobs()])

        # 4) 取消任务，等结算后自动排水变为 disabled
        svc2.cancel_job(jid)
        self.assertTrue(svc2.wait_for_idle(timeout=5.0))
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if svc2.module_manager.get_status("unipus")["state"] == "disabled":
                break
            time.sleep(0.05)
        self.assertEqual(svc2.module_manager.get_status("unipus")["state"], "disabled")
        done = svc2.job(jid)
        self.assertEqual(done["status"], "cancelled")
        self.assertEqual(done.get("counts", {}).get("credited_seconds"), 42)

    def test_bridge_syncs_logs_meta_and_cancel(self) -> None:
        db_path = self.root / "bridge.db"
        store = JobStore(db_path)
        self.addCleanup(store.close)
        store.create_job(
            job_id="br-1",
            module_id="unipus",
            job_type="unipus.brush",
            platform="unipus",
            title="桥接测试",
        )
        ctx = WorkerContext(
            job_id="br-1",
            db_path=db_path,
            root=self.root,
            platform="unipus",
            store=store,
        )

        def _fake_runner(child: ConsoleService) -> None:
            child._job_log("br-1", "info", "step-one")
            with child._lock:
                j = child._jobs_by_id["br-1"]
                j["progress"] = 55
                j["counts"]["submitted"] = 3
                j["summary"] = "已提交 3 组"
                j["status"] = "succeeded"

        out = run_service_job_in_worker(
            ctx,
            initial_job={"job_id": "br-1", "platform": "unipus", "counts": {"submitted": 0}, "progress": 0},
            runner=_fake_runner,
            sync_keys=("progress", "counts"),
            poll_interval=0.05,
        )
        self.assertEqual(out["status"], "succeeded")
        self.assertEqual(out["summary"], "已提交 3 组")
        saved = store.get_job("br-1", include_logs=True)
        assert saved is not None
        self.assertEqual(saved["progress"], 55)
        self.assertEqual(saved["counts"]["submitted"], 3)
        self.assertEqual([x["text"] for x in saved["logs"]], ["step-one"])

    def test_static_dynamic_workspace_modules_served(self) -> None:
        httpd = make_server(self.service, host="127.0.0.1", port=0)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close()))

        for path in (
            "/static/v3/workspaces/registry.js",
            "/static/v3/workspaces/unipus.js",
            "/static/v3/workspaces/pigai.js",
            "/static/v3/workspaces.js",
        ):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("GET", path)
                resp = conn.getresponse()
                body = resp.read().decode("utf-8", errors="replace")
                self.assertEqual(resp.status, 200, path)
                self.assertIn("javascript", resp.getheader("Content-Type") or "")
                self.assertTrue(len(body) > 50)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
