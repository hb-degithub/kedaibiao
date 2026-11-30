# U校园 AI 版：全接口自检结果（2026-11-30）

> 平台是 **U校园 AI 版**：门户 `https://uai.unipus.cn`（页面标题「U校园AI版5.0」），
> 内容 `ucontent.unipus.cn`，登录页是 **`https://uai.unipus.cn/portal/sso/login`**
> （AI 版自己的登录页，不跳经典版 `sso.unipus.cn` 的登录界面）。

运行方式：

```bash
PYTHONPATH=src .venv/bin/python scripts/unipus_api_matrix.py --json /tmp/unipus-matrix.json
```

## 结果：26 / 26 全部通过

样本课程：`大学英语I（三）B班 · 新标准大学英语（第三版）视听说教程2`
（6 单元 / 261 组 / 必修 33），账号（手机号已脱敏：189****02）。

| 分组 | 接口 | 耗时 | 关键返回 |
| --- | --- | --- | --- |
| 会话 | `refresh_session` / `is_logged_in` | <1ms | 会话有效 |
| 门户 | `user/info` | 111ms | SessionInfo |
| 门户 | `cmgt/course/my/bookshelf` | 165ms | 8 本 |
| 门户 | `course/getCourseListByStudent` | 127ms | 10 条绑定 |
| 门户 | `aca/plan/detail` + `achievement/queryUserScore`（成绩账本） | 436ms | class_id/course_id/items/plan |
| 门户 | `product/course/courseActiveFlag` | 119ms | `code=1 success` |
| 门户 | `tla/.../unitTaskSituation`（按班任务树） | 582ms | `code=1 SUCCESS` |
| ucontent | `course/api/course/{id}/default`（目录） | 284ms | 6 单元 |
| ucontent | `fetch_required_leafs`（必修集） | 931ms | missing=False |
| ucontent | `progress/v2`（单任务状态） | 122ms | finished=True |
| ucontent | `v3/content`（题目内容） | 140ms | 1 题 |
| ucontent | `v3/answer`（标准答案 · 鉴权探针） | 141ms | 1 条 |
| 适配器 | `native_course_tree` / `native_assignment_state` / `native_plan`（干跑） / `fetch_questions`+`fetch_standard_answers` | ≤306ms | 干跑 can_submit=True |
| 时长 | `plan_duration_pool`（干跑，不连接） | <1ms | 6 房间 |
| 控制台 | `courses` / `assignments`×2 / `detail` / `answers` / `submit`（干跑） / `duration`（干跑） | ≤897ms（带状态那次 35s） | 全部 200 |

## 两个「未接线」端点是活的

`product/course/courseActiveFlag` 与 `tla/learningDetail/chapters/unitTaskSituation`
之前只在 `endpoints.py` 里登记、代码没有调用点。本次实测：

- `courseActiveFlag`：**POST** + `{"resourceId": <数字或字符串>}` → `code=1`；
- `unitTaskSituation`：**GET** + `?id=<courseResourceId>&nodeId=<单元 ID>` → `code=1`。

`unitTaskSituation` 是关键线索：它是**按班**任务树（叶子带 `required`），
正是「门户 0/33 推不动」悬案需要的那套口径，后续可以接上做对照。

## 本次修掉的三处（都在自检脚本里）

1. `assignment_id` 的分隔符是 **`/`** 而不是 `:`（实例本身含冒号，
   按冒号切会拼出 `…/course-v2/7622…/20240227/分组/default` 这种畸形 URL，
   平台回 HTML 登录页）—— 改用 `parsing.split_assignment_id`；
2. `courseActiveFlag` 要 **POST + resourceId**；`unitTaskSituation` 要 **nodeId**；
3. 控制台 `assignments` 带 `with_state=1` 不要不带课程跑：逐组打
   `progress/v2`（261 组 × N 门）会撞上超时，一门课的超时会把整次调用拖失败。

## 顺带确认的事

- 登录**不一定**要过极验：这次 `POST sso/0.1/sso/cip/login` 直接返回
  `code=0` + serviceTicket，换到 JWT，`user/info` 正常。之前那轮反复要求验证码
  是风控状态问题，隔几小时就放行。
- 因此极验那条线（`gct.js` 入口藏在闭包）**不再是阻塞项**：
  真实路径是「HTTP 三步登录 + 生效期内的 cookie 复用」。
