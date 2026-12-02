# U校园「刷课」调研：进度到底怎么涨（2026-10-20 对照实验）

> 结论先行：**U校园目前没有独立的「刷课」入口，而且现有两条链路都推不动门户进度**。
> 本文记录实验证据，避免后来的人再从头猜一遍。

## 1. 现在有什么（刷新后用）

| 位置 | 能力 | 默认 |
| --- | --- | --- |
| 工具页 →「学习时长上报」 | engine.io v3 挂时长会话（20s 心跳，可发一次 kick） | 干跑，`confirm=true` 才连 |
| 作业页 →「一键全部提交」 | 提交任务组（含纯学习组） | 干跑，`confirm=true` 才真交 |
| CLI | `action unipus duration seconds=600 confirm=true` | 同上 |

## 2. 实验：三条链路，逐条验证

目标课程：`20001188271`（三 B班 · 视听说教程2），门户进度 **0/33**，
但目录里 261 个任务组**全部**有首交时间（跨班教材实例串号，规格 §6.3 讲过）。

### 2.1 实验 A：提交一个「没全对」的组

- 组：`Exercise 1`（`6f917c7d1082d9d`），提交前 `score=[1,1,1,1,1,0,0,0,0,0]`；
- 提交：`code=0`、`score_pct=1.0`、`server_finish=true`（服务端接受）；
- **回读 `progress/v2`：`score` 仍然是 `[1,1,1,1,1,0,0,0,0,0]`，一个字节都没变**；
- 门户进度 0/33 不变（即时 + 15 秒后各查一次）。

→ **平台留存策略是「一组只留首条记录」**（`flowStrategy.record_every_submit=false`）。
**重交不会改分**，所以「批量重交已做过的组」是白跑，还可能白白触发风控。

### 2.2 实验 B：挂 180 秒学习时长（带 kick）

- `wss://ucontent.unipus.cn/unipusiopoint/?EIO=3&transport=websocket&uuid=<open_id>&token=<annotator>`
- 结果：连接成功、入房成功、kick 被接受（服务端回 `43/userActivities,1[{"code":0,"msg":"ok: 首次进入房间"}]`）、
  8 次 ping / 8 次 pong；
- **`credited_seconds = 0`**，全程**没有收到任何 `r_set` 记账广播**；
- 门户进度、单元 `state.pass` 全部不变。

→ 3 分钟尺度上，时长链路**没有任何记账证据**。是否阈值更长（例如按 5 分钟一记）、
或 `module/moduleGroup` 取值不对，仍未验证。

### 2.3 实验 C：门户进度是按班「必修任务」算的

`POST /api/tla/courseStudyStrategy/detail`（带宿主四头）给出按班策略：

| 单元 | passScore | requiredTask |
| --- | --- | --- |
| Get your foot in the door / Strength from within / Sports for all | 0 | **0**（不要求） |
| Horns of a dilemma / Time off / Science empowers | 60 | **11 / 11 / 11** |

合计 **33 个必修任务** —— 正好等于门户 `totalPointNum=33`。
所以 `finishPointNum/totalPointNum` 是**「通过（≥passScore）的必修任务数 / 必修任务总数」**，
不是计分点之和，也不是「做过多少组」。

这 33 个必修组里，19 个已全对或无数值，14 个没全对（含主观题组大面积 0 分）；
但门户仍是 0/33 —— 说明**门户口径与 ucontent 的组级记录不是同一套账**，
仅靠提交/挂时长都没有推动它。

## 3. 对产品的结论

1. 「一键全部提交」现在默认**跳过所有已完成组**（`skip_done=true`）：
   已完成但没全对的也跳过，日志会写明「平台留存首条记录，重交不改分」。
   想重交必须显式 `skip_done=false`（基本属于无效操作，仅供排查）。
2. 「刷课」若要做成真能涨进度的功能，还缺一次**更长的时长实验**（≥6 分钟，看是否出现
   `r_set` 记账帧）以及**必修口径对齐**（按班 33 个必修组，而不是全 261 组）。
3. 在上面的证据补齐之前，不要对外宣称「能刷课」。


---

## 4. 落地：控制台「刷课」页（2026-10-20）

### 4.1 界面（已合并进作业页，2026-10-20）

**不另开页面**：作业页本身按教材分组。

1. **先只显示「书」**：每本书一行 —— 书名 · 任务数 · **完成进度（如 18/18）+ 进度条**。
   进度来自门户 `finishPointNum/totalPointNum`（`actions/courses` 的「完成进度」列）；
2. **点开一本书**才是详情：任务列表（原表格，每行「详情 / 提交」），
   书名右侧的「刷课」打开该书的面板：进度（0/33）、任务组数（261）、必修数（33）、
   刷课时长 / 是否提交未完成 / 是否只处理必修；
3. 下面是**单元 → 任务**树（任务名 / 必修 / 状态 / 得分 / 分组号 / 提交）；
   每一行的「提交」与该平台作业页的提交走**同一条 API**
   （`POST /api/assignments/submit`，两步：干跑 → 确认）；
4. 「① 先干跑」出计划与日志，「② 确认真跑」才提交/建连接。

`PERSONAL`（非班级教材）这类独立项：教材列表里它们**单独成行**（不挂在班级下），
因为它们没有班级进度，点进去同样能看到单元与任务。

### 4.2 后端接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/platforms/unipus/course-tree?course=<课程号>&state=required` | 教材树（只读）。`state` 可选 `required`（默认，只查必修组状态，约 5 秒）/ `all`（261 组，几十秒）/ `none` |
| POST | `/api/platforms/unipus/brush` | 刷课后台任务（默认干跑） |

`brush` 请求体：

```json
{ "course": "20001188271", "minutes": 10, "confirm": false,
  "submit_pending": false, "only_required": true, "interval": 8 }
```

### 4.3 刷时长的机制（照参考实现的真实任务模式）

- 端点 `wss://ucontent.unipus.cn/unipusio/`（与房间池的 `unipusiopoint` 不同）；
- 入房 `40/userActivities?uuid=<open_id>&token=<annotator>,`；
- 每 5 秒发 `42/userActivities,0["start",{module:<分组ID>, moduleGroup:<实例ID>,
  client:"U校园pc", url:<真实任务页URL>, tag1:<单元>, tag2:<micro>,
  tag3:'{"microBlock":"<单元>/<micro>","version":"1","source":"ucontent"}'}]`；
- 轮换前补 `42/userActivities,2["stop",{…,"timer":<ms>}]`；
- 任务页 URL = `https://ucontent.unipus.cn/_explorationpc_default/pc.html?cid=<班级ID>&cloudCurriculaId=<班级课程ID>&source=cloud&courseResourceId=<班级教材ID>#/<实例>/courseware/<单元>/<micro>/<分组>`
  —— 服务端**靠这个 URL 认任务归属**，编造的 URL 只会落进通用桶。

### 4.3.1 2026-10-20 真跑一次（75 秒）的新证据

修掉一个自伤 bug（路径断言只认 `/unipusiopoint/`，任务模式的 `/unipusio/`
被自己拦成「学习时长路径不符」，一次 start 都没发出去）之后真跑：

```
connected: True | joined: True | start: 8 | stop: 1 | 记账: 0.0 | error: 无
收到帧:
  0{"sid":"…","pingInterval":25000,"pingTimeout":20000}
  40
  40/userActivities,
  43/userActivities,0[{"code":0,"msg":"ok","concurrent":1}]        ← 第一次 start 被接受
  43/userActivities,0[{"code":0,"msg":"ok: task没有信息变更"}]      ← 重复 start 的回应
```

