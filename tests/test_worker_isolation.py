"""后台任务子进程隔离、UDS IPC、SQLite WAL 状态与主控重启 Reattach 测试。"""

from __future__ import annotations

import os
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path

from kedaibiao.core.models import Credentials
from kedaibiao.workers.ipc import WorkerIPCServer, ipc_request, resolve_socket_path
from kedaibiao.workers.store import JobBusyError, JobStore
from kedaibiao.workers.supervisor import JobSupervisor


class TestIPCAndStore(unittest.TestCase):
    def test_uds_json_and_binary_roundtrip_even_for_long_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 故意构造超长路径（> 120 字节），验证 resolve_socket_path 自动缩短到合法范围
            deep_dir = Path(tmp) / ("a" * 60) / ("b" * 60)
            desired = deep_dir / "worker.sock"
            resolved = resolve_socket_path(desired)
            self.assertLessEqual(len(str(resolved).encode("utf-8")), 95)

            def handler(method: str, payload: dict) -> tuple[dict, bytes]:
                if method == "command" and payload.get("name") == "frame":
                    return {"ok": True, "seq": 7}, b"\xff\xd8FRAME_BYTES"
                return {"ok": True, "echo": method}, b""

            srv = WorkerIPCServer(resolved, handler)
            actual = srv.start()
            try:
                hdr, raw = ipc_request(actual, "command", {"name": "frame"})
                self.assertTrue(hdr["ok"])
                self.assertEqual(hdr["seq"], 7)
                self.assertEqual(raw, b"\xff\xd8FRAME_BYTES")
            finally:
                srv.close()
            self.assertFalse(actual.exists())

    def test_job_store_slot_mutex_and_logs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "jobs.db"
            store = JobStore(db)
            try:
                j1 = store.create_job(
                    job_id="w-1",
                    module_id="unipus",
                    job_type="unipus.brush",
                    module_generation=1,
                    platform="unipus",
                    account_id=10,
                    slot_key="unipus|acct:10",
                    title="测试刷时长",
                )
                self.assertEqual(j1["status"], "running")

                # 同一 slot_key 并发拒绝
                with self.assertRaises(JobBusyError):
                    store.create_job(
                        job_id="w-2",
                        module_id="unipus",
                        job_type="unipus.brush",
                        slot_key="unipus|acct:10",
                    )

                # 不同 slot 受全局上限控制
                with self.assertRaises(JobBusyError):
                    store.create_job(
                        job_id="w-cap",
                        module_id="pigai",
                        job_type="pigai.grade",
                        slot_key="pigai|acct:1",
                        max_concurrent=1,
                    )

                store.append_log("w-1", "info", "tick-1")
                store.append_log("w-1", "ok", "tick-2")
                logs = store.get_logs("w-1")
                self.assertEqual([x["message"] for x in logs], ["tick-1", "tick-2"])
                self.assertEqual(store.active_counts_by_module(), {"unipus": {1: 1}})

                store.finish_job("w-1", status="succeeded", summary="done")
                self.assertEqual(store.active_counts_by_module(), {})
            finally:
                store.close()


