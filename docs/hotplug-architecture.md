# 热插拔与零中断模块化架构设计方案

> 状态：**已落地（Phase 1–5 完成并验证）** · 目标：将 `kedaibiao` 改造为「模块可热插拔、更新与禁用不影响运行中任务、主控重启后台长任务不断线」的混合架构。
>
> **核心实现文件**：
> - 底座与配置：`src/kedaibiao/core/modules.py`、`src/kedaibiao/config/hotplug.py`、`config/default.toml`
> - Worker 隔离：`src/kedaibiao/workers/{protocol,ipc,store,runner,supervisor,bridge}.py`
> - 平台模块：`src/kedaibiao/platforms/{unipus,pigai,chaoxing,itest,neusoft,pinco}/{actions,module}.py`（及隔离长任务平台的 `jobs.py`）
> - 控制面与前端：`src/kedaibiao/api/{service,server,actions}.py`、`src/kedaibiao/runtime.py`、`src/kedaibiao/__main__.py`、`src/kedaibiao/api/static/v3/modules_panel.js`、`src/kedaibiao/api/static/v3/workspaces/{registry,unipus,pigai,chaoxing,itest,neusoft,pinco}.js`

---

## 1. 背景与现状诊断

当前项目已经完成了 6 大教学平台（`unipus`、`chaoxing`、`neusoft`、`pigai`、`itest`、`pinco`）与控制台 v3 的全链路打通，但模块边界与执行模型仍呈**单进程强耦合**形态：

| 维度 | 当前实现 | 核心瓶颈 |
| --- | --- | --- |
| **服务层与路由层巨石化** | `src/kedaibiao/api/service.py`（8,981 行）、`actions.py`（4,045 行）、`server.py`（1,231 行） | 所有平台专属路由、动作处理器、后台任务编排都硬编码在共享文件内，改一个平台就得碰共享入口，无法单独停用、升级或卸载。 |
| **后台任务绑定在主控线程** | `ConsoleService` 内部以守护线程运行 `_execute`、`_run_brush`、`_run_unipus_auto_complete_all`、`_run_batch_submit`、`_run_chaoxing_job`、`_run_itest_auto`、`_run_grade_loop` | 任务状态（`_jobs`、`_jobs_by_id`、`_active_jobs_by_key`、`_chaoxing_live`、`_human_events`）全在 `ConsoleService` 内存中。任何代码热更或 `kedaibiao web` 重启都会触发 `shutdown_jobs()`，把正在刷时长/刷课/等评分/考试的任务全部取消。 |
| **热重载缺少代次隔离** | 仅有启动期一次性 `load_builtin_adapters()` 与 `load_builtin_actions()` | 直接使用 `importlib.reload()` 会原地修改模块 `__dict__`，导致运行中线程读到半更新对象、触发 `AttributeError` 或 `isinstance()`/`super()` `TypeError`。 |
| **核心能力装配写死** | `runtime.py` 硬编码构造 `[BankAnswerer, LLM, RuleAnswerer]` 与 `if/elif` 通知分派；`tasks/schedule.py` 在控制台后台线程内同步执行跑批 | 答题器、大模型提示词/解析、通知渠道、定时调度器无法在运行时单独重载、启停或降级。 |
| **前端工作区单体打包** | `src/kedaibiao/api/static/v3/workspaces.js`（2,245 行）静态引入并绑定全部 6 个平台抽屉 | 改一个平台的前端交互需要整体刷新并绕过缓存，也无法跟随后端模块的启用/禁用/热重载动态生效。 |

---

## 2. 设计目标与架构原则

1. **零中断（Zero Disruption）**：
   - 对任意模块执行**热重载、禁用（排水）或文件保存自动重载**，均不中断已经开始执行的后台长任务（刷课、刷学习时长、批改网评分循环、超星学习/考试、iTEST 自动化等）以及正在处理中的同步 HTTP 请求。
   - 即使重启或升级 `kedaibiao web` 主控进程，已脱离运行的后台 Worker 子进程也继续执行，主控重启后自动重连接管。
2. **核心层零第三方依赖**：
   - 严格沿袭 `pyproject.toml` 的约束：模块管理器、代次隔离加载、子进程执行器、Unix Domain Socket（UDS）IPC、SQLite WAL 任务表、文件变更监听器全部基于 **Python 3.11+ 标准库** 实现。
3. **原子切换与失败自动回滚**：
   - 新版本模块在加载、语法解析或契约校验期间任何一步失败，立即还原 `sys.modules` 快照并保留上一代可用版本，绝不让单个坏模块拖垮主控或影响其他平台。
4. **优雅排水（Graceful Drain）**：
   - 模块卸载或禁用时进入 `DRAINING` 状态：立即拒绝新的同步动作与新任务创建（或将新流量路由至新代次），同时允许旧代次在途同步调用与旧代次 Worker 跑完后自然释放。
5. **可离线自测与向后兼容**：
   - 保留 `in_process` 兼容执行模式（供单测与轻量调用快速验证），确保 `make test` 依然能在裸 Python 环境下纯离线秒级跑完；同时补充真实跨进程隔离集成测试。

---

## 3. 总体混合架构（Hybrid Architecture）

系统拆分为**控制面（Control Plane）**、**进程内代次隔离数据面（Data Plane A）**、**独立子进程任务面（Data Plane B）**以及**前端动态工作区（Frontend ES Modules）**四部分：