结论：**帧已经正确发到服务端并被接受**（`code:0`、`concurrent:1`），
但 75 秒内仍**没有 `r_set` 记账广播**。下一步要确认的是「为什么服务端不记账」：
`url` 里的 `cloudCurriculaId` 是否应该是别的东西、是否要求任务页真的被打开过。

### 4.4 仍未验证 / 已知限制

- **记账仍未验证**：本机三次尝试（房间池 180s、单目标任务模式 150s、页面前端抓帧失败）
  都是 `credited_seconds=0`。参考实现声称任务模式「当场落账 1×」，差异原因未查明
  （怀疑 page URL 的 `cloudCurriculaId` 与班级实际不符，或账号当次不满足记账条件）。
- 需要一次**真实浏览器抓包**（任务页的 WS 帧）来对齐：抓法见 §5。
- 本书 33 个必修组**全部已做过**，且平台留存首条记录 → 「提交未完成」当前为 0 个；
  刷课对这本书只能挂时长（未验证）。

## 5. 下一次该怎么取证（留给后来人）

1. 用 Chrome 登录 U校园 → 进入任意一门课的教程学习页（`pc.html?...`）；
2. F12 → Network → WS → 找到 `unipusio`/`unipusiopoint` 连接 → Messages；
3. 复制 20 秒内的 `start`/`kick` 帧与服务端 `r_set` 帧（脱敏 token）；
4. 拿这些帧对着 `duration.py` 的 `build_task_start_frame` 逐字段比对，
   差异处就是记账失败的原因。


---

## 6. 未激活教材（2026-10-20 真跑暴露）

### 6.1 现象

对「三 B班 · 综合教程3」真交 55 个必修任务，前 6 个全部：

```
UnipusApiError: [ucontent] 业务失败（code=100002）…/newExploration/submit: 没有权限
```

随后全变成 `code=600001/600002 操作过于频繁`（我们连打触发限流）。

### 6.2 原因：这本书**不在书架里**（= 未激活）

| 课程 | 在书架 | activation | 结果 |
| --- | --- | --- | --- |
| 视听说教程2（三B） | ✅ CLASS_COURSE | 0（=已激活） | 可提交 |
| 综合教程2（三B） | ✅ CLASS_COURSE | 0 | 可提交 |
| **视听说教程3（三B）** | ❌ 不在任何分组 | — | **100002** |
| **综合教程3（三B）** | ❌ 不在任何分组 | — | **100002** |

书架（`/api/cmgt/course/my/bookshelf`）只有 4 本 CLASS_COURSE + 2 本 PERSONAL，
教程3 的两本根本不在其中 —— 学生还没输入激活码。未激活的教材，平台对提交一律
返回 `100002 没有权限`（这是权限，不是限流，重试无用）。

### 6.3 现在的处理

- `list_courses()` / 教材树新增 `in_bookshelf` 与 `activated`
  （不在书架 ⇒ `activated=False`；没查书架时保持 `None` = 未知）；
- 控制台作业页每本书名后显示徽标：**已激活 / 未激活**；
- 未激活的书：展开后有醒目提示，行内「提交」按钮**禁用**（title 写明 100002），
  「详情」仍可用；刷课面板的「提交未完成」按钮同样禁用，「刷时长」不受影响；
- 服务层：连续 2 个 `100002` 立即停止本轮提交（不再空打）；
- 限流（600001/600002）立即停止本轮，并提示「建议等 ≥180 秒」；
- 组间间隔默认 20 秒（下限 5 秒）。

### 6.4 需要用户做的事

未激活的教材只能在 U校园网页端**输入激活码**激活（平台侧权限，代码绕不过）。
激活后再刷新控制台，徽标会变成「已激活」，提交才会成功。


---

## 7. 题型与作答方式（2026-10-20，按真实目录统计）

参考实现里 U校园的题型不是"一套题一套接口"，而是**同一条提交 API + 不同的载荷形状**；
每类题在目录节点 `base` 里有明确标识（复合串如 `single-choice,short_answer`）。
本项目已把 `base`/`tab_type` 翻译成中文类型，显示在教材树的「类型」列。

| 类型 | 目录里的 `base` | 服务端有标准答案？ | 我们怎么交 |
| --- | --- | --- | --- |
| 客观题（听力/阅读/词汇） | `single-choice`、`multichoice`、`sequence`、`vocabulary`、`material-banked-cloze` | ✅ | 转发标准答案（已验证 `code=0`） |
| 阅读/内容、学习内容 | `basic-scoop-content`、`rich-text-read`、`text-learn` | —（无判分项） | 按 `submitType=2` 提交记进度 |
| 视频/听力学习 | `video-point-read`、`audio-learn` | —（学习行为） | 同上；时长另走 WS（见 §4） |
| **翻译** | `translation`、`short_answer` | ❌ | 需要自拟文本；可用「占位文本」选项（会得完成分，内容非人所写），或后续接大模型 |
| **写作** | `writing` | ❌ | 同上 |
| 讨论 | `discussion` | ❌ | 同上 |
| **单元测验** | `exit-ticket`（`tab_type=check`） | ✅（测验有标准答案） | 与客观题同一条提交 API |
| 口语 | `role-play`、`oral*`、`dialog-follow`、`ai-spoken` | ❌（客户端自报 record） | `self_report_scores=True` 才会带满分 record；默认关（合规决定） |
| 上传作业 | `multiFileUpload` | ❌ | 参考实现自述未接入，本项目同样不做 |

统计样例（综合教程2 的 325 个任务组）：词汇 47、阅读/内容 40、简答/翻译 39、
视频学习 36、客观题 32、选词填空 23、翻译 22、学习内容 21、口语（情景）10、
排序 8、多选 7、上传 6、写作 2、单元测验走 `check` 分组。

### 7.1 已实现 / 未实现

- 已实现：类型识别（树里 `type` / `type_label` / `needs_answer` / `is_study`）、
  客观题与测验的标准答案转发、学习类 `submitType=2`、占位文本选项
  （`subjective_placeholder`，默认空 = 不发占位）。
- **已实现（2026-10-20 追加）：翻译/写作接大模型作答** —— 勾选「翻译/写作用大模型作答」后：
  1. 只对**服务端没有标准答案**的主观题生成（有标准答案就用标准答案，更准）；
  2. 按题面语言选提示词：含中文 → 翻译成英文；英文题 → 用英语作答；
  3. 生成内容按 `child_count` 拆行，作为 `answer.children[].value` 提交；
  4. 网关偶发返回空串 → 重试 3 次（2s/4s 退避）；仍为空则**跳过该组不提交**
     （空提交会记 0 分，而平台留存首条记录、之后改不了）；
  5. 生成文本写入执行日志（截断）便于人工复查。

  实测：4/4 组都能生成（其中 2 组第一次空响应、重试后成功）；
  真提交一组「简答/翻译」→ `code=0`、服务端接受，`score=[0,0]` —— 主观题是
  **人工/机器混合评分**，提交后要等老师批阅才会出分，不是我们写错了。

- 未实现（需要用户决策）：口语自报满分、上传作业。


---

## 8. 「为什么提交 0 个」与重交开关（2026-10-20）

用户对已激活的「视听说教程2」点「提交未完成（真交）」，结果是
`未完成 0（范围：仅必修）` → 提交 0 个。这不是 bug：

| 事实 | 数值 |
| --- | --- |
| 必修任务 | 33 |
| 其中「未做」（无首交记录） | **0** |
| 已完成 | 33（满分 19、未满分 14） |
| 门户进度 | 0/33 |

