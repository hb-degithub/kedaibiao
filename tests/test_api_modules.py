"""模块管理 REST API、权限控制、禁用排水拦截与 CLI modules 子命令测试。"""

from __future__ import annotations

import http.client
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

from kedaibiao.api.server import make_server
from kedaibiao.api.service import ConsoleService
from kedaibiao.core.modules import RouteSpec


class TestApiModulesAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        (self.root / "config" / "local.toml").write_text(
            "[kedaibiao]\n"
            f'db_url = "sqlite:///{self.root}/console.db"\n'
            f'session_dir = "{self.root}/sessions"\n'
            'notify = "null"\n'
            "[hotplug]\n"
            'worker_mode = "in_process"\n',
            encoding="utf-8",
        )
        self.service = ConsoleService(root=self.root, environ={})
        self.addCleanup(lambda: self.service.shutdown_jobs(wait_seconds=1.0))
        _, admin_pass = self.service.bootstrap_admin()
        assert admin_pass is not None
        self.admin_pass = admin_pass

        # 创建一个普通用户以校验权限隔离
        from kedaibiao.api.service import Viewer

        self.service.create_user(Viewer(user_id=1, is_superadmin=True, username="admin"), "normal_u", "Pass123456!")

        self.httpd = make_server(self.service, host="127.0.0.1", port=0)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def _call(
        self,
        path: str,
        *,
        method: str = "GET",
        json_body: Any = None,
        cookie: str = "",
    ) -> tuple[int, Any, http.client.HTTPMessage]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers: dict[str, str] = {}
        if cookie:
            headers["Cookie"] = cookie
        body: bytes | None = None
        if method == "POST":
            headers["Content-Type"] = "application/json"
            body = json.dumps({} if json_body is None else json_body).encode("utf-8")
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.startswith(("{", "[")) else raw
            return resp.status, parsed, resp.headers
        finally:
            conn.close()

    def _login(self, username: str, password: str) -> str:
        status, _, headers = self._call(
            "/api/auth/login",
            method="POST",
            json_body={"username": username, "password": password},
        )
        self.assertEqual(status, 200)
        set_cookie = headers.get("Set-Cookie") or ""
        return set_cookie.split(";", 1)[0]

    def test_modules_list_permissions_disable_enable_and_reload(self) -> None:
        user_cookie = self._login("normal_u", "Pass123456!")
        admin_cookie = self._login("admin", self.admin_pass)

        # 普通用户可查看模块清单
        st, body, _ = self._call("/api/modules", cookie=user_cookie)
        self.assertEqual(st, 200)
        ids = {m["id"] for m in body["modules"]}
        self.assertIn("unipus", ids)
        self.assertIn("answerer.llm", ids)
        self.assertIn("scheduler.core", ids)

        # 普通用户禁止执行重载/禁用/启用/改监听开关
        for path, payload in (
            ("/api/modules/unipus/reload", {}),
            ("/api/modules/unipus/disable", {}),
            ("/api/modules/unipus/enable", {}),
            ("/api/modules/watcher", {"enabled": True}),
        ):
            st, err, _ = self._call(path, method="POST", json_body=payload, cookie=user_cookie)
            self.assertEqual(st, 403, f"{path} 应当返回 403，实际 {st}: {err}")

        # 超管禁用 unipus -> unipus 动作被 503 拦截，其它平台照常 200
        st, dis, _ = self._call("/api/modules/unipus/disable", method="POST", cookie=admin_cookie)
        self.assertEqual(st, 200)
        self.assertEqual(dis["module"]["state"], "disabled")

        st, err_act, _ = self._call("/api/platforms/unipus/actions", cookie=admin_cookie)
        self.assertEqual(st, 503)
        self.assertEqual(err_act["kind"], "module_disabled")

        st, ok_act, _ = self._call("/api/platforms/pigai/actions", cookie=admin_cookie)
        self.assertEqual(st, 200)
        self.assertEqual(ok_act["platform"], "pigai")

        # 重新启用并热重载
        st, en, _ = self._call("/api/modules/unipus/enable", method="POST", cookie=admin_cookie)
        self.assertEqual(st, 200)
        self.assertEqual(en["module"]["state"], "active")

        st, ok_again, _ = self._call("/api/platforms/unipus/actions", cookie=admin_cookie)
        self.assertEqual(st, 200)

        st, rel, _ = self._call("/api/modules/unipus/reload", method="POST", cookie=admin_cookie)
        self.assertEqual(st, 200)
        self.assertTrue(rel["ok"])
        self.assertEqual(rel["generation"], 2)

        # 开关 FileWatcher
        st, w_on, _ = self._call(
            "/api/modules/watcher", method="POST", json_body={"enabled": True}, cookie=admin_cookie
        )
        self.assertEqual(st, 200)
        self.assertTrue(w_on["watcher"]["running"])

        st, w_off, _ = self._call(
            "/api/modules/watcher", method="POST", json_body={"enabled": False}, cookie=admin_cookie
        )
        self.assertEqual(st, 200)
        self.assertFalse(w_off["watcher"]["running"])

        # 声明式动态子路由透传
        self.service.module_manager._compiled_routes["unipus"] = [
            RouteSpec(
                method="GET",
                pattern="ping-route/{item}",
                handler=lambda ctx: {"ok": True, "item": ctx["params"]["item"]},
            )
        ]
        st, r_res, _ = self._call("/api/platforms/unipus/ping-route/abc", cookie=admin_cookie)
        self.assertEqual(st, 200)
        self.assertEqual(r_res, {"ok": True, "item": "abc"})

    def test_cli_modules_list(self) -> None:
        env = dict(**{"PYTHONPATH": str(Path.cwd() / "src")})
        proc = subprocess.run(
            [sys.executable, "-m", "kedaibiao", "--root", str(self.root), "modules", "list"],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("unipus", proc.stdout)
        self.assertIn("answerer.llm", proc.stdout)


if __name__ == "__main__":
    unittest.main()