```mermaid
flowchart TB
    Browser["Web 控制台 / CLI"] -->|"HTTP / JSON + 动态 ES Module"| ControlPlane

    subgraph ControlPlane["控制面: kedaibiao web (轻量主控进程)"]
        Auth["认证 / 用户 / 账号库 / 配置"]
        Router["薄 HTTP 路由分发器 (server.py)"]
        MM["ModuleManager (代次管理 / 原子重载 / 排水)"]
        FW["FileWatcher (文件变更监听 + 防抖)"]
        Sup["JobSupervisor (子进程拉起 / Reattach / IPC 转发)"]
        DB[("SQLite WAL: accounts / jobs / job_logs / bank")]
    end

    subgraph DataPlaneA["数据面 A: 进程内代次隔离模块"]
        GenOld["ModuleGeneration v1 (draining: 仅服务在途同步请求)"]
        GenNew["ModuleGeneration v2 (active: 承接全部新请求)"]
        CoreMods["通用能力模块: answerer.* / notify.* / scheduler.core"]
    end

    subgraph DataPlaneB["数据面 B: 独立脱离后台 Worker 子进程 (start_new_session=True)"]
        W1["Worker A (unipus.brush @ v1) - 即使主控重载或重启仍持续运行"]
        W2["Worker B (chaoxing.study @ v2) - Playwright 浏览器会话"]
        W3["Worker C (pigai.grade_loop @ v1) - 评分轮询与重写"]
    end

    Router -->|"acquire(module_id)"| MM
    MM -->|"旧请求继续用 v1"| GenOld
    MM -->|"新请求路由到 v2"| GenNew
    MM --> CoreMods
    FW -->|"py 变更: reload(id) / js 变更: bump ui_version"| MM

    Router -->|"创建/查询/控制/实时画面"| Sup
    Sup -->|"stdin 传凭据 + Popen(detached)"| W1
    Sup <-->|"UDS (data/runtime/jobs/<job_id>.sock): ping/cancel/command"| W2
    Sup <-->|"UDS IPC"| W3

    W1 -->|"WAL 写日志/心跳/状态"| DB
    W2 -->|"WAL 写日志/心跳/状态"| DB
    W3 -->|"WAL 写日志/心跳/状态"| DB
    Sup -->|"重连/查询历史/日志"| DB
```

### 负载分流准则（Data Plane A vs Data Plane B）

| 工作负载类型 | 归属平面 | 隔离机制 | 更新/重启时表现 |
| --- | --- | --- | --- |
| 课程列表、作业列表、题目详情、只读动作、`pinco/plan`、`submit_assignment` 等短时同步操作 | **数据面 A（进程内代次隔离）** | `ModuleGeneration` 快照 + `in_flight_sync` 引用计数 | 新请求切到新代次；旧请求用旧代次执行完再销毁旧模块对象。 |
| 答题器（`Bank` / `LLM` / `Rule`）、通知渠道（`console` / `webhook` / `email`）、定时调度器骨架 | **数据面 A（进程内代次隔离）** | 注册表重绑定 + `ModuleGeneration` | 重载 `answerer.llm` 立即更新后续答题提示词；重载 `scheduler.core` 重加载定时计划而不停已触发任务。 |
| 流水线跑批（`pipeline.run`）、U校园刷课/刷时长/全清、东软刷资源、超星学习/考试、iTEST 自动考试、批改网评分循环 | **数据面 B（独立子进程 Worker）** | `start_new_session=True` 独立 OS 进程 + 专属 UDS + SQLite WAL | 模块热重载、禁用排水甚至重启 `kedaibiao web` 均**完全不影响**正在跑的 Worker；旧 Worker 跑在旧代码进程中直到自然完成。 |

---

## 4. 统一模块契约与目标目录结构

### 4.1 核心模块模型（`src/kedaibiao/core/modules.py`）

新增纯标准库模块契约层，所有平台插件与核心能力插件统一实现同一套清单与工厂协议：

```python
ModuleKind = Literal["platform", "answerer", "notifier", "scheduler"]

class ModuleState(str, Enum):
    UNLOADED = "unloaded"     # 已发现但尚未装配
    ACTIVE = "active"         # 正常对外提供服务
    RELOADING = "reloading"   # 正在构建新代次（对外部不可见，毫秒级窗口）
    DRAINING = "draining"     # 已禁用/待卸载：拒绝新流量，等待在途同步请求与 Worker 自然结束
    DISABLED = "disabled"     # 已彻底停止且无在途任务
    ERROR = "error"           # 首次加载失败且无可用旧代次（若热重载失败则自动回滚为 ACTIVE）
```

模块生命周期状态流转如下：

```mermaid
stateDiagram-v2
    [*] --> UNLOADED
    UNLOADED --> ACTIVE: "load() 成功"
    UNLOADED --> ERROR: "load() 失败"
    ERROR --> ACTIVE: "reload() 修复成功"

    ACTIVE --> RELOADING: "reload()"
    RELOADING --> ACTIVE: "新代次切换成功 / 失败回滚保留旧代次"

    ACTIVE --> DRAINING: "disable() 且存在在途请求或运行中 Worker"
    ACTIVE --> DISABLED: "disable() 且无在途任务"
    DRAINING --> DISABLED: "in_flight_sync == 0 且 active_jobs == 0"
    DRAINING --> ACTIVE: "enable() 取消排水"
    DISABLED --> ACTIVE: "enable()"
```

#### 关键数据结构

1. **`ModuleManifest`（冻结元数据）**：
   - `id: str`：唯一模块标识（如 `"unipus"`、`"chaoxing"`、`"answerer.llm"`、`"notify.webhook"`、`"scheduler.core"`）。
   - `kind: ModuleKind`：模块类别。
   - `display_name: str`：控制台展示名称。
   - `entry_module: str`：入口 Python 模块路径（如 `"kedaibiao.platforms.unipus.module"`），必须暴露 `MANIFEST` 与 `build_module()`。
   - `package_prefixes: tuple[str, ...]`：热重载时需要脱离 `sys.modules` 的包前缀（如 `("kedaibiao.platforms.unipus",)`）。
   - `ui_entry: str | None`：前端工作区 ES 模块相对路径（如 `"workspaces/unipus.js"`）。
   - `watch_paths: tuple[str, ...]`：`FileWatcher` 监听的源码目录/文件（含前端 `.js` 文件）。
   - `dependencies: tuple[str, ...]`：可选依赖声明，用于在模块面板标示缺包原因。
   - `priority: int = 100`：排序优先级（用于答题链顺序、面板排序）。