即：**平台侧这些任务都有提交记录**，而门户的「通过」判定远比「做过」严格
（未满分的 14 组拉低了通过数）。按平台留存策略（`record_every_submit=false`），
重交不改分，所以默认不重交。

为此加了两个东西：

1. **统计明细**：日志现在直接摊开
   `范围（仅必修）33 组：未做 0，已完成 33（其中满分 19、未满分 14）；本次待提交 0`；
2. **「已完成未满分也重交」开关**（默认关）：打开后待提交变成 14 组
   （`本轮最多 5 组` 会先处理 5 个），日志同时警告「实测重交不改分，仅供排查」。

### 8.1 结论（对用户问题的正解）

- 想把门户进度从 0/33 推上去，**靠重复提交已做过的任务没有证据支持**；
- 真正没做的任务：在「视听说教程3 / 综合教程3」那两本里，但它们**未激活**
  （100002 没有权限）；
- 所以当前账号在这三门已激活课上的进度，已经到 API 能做的边界。


---

## 9. 决定性发现：门户成绩是「两项等权」（2026-10-20）

`POST /api/aca/achievement/queryUserScore`（需宿主四头）直接给出成绩构成：

| 考核项 | 权重 | 实测值 | 逐教材 |
| --- | --- | --- | --- |
| **必修学习时长** | **50%** | `finishProcess = 00:00:00`，**0 分** | 4 本教材 `duration` 全是 `00:00:00` |
| **教程学习成绩**（任务点） | **50%** | `0/204 任务点`，**0 分** | 视听说2 `0/33`、综合2 `0/94`、视听说3 `0/22`、综合3 `0/55` |

`/api/aca/plan/detail` 同时给出标准：必修学习时长 `minHours 0 / maxHours 15~20`（按教材分配）。

### 9.1 这解释了两件事

1. **「完成任务却显示 0/33」不是我们漏交**：门户的任务点通过判定与 ucontent 的组级
   记录不是同一套账（组里有分数、门户仍是 0/204）；而且进度只占一半，
   另一半是**学习时长**，账号目前是 `00:00:00`。
2. **真正能推项目的杠杆是学习时长**（50% 权重）。

### 9.2 但时长仍然刷不动（第三次实测）

| 尝试 | 结果 |
| --- | --- |
| 房间池 kick（cmgt/h5）180 秒 | 入房/kick 全成功，`credited=0`、无 `r_set` |
| 任务模式 start（unipusio，真实任务页）75 秒 | start 8 次、服务端回 `ok`，`credited=0` |
| **房间池 kick 300 秒（5 分钟）** | 14 次 ping/pong、kick 回 `ok: 首次进入房间`，**仍是 `credited=0`、0 条 `r_set`** |

三次都没有任何记账广播。结论：**仅靠 WebSocket 复刻目前拿不到时长**，
差异可能在「浏览器真实页面的计时 SDK 上下文」（taskInfo / 页面可见性 / 前端
`general-timing-sdk` 的 start 参数），需要一次真实页面抓包才能对齐。

### 9.3 现状总结

- 任务点：API 能交的都交了（已激活三本，必修全部有记录）；门户仍 0/204，口径未明；
- 学习时长：0，且三次尝试都无法通过 API 记账；
- 因此**当前无法用本工具把这两门课的进度从 0 推上去**，直到：
  (a) 拿到一次真实页面的 WS 抓包（`unipusio` 的 start 帧 + `r_set`），或
  (b) 用户接受用浏览器真实页面挂机（人工打开页面即可，工具不参与）。


---

## 10. 突破：多房间并发**能记账**（2026-10-20，第四次实测）

前三次都是**单房间**（1 条连接），全部 `credited=0`。这次照参考实现的**房间池**
（服务端按 `(module, moduleGroup)` 成对独立记账）开 6 条并发连接：

| 房间 | 记账 | r_set 条数 |
| --- | --- | --- |
| course/h5 | 95s | 14 |
| homework/h5 | 95s | 14 |
| tla/h5 | 85s | 13 |
| ucmg/h5 | 85s | 13 |
| cmgt/h5 | 75s | 12 |
| studio/h5 | 74s | 11 |
| **合计（150 秒）** | **509 秒** | 77 |

结论：**单房间不记账，多房间才有 `r_set`**。150 秒 → 509 秒（约 3.4×，
前 60 秒有起步坡）。控制台里真跑 2 分钟 → **239 秒（r_set 50 条）**。

### 10.1 已落地

- `duration.build_room_pool(rooms)`：按参考实现顺序（先 group 后 module）生成房间池，
  上限 60、实测安全区 20；
- `plan_duration_pool` / `run_duration_pool`：默认干跑；真跑时每房间一条连接
  （各自 kick 一次 + 20s 心跳），汇总 `credited_seconds` 与 `r_set`；
- 刷课面板新增「**刷时长并发数**」（= 同时开的连接数/房间数，默认 6，可选 2~60，
  内置 2/4/6/8/10/12/16/20 预设；>20 会提示「超过实测安全区、可能握手被拒」）；
  时长模式改走房间池；
- 日志逐房间列出记账秒数。

### 10.2 仍未解决：门户的「必修学习时长」仍是 00:00:00

房间池是**账号级** `(module, moduleGroup)` 记账（载荷里没有课程/分组 ID），
门户的「必修学习时长」是按**教材/任务**归集的另一套账。实测房间池记账 509 秒后，
门户仍是 `00:00:00`。参考实现也明确写过这条限制，并指出门户那半边要看
`/api/aca/achievement/queryUserScore`。

任务模式（`unipusio` + 真实任务页 URL）才是往门户那套账里写的路径，但我们发的
`start` 只收到 `ok: task没有信息变更`、没有 `r_set` —— 还差一次**真实页面抓包**
（`start` 帧的 `url`/`tag` 逐字对照）才能对齐。

## 10. 复测（2026-11-16）：刷满 42 分钟，门户仍是 0/33

用控制台「只刷时长」跑了 10 分钟 × 6 房间（`rooms=6`，`confirm=true`）：

```
18:26:18  开始（视听说教程2，261 组 / 必修 33）
18:36:19  房间池：连接 6 / kick 6；记账 2569 秒（r_set 283 条）
          ucmg/h5 425s · homework/h5 415s · course/h5 425s
          tla/h5 445s · studio/h5 445s · cmgt/h5 414s
```

**时长侧确认有效**：账号级记账 2569 秒 ≈ 42.8 分钟，10 分钟拿到 4.3 倍。

**门户侧完全没有动**（同一次会话内回读）：

```
课程 20001188271 · 大学英语I（三）B班 · 视听说教程2
  门户 finishPointNum / totalPointNum = 0 / 33
  必修 33 组：全部 finished=true（都有 first_pass 记录）
             按逐项 0/1 统计：19 组满分或无数值、14 组未满分
             其中 ≥60% 的组：0 个（平台 score_pct 语义不可靠，见 §2.1）
```

结论（与 §2.3、§8.1 一致，证据更硬）：

1. **刷时长不会移动门户进度条**。房间池记的是**账号级**时长，
   门户 `finishPointNum` 记的是**班级任务点完成数**，两套账不互通；
2. 33 个必修组里 19 个在 ucontent 侧已是满分/内容组，门户仍算 0 ——
   说明门户判定不是读 ucontent 的组分数；
3. 想推 0/33 只能让「**每个任务点在班级口径下**被记为完成」，
   对应任务模式（`run_task_duration` + 班级页 URL）—— 该链路
   §2.2 实测 `credited_seconds=0`，**尚未证实可行**；
