# 课代表 · kedaibiao

> ⚠️ **仅供学习与技术研究，除此之外的一切用途都被明确禁止。**
> **严禁作弊、代考、代刷课、代写作业、刷分刷时长、操作他人账号或任何违法用途。**
> **违反者后果自负；使用前必须读完全文「免责声明」，不同意请立即删除本项目。**

> 多平台作业 / 课程一体化自动化框架 —— 把散落在各个教学平台上的待办、作业、考试、题库收进同一套调度里。

课代表负责「收作业」：统一登录态、统一任务模型、统一作答与提交链路、统一执行留痕。
平台差异全部关在适配器里，核心调度一行都不用改。

**当前状态：v0.1.0 —— 6 个真实平台适配器 + v3 模块化控制台 + 模块热插拔与独立 Worker 隔离架构（Phase 1–5）。** 核心层、题库层、热插拔模块层与 Worker 隔离层均零第三方依赖（纯 Python 3.11+ 标准库，离线单测覆盖 2345 项用例）；
U校园、东软智慧教育、超星学习通、iTEST、批改网、希沃品课 6 大平台均已模块化接入，支持多账号独立进度与后台并发、
免密短信与无卡顿滑块登录、U校园任务模式 1× 刷时长（含单课自动刷满目标时长与账号级一键统计/按序全清）及大模型主观题自动作答；
平台与核心能力模块支持代次隔离热重载与优雅排水，长耗时后台任务运行在独立脱离的 Worker 子进程中，热重载或重启控制台均不断线。
每个平台「实测到哪一步、哪些只有静态证据」写在
[docs/verification/](docs/verification/) 与 [docs/research/](docs/research/) 里 ——
README 只给结论，证据在文档里。

---

## ⚠️ 免责声明（使用前必读，违者后果自负）

### 一、定位：仅供学习，不附带任何「使用授权」

本项目是**自动化工程的学习样本**：它把多平台登录、任务模型、作答与提交链路抽象成一套
可测试的框架，供学习协议分析、工程分层与测试设计。**它不是学习工具之外的任何东西。**

`AGPL-3.0` 只授予你**著作权意义上的许可**，绝不等同于授权你绕过任何平台规则、学校纪律或
法律义务。**以本项目为工具实施违规行为时，许可证不构成任何抗辩理由。**

### 二、零容忍：以下行为一律禁止

- ❌ **任何作弊与学术不端**：代考、替考、代刷课、代写作业、自动答题交卷、刷分、刷时长、
  伪造学习 / 考勤记录、替他人完成课程任务；
- ❌ **任何商业性使用**：代做、代刷、代考、出售或出租本工具、打包进付费服务、对外提供
  「代刷 / 代考」服务；
- ❌ **任何越权与非法行为**：批量注册、撞库、密码爆破、薅羊毛、爬取或倒卖他人数据、
  操作**非本人**账号、绕过平台风控牟利；
- ❌ **任何违反法律法规、平台服务条款、学校规章或考试纪律的行为**。

**本项目不欢迎上述任何一类使用者。** 发现被用于这些用途时，作者会明确与其切割，
并保留配合平台、学校或司法机关提供相关信息的权利（在符合法律的前提下）。

### 三、严厉后果（如实说明，不是吓唬）

- **平台侧**：账号被限制、冻结或永久封禁；成绩作废、学分清零；已修课程记录被撤销；
  平台可依服务条款追究违约责任；
- **学校侧**：认定为学术不端可给予警告、记过、留校察看乃至**开除学籍**等处分，记入个人档案，
  影响保研、评优、毕业与就业；
- **法律侧**：非法获取计算机信息系统数据、破坏计算机信息系统、侵犯公民个人信息、
  帮助信息网络犯罪活动等，均可能承担行政或**刑事责任**；考试作弊情节严重的同样可能触犯刑法；
- **后果由使用者本人承担。** 作者既不承担、也无法为你兜底。

### 四、责任与担保

- 按**「现状」（AS IS）**提供，不提供任何明示或暗示的担保；
- **不保证**协议长期有效、不保证不被平台检测、不保证结果正确、不保证不封号；
- 作者**从未**提供「反检测」「免封号」「安全刷课」之类的承诺 —— 任何此类说法都不是本项目说的；
- 因使用本项目造成的**一切损失**（成绩、学分、学籍、账号、数据、法律后果等），
  作者不承担任何责任；
- 项目可能随时修改、停止维护或删除，不另行通知。

### 五、唯一被允许的用法

- 只在你**自己的账号、自己的设备**上，为了**学习**协议与工程实现而阅读、离线运行、写测试；
- 默认 `dry_run=True`；任何真实提交都必须由你**显式确认**，且你必须自行确认它不违反你所处的
  任何规定；
- 如果所在的课程、学校或平台禁止任何自动化操作 —— **本项目对你就是不可用的，请直接离开**。

### 六、同意条款

**使用本项目（包括但不限于克隆、运行、修改、分发、参考其代码）即视为你已完整阅读、
理解并同意上述全部内容；不同意请立即停止使用并删除全部副本。**
作者保留在不通知的情况下修改本声明的权利，以仓库最新版本为准。

---

## 1. 它解决什么问题

一个人手上往往同时有多个教学平台：东软系教学平台、超星/学习通、智慧树、U校园……
每个平台一套登录、一套待办列表、一套题型、一套提交接口。重复劳动有两个来源：

1. **来回切换**：作业散落在 N 个站点的 N 个角落里，靠人肉巡检，容易漏交；
2. **重复作答**：同一道题在不同平台、不同学期反复出现，明明答过一次却要再答一遍。

课代表的应对是**分层 + 沉淀**：

- 分层：`core`（与平台无关） / `platforms`（平台适配） / `tasks`（编排） / `bank`（题库）；
- 沉淀：每次作答的题目与答案进题库，被平台判分过的答案带「已验证」标记，可高置信复用。

---

### 平台能力对照表

六个平台都已接入，但**能做什么各不相同** —— 差异全部关在适配器里，核心调度不认识平台。
这张表回答的正是第一段那句「散落的待办」，具体到每个平台能自动化到哪一步。
下表是结论，逐条证据在 [docs/verification/](docs/verification/) 与
[docs/research/](docs/research/)；✅ = 真实账号实测过，⚠️ = 已实现但有附加条件，
⛔ = 平台侧没有这条能力或刻意不接，❌ = 实测证明这条路走不通（平台不认，不是没做）。

| 平台 | 登录方式 | 课程 / 作业 | 取题 | 提交作业 | 考试 / 交卷 | 刷课 · 时长 | 附加动作 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **U校园 AI 版** `unipus` | 门户 `uai.unipus.cn`（密码+极验自动求解 / 免密短信验证码 / 滑块轨迹登录；浏览器登录已卸载到后台线程） | ✅ 班级×教材 | ✅ | ✅ 客观题转发标准答案；无标准答案主观/简答题及开放式自评填空默认走大模型全量题干作答；纯学习/讨论组直接提交 | ✅ **列出门户考试**（本体在 iTEST） | ✅ 默认真实任务模式计时（`/unipusio/` 1× 实时计入本教材必修学习记录，支持自动刷满目标时长、账号级一键统计/按序全清、随时 stop 结算与回读核验；旧版房间池保留在高级选项） | 教材树（跨学期复用自动对齐门户本班必修完成度 + 实时时长卡片）/ 必修集 / 课程资源 / 作业聚合 / 成绩账本 |
| **东软** `neusoft` | App 接口登录（**免图形验证码**） | ✅ 32 门 / 9 学期 | ✅ | ✅ 任务组 | ⚠️ 交卷默认**只存草稿**，需 `KEDAIBIAO_NEUSOFT_ALLOW_SUBMIT=1` | ✅ 刷资源推进 `studyStatus`（视频/文档；图片跳过） | 考勤 / 签到 / 成绩 |
| **超星** `chaoxing` | 手机号+密码、免密短信验证码或浏览器会话；支持图片码自动识别与无卡顿滑块轨迹回放 | ✅ 6 门（纯 HTTP 多页考试列表） | ⛔ 未声明 | ⛔ 未声明 | ✅ 浏览器答题窗口（课程「考试」tab）+ 纯 HTTP 补查 `exam/test/look` 已完成成绩与提交时间 | ✅ 浏览器播放视频（上限 2×）/ 读文档，回读 `isPassed` 判定 | 字体混淆解码 + 视觉答题 + 结果页查分 + 独立 Worker UDS 实时画面/人工放行 |
| **iTEST** `itest` | SSO（密码+极验自动求解 / 免密短信验证码；浏览器登录已卸载到后台线程） | ✅ 1 门（待完成 + 历史已完成合并） | ✅ | ✅ 取卷 → AI 答题 → 填卷核验 → 交卷 | ✅ 支持进行中续考、`history=true` 多页历史记录与 `scoreText` 成绩/交卷时间/成绩报告链接读取；交卷需把确认串写成「交卷」 | — | 历史记录与成绩（`history`）/ 听力需音频转写，缺答案转人工 |
| **批改网** `pigai` | RSA 账号密码 | ✅（列表与详情直显成绩；未截止已交稿自动补查实时分） | ⛔ 无取题接口 | ⚠️ 走「评分循环」（含空 `eid` 拦截、重交强制触发新分析、批注去噪与按题干要求改写）；通用提交会明确拒绝 | — | —（提分循环：改写重交） | 历史作文 / 详情（总分+四维分项+总评）/ 作文号查询 / 取分 |
| **希沃品课** `pinco` | SSO + **整串浏览器 cookie**（业务接口必需） | ✅ 24 门 15 作业 | ✅ | ✅ 保存答案 → 回读校验 → 提交 | — | ✅ 材料翻页推进学习进度 | 签到 / 材料详情 |
| **问卷星** `wjx`（独立工具工作区 `#/wjx`） | 无需平台账号，粘贴问卷星链接即可（支持可选会话 Cookie） | —（按链接直读） | ✅ HTTP 优先、JS 动态页自动回退浏览器提取题目结构（单选/多选/量表/下拉/填空/简答/多项填空/矩阵/滑块/排序/分页） | ⚠️ 默认干跑填表不提交；显式确认才提交 | — | — | 个人隐私题（姓名/学号/手机等）、文件上传、手写签名、定位、低置信度题及智能验证自动交由用户通过表单或实时画面手动完成 |

**写操作的门槛与实测程度**（"能用"不等于"随便用"）：