2. **`RouteSpec`（声明式 HTTP 子路由）**：
   - `method: Literal["GET", "POST"]`
   - `pattern: str`：挂载在 `/api/platforms/<platform_id>/...` 或 `/api/modules/<module_id>/...` 下的路径模式（支持参数占位如 `actions/{action}`、`live`、`captcha`、`brush`）。
   - `handler: Callable[[RouteContext], RouteResponse]`：路由处理函数（支持返回 JSON 或二进制流，例如超星 `live` 返回 `image/jpeg`）。
   - `requires_superadmin: bool = False`

3. **`JobHandlerSpec`（声明式后台任务处理器）**：
   - `job_type: str`：唯一任务类型（如 `"unipus.brush"`、`"chaoxing.study"`、`"pigai.grade_loop"`、`"itest.auto"`、`"pipeline.run"`）。
   - `entrypoint: str`：供 Worker 子进程按模块动态导入执行的协程/函数路径（如 `"kedaibiao.platforms.unipus.jobs:run_brush_worker"`）。
   - `interactive_commands: tuple[str, ...]`：支持的 UDS 实时控制指令（如 `("live_frame", "captcha_info", "pointer", "mark_human")`）。

4. **`ModuleBundle`（`build_module()` 返回的装配包）**：
   - `manifest: ModuleManifest`
   - `adapter_cls: type[PlatformAdapter] | None = None`
   - `actions: tuple[tuple[ActionSpec, ActionHandler], ...] = ()`
   - `routes: tuple[RouteSpec, ...] = ()`
   - `job_handlers: tuple[JobHandlerSpec, ...] = ()`
   - `answerer_factory: Callable[[AnswererBuildContext], Answerer | None] | None = None`
   - `notifier_factory: Callable[[NotifierBuildContext], Notifier | None] | None = None`
   - `scheduler_factory: Callable[[SchedulerBuildContext], Any] | None = None`
   - `on_unload: Callable[[], None] | None = None`（仅在该代次全部在途同步请求清零后触发的清理钩子）

5. **`ModuleGeneration`（运行时不可变代次快照）**：
   - `generation: int`（自增版本号：1, 2, 3...）
   - `version_hash: str`（源码文件内容 SHA-256 短指纹，如 `"a3f8c210"`）
   - `ui_version: str`（前端工作区文件 SHA-256 短指纹，驱动 ES `import()` 缓存刷新）
   - `loaded_at: str`（ISO-8601 时间戳）
   - `bundle: ModuleBundle`
   - `in_flight_sync: int`（当前正在使用该代次处理同步 HTTP/动作的请求计数）
   - `module_snapshot: dict[str, ModuleType]`（保留对该代次所加载 Python 模块对象的强引用，防止在途请求期间被过早回收）

### 4.2 目标目录结构

```text
src/kedaibiao/
├── core/
│   ├── modules.py                  # [新增] ModuleManager / ModuleGeneration / FileWatcher / 契约定义
│   ├── registry.py                 # 保留并增强按代次/模块作用域的注册能力
│   └── ...
├── workers/                        # [新增] 后台任务子进程隔离底座
│   ├── __init__.py
│   ├── store.py                    # SQLite WAL: jobs 与 job_logs 表及互斥锁检查
│   ├── protocol.py                 # UDS length-prefixed JSON/Binary 帧协议定义
│   ├── ipc.py                      # UDS 服务端(Worker) 与 客户端(ControlPlane)
│   ├── supervisor.py               # JobSupervisor: spawn / reattach / cancel / command 转发
│   └── runner.py                   # python -m kedaibiao.workers.runner 独立任务入口
├── platforms/
│   ├── __init__.py                 # 保留 load_builtin_adapters() 向后兼容，内部对接模块清单发现
│   ├── base.py                     # 固定契约（不随插件热重载驱逐）
│   ├── unipus/
│   │   ├── module.py               # [新增] MANIFEST + build_module()
│   │   ├── actions.py              # [拆分] 从 api/actions.py 迁入 U 校园动作
│   │   ├── jobs.py                 # [拆分] 从 api/service.py 迁入 brush / auto_complete_all Worker
│   │   └── ...
│   ├── chaoxing/
│   │   ├── module.py               # [新增] MANIFEST + build_module() (声明 live/captcha/pointer/meta 路由)
│   │   ├── actions.py              # [拆分]
│   │   ├── jobs.py                 # [拆分] 含 UDS interactive_commands 处理
│   │   └── ...
│   ├── neusoft/                    # module.py + actions.py + jobs.py
│   ├── pigai/                      # module.py + actions.py + jobs.py + routes.py
│   ├── itest/                      # module.py + actions.py + jobs.py + routes.py
│   └── pinco/                      # module.py + actions.py + routes.py
├── tasks/
│   ├── answerer.py                 # 导出 bank / rule 模块清单；可选暴露 MANIFEST/build_module
│   ├── llm.py                      # 导出 answerer.llm 模块清单与动态配置支持
│   ├── schedule.py                 # 导出 scheduler.core 模块清单，通过 JobSupervisor 派发到期任务
│   └── pipeline.py                 # 也可作为通用 pipeline.run Worker 执行
├── notify/
│   └── base.py                     # 导出 notify.console / notify.webhook / notify.email 模块清单
├── runtime.py                      # 改为优先从 ModuleManager 获取启用中的 answerer / notifier
└── api/
    ├── actions.py                  # 仅保留 ActionSpec / 信封辅助函数与通用兜底动作
    ├── server.py                   # 瘦身为纯 HTTP 壳 + 动态 RouteSpec 分发 + /api/modules* 管理路由
    ├── service.py                  # 瘦身为主控门面：Auth/Users/Accounts/Overview/Bank/JobSupervisor 代理
    └── static/v3/
        ├── workspaces/             # [拆分] 替代原 2,245 行单体 workspaces.js
        │   ├── registry.js         # 动态 import('./workspaces/<id>.js?v=<ui_version>') 加载器
        │   ├── shared.js           # 通用两步提交、日志抽屉、兜底动作执行器
        │   ├── unipus.js
        │   ├── chaoxing.js
        │   ├── neusoft.js
        │   ├── pigai.js
        │   ├── itest.js
        │   └── pinco.js
        ├── modules_panel.js        # [新增] 「设置 → 模块管理」页面组件
        ├── app.js                  # 接入动态工作区与 /api/modules 变更感知
        └── api.js                  # 增加 /api/modules* API 客户端方法
```