4. 另有 14 个组本质上没满分（部分含口语录音组，需真实录音），
   即使口径对齐也不会自动通过。

## 11. 复测（2026-12-01）：账本里只有 2 秒，房间池确实不落教材时长

新增 `kedaibiao action unipus progress course=<课程号>` 把三套口径并排打出来，
实测（视听说教程2，B 班）：

```
门户进度（任务点口径）   0/33
教材必修组              33 组
已完成（有首交记录）     33 组
满分或内容组            19 组
未满分                 14 组

逐教材（成绩账本）
视听说教程2            任务点 0/33    学习时长 00:00:02   得分 0.0   百分比 30.0
视听说教程3            任务点 19/22   学习时长 00:00:00   得分 73.2  百分比 20.0
综合教程2              任务点 0/94    学习时长 00:00:00   得分 0.0   百分比 30.0
综合教程3              任务点 0/55    学习时长 00:00:00   得分 0.0   百分比 20.0
```

两个硬结论：

1. **房间池刷的 2526 秒，教材时长只涨到 2 秒** —— 账号级时长与教材时长
   确实不互通，§10 的判断这次有了账面数字；
2. **门户任务点本身是能走的**：同一账号的「视听说教程3」是 19/22（73.2%）。
   说明 0/33 不是接口坏了，而是那 33 个必修组与门户的通过判定不是一套账。

## 12. 页面级「挂机」的可行性（同日结论：暂不可行）

想让时长真正落到教材上，唯一的正路是**让平台的教材页自己上报**（页面里
有学习时长心跳）。试过两条注入：

- 注入浏览器 cookie（含 `.unipus.cn` 的 `jwt` 与 sso 的 `TGC`）→ 页面仍跳
  `Unipus-欢迎登录`；
- 额外注入 ucontent 的鉴权头 `x-annotator-auth-token`（API 调用确实靠它，
  目录接口可用）→ 页面**仍然**跳登录页。

说明 ucontent 的**页面**守卫不是看这两个，而是另有一套会话（页面自己的
登录态）。所以：

- 想让「挂机刷时长」真的有效，需要**一个真正登录过 ucontent 的浏览器会话**
  （有头浏览器人工登入一次，或由用户提供该域的 cookie）；
- 在这之前，`unipus duration`（房间池）只能记账号级时长，
  **不要用它来推教材时长**。

## 13. 对照实验（2026-12-01）：挂机上报时间**对教材时长无效**

同一门课、同一个账号，跑前跑后各读一次成绩账本：

| 模式 | 时长 | 连接 | 记账（账号级 credited） | 教材时长 | 门户进度 |
| --- | --- | --- | --- | --- | --- |
| 基线 | — | — | — | 视听说教程2 = **00:00:02** | 0/33 |
| 房间池 | 180s（6 房间） | 成功 | **506 秒** | **仍是 00:00:02** | 仍 0/33 |
| 任务模式 | 150s（1 目标） | 成功 | **0 秒** | **仍是 00:00:02** | 仍 0/33 |

结论（这次是账面数字，不是推测）：

1. **房间池**确实能让账号级时长涨（180s 跑了 506s，4.2× 放大），但平台
   **不把它算进教材/成绩账本** —— 教材时长纹丝不动；
2. **任务模式**连账号级都是 0（与之前两次实测一致），`warnings` 里本来就写着
   「任务模式的记账尚未验证」；
3. 所以「挂机刷时长」对 U校园 AI 版**不成立**：时长是按真实页面行为
   （视频播放、阅读停留等）归集的，心跳/WebSocket 不上账。

要真让时长涨，只有两条：
- 人真的在页面里学（或让页面自己上报 —— 但页面需要一套我们注入不进去的会话，见 §12）；
- 接受它只记账号级、不影响教材与成绩。

## 14. 无头浏览器「实际学习」的进展（2026-12-01）

结论先行：**登录与页面级会话已经打通，但学习播放器还没拿到**。

### 已经打通的（关键技术点）

1. **无头浏览器能真登录** `https://uai.unipus.cn/portal/sso/login`：
   - 表单要等渲染（约 5–7s），选择器用 `input[type=text]` 而不是
     `input[name=username]`（后者匹配不到，会误判成 no-form）；
   - 输入必须用 **React setter**
     （`Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set`）
     再 dispatch `input`，否则受控组件收不到值，提交后仍停在登录页；
   - 提交按钮是 `.usso-login-btn`，点完直接跳 `https://uai.unipus.cn/portal`。
2. **登录后 ucontent 的会话是自动种上的**：再开 ucontent 页面时，
   cookie 里多了 `ucontent` / `sessionid` / `csrftoken` —— 之前用
   `capture` 拿到的 cookie 里没有这三项，所以那时必然被踢回登录页。
   （这条修正了 §12 的结论：不是「注入不进去」，而是**注入的那份缺会话**。）

### 还差的

3. **裸开 `pc.html` 不行**：即使已登录，页面停在
   「程序正在初始化，请耐心等待 / undefined」；控制台是干净的
   （无异常、无 4xx），但打印 `appName: ========>`、`user: ========>`
   都是空 —— 说明 `pc.html` 要靠门户**传参**（token/appName 等），不能裸开。
4. **真实学习入口在门户**：
   `https://uai.unipus.cn/app/cmgt/course-management` → 点教程卡 →
   `https://uai.unipus.cn/app/cmgt/resource-detail/<resourceId>`
   （页内有「教程学习 / 教程目录 / 开始学习 / 学习记录」）。
   点「开始学习」**当前页不跳转**，大概率是开新标签页或新窗口 ——
   下一步要在 CDP 里开 `Target.setDiscoverTargets` 抓新 target 的 URL。

### 下一步（照这个顺序做）

1. 登录后进 `resource-detail/<id>`，监听 `Target.targetCreated` 拿播放器 URL；
2. 在播放器页挂机，抓含 `progress/study/duration` 的请求，确认平台自己在上报；
3. 只有在「页面自己上报 + 成绩账本 duration 真的涨」同时成立时，才算
   页面级挂机可用；否则仍应回到「时长不可刷」的结论。

> 注意：`resource-detail/20000943872` 是「大学英语I（二）B班」下的视听说教程2，
> 与前面按课程号 `20001188271`（B3 班）统计的**不是同一门课**，两者别混。

## 15. 决定性实验（2026-12-01）：真页面挂机也**不累积时长**

§14 的下一步做完了：从门户点任务项，**真的**进了带完整参数的教材页。

### 怎么进的（这就是缺的那一环）

`uai.unipus.cn/app/cmgt/resource-detail/<resourceId>` → 点 `Unit 1` →
点任务项（如 `Learning objectives`）→ **页面自己跳到**：

```
https://ucontent.unipus.cn/_explorationpc_default/pc.html
    ?cid=1581876312442962069
    &theme=3264FA
    &aitutorialId=25556
    &cloudCurriculaId=264706      ← 注意：和裸开时的 342051 不同
    &source=cloud&courseResourceId=...
```

关键参数是 **`aitutorialId` / `cloudCurriculaId` / `theme`** —— 裸开 `pc.html`
时没有这些，所以停在「初始化 / undefined」。

### 进去之后发生了什么（挂机 180 秒）

| 时间 | 请求 |
| --- | --- |
| 5s | `POST /course/api/v3/newExploration/submit`，`submitType: 2`，`quesDatas: []`（学习类任务无题） |
| 7s | `GET /course/api/v2/course_progress/<实例>/<单元>/<open_id>` ×3（新发现的进度接口） |
| 7s → 180s | **零上报**（175 秒里一条都没有） |

