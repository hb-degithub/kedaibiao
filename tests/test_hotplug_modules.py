"""热插拔底座单元测试：配置、代次隔离加载、原子回滚、排水与 FileWatcher。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

from kedaibiao.config.hotplug import HotplugConfigError, load_hotplug_config
from kedaibiao.core.modules import (
    FileWatcher,
    ModuleBundle,
    ModuleDisabledError,
    ModuleManager,
    ModuleManifest,
    ModuleState,
    RouteSpec,
)


class TestHotplugConfig(unittest.TestCase):
    def test_defaults_toml_and_env_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config" / "local.toml").write_text(
                '[hotplug]\nwatch = true\nwatch_interval = 2.5\nworker_mode = "in_process"\n'
                'disabled_modules = ["pinco", "answerer.rule"]\n',
                encoding="utf-8",
            )
            cfg = load_hotplug_config(root, environ={})
            self.assertTrue(cfg.watch)
            self.assertEqual(cfg.watch_interval, 2.5)
            self.assertEqual(cfg.worker_mode, "in_process")
            self.assertEqual(cfg.disabled_modules, ("pinco", "answerer.rule"))

            # 环境变量覆盖 TOML
            cfg2 = load_hotplug_config(
                root,
                environ={
                    "KEDAIBIAO_HOTPLUG_WATCH": "false",
                    "KEDAIBIAO_HOTPLUG_WORKER_MODE": "subprocess",
                    "KEDAIBIAO_HOTPLUG_DETACH_JOBS": "0",
                    "KEDAIBIAO_HOTPLUG_DISABLED": "itest, pigai",
                },
            )
            self.assertFalse(cfg2.watch)
            self.assertEqual(cfg2.worker_mode, "subprocess")
            self.assertFalse(cfg2.detach_jobs_on_exit)
            self.assertEqual(cfg2.disabled_modules, ("itest", "pigai"))

    def test_invalid_config_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(HotplugConfigError):
                load_hotplug_config(root, environ={"KEDAIBIAO_HOTPLUG_WORKER_MODE": "bogus"})
            with self.assertRaises(HotplugConfigError):
                load_hotplug_config(root, environ={"KEDAIBIAO_HOTPLUG_WATCH_INTERVAL": "0"})


class TestModuleManagerAndWatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.pkg_name = f"tmp_hp_pkg_{uuid.uuid4().hex[:8]}"
        self.pkg_dir = self.root / self.pkg_name
        self.pkg_dir.mkdir()
        self.static_dir = self.root / "static"
        (self.static_dir / "workspaces").mkdir(parents=True)
        self.ui_file = self.static_dir / "workspaces" / f"{self.pkg_name}.js"
        self.ui_file.write_text("export default { ver: 1 };\n", encoding="utf-8")

        sys.path.insert(0, str(self.root))
        self.addCleanup(self._cleanup_sys)

    def _cleanup_sys(self) -> None:
        if str(self.root) in sys.path:
            sys.path.remove(str(self.root))
        for key in list(sys.modules):
            if key == self.pkg_name or key.startswith(self.pkg_name + "."):
                sys.modules.pop(key, None)

    def _write_pkg(self, version_tag: str, *, syntax_err: bool = False, unload_log: list[str] | None = None) -> None:
        (self.pkg_dir / "__init__.py").write_text("", encoding="utf-8")
        if syntax_err:
            (self.pkg_dir / "mod.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
            return
        (self.pkg_dir / "mod.py").write_text(
            "from kedaibiao.core.modules import ModuleBundle, ModuleManifest, RouteSpec\n"
            f"VERSION_TAG = {version_tag!r}\n"
            "UNLOAD_LOG = None\n"
            "def compute():\n"
            "    return VERSION_TAG\n"
            "def route_echo(ctx):\n"
            "    return {'tag': VERSION_TAG, 'id': ctx['params'].get('id')}\n"
            "def build_module():\n"
            "    manifest = ModuleManifest(\n"
            f"        id={self.pkg_name!r},\n"
            "        kind='platform',\n"
            "        display_name='临时热插拔测试',\n"
            f"        entry_module='{self.pkg_name}.mod',\n"
            f"        package_prefixes=({self.pkg_name!r},),\n"
            f"        ui_entry='workspaces/{self.pkg_name}.js',\n"
            f"        watch_paths=({str(self.pkg_dir)!r},),\n"
            "    )\n"
            "    def _unload():\n"
            "        if UNLOAD_LOG is not None:\n"
            "            UNLOAD_LOG.append(VERSION_TAG)\n"
            "    return ModuleBundle(\n"
            "        manifest=manifest,\n"
            "        routes=(RouteSpec(method='GET', pattern='items/{id}', handler=route_echo),),\n"
            "        on_unload=_unload,\n"
            "    )\n",
            encoding="utf-8",
        )

    def test_builtin_discovery_loads_platforms_and_core(self) -> None:
        mgr = ModuleManager(root=Path.cwd())
        ids = mgr.discover_builtin()
        for expected in ("unipus", "chaoxing", "neusoft", "pigai", "itest", "pinco",
                         "answerer.bank", "answerer.llm", "answerer.rule",
                         "notify.console", "notify.webhook", "notify.email", "scheduler.core"):
            self.assertIn(expected, ids)

    def test_generation_isolation_rollback_and_drain(self) -> None:
        self._write_pkg("v1")
        active_jobs: dict[str, dict[int, int]] = {}
        mgr = ModuleManager(
            root=self.root,
            static_dir=self.static_dir,
            active_job_counter=lambda: active_jobs,
        )
        manifest = ModuleManifest(
            id=self.pkg_name,
            kind="platform",
            display_name="临时热插拔测试",
            entry_module=f"{self.pkg_name}.mod",
            package_prefixes=(self.pkg_name,),
            ui_entry=f"workspaces/{self.pkg_name}.js",
            watch_paths=(str(self.pkg_dir),),
        )
        mgr.register_manifest(manifest)
        res1 = mgr.load(self.pkg_name)
        self.assertTrue(res1.ok)
        self.assertEqual(res1.generation, 1)

        unload_events: list[str] = []
        sys.modules[f"{self.pkg_name}.mod"].UNLOAD_LOG = unload_events

        # 持有 v1 在途请求期间，写 v2 并执行热重载
        with mgr.acquire(self.pkg_name) as gen1:
            self.assertEqual(gen1.generation, 1)
            mod_v1 = gen1.module_snapshot[f"{self.pkg_name}.mod"]
            self.assertEqual(mod_v1.compute(), "v1")

            self._write_pkg("v2")
            res2 = mgr.reload(self.pkg_name)
            self.assertTrue(res2.ok)
            self.assertEqual(res2.generation, 2)
            self.assertEqual(res2.previous_generation, 1)

            # 旧代次仍在途，不能提前卸载
            self.assertEqual(unload_events, [])
            self.assertEqual(mod_v1.compute(), "v1")

            # 新请求已切到 v2
            with mgr.acquire(self.pkg_name) as gen2:
                self.assertEqual(gen2.generation, 2)
                self.assertEqual(gen2.module_snapshot[f"{self.pkg_name}.mod"].compute(), "v2")

            # 即使现在写坏文件，原子回滚必须保住 v2
            self._write_pkg("broken", syntax_err=True)
            bad = mgr.reload(self.pkg_name)
            self.assertFalse(bad.ok)
            self.assertTrue(bad.rolled_back)
            self.assertEqual(bad.generation, 2)
            status = mgr.get_status(self.pkg_name)
            self.assertEqual(status["state"], "active")
            self.assertIn("SyntaxError", status["last_error"])

            # 在途 v1 依然健在
            self.assertEqual(mod_v1.compute(), "v1")

        # 退出 gen1 上下文后，v1 的 on_unload 自动触发
        self.assertEqual(unload_events, ["v1"])

        # 路由声明匹配
        matched = mgr.match_route(self.pkg_name, "GET", "items/42")
        self.assertIsNotNone(matched)
        assert matched is not None
        self.assertEqual(matched[2], {"id": "42"})
        self.assertEqual(matched[1].handler({"params": matched[2]}), {"tag": "v2", "id": "42"})

        # 模拟有在途同步请求与后台 Worker 时禁用模块 -> 进入 draining -> 清零后变 disabled
        active_jobs[self.pkg_name] = {2: 1}
        st_drain = mgr.disable(self.pkg_name)
        self.assertEqual(st_drain["state"], ModuleState.DRAINING.value)
        with self.assertRaises(ModuleDisabledError):
            with mgr.acquire(self.pkg_name):
                pass
        active_jobs.clear()
        mgr.notify_job_finished(self.pkg_name)
        self.assertEqual(mgr.get_status(self.pkg_name)["state"], ModuleState.DISABLED.value)

        # 重新启用
        st_en = mgr.enable(self.pkg_name)
        self.assertEqual(st_en["state"], ModuleState.ACTIVE.value)

    def test_file_watcher_py_reload_and_js_ui_bump(self) -> None:
        self._write_pkg("v1")
        mgr = ModuleManager(root=self.root, static_dir=self.static_dir)
        mgr.register_manifest(
            ModuleManifest(
                id=self.pkg_name,
                kind="platform",
                display_name="监听测试",
                entry_module=f"{self.pkg_name}.mod",
                package_prefixes=(self.pkg_name,),
                ui_entry=f"workspaces/{self.pkg_name}.js",
                watch_paths=(str(self.pkg_dir),),
            )
        )
        mgr.load(self.pkg_name)
        watcher = FileWatcher(mgr, interval=0.1, debounce=0.2)
        watcher.prime()

        before = mgr.get_status(self.pkg_name)
        self.assertEqual(before["generation"], 1)

        # 1) 改写 .py（确保 mtime 变化），防抖窗口内不触发，过防抖后重载到 v2
        self._write_pkg("v2")
        mod_path = self.pkg_dir / "mod.py"
        st = mod_path.stat()
        os.utime(mod_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

        self.assertEqual(watcher.scan_once(now=10.0), [])
        applied = watcher.scan_once(now=10.25)
        self.assertEqual(len(applied), 1)
        self.assertEqual(applied[0]["kind"], "py")
        self.assertEqual(applied[0]["generation"], 2)

        # 2) 仅改写 .js，只刷新 ui_version，不递增 Python generation
        old_ui = mgr.get_status(self.pkg_name)["ui_version"]
        self.ui_file.write_text("export default { ver: 2 };\n", encoding="utf-8")
        st_js = self.ui_file.stat()
        os.utime(self.ui_file, ns=(st_js.st_atime_ns, st_js.st_mtime_ns + 1_000_000))

        watcher.scan_once(now=20.0)
        applied_js = watcher.scan_once(now=20.25)
        self.assertEqual(len(applied_js), 1)
        self.assertEqual(applied_js[0]["kind"], "js")
        after = mgr.get_status(self.pkg_name)
        self.assertEqual(after["generation"], 2)
        self.assertNotEqual(after["ui_version"], old_ui)


if __name__ == "__main__":
    unittest.main()