---

## 5. 核心机制一：进程内代次隔离热重载（Detach-and-Load）

### 5.1 为什么不能直接用 `importlib.reload()`

Python 内置的 `importlib.reload(mod)` 会在原 `mod.__dict__` 上**原地覆写**属性与类定义：
1. 若请求 A 正在调用旧函数并引用全局变量或类方法，重载瞬间可能触发旧函数绑定到新类/新常量，产生 `TypeError: super(type, obj): obj must be an instance or subtype of type` 或 `AttributeError`；
2. 若新文件存在语法错误，`reload()` 抛异常时模块可能处于「一半新一半旧」的污染状态。

因此本方案采用 **Detach-and-Load（剥离重装 + 代次快照）** 策略。

### 5.2 `ModuleManager.reload(module_id)` 原子六步算法

```python
# 伪代码示意核心逻辑（位于 src/kedaibiao/core/modules.py）
def reload(self, module_id: str) -> ReloadResult:
    with self._reload_lock:
        entry = self._entries[module_id]
        manifest = entry.manifest
        prev_gen = entry.active_generation
        new_version_hash = self._compute_version_hash(manifest.watch_paths)

        # 1. 保存并剥离该模块所属的 sys.modules（不破坏旧模块对象内部字典）
        stashed: dict[str, ModuleType] = {}
        for mod_name in list(sys.modules):
            if self._matches_prefixes(mod_name, manifest.package_prefixes):
                stashed[mod_name] = sys.modules.pop(mod_name)

        try:
            # 2. 刷新导入缓存并全新导入入口模块
            importlib.invalidate_caches()
            entry_mod = importlib.import_module(manifest.entry_module)
            bundle = entry_mod.build_module()
            self._validate_bundle(manifest, bundle)

            # 3. 捕获本代次实际新加载的模块快照
            snapshot = {
                name: mod for name, mod in sys.modules.items()
                if self._matches_prefixes(name, manifest.package_prefixes)
            }
            new_gen = ModuleGeneration(
                generation=(prev_gen.generation + 1) if prev_gen else 1,
                version_hash=new_version_hash,
                ui_version=self._compute_ui_hash(manifest.ui_entry),
                loaded_at=_now_iso(),
                bundle=bundle,
                module_snapshot=snapshot,
            )
        except BaseException as exc:
            # 4. 原子回滚：恢复旧 sys.modules 映射，保留旧代次继续服务
            for mod_name in list(sys.modules):
                if self._matches_prefixes(mod_name, manifest.package_prefixes):
                    sys.modules.pop(mod_name, None)
            sys.modules.update(stashed)
            entry.last_error = f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}"
            if prev_gen is None:
                entry.state = ModuleState.ERROR
            return ReloadResult(ok=False, error=entry.last_error, generation=prev_gen)

        # 5. 原子切换全局可见代次，并更新注册表（适配器/动作/路由/答题器/通知）
        entry.active_generation = new_gen
        entry.last_error = ""
        if entry.state != ModuleState.DISABLED:
            entry.state = ModuleState.ACTIVE
        self._rebind_registries(module_id, bundle)

        # 6. 旧代次移入排水队列：若无在途同步请求立即释放，否则等最后一次 __exit__ 释放
        if prev_gen is not None:
            if prev_gen.in_flight_sync > 0:
                entry.draining_generations.append(prev_gen)
            else:
                self._dispose_generation(prev_gen)

        return ReloadResult(ok=True, generation=new_gen, previous=prev_gen)
```

### 5.3 关键不变量与防坑设计

1. **核心契约模块「钉死（Pinned）」不驱逐**：
   - `kedaibiao.core.*`、`kedaibiao.platforms.base`、`kedaibiao.api.actions` 中的数据结构（`Assignment`、`Question`、`Answer`、`TaskKind`、`ConsoleError`、`ActionSpec`）与 `ModuleManager` 本身**永不进入任何插件的 `package_prefixes`**。
   - 否则平台模块重载后会重新生成一个全新的 `TaskKind` 或 `PlatformError` 类对象，导致控制面 `isinstance()` 或 `except` 捕获失效。
2. **有状态缓存上移到控制面 / SQLite**：
   - 例如品课的复核计划缓存 `ConsoleService._submit_plans`、交互式登录会话 `_login_sessions`、学习通已缓存题目等，**不能存放在平台模块的全局变量里**，必须保存在控制面或 SQLite 中，避免模块热重载后导致用户刚复核过的计划凭空丢失。
3. **同步请求的代次保护（`acquire` 上下文管理器）**：
   - 路由层与动作层在分发前调用 `with module_manager.acquire(module_id) as gen:`：
     - 若模块处于 `DISABLED` 或 `DRAINING`，立即抛出 `ConsoleError(..., kind="module_disabled", status=503)`；
     - 进入上下文时 `gen.in_flight_sync += 1`；
     - 退出上下文时 `gen.in_flight_sync -= 1`，若该 `gen` 位于 `draining_generations` 且计数归零，立即执行 `bundle.on_unload()` 并从排水列表移除以释放内存；
     - 若模块本身正在 `DRAINING` 且 `in_flight_sync == 0` 且该模块在 `JobSupervisor` 中已无 `running` 状态的 Worker，则自动状态流转为 `DISABLED`。