### 结论

**挂机不累积时长**，这次是在「真登录 + 真页面 + 带参进入」的条件下验证的：

- 平台只在**打开/提交任务的那一刻**记一次事件；
- 之后没有心跳、没有周期上报，页面停着不会让时长增长；
- 所以房间池（§13）、任务模式（§13）、页面挂机（本节）三条路**都不累积时长**。

理论上还剩一种可能：**反复打开任务**让每次都记一次（未验证）。但那已经
不是「挂机」，而是模拟点击循环，收益与风险都要另算，不建议默认开启。

## 16. 第三口径：按单元的 `course_progress`（2026-12-01）

`GET /course/api/v2/course_progress/{实例}/{单元}/{open_id}` 对 **6 个单元全部**
`code=0 success`，返回结构是两个层次：

```json
{"rt": {"active": 1, "compile": 0, "css": 1,
        "flag": "{\"sdk\":0,\"lastSubmit\":0}", "last_...": ...},
 "<组ID>": {"lcs": true, "nad": true, "ntc": true, "res": false, "rms": true},
 ...}
```

关键在两点：

1. 单元级的 `flag.lastSubmit` 是 **0** —— 平台在「单元」这一层没有任何提交记录；
2. 每个组的五个布尔位里，`lcs / nad / ntc / rms` 都是 `true`，**只有 `res` 是 `false`**。

而同一批组在 `progress/v2`（按任务组）里是 `finished=true`。

### 三个口径并排

| 口径 | 位置 | 结果 |
| --- | --- | --- |
| 按任务组 | `progress/v2` | 必修 33/33 `finished=true` |
| 按单元 | `course_progress` | `lastSubmit=0`，每组 `res=false` |
| 门户任务点 | 课程绑定 `finish_point_num/total_point_num` | **0/33** |
| 总评 | `lsa-sc/student/score/user-score` | **7.3 / 100** |

**推论（待确认）**：`res` 很可能就是「结果/提交」判定位 —— 它一路 false，
与门户 0/33 一致；而 `finished=true` 只表示「本组任务已走完流程」，不等于
「平台认为你交了」。这解释了为什么刷时长、刷任务都不推门户进度条：
**推的是 `finished`，门户看的是 `res` / 任务点。**

下一步要验证的是：什么样的动作会让 `res` 变 true（真提交一次试试），
以及 `res` 变 true 之后门户任务点会不会跟着 +1。

## 17. 真提交一次，验证 `res` 是不是「提交判定位」（结论：**不是**）

顺手做了 §16 的待验证项：挑一个未满分的必修组
（`Learning objectives`，组 `6f917c7d1d32d9d`）**真提交**了一次。

```
提交结果：dry_run=false, submitted=true, ok=true, server_finish=true,
          first_pass=1796120600
progress/v2：前 {finished: True, full_marks: False}
             后 {finished: True, full_marks: False}   ← 没变
course_progress：该组 res=None，单元 flag.lastSubmit 仍是 "0"
```

**所以 §16 的推论被否掉了**：`res` / `lastSubmit` 与「任务组提交」无关 ——
真提交成功后它们纹丝不动。`res` 不是提交判定位。

目前知道的只是：`res` 对那些组**没有条目**（None），不是 false；
真正派生出 `0/33` 的应该是**考核方案里的任务点定义**
（`lsa-sc/student/plan/detail` 的 `categories`，含 `TEXTBOOK` 等类别）。

### 下一步

拿 `plan/detail` 的 `categories[].items` 明细，去对「33」这个数字：
- 是「方案里定义的必修任务点总数」？
- 还是「教师端布置、学生端只读」的另一套？

对上了，才知道门户进度条该由什么动作推动；对不上就说明它压根不是学生能推动的指标。

## 18. 题目链路实测（2026-12-01）

取题 / 取标准答案在**真实客观题组**上验证通过：

```
Exercise 1  type=single-choice → 2 题 / 2 答案
Exercise 2  type=single-choice → 1 题 / 1 答案
```

用法要点（踩过的坑）：

- `fetch_questions` / `fetch_standard_answers` 要传 **`Assignment(remote_id=...)`**，
  传字符串会报 `'str' object has no attribute 'remote_id'`；
- `Assignment.remote_id` 必须是 `实例ID/分组ID`（分隔符是**斜杠**）；
- `Question` 对象的字段名不是 `index`（模型里另有其名），取值前先看
  `kedaibiao/core/models.py`，别照猜。

也就是说「取题 → 取标准答案 → 构造提交 → 真提交」这条链路，前面三段
（取题、取答案、构造）都已在真实数据上跑通；最后一段「真提交」也在
§17 用一组 `Learning objectives` 验证过（`submitted=true, server_finish=true`）。

至此 U校园 AI 版这一轮能测的都测完了，结论汇总：

| 能力 | 状态 |
| --- | --- |
| 取题 / 取标准答案 | ✅ 实测 2 题/2 答案、1 题/1 答案 |
| 构造提交计划（干跑） | ✅ `can_submit=true` |
| 真提交任务组 | ✅ `submitted=true`、回读 `server_finish=true` |
| 作业清单（含待作答/批阅中/已批阅） | ✅ 12 条已批阅全列出 |
| 考试列表 | ✅ 1 条 iTEST 单元作业（12-07 截止） |
| 新版成绩 / 考核方案 | ✅ 总评 7.3 / 系统默认方案 |
| 完成进度（三口径） | ✅ 已并排展示 |
| 刷时长（房间池/任务模式/页面挂机） | ❌ 三条路都不累积 |
| 门户任务点 0/33 | ⚠️ 与 `progress/v2` 的 33/33 不是一套账，来源待定 |

## 19. 找到时长的独立统计字段：`course_progress.rt.duration_time`

按「时长可能是独立统计」的思路，把 25 个接口的**响应体**全抓了一遍
（`Network.getResponseBody`），发现唯一带时长字段的是按单元接口：

```
GET /course/api/v2/course_progress/{实例}/{单元}/{open_id}
→ {"code":0,"msg":"success",
   "rt":{"duration_time": 0, "active":1, "flag":"{\"sdk\":0,\"lastSubmit\":0}", ...}}
```

**这就是时长的独立统计口径**：

| 位置 | 字段 | 含义 |
| --- | --- | --- |
| `course_progress`（按单元） | `rt.duration_time` | **该单元的学习时长**（秒） |
| 成绩账本 `queryUserScore` | `books[].duration` | 教材级汇总（我们看到的 00:00:02） |

实测这门课 6 个单元读出来 `duration_time` 全是 **`null`**（= 无记录，
不是 0），`active` 都是 1。也就是说：**账号在单元维度上一秒都没被记过**。

### 这解释了所有前面的现象

- 房间池刷的 506 秒 → 落不进 `duration_time`；
- 任务模式 0 秒；
- 页面挂机 175 秒零上报 —— 当时没检查这个字段，但既然没有周期上报，
  服务端也不会自己累加；
- 账本里的 `00:00:02` 是另一个来源的汇总值。

### 下一步（决定性实验）

打开某个单元的真实 `pc.html`（带参那种），**挂 3 分钟以上**，
期间每 30 秒读一次该单元的 `duration_time`：

- 如果它开始增长 → 时长由页面活跃度在服务端累加，页面挂机**可行**；
- 如果始终 `null` → 时长需要更真实的交互（播放视频/翻页/作答），
  纯挂机彻底不可行。

这个实验很便宜，但需要 3 分钟以上的持续观察，留到下一轮做。

### §19 的决定性实验（已做）

