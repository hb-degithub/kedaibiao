"""Phase 5 压测与稳定性验证：多 Worker SQLite WAL 并发、高频并发热重载、孤儿核销与 CLI。"""

from __future__ import annotations

import contextlib
import io
import os
import signal
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from typing import Any

from kedaibiao.__main__ import main as cli_main
from kedaibiao.api.service import ConsoleService, Viewer
from kedaibiao.core.models import Credentials
from kedaibiao.core.modules import ModuleManifest


class TestPhase5StressAndSoak(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        (self.root / "config" / "local.toml").write_text(
            "[kedaibiao]\n"
            f'db_url = "sqlite:///{self.root}/stress.db"\n'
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
        self.service.bootstrap_admin()
        self.admin = Viewer(user_id=1, is_superadmin=True, username="admin")
        self.spawned_pids: list[int] = []
        self.addCleanup(self._cleanup_pids)

    def _cleanup_pids(self) -> None:
        for pid in self.spawned_pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    def test_concurrent_multi_worker_sqlite_wal_and_rapid_reloads(self) -> None:
        worker_mod = self.root / "stress_wal_worker.py"
        worker_mod.write_text(
            "import time\n"
            "\n"
            "def run_burst(ctx):\n"
            "    idx = ctx.params.get('idx', 0)\n"
            "    for step in range(1, 16):\n"
            "        if ctx.is_cancelled():\n"
            "            return {'status': 'cancelled', 'summary': f'w{idx} cancelled'}\n"
            "        ctx.log('info', f'w{idx}-line-{step}')\n"
            "        ctx.update(summary=f'w{idx} step {step}/15', meta={'step': step, 'worker': idx})\n"
            "        time.sleep(0.02)\n"
            "    return {'status': 'succeeded', 'summary': f'w{idx} done'}\n",
            encoding="utf-8",
        )

        job_ids: list[str] = []
        for idx in range(6):
            platform = "unipus" if idx % 2 == 0 else "pigai"
            job = self.service.job_supervisor.spawn(
                job_type=f"{platform}.stress",
                entrypoint="stress_wal_worker:run_burst",
                module_id=platform,
                module_generation=1,
                module_version="stress-v1",
                platform=platform,
                owner_id=1,
                account_id=idx + 1,
                slot_key=f"{platform}|acct:{idx + 1}",
                title=f"WAL 压测任务 #{idx}",
                params={"idx": idx},
                credentials=Credentials(username=f"u{idx}", password="pw"),
                root=self.root,
                extra_sys_path=[str(self.root)],
            )
            job_ids.append(job["job_id"])
            if job.get("pid"):
                self.spawned_pids.append(int(job["pid"]))

        # 并发期间高频查询 jobs() / running_jobs() 并交替重载 unipus / pigai 共 10 次
        for round_no in range(10):
            target = "unipus" if round_no % 2 == 0 else "pigai"
            res = self.service.reload_module(self.admin, target)
            self.assertTrue(res["ok"], res)
            snap_jobs = self.service.jobs(viewer=self.admin)
            self.assertIn("jobs", snap_jobs)
            _ = self.service.running_jobs()

        self.assertTrue(self.service.wait_for_idle(timeout=15.0))
        for jid in job_ids:
            done = self.service.job(jid)
            self.assertEqual(done["status"], "succeeded", done)
            self.assertEqual(done["module_generation"], 1)
            self.assertEqual(done["step"], 15)
            self.assertGreaterEqual(len(done.get("logs") or []), 15)

        u_st = self.service.module_manager.get_status("unipus")
        p_st = self.service.module_manager.get_status("pigai")
        self.assertGreaterEqual(u_st["generation"], 6)
        self.assertGreaterEqual(p_st["generation"], 6)
        self.assertEqual(u_st["active_job_count"], 0)
        self.assertEqual(p_st["active_job_count"], 0)

    def test_concurrent_sync_acquire_and_reload_with_rollback_no_leaks(self) -> None:
        pkg_name = f"tmp_stress_pkg_{uuid.uuid4().hex[:8]}"
        pkg_dir = self.root / pkg_name
        pkg_dir.mkdir()
        (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
        mod_file = pkg_dir / "mod.py"
        mod_file.write_text("VERSION = 1\n", encoding="utf-8")

        sys.path.insert(0, str(self.root))
        self.addCleanup(
            lambda: sys.path.remove(str(self.root)) if str(self.root) in sys.path else None
        )
        self.addCleanup(
            lambda: [sys.modules.pop(k, None) for k in list(sys.modules) if k.startswith(pkg_name)]
        )

        mgr = self.service.module_manager
        mgr.register_manifest(
            ModuleManifest(
                id=pkg_name,
                kind="platform",
                display_name="压测同步模块",
                entry_module=f"{pkg_name}.mod",
                package_prefixes=(pkg_name,),
                watch_paths=(str(pkg_dir),),
                priority=99,
            )
        )
        init_res = mgr.load(pkg_name)
        self.assertTrue(init_res.ok)

        stop_readers = threading.Event()
        errors: list[BaseException] = []
        observed_versions: list[int] = []
        obs_lock = threading.Lock()

        def _reader() -> None:
            while not stop_readers.is_set():
                try:
                    with mgr.acquire(pkg_name) as gen:
                        ver = getattr(gen.module_snapshot.get(f"{pkg_name}.mod"), "VERSION", 0)
                        with obs_lock:
                            observed_versions.append(int(ver))
                        time.sleep(0.004)
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

        readers = [threading.Thread(target=_reader, daemon=True) for _ in range(6)]
        for th in readers:
            th.start()

        try:
            good_ver = 1
            for step in range(1, 17):
                if step % 3 == 0:
                    mod_file.write_text("def broken(:\n", encoding="utf-8")
                    res = mgr.reload(pkg_name)
                    self.assertFalse(res.ok)
                    self.assertTrue(res.rolled_back)
                else:
                    good_ver += 1
                    mod_file.write_text(f"VERSION = {good_ver}\n", encoding="utf-8")
                    res = mgr.reload(pkg_name)
                    self.assertTrue(res.ok, res.error)
                time.sleep(0.01)
        finally:
            stop_readers.set()
            for th in readers:
                th.join(timeout=3.0)

        self.assertEqual(errors, [])
        self.assertTrue(observed_versions)
        self.assertTrue(all(v >= 1 for v in observed_versions))
        st = mgr.get_status(pkg_name)
        self.assertEqual(st["state"], "active")
        self.assertEqual(st["in_flight_sync"], 0)
        self.assertEqual(st["draining_generations"], [])

    def test_orphan_crash_reconcile_and_slot_recovery_under_restart(self) -> None:
        worker_mod = self.root / "stress_orphan_worker.py"
        worker_mod.write_text(
            "def run_wait(ctx):\n"
            "    ctx.log('info', 'orphan-online')\n"
            "    while not ctx.is_cancelled():\n"
            "        if ctx.sleep_interruptible(0.05):\n"
            "            break\n"
            "    return {'status': 'cancelled', 'summary': 'clean-exit'}\n",
            encoding="utf-8",
        )

        jobs: list[dict[str, Any]] = []
        for idx in range(1, 5):
            job = self.service.job_supervisor.spawn(
                job_type="unipus.brush",
                entrypoint="stress_orphan_worker:run_wait",
                module_id="unipus",
                module_generation=1,
                module_version="orphan-v1",
                platform="unipus",
                owner_id=1,
                account_id=idx,
                slot_key=f"slot-{idx}",
                title=f"孤儿压测 #{idx}",
                credentials=Credentials(username=f"o{idx}", password="pw"),
                root=self.root,
                extra_sys_path=[str(self.root)],
            )
            jobs.append(job)
            self.spawned_pids.append(int(job["pid"]))

        # 等所有 4 个 UDS socket 就绪
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if all(Path(str(j["socket_path"])).exists() for j in jobs):
                break
            time.sleep(0.05)
        for j in jobs:
            self.assertTrue(Path(str(j["socket_path"])).exists())

        # detach 关闭控制面后强杀前两个 Worker，保留后两个
        shut = self.service.shutdown_jobs(wait_seconds=1.0, detach_workers=True)
        self.assertTrue(shut["detached"])
        for dead in jobs[:2]:
            pid = int(dead["pid"])
            os.kill(pid, signal.SIGKILL)
            # 若为当前进程子进程则回收僵尸态，模拟真实独立控制面重启后 OS 已清理进程表
            with contextlib.suppress(ChildProcessError):
                os.waitpid(pid, 0)

        svc2 = ConsoleService(root=self.root, environ={})
        self.addCleanup(lambda: svc2.shutdown_jobs(wait_seconds=2.0, detach_workers=False))

        for dead in jobs[:2]:
            st = svc2.job(dead["job_id"])
            self.assertEqual(st["status"], "failed")

        # 槽位 slot-1 应已释放，可直接拉起新任务而不触发 JobBusyError
        recovered = svc2.job_supervisor.spawn(
            job_type="unipus.brush",
            entrypoint="stress_orphan_worker:run_wait",
            module_id="unipus",
            module_generation=1,
            module_version="orphan-v1",
            platform="unipus",
            owner_id=1,
            account_id=1,
            slot_key="slot-1",
            title="槽位恢复验证任务",
            credentials=Credentials(username="o1", password="pw"),
            root=self.root,
            extra_sys_path=[str(self.root)],
        )
        self.spawned_pids.append(int(recovered["pid"]))

        running_ids = {j["job_id"] for j in svc2.running_jobs()}
        self.assertIn(jobs[2]["job_id"], running_ids)
        self.assertIn(jobs[3]["job_id"], running_ids)
        self.assertIn(recovered["job_id"], running_ids)

        for jid in (jobs[2]["job_id"], jobs[3]["job_id"], recovered["job_id"]):
            svc2.cancel_job(jid)
        self.assertTrue(svc2.wait_for_idle(timeout=5.0))

    def test_cli_modules_subcommands_end_to_end(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["modules", "list", "--root", str(self.root)])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        for expected in ("unipus", "pigai", "chaoxing", "itest", "neusoft", "pinco", "scheduler.core"):
            self.assertIn(expected, out)


if __name__ == "__main__":
    unittest.main()