4. **单类插件的 `package_prefixes` 边界**：
   - `answerer.*` / `notify.*` 若定义在单文件内（如 `tasks/llm.py`），其 `package_prefixes` 只精确匹配自身模块名（如 `("kedaibiao.tasks.llm",)`），不误伤同目录下的 `tasks/pipeline.py` 或 `tasks/answerer.py`。

---

## 6. 核心机制二：后台长任务子进程隔离与主控无感重启

所有耗时数分钟乃至数小时的任务，全部脱离主控进程与线程，交由 `JobSupervisor` 以**独立操作系统会话进程（Detached Worker Subprocess）**拉起，通过 **SQLite WAL** 持久化状态与日志，并通过 **per-job Unix Domain Socket（UDS）** 提供低延迟实时控制与交互转发。

### 6.1 任务启动、控制、热更与主控重启时序

```mermaid
sequenceDiagram
    autonumber
    participant UI as "Web 控制台"
    participant CP as "控制面 (kedaibiao web)"
    participant DB as "SQLite WAL (jobs / job_logs)"
    participant W as "Worker 子进程 (v1)"

    UI->>CP: "POST /api/platforms/unipus/brush"
    CP->>DB: "原子检查 slot_key 互斥 + 写入 jobs(status=running, gen=1)"
    CP->>W: "Popen(start_new_session=True) + stdin 一次性传入凭据与参数 JSON"
    CP-->>UI: "202 Accepted {job_id}"

    par "Worker 独立推进"
        W->>DB: "定期写入 heartbeat_at / progress / job_logs"
    and "前端轮询与实时控制"
        UI->>CP: "GET /api/jobs/<id>"
        CP->>DB: "读取任务快照与最新日志"
        UI->>CP: "GET /api/platforms/chaoxing/live?job=<id>"
        CP->>W: "UDS command('live_frame')"
        W-->>CP: "原始 JPEG 二进制帧"
        CP-->>UI: "200 image/jpeg"
    end

    Note over CP: "此时更新 unipus/chaoxing 代码并触发热重载 (v1 -> v2)，或直接重启 kedaibiao web"
    CP->>CP: "控制面加载 v2；关闭时默认 detach，不向 Worker 发送 SIGTERM"
    Note over W: "Worker (v1) 在独立 OS 进程中持续运行，完全不受影响"

    CP->>DB: "主控重启启动 -> JobSupervisor.reattach() 扫描 running 任务"
    CP->>W: "UDS ping() 验证存活，重新绑定路由句柄"
    UI->>CP: "POST /api/jobs/<id>/cancel"
    CP->>W: "UDS cancel() + DB 置 cancel_requested=1"
    W->>DB: "安全结算分段并落盘 cookie/session，更新 status=succeeded/cancelled"
```

### 6.2 SQLite WAL 持久化模型（`src/kedaibiao/workers/store.py`）

沿用 `src/kedaibiao/db.py` 的 `SqliteStore`（自带 `journal_mode=WAL` 与 `busy_timeout=10000`），新增两张表替代 `ConsoleService` 内存字典：

| 表名 | 核心字段 | 说明 |
| --- | --- | --- |
| **`jobs`** | `job_id` (PK), `module_id`, `job_type`, `module_generation`, `module_version`, `platform`, `owner_id`, `account_id`, `slot_key`, `title`, `status`, `pid`, `socket_path`, `summary`, `meta_json`, `result_json`, `error`, `cancel_requested`, `created_at`, `started_at`, `heartbeat_at`, `finished_at` | `slot_key` 仍保持「同一平台+账号同一时刻仅允许 1 个 `running` 任务」以及全局 `MAX_CONCURRENT_JOBS = 16` 上限；`module_generation` 与 `module_version` 精确记录该任务运行时的代码代次。 |
| **`job_logs`** | `id` (PK AUTOINCREMENT), `job_id` (INDEX), `at`, `level`, `message` | Worker 追加写，前端按 `after_id` 或最近 N 条增量读取，解决主控重启后历史日志丢失问题。 |

### 6.3 独立 Worker 启动与安全凭据传递（`src/kedaibiao/workers/runner.py`）

1. **启动命令**：
   ```bash
   python -m kedaibiao.workers.runner --job-id <id> --db <db_path> --sock <sock_path>
   ```
   `subprocess.Popen` 配置 `start_new_session=True`（脱离主控进程组，终端 Ctrl-C 或主控进程重启不会向 Worker 发送 `SIGINT`/`SIGHUP`），`close_fds=True`。
2. **安全传参（对齐 `docs/security.md`）**：
   - 解析好的 `Credentials`、环境变量快照 `environ`、`cookie_file` 路径、任务参数 `params` **仅通过 `stdin` 一次性写入 JSON 后立即 `stdin.close()`**，Worker 读入内存后立即进入执行逻辑。
   - **绝不**将密码、Token、Cookie 或环境变量序列化到命令行参数（防 `ps` 泄漏），也**绝不**落盘明文凭据文件。
3. **资源收敛与会话落盘**：
   - Worker 退出前（`finally` 块）照常执行 `save_adapter_session()` 与 `persist_http_cookies()`、关闭浏览器实例并删除自身的 `.sock` 文件。

### 6.4 Per-Job Unix Domain Socket IPC（`src/kedaibiao/workers/ipc.py`）