真登录 → 门户 → 教程详情 → Unit 1 → 点任务 → 进入**带参**的 pc.html，
挂 211 秒，每 30 秒读一次该单元的 `duration_time`：

```
起始 None
 30s → None    120s → None
 60s → None    150s → None
 90s → None    181s → None
               211s → None
```

**结论：页面挂机也不累积时长。** 至此四条路（房间池 / 任务模式 /
页面挂机 / 真页面长挂）全部实测不累积，`duration_time` 始终 `null`。

时长是按**真实交互**（视频播放进度、翻页、作答等）由服务端记的，
任何形式的「空转」都不会产生记录。

> ⚠️ **2026-12-02 修正**：本节当时的结论建立在 `course_progress.rt.duration_time`
> 上；后来发现**这个字段不是学习时长**（详见 §22）。页面「学习记录」的真实时长在
> `/api/tla/learningDetail/studyRecord/*`，且页面计时 SDK 的 `start`/`stop` 会以
> 1× 实时记入它。因此「空转完全不产生记录」的结论**对 studyRecord 不成立**；
> 房间池不计入 studyRecord 这一点仍然成立。

## 20. 视频任务真实播放 240 秒 —— duration_time 仍然不增长（2026-12-01，决定性）

结论先行：视频**真播了**（`currentTime` 从 0 涨到 228s），但 `rt.duration_time`
**全程 `None`**。这是「刷时长」最后一种可能的实测结果 —— 也不成立。

### 实验目标

