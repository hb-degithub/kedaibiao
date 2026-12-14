"""模块热插拔底座：代次隔离加载（Detach-and-Load）、优雅排水与文件监听。

设计要点：
1. **零第三方依赖**：仅用 Python 3.11+ 标准库实现，遵守 ``core`` 层约束。
2. **代次隔离而非原地 ``importlib.reload``**：重载时把旧模块的 ``sys.modules`` 条目
   剥离出来保留给正在执行中的请求，新导入构造出独立的 ``ModuleGeneration`` 快照；
   任何一步出错立即恢复旧 ``sys.modules`` 映射并保留旧代次，实现原子回滚。
3. **契约层钉死（Pinned）**：``core``、``platforms.base``、``db``、``config``、``workers``
   永不随插件驱逐，保证跨代次 ``isinstance`` 与异常捕获一致。
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import inspect
import logging
import pkgutil
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from types import ModuleType
from typing import Any, Literal

log = logging.getLogger(__name__)

ModuleKind = Literal["platform", "answerer", "notifier", "scheduler"]

#: 钉死的基础包前缀：热重载任何模块时绝不从 sys.modules 驱逐，
#: 避免产生多份数据模型类/异常类导致 isinstance 与 except 失配。
PINNED_PREFIXES: tuple[str, ...] = (
    "kedaibiao.core",
    "kedaibiao.platforms.base",
    "kedaibiao.db",
    "kedaibiao.config",
    "kedaibiao.workers",
)


class ModuleError(RuntimeError):
    """模块生命周期或状态异常。"""


class ModuleLookupError(KeyError):
    """未找到指定模块（避免遮蔽内置 ModuleNotFoundError）。"""


class ModuleDisabledError(ModuleError):
    """模块处于已禁用或排水中状态，拒绝接受新请求。"""


class ModuleState(str, Enum):
    UNLOADED = "unloaded"
    ACTIVE = "active"
    RELOADING = "reloading"
    DRAINING = "draining"
    DISABLED = "disabled"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class ModuleManifest:
    """模块静态声明清单。"""

    id: str
    kind: ModuleKind
    display_name: str
    entry_module: str
    package_prefixes: tuple[str, ...] = ()
    ui_entry: str | None = None
    watch_paths: tuple[str, ...] = ()
    dependencies: tuple[str, ...] = ()
    priority: int = 100


@dataclass(frozen=True, slots=True)
class RouteSpec:
    """模块声明式 HTTP 子路由（挂载在 ``/api/platforms/<id>/...`` 等前缀下）。"""

    method: Literal["GET", "POST"]
    pattern: str
    handler: Callable[..., Any]
    requires_superadmin: bool = False


@dataclass(frozen=True, slots=True)
class JobHandlerSpec:
    """模块声明的后台长任务处理器。"""

    job_type: str
    entrypoint: str
    interactive_commands: tuple[str, ...] = ()


@dataclass(slots=True)
class ModuleBundle:
    """入口模块 ``build_module()`` 返回的装配包。"""

    manifest: ModuleManifest
    adapter_cls: type[Any] | None = None
    actions: tuple[tuple[Any, Any], ...] = ()
    routes: tuple[RouteSpec, ...] = ()
    job_handlers: tuple[JobHandlerSpec, ...] = ()
    answerer_factory: Callable[..., Any] | None = None
    notifier_factory: Callable[..., Any] | None = None
    scheduler_factory: Callable[..., Any] | None = None
    on_unload: Callable[[], None] | None = None


@dataclass(slots=True)
class ModuleGeneration:
    """单个模块的一次不可变加载代次快照。"""

    generation: int
    version_hash: str
    ui_version: str
    loaded_at: str
    bundle: ModuleBundle
    in_flight_sync: int = 0
    module_snapshot: dict[str, ModuleType] = field(default_factory=dict)


@dataclass(slots=True)
class ReloadResult:
    """一次模块加载或热重载的结果。"""

    ok: bool
    module_id: str
    generation: int
    previous_generation: int
    version_hash: str = ""
    ui_version: str = ""
    duration_ms: float = 0.0
    error: str = ""
    rolled_back: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "module_id": self.module_id,
            "generation": self.generation,
            "previous_generation": self.previous_generation,
            "version_hash": self.version_hash,
            "ui_version": self.ui_version,
            "duration_ms": round(self.duration_ms, 2),
            "error": self.error,
            "rolled_back": self.rolled_back,
        }


@dataclass(slots=True)
class _ModuleEntry:
    manifest: ModuleManifest
    state: ModuleState = ModuleState.UNLOADED
    active_generation: ModuleGeneration | None = None
    draining_generations: list[ModuleGeneration] = field(default_factory=list)
    last_error: str = ""
    last_reload_ms: float = 0.0


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _matches_prefix(name: str, prefixes: tuple[str, ...]) -> bool:
    for prefix in prefixes:
        if not prefix:
            continue
        if name == prefix or name.startswith(prefix + "."):
            return True
    return False


def _is_evictable(mod_name: str, prefixes: tuple[str, ...]) -> bool:
    if not prefixes:
        return False
    if _matches_prefix(mod_name, PINNED_PREFIXES):
        return False
    return _matches_prefix(mod_name, prefixes)


def _iter_watch_files(paths: Iterable[str], *, root: Path, suffixes: tuple[str, ...]) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for raw in paths:
        if not raw:
            continue
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = root / candidate
        if not candidate.exists():
            continue
        if candidate.is_file():
            if candidate.suffix in suffixes and candidate not in seen:
                seen.add(candidate)
                files.append(candidate)
            continue
        for item in sorted(candidate.rglob("*")):
            if not item.is_file():
                continue
            if "__pycache__" in item.parts:
                continue
            if item.name.startswith(".") or item.name.endswith(("~", ".swp", ".tmp")):
                continue
            if item.suffix in suffixes and item not in seen:
                seen.add(item)
                files.append(item)
    return sorted(files)


def _hash_files(files: Iterable[Path]) -> str:
    h = hashlib.sha256()
    count = 0
    for path in files:
        try:
            data = path.read_bytes()
        except OSError:
            continue
        h.update(str(path).encode("utf-8", errors="replace"))
        h.update(b"\0")
        h.update(data)
        h.update(b"\0")
        count += 1
    if count == 0:
        return "00000000"
    return h.hexdigest()[:8]


def _match_pattern(pattern: str, subpath: str) -> dict[str, str] | None:
    pat_parts = [p for p in pattern.strip("/").split("/") if p]
    sub_parts = [p for p in subpath.strip("/").split("/") if p]
    if len(pat_parts) != len(sub_parts):
        return None
    params: dict[str, str] = {}
    for expected, actual in zip(pat_parts, sub_parts, strict=True):
        if expected.startswith("{") and expected.endswith("}") and len(expected) > 2:
            params[expected[1:-1]] = actual
        elif expected != actual:
            return None
    return params


def _find_package_dir(module_name: str) -> Path | None:
    try:
        spec = importlib.util.find_spec(module_name)
    except (ImportError, ValueError):
        return None
    if spec is None:
        return None
    if spec.submodule_search_locations:
        for loc in spec.submodule_search_locations:
            return Path(loc)
    if spec.origin:
        return Path(spec.origin).parent
    return None


class ModuleManager:
    """线程安全的模块管理器：代次隔离热重载、注册表同步、优雅排水。"""

    def __init__(
        self,
        *,
        root: str | Path = ".",
        static_dir: Path | None = None,
        active_job_counter: Callable[[], dict[str, dict[int, int]]] | None = None,
    ) -> None:
        self.root = Path(root)
        self.static_dir = static_dir
        self._active_job_counter = active_job_counter
        self._lock = threading.RLock()
        self._reload_lock = threading.RLock()
        self._entries: dict[str, _ModuleEntry] = {}
        self._compiled_routes: dict[str, list[RouteSpec]] = {}

    def register_manifest(self, manifest: ModuleManifest) -> None:
        with self._lock:
            existing = self._entries.get(manifest.id)
            if existing is None:
                self._entries[manifest.id] = _ModuleEntry(manifest=manifest)
            else:
                existing.manifest = manifest

    def has_module(self, module_id: str) -> bool:
        with self._lock:
            return module_id in self._entries

    def get_manifest(self, module_id: str) -> ModuleManifest:
        with self._lock:
            entry = self._entries.get(module_id)
            if entry is None:
                raise ModuleLookupError(f"未找到模块: {module_id!r}")
            return entry.manifest

    def is_enabled(self, module_id: str) -> bool:
        with self._lock:
            entry = self._entries.get(module_id)
            if entry is None:
                return False
            return entry.state not in (ModuleState.DISABLED, ModuleState.DRAINING)

    def discover_builtin(self) -> list[str]:
        """自动发现内置平台模块与核心通用能力模块。"""
        discovered: list[str] = []

        # 1) 平台适配器子包
        try:
            platforms_pkg = importlib.import_module("kedaibiao.platforms")
        except Exception:  # noqa: BLE001
            platforms_pkg = None
        if platforms_pkg is not None and hasattr(platforms_pkg, "__path__"):
            for info in pkgutil.iter_modules(platforms_pkg.__path__):
                if not info.ispkg:
                    continue
                name = info.name
                mod_spec = importlib.util.find_spec(f"kedaibiao.platforms.{name}.module")
                manifest: ModuleManifest | None = None
                if mod_spec is not None:
                    try:
                        mod_obj = importlib.import_module(f"kedaibiao.platforms.{name}.module")
                        cand = getattr(mod_obj, "MANIFEST", None)
                        if isinstance(cand, ModuleManifest):
                            manifest = cand
                    except Exception:  # noqa: BLE001
                        log.debug("读取 %s.module 清单失败，回退默认清单", name, exc_info=True)
                if manifest is None:
                    pkg_dir = _find_package_dir(f"kedaibiao.platforms.{name}")
                    watch_paths = (str(pkg_dir),) if pkg_dir is not None else ()
                    ui_entry: str | None = None
                    if self.static_dir is not None:
                        if (self.static_dir / "workspaces" / f"{name}.js").is_file():
                            ui_entry = f"workspaces/{name}.js"
                        elif (self.static_dir / "workspaces.js").is_file():
                            ui_entry = "workspaces.js"
                    manifest = ModuleManifest(
                        id=name,
                        kind="platform",
                        display_name=name,
                        entry_module=f"kedaibiao.platforms.{name}",
                        package_prefixes=(f"kedaibiao.platforms.{name}",),
                        ui_entry=ui_entry,
                        watch_paths=watch_paths,
                        priority=50,
                    )
                self.register_manifest(manifest)
                discovered.append(manifest.id)

        # 2) 核心通用能力模块（答题器 / 通知渠道 / 定时调度器）
        src_root = self._src_file_path("kedaibiao/tasks/answerer.py")
        llm_file = self._src_file_path("kedaibiao/tasks/llm.py")
        notify_file = self._src_file_path("kedaibiao/notify/base.py")
        sched_file = self._src_file_path("kedaibiao/tasks/schedule.py")

        core_manifests = (
            ModuleManifest(
                id="answerer.bank",
                kind="answerer",
                display_name="题库答题器",
                entry_module="kedaibiao.tasks.answerer",
                package_prefixes=(),
                watch_paths=(src_root,) if src_root else (),
                priority=10,
            ),
            ModuleManifest(
                id="answerer.llm",
                kind="answerer",
                display_name="大模型答题器",
                entry_module="kedaibiao.tasks.llm",
                package_prefixes=("kedaibiao.tasks.llm",),
                watch_paths=(llm_file,) if llm_file else (),
                priority=50,
            ),
            ModuleManifest(
                id="answerer.rule",
                kind="answerer",
                display_name="规则兜底答题器",
                entry_module="kedaibiao.tasks.answerer",
                package_prefixes=(),
                watch_paths=(src_root,) if src_root else (),
                priority=90,
            ),
            ModuleManifest(
                id="notify.console",
                kind="notifier",
                display_name="控制台通知",
                entry_module="kedaibiao.notify.base",
                package_prefixes=(),
                watch_paths=(notify_file,) if notify_file else (),
                priority=10,
            ),
            ModuleManifest(
                id="notify.webhook",
                kind="notifier",
                display_name="Webhook 通知",
                entry_module="kedaibiao.notify.base",
                package_prefixes=(),
                watch_paths=(notify_file,) if notify_file else (),
                priority=20,
            ),
            ModuleManifest(
                id="notify.email",
                kind="notifier",
                display_name="邮件通知",
                entry_module="kedaibiao.notify.base",
                package_prefixes=(),
                watch_paths=(notify_file,) if notify_file else (),
                priority=30,
            ),
            ModuleManifest(
                id="scheduler.core",
                kind="scheduler",
                display_name="定时跑批调度器",
                entry_module="kedaibiao.tasks.schedule",
                package_prefixes=("kedaibiao.tasks.schedule",),
                watch_paths=(sched_file,) if sched_file else (),
                priority=100,
            ),
        )
        for manifest in core_manifests:
            self.register_manifest(manifest)
            discovered.append(manifest.id)

        return discovered

    def _src_file_path(self, rel: str) -> str:
        # 优先根据 kedaibiao 包所在真实路径定位，确保源码安装/editable 均命中
        try:
            pkg = importlib.import_module("kedaibiao")
            pkg_file = getattr(pkg, "__file__", None)
            if pkg_file:
                candidate = Path(pkg_file).resolve().parent / rel.removeprefix("kedaibiao/")
                if candidate.is_file():
                    return str(candidate)
        except Exception:  # noqa: BLE001
            pass
        candidate = self.root / "src" / rel
        return str(candidate) if candidate.is_file() else ""

    def load_all(self, *, disabled: Iterable[str] = ()) -> dict[str, ReloadResult]:
        disabled_set = {str(x).strip() for x in disabled if str(x).strip()}
        with self._lock:
            module_ids = list(self._entries)
        results: dict[str, ReloadResult] = {}
        for module_id in module_ids:
            res = self._load_or_reload(module_id, evict=False)
            results[module_id] = res
            if module_id in disabled_set:
                self.disable(module_id)
        return results

    def load(self, module_id: str) -> ReloadResult:
        return self._load_or_reload(module_id, evict=False)

    def _compute_hashes(self, manifest: ModuleManifest) -> tuple[str, str]:
        py_files = _iter_watch_files(manifest.watch_paths, root=self.root, suffixes=(".py",))
        version_hash = _hash_files(py_files)
        ui_version = self._compute_ui_hash(manifest.ui_entry)
        return version_hash, ui_version

    def _compute_ui_hash(self, ui_entry: str | None) -> str:
        if not ui_entry:
            return ""
        base = self.static_dir if self.static_dir is not None else (self.root / "src/kedaibiao/api/static/v3")
        path = Path(ui_entry)
        if not path.is_absolute():
            path = base / ui_entry
        if not path.is_file():
            return "missing"
        return _hash_files([path])

    def _build_bundle(self, manifest: ModuleManifest, entry_mod: ModuleType) -> ModuleBundle:
        builder = getattr(entry_mod, "build_module", None)
        if callable(builder):
            bundle = builder()
            if not isinstance(bundle, ModuleBundle):
                raise TypeError(
                    f"{manifest.entry_module}.build_module() 必须返回 ModuleBundle，"
                    f"收到 {type(bundle).__name__}"
                )
            return bundle

        if manifest.kind == "platform":
            from kedaibiao.platforms import _iter_adapter_classes  # noqa: PLC0415

            classes = _iter_adapter_classes(entry_mod)
            adapter_cls = None
            for cls in classes:
                if getattr(cls, "name", "") == manifest.id:
                    adapter_cls = cls
                    break
            if adapter_cls is None and classes:
                adapter_cls = classes[0]
            if adapter_cls is not None:
                display = getattr(adapter_cls, "display_name", "") or manifest.display_name
                if display != manifest.display_name:
                    manifest = ModuleManifest(
                        id=manifest.id,
                        kind=manifest.kind,
                        display_name=display,
                        entry_module=manifest.entry_module,
                        package_prefixes=manifest.package_prefixes,
                        ui_entry=manifest.ui_entry,
                        watch_paths=manifest.watch_paths,
                        dependencies=manifest.dependencies,
                        priority=manifest.priority,
                    )
            return ModuleBundle(manifest=manifest, adapter_cls=adapter_cls)

        if manifest.id == "answerer.bank":
            bank_cls = getattr(entry_mod, "BankAnswerer")
            return ModuleBundle(
                manifest=manifest,
                answerer_factory=lambda bank, _env, cls=bank_cls: cls(bank),
            )
        if manifest.id == "answerer.llm":
            llm_builder = getattr(entry_mod, "build_llm_answerer")
            return ModuleBundle(
                manifest=manifest,
                answerer_factory=lambda _bank, env, fn=llm_builder: fn(env),
            )
        if manifest.id == "answerer.rule":
            rule_cls = getattr(entry_mod, "RuleAnswerer")
            return ModuleBundle(
                manifest=manifest,
                answerer_factory=lambda _bank, _env, cls=rule_cls: cls(),
            )
        if manifest.id == "notify.console":
            console_cls = getattr(entry_mod, "ConsoleNotifier")
            return ModuleBundle(
                manifest=manifest,
                notifier_factory=lambda _env, cls=console_cls: cls(),
            )
        if manifest.id == "notify.webhook":
            wh_cls = getattr(entry_mod, "WebhookNotifier")

            def _mk_webhook(env: dict[str, str], cls: Any = wh_cls) -> Any:
                url = str((env or {}).get("KEDAIBIAO_NOTIFY_WEBHOOK_URL") or "")
                return cls(url) if url else None

            return ModuleBundle(manifest=manifest, notifier_factory=_mk_webhook)
        if manifest.id == "notify.email":
            email_cls = getattr(entry_mod, "EmailNotifier")
            return ModuleBundle(
                manifest=manifest,
                notifier_factory=lambda env, cls=email_cls: cls.from_environ(dict(env or {})),
            )
        if manifest.id == "scheduler.core":
            sched_api = {
                "load_plan": getattr(entry_mod, "load_plan"),
                "ScheduleRunner": getattr(entry_mod, "ScheduleRunner"),
                "execute_job": getattr(entry_mod, "execute_job"),
                "ScheduleConfigError": getattr(entry_mod, "ScheduleConfigError"),
            }
            return ModuleBundle(
                manifest=manifest,
                scheduler_factory=lambda api=sched_api: dict(api),
            )

        return ModuleBundle(manifest=manifest)

    def _rebind_registries(self, module_id: str, bundle: ModuleBundle) -> None:
        if bundle.adapter_cls is not None:
            from kedaibiao import adapters  # noqa: PLC0415

            name = getattr(bundle.adapter_cls, "name", "") or module_id
            adapters.register(name, bundle.adapter_cls, override=True)

        if bundle.answerer_factory is not None:
            from kedaibiao import answerers  # noqa: PLC0415

            ans_name = module_id.removeprefix("answerer.") or module_id
            answerers.register(ans_name, bundle.answerer_factory, override=True)

        if bundle.notifier_factory is not None:
            from kedaibiao import notifiers  # noqa: PLC0415

            not_name = module_id.removeprefix("notify.") or module_id
            notifiers.register(not_name, bundle.notifier_factory, override=True)

        if bundle.actions:
            from kedaibiao.api import actions as actions_mod  # noqa: PLC0415

            for spec, handler in bundle.actions:
                actions_mod.register(spec, handler)

        with self._lock:
            self._compiled_routes[module_id] = list(bundle.routes)

    def _dispose_generation(self, gen: ModuleGeneration) -> None:
        hook = gen.bundle.on_unload
        if hook is not None:
            try:
                hook()
            except Exception:  # noqa: BLE001 - 卸载清理钩子不应把主控炸掉
                log.exception("模块 %s 代次 v%d on_unload 失败", gen.bundle.manifest.id, gen.generation)
        gen.module_snapshot.clear()

    def reload(self, module_id: str) -> ReloadResult:
        """以 Detach-and-Load 模式原子重载指定模块。"""
        return self._load_or_reload(module_id, evict=True)

    def _load_or_reload(self, module_id: str, *, evict: bool) -> ReloadResult:
        started = time.perf_counter()
        with self._reload_lock:
            with self._lock:
                entry = self._entries.get(module_id)
                if entry is None:
                    raise ModuleLookupError(f"未找到模块: {module_id!r}")
                manifest = entry.manifest
                prev_gen = entry.active_generation
                prev_state = entry.state
                if prev_state == ModuleState.ACTIVE:
                    entry.state = ModuleState.RELOADING

            version_hash, ui_version = self._compute_hashes(manifest)
            prefixes = manifest.package_prefixes

            # 1. 剥离现有模块（保留旧代次的引用完好无损）；首次 load_all 时跳过剥离
            stashed: dict[str, ModuleType] = {}
            if evict and prefixes:
                for mod_name in list(sys.modules):
                    if _is_evictable(mod_name, prefixes):
                        mod_obj = sys.modules.pop(mod_name, None)
                        if mod_obj is not None:
                            stashed[mod_name] = mod_obj
                            mod_file = getattr(mod_obj, "__file__", None)
                            if mod_file and str(mod_file).endswith(".py"):
                                try:
                                    pyc = Path(importlib.util.cache_from_source(str(mod_file)))
                                    pyc.unlink(missing_ok=True)
                                except (OSError, NotImplementedError, ValueError):
                                    pass

            try:
                # 2. 刷新导入缓存并全新导入
                if evict:
                    importlib.invalidate_caches()
                if (not evict or not prefixes) and manifest.entry_module in sys.modules:
                    entry_mod = sys.modules[manifest.entry_module]
                else:
                    entry_mod = importlib.import_module(manifest.entry_module)

                bundle = self._build_bundle(manifest, entry_mod)
                snapshot = (
                    {
                        mod_name: mod_obj
                        for mod_name, mod_obj in sys.modules.items()
                        if _is_evictable(mod_name, prefixes)
                    }
                    if prefixes
                    else {manifest.entry_module: entry_mod}
                )
                new_gen = ModuleGeneration(
                    generation=(prev_gen.generation + 1) if prev_gen else 1,
                    version_hash=version_hash,
                    ui_version=ui_version,
                    loaded_at=_now_iso(),
                    bundle=bundle,
                    module_snapshot=snapshot,
                )
            except BaseException as exc:  # noqa: BLE001 - 原子回滚保护
                if evict and prefixes:
                    for mod_name in list(sys.modules):
                        if _is_evictable(mod_name, prefixes):
                            sys.modules.pop(mod_name, None)
                    sys.modules.update(stashed)
                err_text = f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}".strip()
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                with self._lock:
                    entry = self._entries[module_id]
                    entry.last_error = err_text
                    entry.last_reload_ms = elapsed_ms
                    if prev_gen is not None:
                        entry.state = (
                            prev_state
                            if prev_state in (ModuleState.DISABLED, ModuleState.DRAINING)
                            else ModuleState.ACTIVE
                        )
                    else:
                        entry.state = ModuleState.ERROR
                log.warning("模块 %s 重载失败，已原子回滚: %s", module_id, exc)
                return ReloadResult(
                    ok=False,
                    module_id=module_id,
                    generation=prev_gen.generation if prev_gen else 0,
                    previous_generation=prev_gen.generation if prev_gen else 0,
                    version_hash=prev_gen.version_hash if prev_gen else "",
                    ui_version=prev_gen.ui_version if prev_gen else "",
                    duration_ms=elapsed_ms,
                    error=err_text,
                    rolled_back=prev_gen is not None,
                )

            # 3. 绑定注册表并原子切换活跃代次
            self._rebind_registries(module_id, bundle)
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            to_dispose: ModuleGeneration | None = None

            with self._lock:
                entry = self._entries[module_id]
                entry.manifest = bundle.manifest
                entry.active_generation = new_gen
                entry.last_error = ""
                entry.last_reload_ms = elapsed_ms
                if prev_state in (ModuleState.DISABLED, ModuleState.DRAINING):
                    entry.state = prev_state
                else:
                    entry.state = ModuleState.ACTIVE
                if prev_gen is not None:
                    if prev_gen.in_flight_sync > 0:
                        entry.draining_generations.append(prev_gen)
                    else:
                        to_dispose = prev_gen

            if to_dispose is not None:
                self._dispose_generation(to_dispose)

            return ReloadResult(
                ok=True,
                module_id=module_id,
                generation=new_gen.generation,
                previous_generation=prev_gen.generation if prev_gen else 0,
                version_hash=new_gen.version_hash,
                ui_version=new_gen.ui_version,
                duration_ms=elapsed_ms,
            )

    def _active_jobs_for(self, module_id: str) -> dict[int, int]:
        if self._active_job_counter is None:
            return {}
        try:
            all_counts = self._active_job_counter() or {}
            return dict(all_counts.get(module_id) or {})
        except Exception:  # noqa: BLE001
            return {}

    def _total_active_jobs_for(self, module_id: str) -> int:
        return sum(self._active_jobs_for(module_id).values())

    def enable(self, module_id: str) -> dict[str, Any]:
        with self._lock:
            entry = self._entries.get(module_id)
            if entry is None:
                raise ModuleLookupError(f"未找到模块: {module_id!r}")
            if entry.active_generation is None or entry.state == ModuleState.ERROR:
                # 若尚未加载或曾加载失败，尝试重新加载一次
                res = self.reload(module_id)
                if not res.ok:
                    raise ModuleError(f"模块 {module_id} 启用失败：{res.error.splitlines()[0]}")
            entry.state = ModuleState.ACTIVE
            if entry.active_generation and entry.active_generation.bundle.adapter_cls is not None:
                from kedaibiao import adapters  # noqa: PLC0415

                cls = entry.active_generation.bundle.adapter_cls
                adapters.register(getattr(cls, "name", "") or module_id, cls, override=True)
            return self.get_status(module_id)

    def disable(self, module_id: str) -> dict[str, Any]:
        with self._lock:
            entry = self._entries.get(module_id)
            if entry is None:
                raise ModuleLookupError(f"未找到模块: {module_id!r}")
            if entry.state == ModuleState.DISABLED:
                return self.get_status(module_id)
            in_flight = (entry.active_generation.in_flight_sync if entry.active_generation else 0) + sum(
                g.in_flight_sync for g in entry.draining_generations
            )
            active_jobs = self._total_active_jobs_for(module_id)
            if in_flight > 0 or active_jobs > 0:
                entry.state = ModuleState.DRAINING
            else:
                entry.state = ModuleState.DISABLED
            return self.get_status(module_id)

    def notify_job_finished(self, module_id: str) -> None:
        with self._lock:
            entry = self._entries.get(module_id)
            if entry is None or entry.state != ModuleState.DRAINING:
                return
            in_flight = (entry.active_generation.in_flight_sync if entry.active_generation else 0) + sum(
                g.in_flight_sync for g in entry.draining_generations
            )
            if in_flight == 0 and self._total_active_jobs_for(module_id) == 0:
                entry.state = ModuleState.DISABLED

    @contextmanager
    def acquire(self, module_id: str) -> Iterator[ModuleGeneration]:
        """获取当前活跃代次并持有同步请求计数，保证在途调用不被热重载破坏。"""
        with self._lock:
            entry = self._entries.get(module_id)
            if entry is None:
                raise ModuleLookupError(f"未找到模块: {module_id!r}")
            if entry.state in (ModuleState.DISABLED, ModuleState.DRAINING):
                raise ModuleDisabledError(
                    f"模块 {entry.manifest.display_name}（{module_id}）当前为"
                    f"「{'排水中' if entry.state == ModuleState.DRAINING else '已禁用'}」状态，暂不接受新请求"
                )
            gen = entry.active_generation
            if gen is None or entry.state == ModuleState.ERROR:
                raise ModuleError(f"模块 {module_id} 尚未就绪：{entry.last_error or '未加载'}")
            gen.in_flight_sync += 1

        try:
            yield gen
        finally:
            to_dispose: list[ModuleGeneration] = []
            with self._lock:
                gen.in_flight_sync = max(0, gen.in_flight_sync - 1)
                entry = self._entries.get(module_id)
                if entry is not None:
                    remaining_draining: list[ModuleGeneration] = []
                    for old_gen in entry.draining_generations:
                        if old_gen.in_flight_sync == 0:
                            to_dispose.append(old_gen)
                        else:
                            remaining_draining.append(old_gen)
                    entry.draining_generations = remaining_draining
                    if entry.state == ModuleState.DRAINING:
                        in_flight = (
                            entry.active_generation.in_flight_sync if entry.active_generation else 0
                        ) + sum(g.in_flight_sync for g in entry.draining_generations)
                        if in_flight == 0 and self._total_active_jobs_for(module_id) == 0:
                            entry.state = ModuleState.DISABLED
            for old_gen in to_dispose:
                self._dispose_generation(old_gen)

    def bump_ui_version(self, module_id: str) -> str:
        with self._lock:
            entry = self._entries.get(module_id)
            if entry is None:
                raise ModuleLookupError(f"未找到模块: {module_id!r}")
            new_ui = self._compute_ui_hash(entry.manifest.ui_entry)
            if entry.active_generation is not None:
                entry.active_generation.ui_version = new_ui
            return new_ui

    def match_route(
        self, module_id: str, method: str, subpath: str
    ) -> tuple[ModuleGeneration, RouteSpec, dict[str, str]] | None:
        with self._lock:
            entry = self._entries.get(module_id)
            if entry is None or entry.active_generation is None:
                return None
            routes = list(self._compiled_routes.get(module_id, ()))
            gen = entry.active_generation
        target_method = method.upper()
        for spec in routes:
            if spec.method.upper() != target_method:
                continue
            params = _match_pattern(spec.pattern, subpath)
            if params is not None:
                return gen, spec, params
        return None

    def get_status(self, module_id: str) -> dict[str, Any]:
        with self._lock:
            entry = self._entries.get(module_id)
            if entry is None:
                raise ModuleLookupError(f"未找到模块: {module_id!r}")
            gen = entry.active_generation
            in_flight = (gen.in_flight_sync if gen else 0) + sum(
                g.in_flight_sync for g in entry.draining_generations
            )
            active_jobs_by_gen = self._active_jobs_for(module_id)
            if (
                entry.state == ModuleState.DRAINING
                and in_flight == 0
                and sum(active_jobs_by_gen.values()) == 0
            ):
                entry.state = ModuleState.DISABLED
            return {
                "id": entry.manifest.id,
                "kind": entry.manifest.kind,
                "display_name": entry.manifest.display_name,
                "entry_module": entry.manifest.entry_module,
                "ui_entry": entry.manifest.ui_entry,
                "state": entry.state.value,
                "generation": gen.generation if gen else 0,
                "version_hash": gen.version_hash if gen else "",
                "ui_version": gen.ui_version if gen else "",
                "loaded_at": gen.loaded_at if gen else None,
                "in_flight_sync": in_flight,
                "draining_generations": [g.generation for g in entry.draining_generations],
                "active_jobs": {str(k): v for k, v in sorted(active_jobs_by_gen.items())},
                "active_job_count": sum(active_jobs_by_gen.values()),
                "last_error": entry.last_error,
                "last_reload_ms": round(entry.last_reload_ms, 2),
                "dependencies": list(entry.manifest.dependencies),
                "priority": entry.manifest.priority,
            }

    def is_active(self, module_id: str) -> bool:
        with self._lock:
            entry = self._entries.get(module_id)
            return entry is not None and entry.state == ModuleState.ACTIVE and entry.active_generation is not None

    def build_active_answerers(self, bank: Any, environ: dict[str, str]) -> list[Any]:
        """按优先级构造所有处于 ACTIVE 状态的答题器实例列表。"""
        with self._lock:
            entries = sorted(
                (
                    e
                    for e in self._entries.values()
                    if e.manifest.kind == "answerer"
                    and e.state == ModuleState.ACTIVE
                    and e.active_generation is not None
                ),
                key=lambda e: (e.manifest.priority, e.manifest.id),
            )
            factories = [
                (e.manifest.id, e.active_generation.bundle.answerer_factory)
                for e in entries
                if e.active_generation is not None
                and e.active_generation.bundle.answerer_factory is not None
            ]
        out: list[Any] = []
        for mid, factory in factories:
            try:
                inst = factory(bank, environ)
                if inst is not None:
                    out.append(inst)
            except Exception:  # noqa: BLE001 - 单个答题器模块失败不应拖垮答题链
                log.exception("构造答题器模块 %s 失败", mid)
        return out

    def build_notifier(self, kind: str, environ: dict[str, str]) -> Any | None:
        """若 notify.<kind> 处于 ACTIVE 状态，则使用对应工厂构造通知器。"""
        mid = f"notify.{kind}"
        with self._lock:
            entry = self._entries.get(mid)
            if (
                entry is None
                or entry.state != ModuleState.ACTIVE
                or entry.active_generation is None
            ):
                return None
            factory = entry.active_generation.bundle.notifier_factory
        if factory is None:
            return None
        return factory(environ)

    def get_scheduler_api(self) -> dict[str, Any]:
        """获取当前活跃代次的定时调度器 API（模块禁用时抛 ModuleDisabledError）。"""
        with self.acquire("scheduler.core") as gen:
            factory = gen.bundle.scheduler_factory
            if factory is None:
                raise ModuleError("scheduler.core 模块未提供 scheduler_factory")
            return factory()

    def list_status(self) -> list[dict[str, Any]]:
        with self._lock:
            entries = sorted(
                self._entries.values(),
                key=lambda e: (0 if e.manifest.kind == "platform" else 1, e.manifest.priority, e.manifest.id),
            )
            ids = [e.manifest.id for e in entries]
        return [self.get_status(mid) for mid in ids]


class FileWatcher:
    """纯标准库源码/前端工作区监听器：基于 mtime + SHA-256 与防抖窗口触发热更新。"""

    def __init__(
        self,
        manager: ModuleManager,
        *,
        interval: float = 1.0,
        debounce: float = 0.4,
    ) -> None:
        self.manager = manager
        self._interval = max(0.1, float(interval))
        self._debounce = max(0.0, float(debounce))
        self._enabled = False
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        #: path -> (mtime_ns, size, sha256)
        self._snapshots: dict[Path, tuple[int, int, str]] = {}
        #: (module_id, change_kind: "py"|"js") -> first_detected_monotonic
        self._pending: dict[tuple[str, str], float] = {}
        self._last_events: list[dict[str, Any]] = []

    def _collect_targets(self) -> dict[Path, set[tuple[str, str]]]:
        targets: dict[Path, set[tuple[str, str]]] = {}
        base_static = (
            self.manager.static_dir
            if self.manager.static_dir is not None
            else (self.manager.root / "src/kedaibiao/api/static/v3")
        )
        for item in self.manager.list_status():
            mid = item["id"]
            manifest = self.manager.get_manifest(mid)
            for py_path in _iter_watch_files(
                manifest.watch_paths, root=self.manager.root, suffixes=(".py",)
            ):
                targets.setdefault(py_path, set()).add((mid, "py"))
            if manifest.ui_entry:
                ui_path = Path(manifest.ui_entry)
                if not ui_path.is_absolute():
                    ui_path = base_static / manifest.ui_entry
                if ui_path.is_file():
                    targets.setdefault(ui_path, set()).add((mid, "js"))
        return targets

    def prime(self) -> None:
        """记录当前所有被监听文件的初始摘要，避免刚开启时误触发重载。"""
        with self._lock:
            self._snapshots.clear()
            self._pending.clear()
            for path in self._collect_targets():
                snap = self._stat_and_hash(path)
                if snap is not None:
                    self._snapshots[path] = snap

    @staticmethod
    def _stat_and_hash(path: Path) -> tuple[int, int, str] | None:
        try:
            st = path.stat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            return (st.st_mtime_ns, st.st_size, digest)
        except OSError:
            return None

    def scan_once(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """执行一次扫描并触发满足防抖窗口的重载。可直接被单元测试调用。"""
        ts = time.monotonic() if now is None else float(now)
        targets = self._collect_targets()
        due: list[tuple[str, str]] = []

        with self._lock:
            # 1) 检测变更
            for path, owners in targets.items():
                try:
                    st = path.stat()
                except OSError:
                    continue
                prev = self._snapshots.get(path)
                if prev is not None and prev[0] == st.st_mtime_ns and prev[1] == st.st_size:
                    continue
                snap = self._stat_and_hash(path)
                if snap is None:
                    continue
                self._snapshots[path] = snap
                if prev is None:
                    # 新出现的文件记录基线即可；若此前已有基线且内容哈希一致则忽略
                    continue
                if prev[2] == snap[2]:
                    continue
                for owner in owners:
                    self._pending.setdefault(owner, ts)

            # 2) 收割到期防抖项（优先处理 py，其次 js）
            for key in list(self._pending):
                if ts - self._pending[key] >= self._debounce:
                    due.append(key)
                    del self._pending[key]

        due.sort(key=lambda pair: (0 if pair[1] == "py" else 1, pair[0]))
        applied: list[dict[str, Any]] = []
        for module_id, kind in due:
            if kind == "py":
                res = self.manager.reload(module_id)
                evt = {"module_id": module_id, "kind": "py", "at": _now_iso(), **res.to_dict()}
            else:
                ui_ver = self.manager.bump_ui_version(module_id)
                evt = {
                    "module_id": module_id,
                    "kind": "js",
                    "at": _now_iso(),
                    "ok": True,
                    "ui_version": ui_ver,
                }
            applied.append(evt)

        if applied:
            with self._lock:
                self._last_events.extend(applied)
                del self._last_events[:-50]
        return applied

    def start(self) -> dict[str, Any]:
        with self._lock:
            self._enabled = True
            if self._thread is not None and self._thread.is_alive():
                return self.status()
            self.prime()
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._loop,
                name="kedaibiao-file-watcher",
                daemon=True,
            )
            self._thread.start()
            return self.status()

    def stop(self) -> None:
        with self._lock:
            self._enabled = False
            self._stop_event.set()
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def configure(
        self,
        *,
        enabled: bool | None = None,
        debounce_ms: int | None = None,
        interval_s: float | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if debounce_ms is not None:
                self._debounce = max(0.0, float(debounce_ms) / 1000.0)
            if interval_s is not None:
                self._interval = max(0.1, float(interval_s))
            if enabled is True:
                return self.start()
            if enabled is False:
                self.stop()
            return self.status()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self._enabled,
                "running": bool(self._thread is not None and self._thread.is_alive()),
                "interval_s": self._interval,
                "debounce_ms": int(round(self._debounce * 1000)),
                "watched_files": len(self._snapshots),
                "recent_events": list(self._last_events[-10:]),
            }

    def _loop(self) -> None:
        while not self._stop_event.wait(self._interval):
            try:
                self.scan_once()
            except Exception:  # noqa: BLE001 - 监听线程永不因单次扫描异常退出
                log.exception("FileWatcher 扫描异常")


__all__ = [
    "FileWatcher",
    "JobHandlerSpec",
    "ModuleBundle",
    "ModuleDisabledError",
    "ModuleError",
    "ModuleGeneration",
    "ModuleKind",
    "ModuleLookupError",
    "ModuleManager",
    "ModuleManifest",
    "ModuleState",
    "PINNED_PREFIXES",
    "ReloadResult",
    "RouteSpec",
]