- **Socket 路径**：`data/runtime/jobs/<job_id>.sock`（目录权限 `0700`，Socket 文件权限 `0600`，仅当前本机用户可连）。
- **帧格式**：`4 字节大端无符号长度 + UTF-8 JSON 头`；若需传输二进制流（如 JPEG 实时画面），JSON 头后紧跟 `4 字节二进制长度 + 原始字节`，避免高频截图的 Base64 编解码损耗。
- **标准 RPC 方法**：
  - `ping` → 返回 `{"ok": true, "pid": ..., "module_generation": ...}`；
  - `status` → 返回实时内存态摘要（补足 DB 写入间隙的秒级进度）；
  - `cancel` → 在 Worker 内设置取消事件（同时 DB 也置 `cancel_requested=1` 双保险），让正在飞的请求做完当前分段再安全退出；
  - `command(name, payload)` → 模块自定义交互指令通道。

#### 平台重交互场景在 Worker 上的映射

| 平台 | 运行在 Worker 的长任务 | 通过 UDS `command` / SQLite 暴露的交互能力 |
| --- | --- | --- |
| **超星（`chaoxing`）** | `chaoxing.study` / `chaoxing.exam`（持有独立 Playwright 浏览器与事件循环） | `live_frame`（返回实时 JPEG）→ `/live`；`captcha_info`（提取滑块背景图与缺口坐标）→ `/captcha`；`pointer`（转发前端鼠标准备/拖动）→ `/pointer`；`mark_human`（唤醒人工接管等待事件）→ `/human` |
| **iTEST（`itest`）** | `itest.auto`（取卷 → AI 作答 → 填答 → 核验） | 进度步骤、校验不符明细、缓存文件路径实时写入 `jobs.meta_json` 与 `job_logs` |
| **批改网（`pigai`）** | `pigai.grade_loop`（写稿 → 提交 → 等分 → 迭代修改） | 每轮分数、维度评价、作文轮次卡片写入 `jobs.meta_json` 与 `job_logs` |
| **U校园（`unipus`）** | `unipus.brush` / `unipus.auto_complete_all` / `unipus.batch_submit` | 分组进度、学习时长计时进度、主观题大模型填充日志实时写库 |
| **东软（`neusoft`）** | `neusoft.study`（视频/文档学习） | 课程与资源推进状态写库 |
| **通用流水线（`pipeline`）** | `pipeline.run`（`start_run` 与定时调度触发） | 逐份作业提交记录与 `EventBus` 事件转写 `job_logs` |

### 6.5 控制面重启与孤儿重连（`JobSupervisor.reattach()`）

1. **主控退出策略变更**：
   - 默认行为改为 **Detach Mode**：`kedaibiao web` 收到 `SIGTERM` / `SIGINT` 时，停止接收新 HTTP 请求、停止 `FileWatcher`、关闭主控自身数据库连接后退出，**不再调用旧版强杀全部任务的 `shutdown_jobs()`**，让脱离运行的 Worker 继续工作。
   - 同时保留显式参数 `--stop-jobs-on-exit`（供需要退出即清场的场景使用）。
2. **主控启动重连（`reattach`）**：
   - 启动时扫描 `jobs WHERE status = 'running'`：
     - 校验 `pid` 存活（`os.kill(pid, 0)`）并尝试对其 `socket_path` 发送 `ping`（超时 0.5s）；
     - 响应正常 → 重新登记进 `JobSupervisor` 活跃索引，控制台立刻恢复展示进度、实时日志、停止按钮及超星实时画面；
     - 进程已死或心跳超时失联 → 将其状态修正为 `failed`（`error="Worker 进程已异常退出（主控重连核销）"`），释放其 `slot_key`，防止账号永远锁死在 `busy`。

---

## 7. 核心机制三：通用能力模块热插拔

不仅平台适配器要可插拔，框架的三大核心横向能力同样接入 `ModuleManager`：

| 模块 ID | 对应源码 | 热插拔收益与行为 |
| --- | --- | --- |
| **`answerer.bank`** | `src/kedaibiao/tasks/answerer.py` (`BankAnswerer`) | 从 `runtime.py` 硬编码中解耦；按 `priority=10` 注册进答题链。 |
| **`answerer.llm`** | `src/kedaibiao/tasks/llm.py` (`LLMAnswerer` / `VisionAnswerer`) | 修改 Prompt、JSON 解析容错或视觉模型下载逻辑后热重载，**立即对后续同步提交干跑与新启动的 Worker 生效**；也可在控制台一键禁用大模型答题而不必改 `.env`。 |
| **`answerer.rule`** | `src/kedaibiao/tasks/answerer.py` (`RuleAnswerer`) | `priority=90` 兜底答题器，支持一键禁用（避免纯规则盲猜干扰高置信度策略）。 |
| **`notify.console` / `notify.webhook` / `notify.email`** | `src/kedaibiao/notify/base.py` | 替换 `runtime.py::build_notifier` 的 `if/elif` 分发，统一由 `kedaibiao.notifiers` 注册表按启用状态动态装配。 |
| **`scheduler.core`** | `src/kedaibiao/tasks/schedule.py` | 托管定时轮询器本身：重载时安全停止旧轮询循环、重新解析 `[schedule]` 配置并热更新调度逻辑；**到期任务通过 `JobSupervisor` 以子进程 Worker 派发**，因此重载或暂停调度器绝不会打断已经触发正在跑批的任务。 |

---

## 8. 核心机制四：文件变更自动监听（FileWatcher）与前端动态工作区

### 8.1 纯标准库文件变更监听（`FileWatcher`）

- **零外部依赖实现**：后台轻量守护线程定时遍历所有已注册模块 `watch_paths` 与 `ui_entry` 下的 `.py` / `.js` 文件（默认轮询间隔 `1.0s`）。
- **防抖与防误触发**：
  1. 先比对 `(st_mtime_ns, st_size)`，发生变化时再计算文件 **SHA-256**（忽略编辑器的无修改保存、交换文件 `.swp`/`~`、`__pycache__`）；
  2. 命中变更后进入 `400ms` 防抖窗口（一次保存多个同模块文件只合并触发一次重载）；
  3. **分流处理**：
     - 后端 `.py` 变更 → 触发 `module_manager.reload(module_id)`；若刚好保存了语法写到一半的文件，原子回滚保住旧代次，等下次保存正确代码自动恢复；
     - 前端 `.js` 变更 → 仅刷新该模块的 `ui_version` 哈希，无需卸载重装后端 Python 模块。