验证「视频播放进度是否会写入 `course_progress.rt.duration_time`」。
[§19](unipus-brush.md#19-找到时长的独立统计字段course_progressrtduration_time)
已经把时长的统计口径定位到该字段，剩下唯一没测的就是**真实播放**。

### 实验对象

| 项 | 值 |
| --- | --- |
| 班级 / 课程 | 大学英语I（三）B班 · 新标准大学英语（第三版）视听说教程2 |
| `course_id` | `20001188271` |
| 实例 | `course-v2:7622d13d30022e6+nsce_3_vls_2+20240227` |
| 单元 | `Get your foot in the door`（单元 ID `6f917c7d1002d9d`） |
| 视频组 | `Taking notes with symbols and abbreviations`（组 ID `6f917c7d1252d9d`），类型 `video-point-read`，**非必修** |

### 怎么进的：`page_base` + hash 路由，直接打开

任务页 URL 由课程树的 `page_base` 拼出。`page_base` 自带这些参数：

```
?cid=1581876312442962069
&cloudCurriculaId=342051
&source=cloud
&courseResourceId=20001188271
```

再拼上 hash 路由 `#/<实例>/courseware/<单元>/<micro>/<分组>`：

```
#/course-v2:7622d13d30022e6+nsce_3_vls_2+20240227/courseware/6f917c7d1002d9d/<micro>/6f917c7d1252d9d
```

**直接打开即可**，不需要再从门户逐级点击（[§14](unipus-brush.md#14-无头浏览器实际学习的进展2026-12-01)–[§15](unipus-brush.md#15-决定性实验2026-12-01真页面挂机也不累积时长) 那条「门户 → 教程详情 → 点任务」的路子这次没走）。

> 对齐说明：上一轮（turn 100）用的是 `resource-detail/20000943872`，那是
> **另一班级（264706）的同一本教材**，与本轮按 `course_id=20001188271` 轮询的
> 课程**不是同一个班级页面**。本轮已对齐到同一班级。

### 浏览器参数：修掉上一轮的 `paused=true`

无头 Chrome，在常规参数外额外加两条：

```
--autoplay-policy=no-user-gesture-required
--mute-audio
```

先**真实登录** AI 版登录页，再直接导航到上面的任务页。

### 播放证据：确实在播（不是「以为在播」）

```
<video> readyState = 4          // 有足够数据可以播
        duration   ≈ 279s

v.muted = true; v.play()
paused             = false      // 上一轮这里是 true
currentTime        : 0 → 228s   // 240 秒观察窗口内，约 1× 速率
```

`currentTime` 持续增长到 228s，说明是**真的在解码播放**，不是摆设。

### 时长读数：240 秒里每 20 秒读一次，全程 `None`

读的是：

```
GET /course/api/v2/course_progress/{实例}/{单元}/{open_id}
→ rt.duration_time
```

| 观察点 | `rt.duration_time` |
| --- | --- |
| 起始 | `None` |
| 20s → 240s（每 20 秒读一次） | **全部 `None`** |

两个必须交代的对照点，排除「假阴性」：

1. **读的是同一单元**（`6f917c7d1002d9d`），不是别的单元；
2. **`open_id` 一致** —— 页面自己请求里用的，和我们轮询用的，是同一个：

```
页面自己请求里用的 open_id：0ce9c5d55318412f914a1d4c1ab7ce30
我们轮询用的      open_id：0ce9c5d55318412f914a1d4c1ab7ce30   ← 同一个
```

### 视频播完后页面自动提交了什么

捕获到一次 `POST /course/api/v3/newExploration/submit`，请求体原文：

```json
{"quesDatas":[],"groupId":"6f917c7d1252d9d","isCompleted":[],"thirdPartyJudges":"[]","submitType":2,"hideLoading":true,"associationGroupId":"","courseId":"course-v2:7622d13d30022e6+nsce_3_vls_2+20240227","openId":"0ce9c5d55318412f914a1d4c1ab7ce30","version":"default"}
```

三个要点：

- **没有任何时长字段**（没有 `duration` / `durationTime` / `seconds` 之类）；
- `isCompleted` 是**空数组** —— 连「已完成」都不带；
- `submitType = 2`，与 [§15](unipus-brush.md#15-决定性实验2026-12-01真页面挂机也不累积时长) 看到的纯学习组提交一致。

### 提交之后再读

| 口径 | 结果 |
| --- | --- |
| 6 个单元的 `duration_time` | **仍然全部 `None`** |
| 成绩账本「必修学习时长」· 视听说教程2 | **仍是 `00:00:02`** |

### 页面全程没有「上报学习时长 / 心跳」接口

把性能条目录到的请求过一遍，只有这几类：

- `GET /course/api/v2/course_progress/...`（**读**，不是写）
- `v3/content`
- 视频 `mp4` 本体
- 笔记接口
- 最后一次 `POST /course/api/v3/newExploration/submit`

**一条「上报学习时长 / 心跳」的接口都没有。** 也就是说：即使视频真的在播，
页面自己也没把播放进度发给服务端 —— 服务端自然无从累加。

### 结论

**视频真实播放也不产生 `duration_time`。**

把五条路并排放一起（全部实测，没有一条是推测）：

| 路径 | 证据 | 结果 |
| --- | --- | --- |
| 房间池 | 180s 跑出账号级 506 秒（[§13](unipus-brush.md#13-对照实验2026-12-01挂机上报时间对教材时长无效)） | 只进账号级，教材时长不动（仍 `00:00:02`） |
| 任务模式 | 150s，`credited_seconds=0`（[§13](unipus-brush.md#13-对照实验2026-12-01挂机上报时间对教材时长无效)） | 无效 |
| 页面挂机 | 175 秒零上报（[§15](unipus-brush.md#15-决定性实验2026-12-01真页面挂机也不累积时长)） | 无记录 |
| 真页面长挂 211 秒 | 每 30 秒读一次（[§19](unipus-brush.md#19-找到时长的独立统计字段course_progressrtduration_time)） | 始终 `null` |
| **视频真实播放 240 秒** | 真播 0 → 228s，播完还自动提交了（本节） | 始终 `None` |

所以：**「挂机 / 播放刷教材时长」在客户端层面无法实现**。时长由平台按**真实学习
行为在服务端记账**，而当前没有可用的客户端写入通道 —— 页面自己都不上报，
我们能注入的接口里也没有这个字段。

### 顺带纠正上一轮的两处实验缺陷

1. **上一轮的视频其实没播**：元素 `paused=true`，`v.play()` 被自动播放策略拦掉了，
   那次「视频播放」的结论不成立。本轮加 `--autoplay-policy=no-user-gesture-required`
   之后 `paused=false`、`currentTime` 真涨，才算真的播过。
2. **上一轮打开的不是同一个班级页面**：用的是 `resource-detail/20000943872`
   （班级 264706 的同一本教材），与按 `course_id=20001188271` 轮询的课程不是一套。
   本轮用 `page_base` 拼出 URL 直接打开，页面与轮询对象已对齐。

### 建议

刷时长这条线**彻底结案，不要再投入**。`duration_time` 的字段位置与读取方式
（`GET /course/api/v2/course_progress/{实例}/{单元}/{open_id}` → `rt.duration_time`）
保留在 [§19](unipus-brush.md#19-找到时长的独立统计字段course_progressrtduration_time)，
需要读数时照着读即可；但不要再指望用任何客户端手段让它增长。

> ⚠️ **2026-12-02 修正**：本节结论同样是拿 `duration_time` 当学习时长得出的。
> 真正的学习记录在 `/api/tla/learningDetail/studyRecord/*`，页面计时 SDK（以及
> 按同一协议复刻的客户端）**确实能增长它**，实测 130s→131s、60s→61s（见 §22）。
> 所以「视频真播也不计时 / 刷时长不可行」**不成立**；§20 其余事实（视频确实真播、
> 页面确实没有向 `duration_time` 写任何东西）保留。

## 21. 修正 §17：真提交**必修**组会推进门户任务点（+1，账本 1~3 分钟可见）

§17 的结论「真提交也不推进度」**判读位置错了**：当时只回读了 `progress/v2`
（提交前后都是 `finished=true`，看不出变化）和 `course_progress` 的单元级 `res`
（与任务组提交无关），**没有读成绩账本** `lsa-sc/student/score/user-score`；
而门户的「教程学习成绩（任务点）」就在账本里。另外 `courses.finish_point_num`
是**缓存值**（提交后仍显示 1/33），也不能拿来即时判断。

### 实测（2026-12-01，同一账号、同一门课）

课程 `大学英语I（三）B班 · 新标准大学英语（第三版）视听说教程2`（`20001188271`）。

| 时间 | 动作 | 组 | 必修 | 账本「教程学习成绩」 |
| --- | --- | --- | --- | --- |
| 18:23 | 真提交 text-learn「Learning objectives」（Horns of a dilemma） | `6f917c7d1d32d9d` | ✅ | 当时只回读了 `progress/v2` / `res`；19:07 账本读到 **1/33**（推断这 +1 来自它） |
| 19:12 | 页面播放后自动提交「Giving a group presentation」 | `6f917c7d1352d9d` | ❌ | **1/33 不变** |
| 19:34 | 真提交 video「Identifying consequences」（Horns of a dilemma） | `6f917c7d1f12d9d` | ✅ | **1/33 → 2/33**（19:35 读到） |
| 19:39 | 真提交 text-learn「Learning objectives」（Time off） | `6f917c7d2182d9d` | ✅ | **2/33 → 3/33**（19:42 前后读到；19:40 那一刻仍是 2） |

两次真提交的回读都是 `submitted=true`、`code=0`、`server_finish=true`，
`first_pass` 被更新成提交时刻。

### 结论

**门户「教程学习成绩（任务点）」随真提交递增：每真提交一个必修组 +1**，
约 1~3 分钟内在账本可见；**非必修组不算**（19:12 那次没动）；干跑不算。
（这里只陈述实测到的增量关系，不推断历史 33 组为何从 0 起算 —— 那需要另一套口径证据。）

同一批观测里被排除/确认的四个口径：

| 口径 | 提交后的表现 | 能不能用来判断 |
| --- | --- | --- |
| `progress/v2` 的 `finished` | 提交前后**都是 true** | ❌ 本来就 true，看不出变化 |
| `course_progress` 单元级 `res` | 不变 | ❌ 单元级状态，与任务组提交无关 |
| `courses.finish_point_num` | 提交后仍 1/33 | ❌ 缓存值，滞后 |
| **成绩账本 `user-score`** | **每次 +1** | ✅ 唯一可靠口径 |

读法（只读，任何时候都能复核）：

```text
POST /api/lsa-sc/student/score/user-score   {"courseInstanceId": 342051, "classId": "1581876312442962069"}
→ value.templateScoreList[] 里 name="教程学习成绩"
  · finishProcess            = "22/149 任务点"（全部教材合计）
  · businessScoreList[].process = 逐教材任务点（视听说教程2 = 3/33）
```

> 本次采样里合计分母从 `204` 变成 `149`：因为「综合教程3」的 `process` 变成 `--`
> （该教材不再计入本次方案），`33 + 22 + 94 = 149`。逐教材的分子才是要看的 1→2→3。

### §17 为什么错

§17 的实验本身没做错（提交确实成功），错在**判读位置**：它去看「提交有没有改变
`progress/v2` / `res`」，而这两者本来就不反映门户任务点。要判断门户进度，必须读
成绩账本；只看 `progress/v2` 就会得出「提交没用」的错误结论。

### 对「刷课 / 刷进度」的含义（重要）

- 推进门户进度条的实测做法是**逐组真提交必修组**，不是刷时长；
- 本账号视听说教程2 的 33 个必修组在 `progress/v2` 里**全部** `finished=true`
  （`first_pass` 有值，最早的是 2026 年 5 月），而账本只认「真提交」——
  所以按 `finished` 跳过的批量提交（`skip_done=True`）**一组都不会交**，
  永远推不动任务点；
- 要推任务点，需要「按任务点推进」模式：**不按 `first_pass` 跳过、强制重交必修组**，
  每交一组 +1；
- 本次只实测了 3 组（0→3，其中 18:23 那组是间接归因）。按用户要求**先停在这里**：
  剩余 30 组未执行，代码也**没有改动**（本轮只记录结论）。

## 22. 真正的学习时长接口：页面「计时 SDK」→ 学习记录 studyRecord（2026-12-02）

**结论先行：找到了，而且实测能记账。** 之前的「duration_time 始终 null / 刷时长不可行」
是**读错了字段**——页面真实的学习计时走两条 WebSocket：一条计时（`userActivities`），
一条视频打点（`ucourse_videotag`）；真正把秒数落下来的读接口是门户的
`/api/tla/learningDetail/studyRecord/*`，不是 `course_progress.duration_time`。

### 一、写：页面「计时」SDK 的协议（2026-12-02 抓包原文）

任务页会加载：

```text
https://ucontent.unipus.cn/unipusio/sdk/realtime-sdk.js   ← 页面源码里叫「计时文件」
```

它初始化 `realtime.configTimeline({wsURL:"https://ucontent.unipus.cn", openId, token,
client, timeout:1800}, {module, moduleGroup, url, tag1, tag2, tag3})`，内部用
socket.io v2（engine.io v3）连一条 WSS：

```text
wss://ucontent.unipus.cn/unipusio/?uuid=<open_id>&token=<annotator token>&EIO=3&transport=websocket
```

入房与上报帧（`<micro>` 是单元下的 micro id，**不是单元 id**）：

```text
40/userActivities?uuid=<open_id>&token=<token>

42/userActivities,0["start",{"module":"<组id>","moduleGroup":"<课程实例id>","client":"pc",
  "url":"<当前任务页URL>","tag1":"<单元id>","tag2":"<micro>",
  "tag3":"{\"microBlock\":\"<单元id>/<micro>\",\"version\":\"1\",\"source\":\"ucontent\"}",
  "timer":1796200293859}]

42/userActivities,1["stop",{…同上…,"timer":1796200354010}]
```

服务端 ack：

```text
43/userActivities,0[{"code":0,"msg":"ok","concurrent":1}]    ← start 被接受
43/userActivities,1[{"code":0,"msg":"ok"}]                    ← stop 被接受
```

**记账 = `stop.timer - start.timer`，1× 实时**（不是倍速）。`client` 由页面 URL 的
`source` 决定：`source=cloud` → `getPlatformSource()==3` → **`client="pc"`**；
`vetc`→`vetc-pc`、`utalk`→`utalkpc`、其余兜底 `U校园pc`。

### 二、读：学习记录接口（近实时）

门户「学习记录」用的是这一套（`jwt` + 宿主四头；`appUserId`/`ssoId` 从会话取）：

```text
GET /api/tla/learningDetail/studyRecord/unitTaskSituation
    ?nodeId=<单元id>&id=<courseResourceId>&appUserId=<app_user_id>&ssoId=<open_id>
→ value.list[] 递归；role=="group" 的叶子带：
  {"nodeId":"6f917c7d1492d9d","name":"Learning objectives","duration":131,"finishProgress":null}

GET /api/tla/learningDetail/studyRecord/totalAndUnitSituation/?id=<courseResourceId>&appUserId=<app_user_id>
→ value.totalDetail {finishProgress, duration} + value.unitList[]{duration,…}
```

**逐组 `duration` 是近实时的**（会话结束后几秒到一分钟内可见）；而
`totalAndUnitSituation` 与成绩账本「必修学习时长」是另一套**滞后聚合**（本次实测始终
`00:00:02`，没有跟着变），所以不要拿它判断刚才的计时有没有生效。

### 三、实测证据链

| 时间 | 动作 | 服务端 | 学习记录读数 |
| --- | --- | --- | --- |
| 15:48–15:50 | 真页面打开任务页，SDK 自动 start/stop（115.5s） | `code:0 ok` | Unit 1 组出现非零 duration |
| 15:54–15:56 | **Python 客户端**复刻协议，130s（Unit 2 / 组 `6f917c7d1492d9d`） | `code:0 ok` | **`duration: 131`** |
| 16:32–16:33 | Python 客户端 60.15s（Unit 3 / 组 `6f917c7d18e2d9d`） | `code:0 ok` | **`duration: 61`**（立即） |
| 16:56–16:58 | 动作 `unipus study` 30s（Unit 4 / 组 `6f917c7d1d32d9d`） | `code:0 ok`（ack 2/2） | **31s → 62s（+31）**，等待 8s 后取样 |

两次 Python 会话与一次动作会话的读数都和会话秒数一一对应（130→131、60→61、30→+31），
说明：**协议复刻正确、记账 1× 实时、归到 `module`（任务组）上**。

> ⚠️ **读数有传播延迟**：动作里「停完立刻读」曾只看到 `+1`，约 60 秒后才看到正确的
> `31`。所以读学习记录要**轮询等待**（动作里最多等 90 秒、每 8 秒读一次），
> 不要拿「停完那一瞬间的值」下结论。

### 四、此前结论的修正（重要）

- **§19/§20 的 `course_progress.rt.duration_time` 不是学习时长**：
  - 3 段式 `/course_progress/{实例}/{单元}/{open_id}` 现在返回 `code=2 No User`；
  - 4 段式 `/course_progress/{实例}/{单元}/{open_id}/default` 返回 `duration_time: 0`
    （还有 `leafs[].duration`、`micros`），但**它不随计时会话变化**；
  - 课程级 2 段式的 `duration_time` 恒为 `null`。
  两个都不是页面「学习记录」用的那个数。
- **§20「视频真播也不计时」需要收回**：视频真播时页面确实在计时（`userActivities`），
  也发视频打点（`ucourse_videotag` 的 `playPoint` 每 10 秒一批，服务端回
  `send kafka success`）；只是这些数写在 studyRecord，不写 `duration_time`。
- **房间池（`/unipusiopoint/`）仍然只记账号级**：本次实测成绩账本「必修学习时长」
  始终 `00:00:02`，与 §13 一致 —— 那是另一套账，不要混。
- 所以：**「刷时长不可行」撤回。正确说法是：任务模式（页面计时协议）1× 实时可记；
  房间池/纯挂机不落学习记录；`duration_time` 这个字段本身不可作判据。**

### 五、对「刷课 / 刷时长」的含义

- 想给某组加时长：对**该组**发一次 `start`，等 N 秒，发 `stop`（`timer` 取真实毫秒）；
  服务端把 `N` 秒记到该组（`module`）上，归属单元按 `tag1`。
- 换组要**换 `module`/`tag2`**（组 id / micro），`tag3.microBlock` 同步改。
- 同一时刻一条连接即可（服务端 ack 里有 `concurrent` 计数）；**并发多组是否叠加未验证**，
  不要默认能叠。
- 视频「打点」是另一条通道（`wss://umcs.unipus.cn/umcs/`，
  `msgType:"videotag"`、`eventList[].data.playPoint`），与计时并列，用于视频观看记录。

### 六、代码

- 新动作：`kedaibiao action unipus study course=<课程号> seconds=60 [confirm=true]`
  （默认干跑）；按组的真实 micro 逐组 `start`→保持→`stop`，停后**轮询回读**
  studyRecord（最多 90 秒）并打「计时前 / 计时后 / 变化 / timer 差 / ack / 回读等待」。
- 修复后的 `duration.py` 任务模式：`client="pc"`、start/stop 都带 `timer`、
  `tag2` 用真实 micro（不再是单元 id 兜底）、每个目标只发一次 start/stop。
- 修掉一个既有坑：`endpoints.py` 里 `UCONTENT_COURSE_PROGRESS` 曾被定义两次
  （3 段式被 2 段式覆盖），现在拆成 `UCONTENT_COURSE_PROGRESS`（课程级）与
  `UCONTENT_UNIT_PROGRESS`（单元级，micros 的唯一来源）。

### 七、并发**不**加速（2026-12-02 实测，负结论）

同一条连接只能做一个组，那多开几条连接能不能叠加？**不能。**

实验：3 条独立 WSS 会话，barrier 对齐后同时 `start` 三个不同必修学习组
（不同单元），各保持 60 秒，再各自 `stop`：

| 会话 | timer 差 | start ack | 学习记录增量 |
| --- | --- | --- | --- |
| Exercise 2（Unit 4） | 60.038s | `code:0`，`concurrent:3` | **21 秒** |
| Learning objectives（Unit 5） | 60.040s | `code:0`，`concurrent:1` | **21 秒** |
| Learning objectives（Unit 6） | 60.036s | `code:0`，`concurrent:3` | **21 秒** |

`21 × 3 ≈ 60`：**总记账 ≈ 壁钟时间（1×），被摊到各会话上**，不是每个会话都记 60。
换句话说，并发多开不但不加速，还会把同一段时间**分给多个组**（每组只剩 1/N）。

**结论：放弃并发，只串行 1×。** 想要 N 分钟时长就老老实实跑 N 分钟；
`unipus/study` 动作也是逐组串行的（`limit` 只是限制本轮处理几组，不会并行）。