| 平台 | 提交前的硬门槛 | 端到端实测 |
| --- | --- | --- |
| U校园 | 默认干跑；口语/角色扮演/上传组不接（占了会记 0 分） | 客观题/纯学习组/翻译/主观题/开放式自评填空均已跑通（`code=0`、回读 `finish=True`）；任务模式计时 1× 实时计入本教材必修学习记录（支持自动刷满目标时长、账号级一键统计/按序全清、多账号并发与结束后门户回读核验）；房间池仅账号级、不落学习记录 |
| 东软 | 交卷需显式 env；默认只存草稿 | 刷资源后回读 `studyStatus` 判定完成 |
| 超星 | 作答在平台自己的答题窗口里，逐题回读，默认干跑 | 6 门课只读 + 答题窗口按课程操作 |
| iTEST | 交卷要人工确认串；进考场即计时、不可逆 | 一键自动化（取卷 → 答题 → 核验 → 补答）UI 实测；进行中考试继续作答与考场弹窗已修复 |
| 批改网 | 不是"提交"而是评分循环；每轮先取分再决定要不要重交，空 `eid` 前置拦截，覆盖提交后强制触发新分析 | 取分实测（早前超时稿回读 72.5 分）；重交强制重评、批注优先级去噪与题干要求改写链路已接入并有离线单测覆盖，端到端多轮实测待真实场次验证 |
| 希沃品课 | 计划复核 + 置信度门槛 + **保存后回读校验**；图片选项题必须人工 | 真提交实测 **22/26**（7 题，1 道卡诺图错） |

> 三句话记住差异：**U校园**真提交必修组可推进门户任务点、任务模式计时可 1× 实时计入本教材必修时长（跨学期复用教材自动对齐门户本班口径）；**超星**的作答只能在平台自己的答题窗口里；
> **批改网**压根没有"提交作业"这个动作，只有"交稿 → 等批改 → 改写重交"。

## 2. 架构

```
                    ┌─────────────────────────────────────────────────────┐
                    │  CLI (__main__)  /  Web API (api/)  /  v3 动态前端   │  控制面
                    └───────────┬───────────────────────────┬─────────────┘
                                │                           │
             ┌──────────────────▼───────────────┐  ┌────────▼─────────────────────┐
             │  core/modules.py  ModuleManager  │  │  workers/  JobSupervisor     │
             │  13 个内置模块 · 代次隔离热重载   │  │  独立子进程 Worker (detached) │
             │  原子回滚 · 优雅排水 · 文件监听   │  │  UDS 实时控制 · SQLite WAL   │
             └──────────────────┬───────────────┘  └────────┬─────────────────────┘
                                │                           │
                    ┌───────────▼───────────────────────────▼─────────────┐
                    │  runtime.py   运行时装配                             │
                    │  配置·凭据·题库·传输·通知·调度 → 流水线               │
                    └───────────────────────────┬─────────────────────────┘
                                                │
                    ┌───────────────────────────▼─────────────────────────┐
                    │  tasks/pipeline.py   任务流水线                      │
                    │  登录 → 拉课 → 拉作业 → 作答 → 提交 → 回填           │
                    └───┬───────────────────┬───────────────────┬─────────┘
                        │                   │                   │
        ┌───────────────▼──┐      ┌─────────▼──────┐      ┌─────▼──────────┐
        │ tasks/answerer   │      │ core/scheduler │      │ bank/store     │
        │ 题库 / 大模型 /  │      │ 并发·限速·重试  │      │ 题库 + 留痕     │
        │ 规则链式降级     │      └─────────┬──────┘      └────────────────┘
        └──────────────────┘                │
                    ┌───────────────────────▼─────────────────────────────┐
                    │  platforms/<平台>/  PlatformAdapter + module/actions/jobs │
                    │  unipus · neusoft · chaoxing · itest · pigai · pinco │
                    └───────────────────────┬─────────────────────────────┘
                                            │
                    ┌───────────────────────▼─────────────────────────────┐
                    │  两种传输方式，按平台二选一                            │
                    │  browser/session.py  Playwright 会话池               │
                    │  net/http.py         协议型 HTTP 客户端              │
                    └─────────────────────────────────────────────────────┘
```

### 分层规则（硬约束）

| 层 | 目录 | 可以依赖 | 禁止 |
| --- | --- | --- | --- |
| 核心 | `core/`（含 `modules.py`） | 仅标准库 | 依赖 `platforms` / `browser` / `api` |
| 配置 / 凭据 / DB | `config/`、`security/`、`db.py` | `core` | 依赖平台或流水线 |
| 传输 | `net/`、`browser/` | 仅标准库 | 依赖 `platforms` / `tasks` |
| 题库 | `bank/` | `core`、`db` | 依赖 `platforms` |
| 适配 | `platforms/`（含 `module.py`/`actions.py`/`jobs.py`） | `core`、`net`、`browser` | 依赖 `tasks`（不能反向调用流水线） |
| 编排 | `tasks/` | 以上全部 | — |
| 任务隔离 | `workers/` | `core`、`config`、`db`、`security`、按入口动态导入任务函数 | 与 HTTP 控制面强耦合 |
| 装配 / 控制面 | `runtime.py`、`api/`、`__main__` | 全部 | — |

违反这条规则意味着平台私有概念泄漏进了核心，新增平台的成本会立刻反弹。

详情见 [docs/architecture.md](docs/architecture.md) 与 [docs/hotplug-architecture.md](docs/hotplug-architecture.md)。

---

## 3. 快速开始

核心层零第三方依赖，克隆下来就能跑测试：

```bash
git clone <repo> && cd 刷题刷课

make test          # 全量单测，纯标准库即可跑
make doctor        # 环境自检（Python 版本、可选依赖、存储可写、凭据状态）
make platforms     # 列出已注册的平台适配器
```

不装 make 就直接：

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -t .
PYTHONPATH=src python3 -m kedaibiao doctor
```

### 命令一览（CLI）

| 子命令 | 作用 |
| --- | --- |
| `platforms` | 列出已注册的平台适配器 |
| `doctor` | 环境自检（Python、可选依赖、存储可写、凭据状态） |
| `config` | 打印生效配置（已脱敏） |
| `run <平台> [--live]` | 跑一次任务流水线；默认干跑，`--live` 才真提交 |
| `schedule [--once] [--dry-run]` | 定时跑批：按 `[[schedule.jobs]]` 执行；默认干跑 |
| `web [--watch] [--stop-jobs-on-exit]` | 起 Web 控制台（默认 `127.0.0.1:8765`）；`--watch` 开启热监听自动重载，默认退出时保留后台 Worker 继续运行 |
| `modules {list,reload,enable,disable} [id]` | 查看或热插拔管理 13 个内置模块（支持本地查看或 `--url` 连接运行中的控制台） |
| `capture <平台>` | 从浏览器用户目录抓取登录态 cookie（浏览器会话型平台） |
| `actions <平台>` | 列出该平台的只读动作 |
| `action <平台> <动作> k=v…` | 执行一个平台动作；写操作默认干跑，`confirm=true` 才真发 |
| `bank-stats` / `bank-export` / `bank-import` | 题库统计 / 导出 JSONL / 从 JSONL 导入 |

### 跑一次任务

平台账号**只在控制台「账号」页绑定** —— `.env` 不再保存任何平台凭据。

```bash
# 1. 起控制台，登录后左侧「账号」→ 添加平台账号（会真登录一次，只存会话）
PYTHONPATH=src python3 -m kedaibiao web

# 2. 干跑 —— 只规划、不产生任何写操作，看清楚它打算交什么
PYTHONPATH=src python3 -m kedaibiao run <平台名>

# 3. 确认无误后，才真正提交
PYTHONPATH=src python3 -m kedaibiao run <平台名> --live
```

命令行也用同一份账号（没有登录态，取该平台绑定过的号）。没绑定就直接报错，
**不会回退去读 `.env`**。

常用限定参数：`--limit 3`（本次最多 3 个作业）、`--kinds homework,exam`（只处理指定类型）。

跑完可以用 `PYTHONPATH=src python3 -m kedaibiao bank-stats` 看题库命中率与执行记录。

### 定时跑批

不用系统 cron 也能定时：在 `config/local.toml` 里写任务，`kedaibiao web` 启动时
自动拉起后台线程（退出时自动停），也可以单独常驻：

```toml
# config/local.toml（不入库）
[schedule]
enabled = true          # web 启动时是否自动起线程
tick = 30.0             # 每 30 秒检查一次到期任务