- **开关控制**：默认 `false`（生产稳定运行优先），开发/热更新调试时可通过 `kedaibiao web --watch`、`config/local.toml` 或控制台「模块管理」开关实时开启/关闭。

### 8.2 前端动态 ES 工作区（`src/kedaibiao/api/static/v3/workspaces/`）

将原本 2,245 行的单体 `workspaces.js` 拆分为**动态加载器 + 共享底座 + 按平台独立的 ES 模块**：

1. **标准前端模块契约**：
   每个 `workspaces/<platform>.js` 导出统一默认对象：
   ```javascript
   export default {
     id: 'unipus',
     label: 'U校园',
     drawers: {
       brush: openUnipusBrushDrawer,
       pending: openUnipusAccountPendingDrawer,
       batchSubmit: openBatchSubmitDrawer,
     },
     openPrimary(ctx) { /* 打开主工作区抽屉 */ },
   };
   ```
2. **带版本戳的按需加载（Cache Busting）**：
   `workspaces/registry.js` 维护 `(moduleId, uiVersion) -> modulePromise` 缓存，按需调用原生动态导入：
   ```javascript
   export async function loadWorkspace(moduleId, uiVersion = 'dev') {
     const key = `${moduleId}@${uiVersion}`;
     if (!cache.has(key)) {
       const url = `/static/v3/workspaces/${encodeURIComponent(moduleId)}.js?v=${encodeURIComponent(uiVersion)}`;
       cache.set(key, import(url).then((m) => m.default || m));
     }
     return cache.get(key);
   }
   ```
3. **无感感知状态与防误操作**：
   - `app.js` 现有轮询同步拉取 `/api/modules` 元数据：
     - 检测到某模块的 `ui_version` 变化 → 自动刷新内存中的模块版本号并提示「`<模块名>` 工作区已更新，下次打开即用新版」；
     - 检测到某模块处于 `draining` / `disabled` → 隐藏或置灰新建任务按钮，但**保留当前正在运行中任务的监控卡片、日志流、停止按钮与超星实时画面抽屉**，确保正在跑的任务可正常观测与干预。

---

## 9. 管理面 API、CLI、配置与控制台「模块管理」页

### 9.1 HTTP REST API（接入 `api/server.py` 与 `api/service.py`）

遵循现有权限模型：只读状态对已登录用户可见，热重载 / 启停 / 监听开关等变更操作严格校验 `viewer.require_superadmin()`。

| 方法与路径 | 权限 | 说明 |
| --- | --- | --- |
| `GET /api/modules` | 已登录用户 | 返回全部模块清单及实时状态：`id`, `kind`, `display_name`, `state`, `generation`, `version_hash`, `ui_version`, `in_flight_sync`, `active_jobs`（按代次分布，如 `{"1": 2, "2": 1}`）, `loaded_at`, `last_error`, `watch_enabled`。 |
| `POST /api/modules/<id>/reload` | 超级管理员 | 立即执行原子热重载。成功返回新/旧 `generation` 与耗时；若语法/导入报错触发回滚，返回 `ok: false`、回滚提示与详细堆栈，不破坏服务可用性。 |
| `POST /api/modules/<id>/enable` | 超级管理员 | 启用处于 `disabled` / `draining` / `error` 的模块。 |
| `POST /api/modules/<id>/disable` | 超级管理员 | 若存在在途请求或活跃 Worker，进入 `draining` 状态并拒绝新请求；否则立即变为 `disabled`。 |
| `POST /api/modules/watcher` | 超级管理员 | 动态开启/关闭全局文件自动监听（`{"enabled": true, "debounce_ms": 400}`）。 |

### 9.2 CLI 命令扩展（`src/kedaibiao/__main__.py`）

- **模块管理子命令**：
  - `python -m kedaibiao modules list [--url http://127.0.0.1:8765]`
  - `python -m kedaibiao modules reload <module_id>`
  - `python -m kedaibiao modules enable <module_id>`
  - `python -m kedaibiao modules disable <module_id>`
- **Web 启动增强参数**：
  - `kedaibiao web --watch`：启动时开启 `FileWatcher` 自动热重载；
  - `kedaibiao web --stop-jobs-on-exit`：显式退回到退出主控时向运行中后台任务发停止信号（默认改为保留 Worker 继续运行）。

### 9.3 配置扩展（`config/default.toml`）

```toml
[hotplug]
# 是否监听源码变更并自动热重载（生产建议 false，开发调试建议 true）
# watch = false
# watch_interval = 1.0
# watch_debounce = 0.4
# 后台长任务执行模式：subprocess（独立子进程，推荐）| in_process（单测/兼容模式）
# worker_mode = "subprocess"
# Web 主控退出时是否保留运行中的子进程继续工作
# detach_jobs_on_exit = true
# 启动时默认禁用的模块 ID 列表
# disabled_modules = []
```

### 9.4 Web 控制台「设置 → 模块管理」页

在控制台「账号与设置」分区新增「模块管理」子标签页（`modules_panel.js`）：
- 顶部全局控制栏：展示**运行中隔离 Worker 总数**、**文件自动监听开关**（含防抖状态）以及**「全部扫描重载」**按钮；
- 按分类分组卡片/表格（**平台模块** / **核心能力模块**）：
  - 显示当前代次（如 `v2 · a3f8c210`）、前端工作区版本、状态徽标（`运行中` / `排水中` / `已禁用` / `加载失败`）；
  - 展示实时负载：`同步在途: N` 与 `后台任务: M`（当存在旧代次排水任务时，额外提示如 `v1 排水中 ×1 · v2 运行中 ×1`）；
  - 操作按钮：`热重载`、`禁用(排水)` / `启用`；
  - 若最近一次重载失败并已回滚，直接在卡片下方展开**错误诊断折叠区**（显示保留的旧代次仍在线 + 新版失败堆栈）。