class TestSubprocessIsolationAndReattach(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "kdb.db"
        self.runtime_dir = self.root / "runtime"
        self.worker_mod = self.root / "sample_worker_mod.py"
        self.worker_mod.write_text(
            "def run_long_job(ctx):\n"
            "    secret = ctx.credentials.password if ctx.credentials else ''\n"
            "    ctx.log('info', f'worker-started:user={ctx.credentials.username if ctx.credentials else \"\"}')\n"
            "    ctx.update(summary='running', meta={'has_secret': secret == 's3cr3t_pw_999'})\n"
            "    ctx.register_command('live_frame', lambda _p: ({'ok': True}, b'\\xff\\xd8LIVE'))\n"
            "    while not ctx.is_cancelled():\n"
            "        if ctx.sleep_interruptible(0.05):\n"
            "            break\n"
            "    ctx.log('ok', 'worker-graceful-exit')\n"
            "    return {'status': 'cancelled', 'summary': 'graceful'}\n",
            encoding="utf-8",
        )
        self.spawned_pids: list[int] = []
        self.addCleanup(self._cleanup_pids)

    def _cleanup_pids(self) -> None:
        for pid in self.spawned_pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    def test_detach_survives_control_plane_restart_and_reattaches(self) -> None:
        sup1 = JobSupervisor(self.db_path, self.runtime_dir, worker_mode="subprocess")
        job = sup1.spawn(
            job_type="test.long",
            entrypoint="sample_worker_mod:run_long_job",
            module_id="unipus",
            module_generation=2,
            module_version="deadbeef",
            platform="unipus",
            owner_id=1,
            account_id=7,
            slot_key="unipus|acct:7",
            title="子进程隔离验证",
            credentials=Credentials(username="stu_demo", password="s3cr3t_pw_999"),
            root=self.root,
            extra_sys_path=[str(self.root)],
        )
        job_id = job["job_id"]
        pid = int(job["pid"])
        self.spawned_pids.append(pid)

        # 等 Worker 完成 UDS 绑定并写首条日志
        deadline = time.monotonic() + 5.0
        sock_path = Path(job["socket_path"])
        while time.monotonic() < deadline and not sock_path.exists():
            time.sleep(0.05)
        self.assertTrue(sock_path.exists(), "Worker UDS Socket 未在预期时间内就绪")

        # 1) 验证敏感凭据没有出现在命令行参数里（若 /proc 可读）
        cmdline_path = Path(f"/proc/{pid}/cmdline")
        if cmdline_path.is_file():
            cmdline = cmdline_path.read_bytes().decode("utf-8", errors="replace")
            self.assertNotIn("s3cr3t_pw_999", cmdline)
            self.assertNotIn("stu_demo", cmdline)

        # 2) 主控关闭（detach 模式：stop_jobs=False），Worker 必须继续存活
        shut = sup1.shutdown(stop_jobs=False)
        self.assertTrue(shut["detached"])
        os.kill(pid, 0)  # 进程仍存活

        # 3) 新起一个控制面 JobSupervisor 并执行 reattach()
        sup2 = JobSupervisor(self.db_path, self.runtime_dir, worker_mode="subprocess")
        try:
            re_res = sup2.reattach()
            self.assertIn(job_id, re_res["reattached"])

            # 4) 通过重连后的控制面发 UDS 控制指令（二进制帧）
            hdr, raw = sup2.command(job_id, "live_frame")
            self.assertTrue(hdr["ok"])
            self.assertEqual(raw, b"\xff\xd8LIVE")

            # 5) 验证 Worker 通过 stdin 拿到了凭据且日志写入了 SQLite WAL
            cur_job = sup2.get_job(job_id)
            assert cur_job is not None
            self.assertTrue(cur_job.get("has_secret"))
            self.assertEqual(cur_job.get("module_generation"), 2)

            # 6) 下发取消并等待优雅结束
            sup2.cancel(job_id)
            self.assertTrue(sup2.wait_for_idle(timeout=5.0))
            done = sup2.get_job(job_id)
            assert done is not None
            self.assertEqual(done["status"], "cancelled")
            self.assertIn("worker-graceful-exit", [x["message"] for x in done["logs"]])
        finally:
            sup2.shutdown(stop_jobs=True)

    def test_reattach_reconciles_dead_orphan_worker(self) -> None:
        finished_modules: list[str] = []
        sup = JobSupervisor(
            self.db_path,
            self.runtime_dir,
            worker_mode="subprocess",
            on_job_finished=finished_modules.append,
        )
        try:
            sup.store.create_job(
                job_id="w-orphan",
                module_id="pigai",
                job_type="pigai.grade_loop",
                platform="pigai",
                slot_key="pigai|acct:99",
                title="崩溃孤儿",
            )
            sup.store.update_job("w-orphan", pid=999_999_991)
            res = sup.reattach()
            self.assertIn("w-orphan", res["reconciled"])
            self.assertEqual(finished_modules, ["pigai"])
            row = sup.get_job("w-orphan")
            assert row is not None
            self.assertEqual(row["status"], "failed")
            # 槽位已被释放，可以立即创建新任务
            fresh = sup.store.create_job(
                job_id="w-fresh",
                module_id="pigai",
                job_type="pigai.grade_loop",
                platform="pigai",
                slot_key="pigai|acct:99",
            )
            self.assertEqual(fresh["status"], "running")
        finally:
            sup.shutdown(stop_jobs=False)


if __name__ == "__main__":
    unittest.main()