[[schedule.jobs]]
name = "unipus-daily"
platform = "unipus"
every = "24h"           # s / m / h / d；纯数字按秒
live = false            # 默认干跑，改成 true 才会真提交
limit = 0               # 0 = 不限
kinds = ""              # 空 = 全部；或 course,homework,exam,practice
```

```bash
kedaibiao schedule                 # 常驻循环（Ctrl-C 退出）
kedaibiao schedule --once          # 只跑到期的任务一次
kedaibiao schedule --once --dry-run  # 即使任务写了 live=true 也强制干跑
```

**安全默认**：整个功能默认关闭；每个任务默认 `live=false`；任务串行执行、
单任务失败不影响下一轮。到期判定与配置校验见
[`tasks/schedule.py`](src/kedaibiao/tasks/schedule.py)。

控制台「概览」页右侧有「定时跑批」面板（`GET /api/schedule`）：每个任务的
平台、间隔、是否真跑、上次运行时间与最近一次错误都能看到；配置写错时面板
显示错误原文，而不是静默显示「没有任务」。

### Web 控制台（v3 模块化零构建控制台，入口 `/` 与 `/v3`）

```bash
PYTHONPATH=src python3 -m kedaibiao web              # 默认绑 127.0.0.1:8765
PYTHONPATH=src python3 -m kedaibiao web --watch      # 开发态：开启源码/前端热监听自动重载
#  http://127.0.0.1:8765/          ← v3：模块化工作台（默认，历史 v1/v2 已下线清理）
#  http://127.0.0.1:8765/v3        ← v3 别名
```

默认只绑 IPv4 回环（`127.0.0.1`）。要绑定非回环地址（例如 Tailscale 网内）用
`--host <地址> --allow-host <主机名>`，启动时会打印警告 —— 能访问到该地址的设备
都能操作控制台（含作业提交等写操作）。前端静态资源位于 `src/kedaibiao/api/static/v3/`，
严格 CSP 无内联脚本/样式，6 大平台专属工作区按 `ui_version` 动态按需加载（`workspaces/*.js`）。

> 📷 控制台本地截图（含真实平台数据，仅本机保留、不入库）：`docs/screenshots/ui-overview-pigai.png`、`docs/screenshots/ui-assignments.png`

v3 核心布局、热插拔与并发特性：

- **导航分区**：左侧上半为五大核心入口（**工作台** · **多账号** · **任务与记录** · **题库** · **设置**），下半为「快速进入平台」列表；「设置」页内含 **平台账号 · 大模型 (LLM) · 模块管理 · 系统与定时任务 · 用户管理（仅超管）**；
- **模块热插拔与零中断 Worker 隔离（Phase 1–5 已落地）**：
  - 6 个平台模块（`unipus` / `chaoxing` / `pigai` / `itest` / `neusoft` / `pinco`）与 7 个核心能力模块（`answerer.{bank,llm,rule}`、`notify.{console,webhook,email}`、`scheduler.core`）统一由 `ModuleManager` 管理，支持在「设置 → 模块管理」、CLI（`kedaibiao modules {list,reload,enable,disable}`）或 `--watch` 文件监听下**代次隔离原子热重载**（语法或契约校验失败自动回滚保留旧代次，禁用有在途任务的模块先进入 `draining` 排水至归零）；
  - 长耗时后台任务（刷课、刷时长、批量提交、批改网评分循环、超星学习/考试、iTEST 自动考试等）默认在 `subprocess` 隔离模式下以 `start_new_session=True` 独立 Worker 子进程运行，通过 SQLite WAL 持久化状态/日志、per-job UDS 处理实时控制（停止、超星实时画面/滑块/鼠标/人工放行）；**热重载、禁用排水甚至重启 `kedaibiao web` 均不中断已运行的后台任务**，重启后自动 `reattach()` 接管存活 Worker（仅修改 `api/server.py`、`api/service.py` 等共享控制面骨架时需重启主控；如需退出时停止后台任务，加 `--stop-jobs-on-exit`）；
  - 热插拔配置可在 `config/local.toml` 的 `[hotplug]` 节或 `KEDAIBIAO_HOTPLUG_*` 环境变量覆盖（详见 [docs/hotplug-architecture.md](docs/hotplug-architecture.md) 与 [docs/web-console-api.md](docs/web-console-api.md#L952)）；
- **多账号管理、独立进度与多账号并发**：
  - 同平台支持绑定多个账号并在平台页顶栏一键快捷切换，**切换账号不会停止任何后台运行中的任务**；
  - 每个账号支持独立同步并持久化进度快照（课程数、完成度、待办数、学习时长与逐课进度，`POST /api/accounts/<id>/progress`）；
  - 后台任务互斥锁按 `(平台, 账号)` 隔离（支持最多 16 路并发），不同账号可同时挂时长/刷课/批量提交；底部全局任务条与日志抽屉提供多任务并行切换与实时进度条；
  - 运行中账号禁止误删（409 拦截），删除当前活跃号自动晋升同平台下一个号为活跃；
- **智能登录向导（密码 / 免密短信验证码 / 无卡顿滑块）**：按平台自动展示推荐登录方式，支持免密短信验证码与低开销 JPEG 实时画面 + 裁剪坐标映射 + 有序轨迹回放过滑块；
- **U校园一体化工作区抽屉**：
  - 顶部常驻「当前已累计学习时长」卡片（近实时学习记录 + 考核目标时长 + 距目标剩余分钟）；
  - 教材树自动按门户 `unitTaskSituation.finishProgress` 核对跨学期复用教材的本班真实必修完成度，区分并标注「历史已做 · 本班未计」；
  - 「刷学习时长」默认走**真实任务模式（`/unipusio/`）**，支持**「自动刷到目标为止」**（60 分钟/轮自动回读门户与续签 JWT、达标即停、连续无增长熔断），实时流式回报进度与日志，随时可停止（先发 `stop` 结算已挂时长）；
  - **账号级「一键统计 / 一键全清」**：按班级去重秒级汇总当前账号全部活跃教材的任务点缺口、目标时长缺口与同账号门户待办考试（非同账号 iTEST 不误提示），支持单队列按序自动清完所有选中教材（先任务点后逐本刷满时长，同账号防限流与时长摊薄，多账号可独立并发）；
  - 「刷未完成任务点」与「一键全部提交」主表单直接展示「主观题用大模型作答（显示当前模型名）」，已配置大模型时默认自动勾选；开放式自评填空同步支持自定义作答或占位提交；
- **全局交互**：统一的 loading / empty / gate / error 四态；`⌘K` 命令面板；深浅色切换；各平台专属重交互工作区（超星、iTEST、批改网、希沃品课、东软、U校园）封装为独立动态 ES 模块在右侧滑出抽屉内运行，关闭自动清理轮询。「课程」「作业」「考勤」页会真的登录并读取平台只读数据，cookie 落盘后同会话先探 `is_logged_in()`，有效即跳过重登。

#### 热插拔配置与 CLI

```toml
# config/local.toml（不入库；也支持 KEDAIBIAO_HOTPLUG_* 环境变量覆盖）
[hotplug]
watch = false                  # 是否自动监听源码与前端工作区变更并热重载（开发态建议 true）
watch_interval = 1.0           # 文件扫描间隔（秒）
watch_debounce = 0.4           # 保存防抖窗口（秒）
worker_mode = "subprocess"     # subprocess（独立子进程，默认）| in_process（单测/轻量兼容）
detach_jobs_on_exit = true     # 主控退出时默认保留运行中 Worker 继续工作
disabled_modules = []          # 启动时默认禁用的模块 ID 列表
```

```bash
PYTHONPATH=src python3 -m kedaibiao modules list                         # 查看 13 个内置模块状态
PYTHONPATH=src python3 -m kedaibiao modules reload unipus \
    --url http://127.0.0.1:8765 --username admin --password <密码>        # 远程原子热重载单模块
```

改完前后端想确认没写坏交互，跑自带的测试（都不碰真实平台账号）：

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -t .  # 标准库零依赖离线单测
python3 scripts/api_matrix_check.py                        # 后端路由/模块/安全/并发自检（自起临时服务）
```

最近一次全面测试（离线 + 六平台实时只读 + 提交干跑/闸门）见
[docs/testing-report-2026-10-23.md](docs/testing-report-2026-10-23.md)；
2026-10-21 的控制台专项报告见
[docs/testing-report-2026-10-21.md](docs/testing-report-2026-10-21.md)。

### 课程页 / 作业页「先数一遍，再逐门读」

两个列表页都是两段式：先把「有多少条」读出来，再逐个补详情，界面上实时显示进度：

- **课程页**：第一步只调课程接口，立刻列出全部课程；第二步逐门统计作业数并本页缓存，可随时停止，单门失败不影响其余课程；
- **作业页**：先拉课程总数（`courses_only=1`，`meta.phase = "courses_only"`），再逐门读取并实时刷新表格；平台支持一次性全量清单时（东软）最后自动对账补回归属不一致的任务；指定单门课程或旧后端不支持时自动走一次性返回。

### 平台只读动作（CLI）

各平台除框架契约之外的只读能力（批改网的待办作业 / 历史作文 / 作文详情 /
作业号查询等）走同一套通用机制，CLI 与控制台**共用**：

```bash
PYTHONPATH=src python3 -m kedaibiao actions pigai              # 看该平台有哪些动作
PYTHONPATH=src python3 -m kedaibiao action pigai pending       # 待办作业
PYTHONPATH=src python3 -m kedaibiao action pigai essay rid=200000001 eid=1000002
```

> 这套机制的设计目标是**接入新平台不用改前端**：适配器能力 → 统一「展示信封」
> （`table` / `detail` / `message`），前端只按 `kind` 渲染。
> 接口见 [docs/web-console-api.md](docs/web-console-api.md#L596)。

### 需要浏览器会话的平台（如 希沃品课）

有的平台业务接口要求**浏览器会话 cookie**（csrf 与浏览器上下文绑定，纯 HTTP
造不出来）。这类平台用 `capture` 从你自己的浏览器登录态里抓：

```bash
# 1) 用 Chrome 打开该平台并登录一次（过掉验证码/扫码）
# 2) 完全退出 Chrome
# 3) 用它的用户目录抓取（headless，不需要显示器）
PYTHONPATH=src python3 -m kedaibiao capture pinco --profile ~/.config/google-chrome

# 也可以手贴（浏览器 DevTools → Network → 任一 api 请求 → Cookie 头）
PYTHONPATH=src python3 -m kedaibiao capture pinco --cookie "csrfToken=…; x-token=…"
```

**抓完会真打一次只读接口验证** —— 因为未登录的登录页也会下发匿名 `csrfToken`，
只看「有没有这个 cookie」会把匿名会话当成登录成功。验证不过会删掉并报错。

> 抓取不接触密码、不碰验证码：用的是你已经登录过的浏览器用户目录。

#### 品课（pinco）已接入的只读动作

```bash
PYTHONPATH=src python3 -m kedaibiao actions pinco                  # 看动作清单
PYTHONPATH=src python3 -m kedaibiao action pinco connection        # 连接自检
PYTHONPATH=src python3 -m kedaibiao action pinco learning          # 学习任务/材料进度
PYTHONPATH=src python3 -m kedaibiao action pinco material course=… material_id=…
PYTHONPATH=src python3 -m kedaibiao action pinco answers assignment_id=…
```

四个动作都**只读**：`learning`（材料 + 进度）、`material`（材料详情/下载地址）、
`answers`（作业题目与作答槽）、`connection`（会话/健康检查/课程数）。

另有两个写操作（控制台「工具」页会显示「写操作」徽标）：

- `progress`（推进学习进度）：默认干跑，参数 `confirm=true` 才真的翻页；
  `material_id` 留空时处理整课未达标的材料（一次最多 `max_materials` 份，
  可重复执行续推）。批量推进仍用下面的脚本。
- `signin`（课堂签到）：把老师发的签到链接/签到码提交给考勤接口；默认干跑，
  `confirm=true` 才真发。见下面的「课堂签到」。

#### 品课「课堂签到」

老师发起课堂签到后，学生端入口是一条 H5 链接
`https://pinco.seewo.com/student/signin?attendanceCode=<码>`。学生端页面只做一件事：
把这个码当 `attendanceKey` 发给 `PostV1TeachingAttendanceAttend`。字段名与失败码
（7207 码无效 / 7208 已结束 / 10419 不匹配）已实测；**成功路径尚未用有效签到码
实测**（老师端二维码约 10 秒一换，只能接当次链接）。

```bash
# 干跑：只解析签到码，不发请求
PYTHONPATH=src python3 scripts/pinco_signin.py --code 'https://pinco.seewo.com/student/signin?attendanceCode=…'

# 真的签到（链接/码必须当次有效）
PYTHONPATH=src python3 scripts/pinco_signin.py --code '<签到链接或码>' --live
```

> ⚠️ 这是**写操作**（会记一次考勤签到），默认 dry-run。证据与未验证边界见
> [docs/verification/pinco-signin.md](docs/verification/pinco-signin.md)。
> 控制台动作：`action pinco signin code=… [confirm=true]`。

#### 品课「刷课」（按页推进学习进度）

机制已实测确认：**材料进度 = 看过的最大页 / 总页数**。把材料当课件打开
（`coursewareId` 就是材料号），逐页上报 `maxPageIndex` 即可推进；PPT 与 PDF
都适用。

```bash
# 默认 dry-run：只列材料与进度，不打开课件、不发任何写请求
PYTHONPATH=src python3 scripts/pinco_progress.py --course <courseId>
PYTHONPATH=src python3 scripts/pinco_progress.py --course <courseId> --material <materialId>

# 真推进必须显式 --live；--all 处理整门课；带页数/时长上限与「进度不动就停」
PYTHONPATH=src python3 scripts/pinco_progress.py --course <courseId> --material <materialId> --live
PYTHONPATH=src python3 scripts/pinco_progress.py --course <courseId> --all --live
```

> ⚠️ 这是**写操作**（会改平台上的学习进度），默认 dry-run。真实会话实测：单份
> 10 页 PPT 从 50% → 100%，整门课 15 份材料（9~387 页）全部推到 100%。证据、
> 阴性结果（学习时长上报不涨进度）与复现见
> [docs/verification/pinco-progress.md](docs/verification/pinco-progress.md)。

#### 东软智慧教育（neusoft）已接入的动作

```bash
PYTHONPATH=src python3 -m kedaibiao actions neusoft          # 动作清单
PYTHONPATH=src python3 -m kedaibiao action neusoft courses   # 课程（按学期聚合）
PYTHONPATH=src python3 -m kedaibiao action neusoft resources course=<课程号>
PYTHONPATH=src python3 -m kedaibiao action neusoft study course=<课程号> limit=1
PYTHONPATH=src python3 -m kedaibiao action neusoft attendance
PYTHONPATH=src python3 -m kedaibiao action neusoft sign attendance_id=<场次号>
```

- **登录**：走 App 接口（`/system/auth/app/login`），**平台侧没有图形验证码**，
  因此不涉及任何验证码对抗；租户从 `/system/tenant/app/option` 的「外网」条目解析。
- **刷课**：`startStudy` → 三段进度上报（`watchProgress=99999`）→ **回读**
  `getRecordInfo`，只有 `studyStatus == 2` 才算完成。接口 `code=0` 不算数。
- **作业**：学习任务是**跨课程的学期列表**（`study-task/page` 要 `termId`，
  传课程上下文会 403），`ctlId` 就是作答要的 `testId`。
- **交卷**：默认**只存草稿不交卷**（写路径只有 APK 静态证据），要交卷需设
  `KEDAIBIAO_NEUSOFT_ALLOW_SUBMIT=1`。
- **签到**：已签 / 已结束 / 需定位却无坐标，三条守卫挡在请求之前。
- 协议事实与实测记录见 [docs/research/neusoft.md](docs/research/neusoft.md)。

#### U校园（unipus）已接入的动作

```bash
PYTHONPATH=src python3 -m kedaibiao actions unipus        # 动作清单
PYTHONPATH=src python3 -m kedaibiao action unipus courses  # 班级×教材（带真实进度）
PYTHONPATH=src python3 -m kedaibiao action unipus assignments course=<课程号>
# 题目 + 服务端标准答案（U校园的作答就是转发服务端答案，先看清楚要交什么）
PYTHONPATH=src python3 -m kedaibiao action unipus answers \
    assignment_id='course-v2:…/<groupId>'
```

- **登录**：纯 HTTP 三步；被风控要求验证码（`1506`）时自动退回浏览器求解
  （与 iTEST 共用极验链路）。`jwt` cookie 还在时可以直接复原门户会话。
- **提交**：`capabilities.submit` 已打开，但**默认干跑**——只读内容与标准答案、
  构造并校验载荷（子题数对齐、`thirdPartyJudges` 等长），不发写请求。控制台
  「提交」点确认后才会真发；CLI 用 `kedaibiao run unipus --live`。
- **学习时长**：`action unipus duration seconds=600` 默认只出计划，`confirm=true`
  才建立 engine.io 会话；`kick=true` 才会发记账报文（形状未实测，默认关）。
- 证据边界（哪些实测、哪些没有）见
  [docs/verification/unipus-readonly.md](docs/verification/unipus-readonly.md)、
  [unipus-submit.md](docs/verification/unipus-submit.md)、
  [unipus-duration.md](docs/verification/unipus-duration.md)、
  [unipus-speech.md](docs/verification/unipus-speech.md)。

#### 作业页按教材分组（含完成进度）

作业页不再是一张 2908 行的平表：**先按教材分组**，每本书一行，显示
「书名 · 任务数 · 完成 18/18 + 进度条」，点书名才展开该书的单元与任务；
个人教材这类没有班级进度的独立项单独成行。门户的 `finishPointNum/totalPointNum`
就是这里的「完成进度」。

#### U校园「刷课 / 刷时长」（控制台「课程与刷课」页）

进入 U校园「课程与刷课」→ 点选一门课的「教材树 / 刷课」或「刷时长」→ 右侧滑出抽屉展示**当前已累计学习时长卡片 + 单元与任务树 + 门户真实必修完成度**：

- **刷时长（默认真实任务模式）**：默认走任务模式 WebSocket（`/unipusio/` 的 `/userActivities`，自动筛选真实学习类必修组与 `micro`，分段 `start`→等→`stop`，1× 实时计入本教材必修学习记录），运行中实时输出进度条与分段日志，随时点「停止」会先发 `stop` 结算已挂秒数，结束后自动回读门户核验实增秒数；旧版房间池（`/unipusiopoint/`）收在「高级：计时通道」中。CLI 动作：`action unipus study course=<课程号> seconds=60 confirm=true`，详见下文「U校园刷时长」与 §22；
- **跨学期复用教材进度对齐**：若同一本教材曾在往期学期做过，U校园内容引擎 `progress/v2` 会显示历史完成，但本班门户 `unitTaskSituation.finishProgress` 仍按本班提交计 0%；教材树已自动以门户进度为真源对齐，标出「历史已做 · 本班未计」并在刷课时按本班未完成口径处理；
- **提交未完成**：只提交本班未完成的任务组（已做过的不重交 —— 平台留存首条记录，实测重交不改分）；组间默认停 20 秒、单轮默认最多 60 组，**运行中可随时点「停止任务」**；遇限流或连续无权限自动停手；
- **只处理必修**：按班级策略里的必修任务（门户进度就是按它算的），默认勾选。
- **⚠️ 门户任务点只认「真提交」**：`finished` / `first_pass` 不等于门户计数 —— 推进门户任务点的实测做法是**逐组真提交必修组**（每交一组 +1，账本 1~3 分钟可见；非必修组不算），见 [docs/verification/unipus-brush.md](docs/verification/unipus-brush.md) §21。
- **翻译 / 写作 / 简答主观题（自动按真实 plan 判定 + 默认大模型作答）**：
  - 提交前读取真实 `native_plan`：服务端自带标准答案的翻译题（如 `Exercise 3`）与 0 计分点纯学习讨论组（如 `Before you read`）直接提交，不再误拦；
  - 真正缺少标准答案的主观/简答题使用完整未截断题干（`full_stem`）调用大模型生成答案，多小题自动按行对齐各子题槽位；
  - 已在设置页配置大模型时，「刷未完成任务点」「一键全部提交」与单题原生提交均**默认自动启用大模型作答**（抽屉主表单显性展示当前模型名，可随时取消或改用占位文本；生成内容写入日志便于复查）。
- **成绩构成**：门户把课程成绩分成「必修学习时长 50% + 教程学习成绩（任务点）50%」，「完成进度」动作与教材树时长卡片会将其一并呈现（任务点只认真提交，见 §21）。

> ✅ 刷时长**已打通并成为控制台默认模式（2026-12）**：任务模式
> `wss://ucontent.unipus.cn/unipusio/` → `/userActivities` 的 `start`/`stop`
> （载荷带 `timer`，服务端 ack `code:0`），以 **1× 实时**记入本教材必修学习记录
> `/api/tla/learningDetail/studyRecord/*`；支持多账号独立并发挂时长。
> 房间池（`/unipusiopoint/`）仅记**账号级**、不落学习记录。
> 协议原文与实测见 [docs/verification/unipus-brush.md](docs/verification/unipus-brush.md) §22。

#### U校园「一键全部提交」（控制台）

平台工作区顶部「一键全部提交」按钮 → 面板里设置「最多处理数 / 组间间隔 / 自动跳过已完成 / 主观题用大模型作答」：

1. **先干跑**：只读内容与标准答案，列出「可提交 / 跳过 / 被拦（子题数不一致等）」及缺少标准答案的主观题提示；「跳过」只认**逐项得分全 1**（平台 `score_pct` 不是正确率，实测十项对五项也回 1）；
2. 看完清单再点 **确认全部真交**：逐组提交（无标准答案主观题自动调用大模型补答，不会静默交空卷）并回读 `progress/v2`，日志实时滚动；
   任务按 `(平台, 账号)` 隔离在后台运行，**切页或切换其他账号均不中断，不同账号可并发执行**。

对应接口 `POST /api/platforms/unipus/batch-submit`（见
[docs/web-console-api.md](docs/web-console-api.md)），默认 `confirm=false`。

> ⚠️ 提交 / 时长 / 语音评测都属**写操作**，一律默认干跑；语音评测的报文形状
> 大部分未实测，只有模块与闸门，没有控制台入口。

#### 超星 / 学习通（只读 + 浏览器自动化）

超星的登录要扫码/验证码，框架**不代过**。这里有三条入口，按「安全性」排序：

1. **只读**（控制台 / 脚本，HTTP）：课程、作业、考试、截止时间。适配器的
   `fetch_questions` / `submit` / `course_playback` 三个能力全是 `False`，
   流水线对应阶段直接跳过，不是「跑起来才拒绝」；
2. **浏览器自动化 · 刷课**：任务点树 → 逐个播放视频（2 倍速、静音）、读文档，
   进度由播放器**自己上报**，完成判定回读 `isPassed` 与章节树；
3. **浏览器自动化 · 刷题**：章节测验 / 作业 / 考试题面 → 字体混淆解码
   （`font-cxsecret`，字形比对，已实测 34 个伪字全中）→ LLM / 题库 / 规则作答
   → 逐题填卷 → 逐题回读核验 → **默认干跑，显式确认才交卷**。

原理、真实 DOM 与实测记录见
[docs/research/chaoxing-web.md](docs/research/chaoxing-web.md)。

**已接入主控制台**：顶栏平台切换里就有「超星学习通」，账号用**手机号 + 密码**
在「账号」页绑定一次（自动过登录页，会话落盘复用）：

- **课程**：6 门课，只读；
- **作业页 · 刷课**：按任务点播放视频 / 阅读文档，默认干跑先看计划，
  勾选确认后才真播；完成判定回读平台记录；
- **作业页 · 就地作答**：每一行都有「做考试 / 做测验」按钮，**不跳工具页** ——
  点开就在本页展开面板：考试信息（开始/截止时间、考试时长、**剩余提交次数**）、
  逐题题目信息（题号/题型/答案/置信度/来源/题目）、实时日志、交卷后的分数横幅。
  填课程号加载时还会自动补齐列表里的「开始」「剩余次数」两列
  （章节测验读 `#limitWorkSubmitTimes`/`#addTimes`；考试读须知页）；
  **可重复作答的场次**会显示「可重考」并给「重考」按钮（一行里挂着
  `重考` 的 `goTest` 就是入口），已完成也能再进；
- **工具页**：同样的能力也以平台动作形式提供（脚本/自动化用）。

> 📷 控制台里的学习通 —— 本地截图：`docs/screenshots/chaoxing/console-tab.png`

> 📷 作业页里就地作答（题目信息 + 日志）—— 本地截图：`docs/screenshots/chaoxing/console-chaoxing-done.png`

##### 自动化台（本地网页，推荐）

```bash
# 1) 用账号密码登录一次，会话落到 data/sessions/chaoxing.storage_state.json
python3 scripts/chaoxing_auto.py login --user 手机号

# 2) 起自动化台（只绑 127.0.0.1）
python3 scripts/chaoxing_studio.py
#   → http://127.0.0.1:8900/
```

页面左边选课程，右边四个页签：

- **任务点 / 刷课**：列出视频/文档任务点与完成状态，点「开始刷课」；可限制
  最多任务点数、倍速（上限 2x）、文档停留秒数。视频逐个播完，日志实时滚动；
- **章节测验**：「干跑填卷」只填卷并逐题回读核验、不提交；「填卷并交卷」才真交；
- **作业 / 考试**：列出考试/作业（待做/已完成/已过期/只允许手机 APP），
  网页端可做的可直接干跑或交卷；**交卷后显示平台回显的分数**
  （本次成绩/最终成绩），平台不公布时如实说明；
- **运行日志**：勾选顶栏「前台显示」，会显示浏览器当前画面（视频播放、答题页
  都能看到）和实时日志。

> 📷 学习通自动化台 —— 本地截图：`docs/screenshots/chaoxing/studio.png`

> 📷 考试列表与交卷 —— 本地截图：`docs/screenshots/chaoxing/studio-exam.png`

**滑块验证**：考试入口的风控滑块（`captcha.chaoxing.com`）默认**自动求解**
（拼图轮廓比对求缺口 → 逐帧拖拽）。作答面板里可以切换成**人工过滑块**：

- 自动（默认）：先自动解，解不开再交人工；
- 人工：遇到滑块就暂停，等你在可见窗口拖完点「继续」；
- 也可以用环境变量设默认值：`KEDAIBIAO_CHAXING_CAPTCHA=human`。

连续两次自动解不过会自动停下（避免把账号打进更严的风控）。

**人工认证**：只有视频/考试**真的**要求人脸时（隐藏域开关为 1 才算；考试须知模板里
的隐藏人脸 DOM 不算），任务会暂停，页面弹出「我已完成认证，继续」。

headless 服务器上完成不了，需要在有显示/摄像头的本机用 `--show` 跑：

```bash
python3 scripts/chaoxing_studio.py --show
```

在窗口里拖完滑块 / 完成人脸，再点「继续」。

##### 题面走 OCR（默认）

学习通题面有字体混淆 + 公式图片，所以章节测验/考试的题面**默认截图后交给视觉模型**
（每题截一张图，选项字母仍按 DOM 点选），截图失败才退回字体解码。关闭用
`KEDAIBIAO_CHAXING_OCR=0`。

##### 公式截图题

题面里的公式是图片，纯文本模型答不了。刷题链路会把题干/选项图片交给
`VisionAnswerer`（OpenAI 多模态格式，需要可读图的模型；可用
`KEDAIBIAO_LLM_VISION_MODEL` 单独指定，UA 用 `KEDAIBIAO_LLM_USER_AGENT`）。
模型不可用时降级规则答题器，报告里如实标低置信度。

> 📷 学习通只读看板 —— 本地截图：`docs/screenshots/chaoxing/overview.png`

### 可选依赖

```bash
make install-browser   # playwright + chromium，浏览器型平台需要
```

> 控制台**不用 FastAPI**：本机装不上（没有 pip，`python3 -m venv` 缺 ensurepip），
> 所以用标准库 `http.server`。逻辑全在 `api/service.py`，与 HTTP 框架无关 ——
> 将来要换 FastAPI 只换外壳。

---

## 4. 安全默认（重要）

这套框架的默认值是**保守**的，因为它的写操作不可撤销：

| 开关 | 默认 | 含义 |
| --- | --- | --- |
| `dry_run` | `true` | 只规划不提交；跑批会打印「打算交什么」 |
| `min_confidence` | `0.75` | 任一题置信度低于阈值就整份不提交 |
| `skip_finished` | `true` | 平台已完成 / 本地已成功过的作业直接跳过 |
| `headless` | `true` | 无头运行；撞验证码时截图并放弃，不硬闯 |
| `max_concurrency` | `3` | 全局并发上限，避免把对方站点打崩 |

要真提交必须**显式**关掉干跑：`kedaibiao run <平台> --live`（或 `KEDAIBIAO_DRY_RUN=0`）。

`Credentials.__repr__` 被重写为屏蔽密码，`.env`、`data/`、`*.storage_state.json`、
`*.cookies.json` 全在 `.gitignore` 里 —— 凭据和登录态永远不进版本库。

### 批改网提分循环的等待与改写策略

- **空稿件号前置拦截**：尚未提交过作文（`eid` 为空）时直接短路返回「未提交」提示，不盲目打详情页或分析队列；支持从写作页详情兜底提取最新 `eid`；
- **重交强制重评（`force_analysis=True`）**：覆盖提交同 `eid` 稿件后跳过「已出分」前置短路，直接触发新一轮分析，避免把改写前的旧分误当成新分；
- **开头探密一点**：平台建议每 12 秒轮询一次，但出分往往更早。前 3 次轮询把等待
  压到最多 2 秒，之后立刻回到服务端给的节奏（`grading.FAST_POLLS` / `FAST_POLL_CAP`，
  设 `FAST_POLLS = 0` 即可关闭）；
- **超时先抢救、再自动延长一轮**：等分超时的瞬间免费补读一次快照（只读，不触发分析、不提交），
  刚好出分就按正常结果继续；抢救不到就自动再等一轮（约 60 秒，有轮询 key 就续等、
  不重复触发分析），仍无分才停 —— 结论文案会说明「稿已交、只是分数没出」，
  不需要重新提交；
- **批注去噪与按题干要求改写**：`feedback_lines()` 优先保留真正可改错的 `error` / `warn` 批注（附原句上下文），剔除 `confusion`（易混词汇）和 `i_tip.*` 泛泛提示，名额富余时再补充少量润色建议；改写提示词会带入题目要求（`requirement`）并强化分段衔接与关键词呼应。

### U校园刷时长：任务模式（默认，1×）可记入学习记录；房间池仅账号级

任务模式（**控制台默认**）：控制台「课程与刷课 → 刷时长（真跑）」或 CLI `action unipus study course=<课程号> seconds=60 confirm=true`；
旧版房间池：抽屉内「高级：计时通道 → 旧版房间池」，或 CLI `action unipus duration`。

> ✅ **结论（2026-12-02 修正）：任务模式可以刷时长。** 页面计时 SDK 的
> `start`/`stop` 协议已被完整复刻：`action unipus study course=<课程号> seconds=60 confirm=true`
> 实测 60.15 秒 → 学习记录里该组 `duration` 从 `null` 变 **61**；130 秒 → **131**。
> 房间池只记**账号级**、不落学习记录；此前「刷时长不可行」是拿 `duration_time`
> 当判据读错了字段。详见
> [docs/verification/unipus-brush.md](docs/verification/unipus-brush.md) §22。

- **任务模式（正路，2026-12-02 实测）**：一条连接、逐组 `start`→等 N 秒→`stop`，
  服务端按 `timer` 差把秒数记到该组（1× 实时）；`client="pc"`、`module=组id`、
  `tag1=单元`、`tag2=micro`、start/stop 都带 `timer`；动作
  `action unipus study course=<课程号> seconds=60 [confirm=true]`，默认干跑；
- **并发不加速（2026-12-02 实测）**：3 条会话同时跑 60 秒，学习记录每组只涨 21 秒
  （21×3 ≈ 60）—— 服务端把同一段 1× 时间**摊到各会话**上。多开无收益，只串行。
- **房间池（旧路，只记账号级）**：单房间实测 0 记账，6 房间 150 秒记 509 秒；10 分钟
  × 6 房间实测 **2526~2569 秒（约 4.2 倍）**，`r_set` 276~283 条 —— 只进账号级，
  不落学习记录、不进成绩账本；
- **有进度、能停**：等待期间每 15 秒回一条「已等 Ns / 目标 Ns」，点「停止」会真的
  提前结束（心跳循环每拍检查一次），并标注「本次提前结束，记账只算已收到的」；
- **跑完按钮会复位**：四个按钮（干跑 / 真跑 / 真交）在任务结束时恢复原文案，
  不会一直挂着「执行中…」；
- **两套账不要混**：任务模式写门户「学习记录」
  `/api/tla/learningDetail/studyRecord/*`（逐组 `duration`，近实时）；成绩账本
  「必修学习时长」是另一套**滞后聚合**（本次实测仍 `00:00:02`），不能拿它判断刚才的
  计时有没有生效；`course_progress.rt.duration_time` 更是另一个字段，恒 0/null；
  刷满 42 分钟也没能让视听说教程2 的 `0/33` 动一下 —— 但 2026-12-01 找到了真正原因：
  门户任务点只认**真提交的必修组**，与时长无关（真提交一组 +1，见 §21）。
  证据见 [docs/verification/unipus-brush.md](docs/verification/unipus-brush.md) §10 与 §13–§22；
- 另有 14 个必修组本来没满分（含口语录音组，要真实录音），即使口径对齐也过不了。

### 网络抖动与会话恢复

平台调用会偶发 DNS 失败 / 超时 / 被重定向到登录页，这类**不是账号问题**：

- 会话恢复（`_restore_session`）：网络类异常重试 **3 次**（2s / 4s 退避，可被「停止」
  打断），用尽后提示「网络异常（连不上平台）…不是账号问题，不需要重新登录」；
  凭据被拒、协议错误**不重试**（重试没用，只会白打请求）；
- 单任务状态读取（`fetch_group_state`）：对「返回 HTML 而不是 JSON」「timed out」
  重试一次，避免并发读多门课时一门课的统计整页失败；
- 平台把没做过的组的 `score` 回成**空字符串**时有容错：按「没有计分点」处理，
  不再抛「不是合法 JSON」。

### 大模型配置中心（控制台「设置 → 大模型 (LLM)」）

模型配置是**全局唯一**的：所有平台共用同一份，适配器只声明「会不会用模型」，
不各自存 key。三个部分：

| 配置 | 作用 | 环境变量 |
| --- | --- | --- |
| **① 主模型** | 答题主力（OpenAI 兼容 `/chat/completions`） | `KEDAIBIAO_LLM_BASE_URL` / `_API_KEY` / `_MODEL` |
| **② 读图 / OCR 模型** | 题面截图、公式图片走多模态；可指向另一家网关/另一把 key | `KEDAIBIAO_LLM_OCR_MODEL` / `_OCR_BASE_URL` / `_OCR_API_KEY` |
| **③ 低置信度升级** | 置信度低于阈值时，**逐题**再问第二个模型；两边取更可信的那个 | `KEDAIBIAO_LLM_ESCALATE_THRESHOLD` / `_FALLBACK_MODEL` / `_FALLBACK_BASE_URL` / `_FALLBACK_API_KEY` |

```bash
KEDAIBIAO_LLM_MODEL=deepseek-chat            # 便宜模型答题
KEDAIBIAO_LLM_OCR_MODEL=qwen-vl-max          # 好的多模态模型读图
KEDAIBIAO_LLM_ESCALATE_THRESHOLD=0.8         # 0 = 关闭（默认）
KEDAIBIAO_LLM_FALLBACK_MODEL=deepseek-reasoner  # 不确定的题转强模型
```

**注意事项**（也写进了页面底部的「注意事项」块）：

- **没配也能跑**：主模型未配置时答题链自动跳过它（题库 → 规则兜底），不会让整个跑批失败；
- **模型只负责答，不负责交**：答案仍要过最低置信度门槛与 `dry_run`；
- **升级逐题触发**，不是整份重跑 —— 一份卷子通常只有几道题升级，费用可控；阈值建议 `0.7~0.85`；
- **第二个模型只有在置信度更高时才替换**主答案，替换后标 `escalated_from`（报告里能看出来）；
- **第二个模型与主模型相同会被忽略**：重问同一个模型没有意义，只会白花钱；
- **三个 key 各自独立、只写不读**：`/api/settings/llm` 只返回「已设置 / 未设置」，永远不返回明文；
- **保存即同步生效**：配置存本机数据库（不入库、不进 git），保存后前端开关状态立刻同步，正在跑的任务不受影响；
- 模型会漏题、会瞎报置信度：置信度已打折（×0.85）后上报，越界选项一律丢弃。

### 品课交作业（完整链路，2026-10-28 实测跑通）

品课的提交是**两步协议**：答案先逐题保存，提交接口只带作业号。所以系统里的链路是：

```
取题 → 生成计划 →（人工确认后）逐题保存答案 → 回读校验 → 提交 → 回读平台状态
```

三个入口共用同一条链路：

| 入口 | 用法 |
| --- | --- |
| 控制台 | 作业页顶部「提交计划（复核）」→ 逐题核对 → 「确认真交」 |
| CLI 干跑 | `kedaibiao action pinco submit assignment_id=<作业号>`（只出计划，不写） |
| CLI 真交 | `kedaibiao action pinco submit assignment_id=<作业号> confirm=true`（不可逆） |
| 定时跑批 | `[[schedule.jobs]] platform="pinco" action="submit"` + `params.confirm = "true"` |

硬门槛（任一不过就**不发写请求**）：

- 计划里出现「需人工 / 低置信度」的题 → 拒绝交；
- 逐题保存失败，或回读答案与计划不一致 → 中止（**宁可交不上去，也不交白卷**）；
- 提交类请求必须持有「答案已保存并校验」的凭据，凭据只在提交那一行生效。

> 平台把「卡诺图/公式」这类选项做成图片，文本链路读不到 —— 这类题必须人工确认，
> 系统会明确拒绝而不是猜。

### 记住密码 & 会话过期自动重登

控制台默认**不存密码**。需要省掉「会话过期就重输」这一步时，在「账号 → 重新登录」
里勾上「记住密码」：

- 打开时**必须当场登录成功**才保存 —— 否则存进去的是错密码，下次会静默失败；
- 保存的是**本机混淆后的密文**（`data/.vault-key` 是钥匙，本机 0600）：
  能防误把数据库/截图传出去，**防不住有本机读权限的人**，所以默认关闭、随时可关；
- 关掉立刻清除密文；换机器 / 删掉 key 文件后解不开，重输一次即可；
- 生效范围：控制台动作（课程/作业/提交计划等）与后台跑批，会话失效时自动重登一次。

### 验证码与免密短信登录（自动优先，流畅人工兜底）

交互式登录向导同时支持「账号密码 + 验证码」与「免密短信验证码」两条链路，并优化了滑块远程交互体验：

- **入口**：v3 控制台「多账号」或「设置 → 平台账号」添加/重登向导（或平台页顶部 `+ 添新号`）；
- **免密短信验证码登录**：所有支持短信验证码的平台统一通过 `GET /api/accounts/login/platforms`（`sms_platforms`）暴露能力；输入手机号 → 发短信（若遇前置滑块/图形码先在画面中完成）→ 填验证码完成登录并持久化独立账号会话；
- **无卡顿滑块转发与轨迹回放**：远端人工过滑块改为低开销 JPEG 实时帧流（`GET /api/accounts/login/<sid>/frame`）+ 裁剪区域坐标精确映射 + 完整拖拽轨迹有序回放（`replay_drag`），消除逐事件网络转发卡顿；
- **滑块平台（U校园 / iTEST）**：密码登录仍优先复用极验 v3 求解器（`platforms/unipus/geetest/`）后台自动求解，浏览器登录调用通过 `asyncio.to_thread` 卸载到后台线程避免阻塞异步事件循环；临时 Chromium profile 自动附加 `--password-store=basic --use-mock-keychain`，避免 Linux 后台无 GNOME Keyring 时阻塞超时；
- **图片码平台（超星）**：先用多模态模型自动识别，最多试 2 次；识别不出再把图交给人工输入，也支持直接切免密短信登录；
- **保存与兼容**：登录后自动归一化浏览器 cookie（兼容 Playwright `storage_state` 与 `expires=-1` 会话 cookie），落到该账号独立会话文件复用。

细节、状态机与验收步骤见 [docs/verification/login-captcha.md](docs/verification/login-captcha.md)。

### 跑批通知

无人值守跑批必须能「叫醒人」，通知渠道按 `notify` 配置（`.env` 或环境变量）：

| 渠道 | 配置 | 说明 |
| --- | --- | --- |
| `console`（默认） | — | 打到日志 |
| `webhook` | `KEDAIBIAO_NOTIFY_WEBHOOK_URL` | 任意 JSON 接收端：Server 酱 / 钉钉 / 飞书 / Bark |
| `email` | `KEDAIBIAO_SMTP_*` | SMTP 邮件（标准库 `smtplib`，无第三方依赖） |
| `null` | — | 关闭 |

邮件渠道的最小配置：

```bash
KEDAIBIAO_NOTIFY=email
KEDAIBIAO_SMTP_HOST=smtp.example.com
KEDAIBIAO_SMTP_TO=you@example.com
KEDAIBIAO_SMTP_USER=bot@example.com
KEDAIBIAO_SMTP_PASSWORD=…        # 授权码，只在本机 .env 里
```

必填项缺失会自动**降级为控制台**并告警；发送失败只记日志、返回失败，不影响跑批；
日志与异常文案里不出现密码。定时任务（`schedule`）走同一条通知链。

### 仓库里不会出现的东西（隐私边界）

仓库要公开发布，所以**真实账号数据一律不进版本库**：

| 类别 | 处理 |
| --- | --- |
| 凭据 / 会话 | `.env`、cookie、`storage_state*.json`、`data/`、数据库及 SQLite 日志（`*.db` / `*.db-wal` / `*.db-shm`）—— 全部 `.gitignore` |
| 截图 | `docs/screenshots/` 整目录忽略：截图里有真实课程名、作业号、账号信息，README 只留文字位置 |
| 平台抓包 | `.har`、`docs/research/_raw/` 忽略；进仓库的 `tests/fixtures/` 是**脱敏后**的样本（账号 uid / personId / 页面令牌已换成 `1000000xx` 假值） |
| 文档里的真实值 | 姓名 / 学校 / 班级 / 作业号换成占位或假值；真实值只登记在本机 `.secret-denylist`（该文件不入库） |

三道闸，提交前自动/手动都能跑：

```bash
make check-secrets                                     # 查暂存区；pre-commit 钩子会自动跑
python3 scripts/check_secrets.py --all                 # 查全部已跟踪文件
.venv/bin/python -m pytest -q tests/test_privacy.py     # 路径 + 账号号段 + 本机 deny 列表
```

> **历史也要干净**：本仓库发布前用 `git filter-repo --replace-text` 清过一遍，
> 校验命令与边界见 [docs/security.md §6](docs/security.md#6-发布与历史清理)。

---

## 5. 目录结构

```
.
├── pyproject.toml          依赖与 entry point 注册
├── Makefile                常用命令
├── config/                 default.toml / local.toml（本地配置不入库）
├── docs/
│   ├── architecture.md     分层、数据流、扩展点
│   ├── hotplug-architecture.md 热插拔与零中断 Worker 隔离架构设计（Phase 1–5）
│   ├── web-console-api.md  Web 控制台 API 与 `/api/modules*` 契约
│   ├── integration-guide.md 多窗口并行开发与整合的边界纪律
│   ├── license-policy.md   第三方代码引用政策与已评估清单
│   ├── security.md         敏感信息与入库纪律（凭据/截图/db 绝不入库）
│   ├── naming.md           命名与标识符规范
│   ├── verification/       每个平台「实测到哪一步」的验收记录（含未验证边界）
│   └── research/           平台与依赖的调研报告（含证据来源）
├── src/kedaibiao/
│   ├── runtime.py          运行时装配：配置·凭据·存储·传输 → 流水线
│   ├── db.py               SQLite 连接封装与 WAL 基础设施
│   ├── __main__.py         CLI（含 `web` / `modules` 等子命令）
│   ├── core/               模型 · 注册表 · 事件总线 · 调度器 · 热插拔模块管理（modules.py）
│   ├── workers/            独立子进程任务隔离（protocol / ipc / store / runner / supervisor / bridge）
│   ├── platforms/          6 大平台适配器与模块化入口（base.py 契约 + 各平台 module/actions/jobs.py）
│   │   └── unipus/geetest/vendor/  MIT 原样 vendor 的极验求解 JS + NOTICE
│   ├── browser/            Playwright 会话池（浏览器型平台）
│   ├── net/                协议型 HTTP 客户端（协议型平台）
│   ├── tasks/              流水线 · 答题器 · 定时跑批
│   ├── bank/               题库与执行留痕（SQLite）
│   ├── security/           凭据装载、账号库、角色鉴权与脱敏
│   ├── notify/             通知渠道（console / webhook / email）
│   ├── api/                Web 控制台（service.py / server.py / actions.py）
│   │   └── static/v3/      零构建模块化前端（严格 CSP、modules_panel.js、workspaces/*.js 动态工作区）
│   └── config/             配置加载（TOML + .env + 环境变量 + hotplug.py + overrides.py）
└── tests/                  离线单测：零外部依赖，含热插拔/Worker 隔离与多平台测试
```

---

## 6. 新增一个平台适配器

1. 建目录 `src/kedaibiao/platforms/<平台>/`；
2. 继承 `PlatformAdapter`，按需实现 6 个钩子：

   ```python
   class XxxAdapter(PlatformAdapter):
       name = "xxx"                 # 机器名，用作 registry key 与 DB 字段
       display_name = "某某平台"
       capabilities = Capabilities(course_playback=True)

       async def login(self, credentials: Credentials) -> bool: ...
       async def is_logged_in(self) -> bool: ...
       async def list_courses(self) -> list[Course]: ...
       async def list_assignments(self, course: Course) -> list[Assignment]: ...
       async def fetch_questions(self, assignment: Assignment) -> list[Question]: ...
       async def submit(self, assignment, answers) -> SubmissionResult: ...
   ```

3. 新增 `src/kedaibiao/platforms/<平台>/module.py` 暴露 `MANIFEST` 与 `build_module()`（按需拆分 `actions.py`、`jobs.py` 及前端 `src/kedaibiao/api/static/v3/workspaces/<平台>.js`），`ModuleManager` 启动时会自动发现并支持热重载与启停；若以安装包形式对外发布，也可同步在 `pyproject.toml` 的 `[project.entry-points."kedaibiao.adapters"]` 里登记；
4. 用 `FakeAdapter` 的写法补单测 —— **适配器必须能在不联网的前提下被验证**，
   把网络层抽成可替换的 client。

适配器里禁止出现的东西：`time.sleep`（用 `Scheduler`）、裸 `print`
（用 `self.log`）、私有的「成功码」判定（集中写在一处并注释来源）。

---

## 7. 开源项目与第三方代码

### 7.1 政策（硬门槛）

**引用任何开源项目之前，先读它的 LICENSE、把结论写进
[docs/license-policy.md](docs/license-policy.md)，再动代码。**

本项目以 **AGPL-3.0-only** 发布，因此：

- ✅ 可并入 / 可依赖：MIT、BSD-2/3、ISC、Apache-2.0、LGPL、GPL-3.0
  （须保留其声明并满足署名要求）；
- ❌ 不可并入：带附加限制的许可 —— 「禁止商用」「仅限非商业」「衍生作品须同等条款」，
  AGPL 第 7 条不允许在其之上再加限制；
- ❌ 不可并入：无 LICENSE、无 SPDX 标识符、许可无法核验的代码；GPL-2.0-only 与
  AGPL-3.0 不兼容，同样不可并入；
- ❌ 不复制他人的代码、注释、文档文本与命名 —— 借鉴思路可以，搬运表达不行。

### 7.2 已并入仓库的第三方代码（vendor）

| 项目 | 许可 | 并入方式 | 归属声明 |
| --- | --- | --- | --- |
| [`sijiyo/projects`](https://github.com/sijiyo/projects) | MIT ✅ | **原样 vendor** `geetest3_slide/jiyan.js`：计算极验 v3 的 `get_w` / `get_encode_trace`。反混淆 JS 逐行翻译极易出错，故不改逻辑，只在文件头加说明 | [`vendor/NOTICE`](src/kedaibiao/platforms/unipus/geetest/vendor/NOTICE) + [`LICENSE.sijiyo-projects`](src/kedaibiao/platforms/unipus/geetest/vendor/LICENSE.sijiyo-projects) |
| `driver.js` | AGPL-3.0-only | 本项目原创：把 `jiyan.js` 包成「stdin JSON → stdout JSON」，供 Python 侧 subprocess 调用 | 同上 |

> MIT 与 AGPL-3.0 兼容，前提是**保留版权声明与许可文本** —— 上面这两份文件就是为此存在的。
> 改 vendor 内容必须同步更新 `NOTICE`；完整清单见
> [`vendor/README.md`](src/kedaibiao/platforms/unipus/geetest/vendor/README.md)。

### 7.3 运行时依赖（全部可选）

核心层、热插拔模块层与 Worker 隔离层（`core/`、`workers/`、`bank/`、`net/`、`config/`）**只用标准库**：`pyproject.toml` 的
`dependencies = []`，什么都不装也能导入并跑离线单测。平台能力按需装：

| 依赖 | 许可 | 用途 | 安装 |
| --- | --- | --- | --- |
| [Playwright](https://github.com/microsoft/playwright) + Chromium | Apache-2.0 | 浏览器型平台的会话与自动化（超星、iTEST、品课）、极验登录链路 | `make install-browser` |
| [fontTools](https://github.com/fonttools/fonttools) | MIT | 学习通 `font-cxsecret` 字体混淆解码（读 cmap 做字形比对） | `pip install -e ".[chaoxing]"` |
| [Pillow](https://github.com/python-pillow/Pillow) | MIT-CMU | 字形渲染比对、极验缺口定位（原方案用 OpenCV，这里用 Pillow 顶替） | 同上 |
| [faster-whisper](https://github.com/SYSTRAN/faster-whisper)（含 CTranslate2） | MIT | iTEST 听力题本地转写，CPU 可跑 | `pip install -e ".[stt]"` |
| [pytest](https://github.com/pytest-dev/pytest) · [ruff](https://github.com/astral-sh/ruff) · [mypy](https://github.com/python/mypy) | MIT | 开发与 CI | `make install-dev` |

**预留未启用**：`pyproject.toml` 里的 `api`（FastAPI / uvicorn）与 `db`（SQLAlchemy）两组
extra 目前没用到 —— 控制台是标准库 `http.server`，存储是 `sqlite3`。

**外部程序**：极验 `w` 由 vendored `jiyan.js` 计算，需要本机有 **Node.js**（MIT）。
只在登录时用到；没装则只有「极验滑块登录」不可用，其余功能不受影响。

**外部服务**：大模型走任意 **OpenAI 兼容** HTTP 接口（`tasks/llm.py` 标准库实现，
不依赖官方 SDK）；地址与模型在控制台「设置 → 大模型 (LLM)」或 `.env` 里配，不可用时降级规则答题器。

### 7.4 只读参考、评估后不采用

| 项目 | 许可 | 结论 |
| --- | --- | --- |
| [`vsmutok/PuzzleCaptchaSolver`](https://github.com/vsmutok/PuzzleCaptchaSolver) | MIT | 只**参考**缺口定位思路（其 OpenCV 实现未复制，改用 Pillow 重写） |
| [`xKiian/GeekedTest`](https://github.com/xKiian/GeekedTest) | MIT | 只支持极验 v4，与本项目面对的 v3 场景不适用 |
| [`DaKMaple/captcha_verify`](https://github.com/DaKMaple/captcha_verify) | **无协议** ❌ | 不可用：无授权即默认保留全部权利 |
| [`whatsBeeHive/pigaiwang-toolkit`](https://github.com/whatsBeeHive/pigaiwang-toolkit) | 未评估 | 仅阅读其油猴脚本理解批改网页面结构，未复制、未并入 |
| [`Yunlk/uai-core`](https://github.com/Yunlk/uai-core) | 自定义非商业协议 ❌ | 不可引用，只可借鉴思路：禁商用 + 衍生作品须同等条款，且是 U校园专用 Rust CLI，与本项目平台零重合。详见 [调研报告](docs/research/uai-core.md) |

评估口径（七问清单）与决策流程见 [docs/license-policy.md](docs/license-policy.md)；
候选项目的原始对比表见 [docs/geetest-v3.md](docs/geetest-v3.md#3-开源方案已核协议)。

### 7.5 合规边界

极验是**商业反机器人产品**。vendored 求解器只服务于使用者本人账号的自动登录，
不用于批量注册、撞库、薅羊毛或任何未经授权的第三方账号操作 —— 见
[`vendor/NOTICE`](src/kedaibiao/platforms/unipus/geetest/vendor/NOTICE) 的「合规边界」一节。

### 7.6 致谢

感谢这些项目（按用途排序）：**Python 标准库与 CPython**（承载整个核心层）、
**Playwright**（浏览器自动化）、**fontTools** 与 **Pillow**（字形与图像）、
**faster-whisper / CTranslate2**（及其上游 OpenAI Whisper，本地语音转写）、
**sijiyo/projects**（极验 v3 求解）、**Node.js**、**SQLite**，
以及 **pytest / ruff / mypy** 工具链。许可与归属以上表为准。

> 各教学平台的协议事实来自本项目自己的抓包、实测与回读，不来自任何第三方 SDK 或
> 未授权的代码搬运；证据出处逐条写在 `docs/research/` 与 `docs/verification/`。

---

## 8. 路线图

- [x] **M0 骨架**：分层、模型、调度、题库、流水线、运行时装配、CLI、单测
- [x] **M1 首个真实平台：U校园（只读链路已用真实账号跑通）**
  - [x] U校园适配器只读链路：登录 → 拉课程 → 拉任务 → 拉题目
        (`src/kedaibiao/platforms/unipus/`，离线测试全绿)
  - [x] 传输层、凭据、运行时装配、`kedaibiao run` 入口
  - [x] **真实账号联调**（2026-10-20）：10 门班级×教材、264 个任务、
        题干/选项/标准答案全部真实可读；证据与复现见
        [docs/verification/unipus-readonly.md](docs/verification/unipus-readonly.md)
  - [x] 规格里两处待实测确认：目录容器键名（递归 `role=unit/group`）、
        三套成功码（SSO `"0"` / 门户 `1` / ucontent `0`）
  - [x] 鉴权常量轮换问题已定位并修复（旧参考实现的 annotator 常量已失效，
        症状是「内容/目录能读、进度/答案 401」）
- [ ] **M2 作答闭环**：题型解析、题库回填、提交与判分校验
  - [x] 内容/标准答案解密与子题对齐（U1/U2 部分解决）
  - [x] U校园提交与大模型主观题闭环：客观题 / 纯学习组 / 讨论组 / 带标准答案翻译题 / 无标准答案主观简答题（`full_stem` 全量题干 + 多小题按行对齐）/ 开放式自评填空均已跑通；跨学期复用教材自动对齐门户本班必修进度
  - [x] 东软：刷资源后回读 `studyStatus` 判定完成；交卷默认只存草稿，
        `KEDAIBIAO_NEUSOFT_ALLOW_SUBMIT=1` 才真交
  - [x] iTEST：取卷 → 大模型生成答案单 → 逐项填卷核验 → 交卷需把确认串写成「交卷」；进行中考试继续作答、考场弹窗与浏览器登录线程卸载已修复
  - [x] 批改网：提交编码形态已由真实探测确认（单次百分号编码）；补齐空 `eid` 前置拦截、覆盖重交强制触发新分析（`force_analysis=True`）、批注优先级去噪与题干要求改写提示词
  - [x] 超星：字体混淆解码 + 视觉模型答题 + 逐题回读，默认干跑
  - [x] 东软排版（2026-10-22）：图片资源跳过且不占 `limit`（单独记 `unsupported`）；
        课程 / 学习任务 / 考勤按 `total` + 短页翻页，服务端忽略 `pageNo` 时安全停止
  - [x] 品课真提交（2026-10-28）：协议已实测确认 —— **保存答案 → 回读校验 → 提交**
        （提交体只有 `studentHomeworkId`，答案靠逐题保存接口落库）。见
        [docs/research/pinco-write-protocol.md](docs/research/pinco-write-protocol.md) §9；
        控制台「提交计划（复核）」、CLI `action pinco submit`、定时任务共用同一链路
  - [ ] 剩余：口语评测（U校园）、上传题 —— 只有模块与闸门，线上行为未实测
- [x] **M3 调度与观测**：Web 控制台（v3 `/` & `/v3`）、
      通知渠道（console / webhook / SMTP 邮件，Server 酱 · 钉钉 · 飞书 · Bark 都能套）、执行留痕与题库
  - [x] 定时跑批（2026-10-22）：`[[schedule.jobs]]` + `kedaibiao schedule`，
        web 启动时自动拉起、退出自动停；默认关闭、默认干跑、任务串行
  - [x] 失败重试面板（2026-10-22）：运行日志页把最近失败按平台聚合，提供「干跑重跑 / 真跑重跑」；真跑需二次确认，语义是重跑整条流水线、已完成作业跳过（`skip_finished=true`）
- [x] **M4 多平台**：适配器契约已被 **6 个平台**验证（U校园、东软、超星、iTEST、批改网、
      希沃品课），新增平台不需要改核心调度
- [x] **M5 稳定性（2026-11）**：刷时长池进度回报与真停止、任务结束按钮复位、
      空 `score` 容错、单任务状态读取重试、会话恢复网络重试；品课交作业完整链路进系统
- [x] **M6 控制台 v3、多账号并发与 U校园全链路闭环（2026-12）**：
  - [x] 零构建模块化 v3 控制台上线默认路由 `/` 与 `/v3`（严格 CSP）
  - [x] 多账号管理升级：每个账号独立同步/持久化进度快照；后台任务按 `(平台, 账号)` 隔离锁支持最多 16 路并发，切号不中断任务，底部任务条与日志抽屉支持多任务并行切换
  - [x] 交互式登录升级：全平台支持免密短信验证码登录、实时 JPEG 画面与无卡顿滑块轨迹回放、临时 Chromium 密钥环阻塞修复与 Playwright cookie 兼容
  - [x] U校园刷时长默认切换为**真实任务模式（`/unipusio/`）**，支持单课**自动刷满目标时长**（多轮门户回读 + JWT 续签 + 熔断保护）及账号级**一键统计未完成 / 一键按序全清**（跨教材先任务点后目标时长，同账号防摊薄、多账号并发，门户待办考试按同用户名 iTEST 账号过滤）；教材树展示实时已累计时长并自动对齐跨学期复用教材的本班门户进度
  - [x] 下线并清理历史 v1/v2 控制台静态资源、旧路由、失效 UI 冒烟脚本与过期文档，收敛为纯 v3 控制台
  - [x] U校园刷课 / 一键批量提交 / 单题提交打通基于真实 `native_plan` 的大模型主观题自动作答（已配置大模型时默认显性开启，完整题干不截断，有标准答案翻译题与 `study` 讨论组不再误拦）
  - [x] iTEST 修复进行中考试被误判已完成、考场弹窗拦截与 `examId` 编码问题
- [x] **M7 模块热插拔与零中断 Worker 隔离架构（2026-12，Phase 1–5）**：
  - [x] 纯标准库 `ModuleManager`（`core/modules.py`）与 `FileWatcher`：纳管 6 个平台模块 + 7 个核心能力模块（答题器 / 通知 / 定时调度），支持代次隔离原子重载、失败自动回滚与 `draining` 优雅排水
  - [x] 独立子进程 Worker 隔离（`workers/`）：`JobSupervisor` 以 `start_new_session=True` 脱离运行长耗时后台任务，SQLite WAL 持久化状态与日志、per-job UDS IPC 转发实时控制（含超星实时画面/滑块/鼠标/人工放行），热重载或重启 `kedaibiao web` 后自动 `reattach()` 接管存活 Worker 不断线
  - [x] 6 大平台抽离独立 `module.py` / `actions.py` / `jobs.py` 与前端动态 ES 工作区（`api/static/v3/workspaces/*.js` + `modules_panel.js`），新增 `/api/modules*` 管理接口、CLI `kedaibiao modules` 与 `web --watch` / `--stop-jobs-on-exit`
  - [x] SQLite `OverrideStore` 连接泄漏修复与句柄上限加固，配套补齐 Phase 1–5、Worker 隔离、模块 API 与压测单测
  - [x] **跨平台成绩与历史记录补齐（2026-12）**：
    - 学习通支持纯 HTTP 多页拉取 `exam-list` 与并发补查 `exam/test/look` 已完成成绩、提交时间及「考后不允许查看」原因；
    - iTEST 接入 `history=true` 多页历史考试记录、交卷时间、`canViewKaojuanJudgeBean.scoreText` 成绩与报告链接，新增 `history` 只读动作；
    - 批改网修复作业列表与详情抽屉成绩展示，对「未截止」已交稿自动补查实时分并展示四维分项与总评。
  - [x] **问卷星助手（`platforms/wjx/` + 控制台左侧平台下方独立入口 `#/wjx`）**：
    - 支持读取问卷星各类题目结构（单选、多选、量表、下拉、单项/多行/多项填空、矩阵单选/多选、滑块、排序、多页问卷；HTTP 优先，动态页自动回退 Playwright）；
    - 按题型调用大模型生成并严格校验答案（支持普通调查问卷与考试测验双模式及用户自定义作答偏好）；
    - 自动识别无法完成或涉及隐私的题目（文件上传、手写签名、定位、比重、未知题型、姓名/学号/手机号等个人隐私填空、低置信度题）以及提交时的智能验证/滑块，标记并交给用户通过表单补答或实时浏览器画面手动完成，默认干跑不提交。

**M1 的验收标准是「只读跑通」** —— 在没有任何一次写操作的前提下，把某个平台的
课程与作业清单完整拉下来并落库。

> U校园的写入能力（提交 / 学习时长 / 语音评测）一律**默认干跑**：客观题、纯学习/讨论组、
> 翻译/主观题提交以及任务模式学习时长均已完成实测；语音评测与上传题仍仅保留模块与闸门，
> 打开前请先读对应的 `docs/verification/unipus-*.md`。

---

## 9. 免责声明

完整的警示见文首「免责声明（使用前必读，违者后果自负）」，这里只留三条底线：

1. **仅供学习与技术研究 —— 对作弊、代考、代刷课、代写作业、刷分刷时长、操作他人账号、
   商业代做代刷以及任何违法用途零容忍，一律禁止；**
2. 平台服务条款通常禁止自动化访问：**账号封禁、成绩作废、学分清零、学籍处分乃至法律责任，
   全部由使用者自行承担**；
3. 代码按「现状」提供、不提供任何担保，**作者不对使用本项目产生的任何后果负责**。

框架默认 `dry_run=True` 正是为此 —— 先看清楚它打算做什么，再决定是否放手。
**使用即视为同意；如不同意上述任一条，请立即停止使用并删除本项目。**

---

## 10. 许可

**GNU Affero General Public License v3.0（AGPL-3.0-only）**，全文见 [LICENSE](LICENSE)。

```
Copyright (C) 2026  HB <wzdshb@126.com>

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU Affero General Public License as published
by the Free Software Foundation, version 3 of the License.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU Affero General Public License for more details.
```

### 这对「接入别的平台」意味着什么

AGPL-3.0 是**强传染**许可，且覆盖网络服务（第 13 条：通过网络提供服务也算分发，
必须向用户提供完整源码）。因此：

- ✅ 并入的第三方代码必须是 **AGPL 兼容**的（MIT / BSD / Apache-2.0 / ISC / GPL 都可以）；
- ❌ **不能**并入带附加限制的代码 —— 包括「禁止商用」「衍生作品须同等条款」
  「仅限非商业使用」这类条款。AGPL-3.0 第 7 条明确不允许附加限制。
  具体到本项目：[`Yunlk/uai-core`](https://github.com/Yunlk/uai-core) 就属于这一类，
  **不能并入本仓库**，详见 [docs/license-policy.md](docs/license-policy.md)。

接入新平台时，请先过一遍 [docs/license-policy.md](docs/license-policy.md) 的决策流程；
第三方代码的实际归属声明在
[vendor/NOTICE](src/kedaibiao/platforms/unipus/geetest/vendor/NOTICE)，
完整依赖清单与许可见 [§7 开源项目与第三方代码](#7-开源项目与第三方代码)。

> 想改用 `AGPL-3.0-or-later`（允许未来升到 AGPL-4.0）：把 `pyproject.toml` 的
> `license` 改成 `"AGPL-3.0-or-later"` 即可，其余不变。