---

## 10. 分阶段实施路线图、验收标准与待评审事项

### 10.1 五阶段实施计划

| 阶段 | 核心交付物 | 兼容性保障 | 验收标准（自动化 + 实景） |
| --- | --- | --- | --- |
| **Phase 1：热插拔底座与子进程隔离基础设施** | 1. `core/modules.py`（`ModuleManager` + `FileWatcher`）<br>2. `workers/`（`store.py` / `protocol.py` / `ipc.py` / `supervisor.py` / `runner.py`）<br>3. `/api/modules*` 接口与 CLI `modules` 命令<br>4. 控制台「模块管理」页 `modules_panel.js` | 保留 `worker_mode="in_process"` 开关，既有 6 个平台入口零改动照常运行，`make test` 全绿。 | 1. 单元测试：代次切换、旧代次排水计数、坏模块原子回滚、UDS 收发帧、SQLite WAL `jobs`/`job_logs` 并发写入；<br>2. 集成测试：拉起模拟长任务 Worker → 杀死并重启控制面 → `reattach()` 成功接管并可取消。 |
| **Phase 2：试点平台迁移（`unipus` + `pigai`）** | 1. 抽出 `platforms/unipus/{module,actions,jobs}.py` 与 `platforms/pigai/{module,actions,jobs,routes}.py`<br>2. 拆分前端 `workspaces/{registry,shared,unipus,pigai}.js`<br>3. 统一由 `JobSupervisor` 托管 `unipus.*` 与 `pigai.grade_loop` | 保持 `/api/platforms/unipus/brush`、`/api/essays/grade-loop` 等原有 URL 路径与返回 JSON 结构 100% 不变。 | 1. 在 `unipus.brush` / `pigai.grade_loop` 运行期间修改对应 `.py`/`.js` 并触发重载；<br>2. 验证运行中的 Worker（v1）零报错跑完且结果正常落库；<br>3. 验证新发起的动作/任务立刻走新版（v2）；<br>4. 验证重启 `kedaibiao web` 后运行中的任务继续推进且日志不断流。 |
| **Phase 3：重交互浏览器平台迁移（`chaoxing` + `itest`）** | 1. 抽出 `platforms/chaoxing/{module,actions,jobs}.py`（Playwright 实时截图/滑块/鼠标事件封装为 UDS `command`）<br>2. 抽出 `platforms/itest/{module,actions,jobs,routes}.py`<br>3. 拆分前端 `workspaces/{chaoxing,itest}.js` | 保持 `/api/platforms/chaoxing/{live,captcha,pointer}`、`/api/jobs/<id>/human`、`/api/platforms/itest/{auto,manual}` 接口兼容。 | 1. 运行 `chaoxing` 任务时重载控制面/重启主控，验证重启后控制台仍能实时拉取 JPEG 画面、提取滑块缺口、转发指针拖动并完成人工接管；<br>2. 验证 `itest.auto` 在独立子进程中安全跑完取卷/填答。 |
| **Phase 4：其余平台与核心通用模块全面模块化的收口** | 1. 迁移 `neusoft` 与 `pinco`（Pinco `_submit_plans` 迁入控制面存储）<br>2. 迁移 `answerer.*`、`notify.*`、`scheduler.core`<br>3. 将平台专属代码从 `service.py`、`actions.py`、`server.py` 彻底清出（`service.py` 瘦身至 1,500 行以内）<br>4. 删除旧单体 `workspaces.js` | `ConsoleClient`（`api.js`）对外方法保持兼容，全部既有端到端路由回归通过。 | 1. 禁用单个模块（如 `pinco`）后确认其余 5 个平台照常工作、禁用模块返回可控 503；<br>2. 热重载 `answerer.llm` 与 `scheduler.core` 验证新配置/新逻辑即时生效且不影响运行中跑批。 |
| **Phase 5：全量回归、压测与文档定稿** | 1. SQLite WAL 多 Worker 并发压测与高频热重载稳定性测试<br>2. 失联孤儿 Worker 清理压测<br>3. 同步更新 `docs/architecture.md` 与 `docs/web-console-api.md` | — | `make test`、`make lint`、全量前端与 API 契约测试全部通过。 |

---

### 10.2 待评审确认事项（Open Questions）

在进入 **Phase 1** 动手编码前，请确认以下 4 个设计细节是否符合预期：

1. **主控退出时的默认行为**：本方案拟定 `kedaibiao web` 收到 `SIGTERM` / `Ctrl-C` 退出时**默认保留运行中的 Worker 子进程继续跑**（重启后自动 `reattach` 接管），仅在显式传 `--stop-jobs-on-exit` 时才群发停止信号。是否认可该默认策略？
2. **文件监听（`FileWatcher`）默认开关**：拟定配置文件中 `watch = false`（生产稳定运行优先），开发态通过 `kedaibiao web --watch` 或控制台开关开启。是否需要改成检测到开发环境时默认开启？
3. **外部独立插件目录预留**：当前计划先收编仓库内置的 6 个平台与核心模块；是否需要在 Phase 1 同步预留外置热插拔目录（如 `plugins/`）或直接沿用现有 Python `entry_points` 机制即可？
4. **Phase 2 试点顺序**：计划优先迁移后台任务重、模式典型的 **`unipus` + `pigai`** 验证零中断与重连闭环，再在 Phase 3 攻克带 Playwright 实时画面的 `chaoxing` + `itest`。该推进顺序是否合适？
