"""U校园 AI 版（Unipus，`uai.unipus.cn`）适配器：把平台数据翻译成 ``core.models``。

链路：登录 → 拉课程 → 拉任务 → 拉题目 → **提交（默认干跑）**。

提交的两条入口共用同一份构造逻辑（``platforms/unipus/submit.py``）：

- :meth:`UnipusAdapter.submit`：通用契约（CLI/流水线用），默认**干跑**，
  只有显式 ``submit_live=True`` 才发 POST；
- :meth:`UnipusAdapter.native_plan` / :meth:`UnipusAdapter.native_submit`：
  控制台的「干跑 / 确认真交」入口（``native_submit_flow = True``）。U校园的
  答案是服务端标准答案、通用 answerer 产不出来，所以不能走
  ``fetch_questions → answerer → submit`` 三段式。

成功判定与「接受 ≠ 达标」见 ``submit.parse_submit_result`` 与提交后回读
``progress/v2``（规格 §8.3）。

两条必须记住的约定（会进幂等键，上线后不能改）：

1. ``Assignment.remote_id`` = ``f"{课程实例 ID}/{分组 ID}"``，
   由 :func:`~kedaibiao.platforms.unipus.parsing.pack_assignment_id` 生成 ——
   这个值同时是 ``RunRecord.assignment_id`` 与 ``ProgressStore.already_done``
   的键；
2. ``Course.remote_id`` = 门户「班级教材 ID」（``courseResourceId``），
   缺失时退到课堂实例 ID。

规格第 11.2 节点名的两个坑在本层有对应处理：19 位题目 ID 全程 ``str``
（``parsing.precision_id``），登录/请求链共用同一个 ``HttpClient``（``client``）。
"""

from __future__ import annotations

import asyncio
import http.cookiejar
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any

from kedaibiao.core.models import (
    Answer,
    Assignment,
    Course,
    Credentials,
    Question,
    SubmissionResult,
    TaskKind,
)
from kedaibiao.platforms.base import (
    AdapterContext,
    Capabilities,
    NotSupportedError,
    PlatformAdapter,
)
from kedaibiao.platforms.unipus import parsing, submit as submit_mod
from kedaibiao.platforms.unipus import endpoints
from kedaibiao.platforms.unipus.client import UnipusClient
from kedaibiao.platforms.unipus.errors import (
    UnipusCaptchaRequired,
    UnipusError,
    UnipusProtocolError,
    UnipusRateLimited,
)
from kedaibiao.platforms.unipus.parsing import (
    SCOPE_UCONTENT_LEAFS,
    BookshelfBook,
    CourseBinding,
    GroupState,
    RequiredSet,
    StandardAnswer,
    catalog_group_ids,
    pack_assignment_id,
    split_assignment_id,
)

#: ``Question.raw`` 里的标记：题面在协议层不可得（规格 U1）
STEM_UNAVAILABLE_KEY = "stem_unavailable"

#: ``Assignment.raw`` 里的标记：任务类别判断不出（目录节点没有该信息）
KIND_UNCONFIRMED_KEY = "kind_unconfirmed"

#: ``Assignment.raw`` 里的标记：完成度/进度未经 ``progress/v2`` 核实
STATE_UNCONFIRMED_KEY = "state_unconfirmed"


class UnipusAdapter(PlatformAdapter):
    """U校园适配器。"""

    name = "unipus"
    display_name = "U校园 AI 版（Unipus）"
    capabilities = Capabilities(
        login=True,
        list_courses=True,
        list_assignments=True,
        fetch_questions=True,
        submit=True,
        course_playback=False,
    )

    #: 控制台（``api/service.py:_submit_one``）看到这个标记会走
    #: :meth:`native_plan` / :meth:`native_submit`，而不是通用的
    #: ``fetch_questions → answerer → submit``。原因：U校园的答案是**服务端标准
    #: 答案原样转发**，题库/大模型产不出这种「答案」，通用路径到不了 submit。
    native_submit_flow = True

    #: 是否允许**真实发送**提交请求（默认 False = 干跑）。
    #:
    #: ``submit()`` 受它控制；``native_submit()`` 是控制台「已人工确认」才调的
    #: 入口，不受它限制（与 iTEST 的 native 链路一致）。干跑只做只读 GET
    #: （内容 + 答案）来构造 plan，**不发任何写请求**。
    submit_live: bool = False

    def __init__(
        self,
        ctx: AdapterContext | None = None,
        *,
        timeout: float | None = None,
        clock: Any | None = None,
        submit_live: bool | None = None,
        self_report_scores: bool = False,
        subjective_placeholder: str = "",
    ) -> None:
        super().__init__(ctx)
        if submit_live is not None:
            self.submit_live = submit_live
        #: 口语/角色扮演类是否**客户端自报满分**（默认 False，只交完成度）。
        #: facts §2/§9.1-7：分数由客户端本地赋值、服务端照存；照搬属产品与合规决策。
        self.self_report_scores = self_report_scores
        #: 主观题无标准答案时的占位文本（默认空串）。参考实现用 ``[已提交]``，
        #: 但那不是学生写的，要用必须对外明示。
        self.subjective_placeholder = subjective_placeholder
        self._client: UnipusClient | None = None
        self._timeout = timeout
        self._clock = clock
        #: cookie 落盘位置（由 ``runtime.make_adapter`` 注入）——浏览器求解
        #: 验证码后要把 cookie 写回同一个文件，下次才能免登录。
        self._cookie_file: str | None = None

    # -- 客户端 -----------------------------------------------------------

    def client(self) -> UnipusClient:
        """惰性构造编排器：网络客户端一律来自 ``AdapterContext.http``。"""
        if self._client is None:
            options: dict[str, Any] = {"logger": self.log}
            if self._timeout is not None:
                options["timeout"] = self._timeout
            if self._clock is not None:
                options["clock"] = self._clock
            self._client = UnipusClient(self.ctx.client(), **options)
        return self._client

    @property
    def session(self) -> Any:
        """当前会话（只读用途；不含任何写操作）。"""
        return self.client().session if self._client is not None else None

    # -- 生命周期 ---------------------------------------------------------

    async def login(self, credentials: Credentials) -> bool:
        """登录。SSO 要验证码时**自动退回浏览器求解**。

        两条路径：

        - 风控没触发 → 纯 HTTP 三步登录（快）；
        - 风控要验证码（业务码 1506）→ 浏览器打开 SSO、解极验滑块、注入登录，
          成功后把会话 cookie 灌进当前 HttpClient，再用 cookie 里的 ``jwt``
          补齐门户会话。``login_via_browser`` 与 iTEST 共用，已实测可用。
        """
        if not credentials.username:
            raise UnipusProtocolError("U校园登录需要非空用户名")
        self.last_session_error = ""
        try:
            ok = await self.client().login(credentials.username, credentials.password)
            if not ok and self.client().last_login_error:
                self.last_session_error = self.client().last_login_error
            return ok
        except UnipusCaptchaRequired:
            self.log.info("SSO 要求验证码（1506），退回浏览器求解")
        return await self._login_via_browser(credentials)

    async def _login_via_browser(self, credentials: Credentials) -> bool:
        """浏览器触发 + 极验求解 + 注入登录；成功后补齐门户会话。"""
        from kedaibiao.platforms.unipus.geetest.browser import login_via_browser

        try:
            result = await asyncio.to_thread(
                login_via_browser,
                platform="unipus",
                username=credentials.username,
                password=credentials.password,
                cookie_file=self._cookie_file,
                on_event=self.log.info,
            )
        except Exception as exc:  # noqa: BLE001 - 浏览器/驱动异常一律翻成登录失败
            self.last_session_error = f"浏览器求解登录异常：{type(exc).__name__}: {exc}"
            self.log.warning("浏览器求解登录异常: %s: %s", type(exc).__name__, exc)
            return False
        if not result.ok:
            # 注意：**这不是「账号密码不对」**。走到这里说明密码那一步已经过了，
            # 卡住的是极验滑块（1506 之后转来的）。回给用户的话必须说清楚，
            # 否则他会一直去改密码（2026-11-24 实测踩过）。
            reason = result.message or "未返回原因"
            self.last_session_error = (
                "平台要求极验滑块验证码，自动求解没通过"
                f"（{reason}）。密码本身是对的 —— 可以先用本机浏览器登录一次，"
                "再用 `kedaibiao capture unipus --cookie '…'` 把会话导进来。"
            )
            self.log.warning("浏览器求解登录失败: %s", reason)
            return False
        self._adopt_cookies(result.cookies)
        # 浏览器会话里的 jwt cookie 就是门户 JWT，直接用它补齐会话
        if await self._bootstrap_session_from_cookies():
            self.log.info("浏览器登录成功，门户会话已补齐: %s", self.client().session.describe())
            return True
        # 兜底：TGC 已建立，重走纯 HTTP 登录（通常不再弹验证码）
        try:
            ok = await self.client().login(credentials.username, credentials.password)
            if not ok and self.client().last_login_error:
                self.last_session_error = self.client().last_login_error
            return ok
        except UnipusCaptchaRequired:
            self.last_session_error = "浏览器登录后重试仍要求验证码"
            self.log.warning("浏览器登录后重试仍要求验证码")
            return False

    def _cookie_value(self, name: str) -> str:
        """从当前 cookie 罐里取一个 cookie 值；取不到返回空串。"""
        transport = getattr(self.ctx.client(), "transport", None)
        jar = getattr(transport, "cookies", None)
        if jar is None:
            return ""
        try:
            items = list(jar)
        except TypeError:
            return ""
        for cookie in items:
            if getattr(cookie, "name", "") == name:
                value = getattr(cookie, "value", "")
                if value:
                    return str(value)
        return ""

    def _adopt_cookies(self, cookies: Sequence[dict[str, Any]]) -> int:
        """把浏览器拿到的 cookie 灌进当前 HttpClient 的 cookie 罐。

        注意 ``urllib`` 的 ``CookieJar`` **没有** ``set()``（iTEST 那份同款代码会
        静默跳过、等于没灌），所以这里手工造 ``http.cookiejar.Cookie``。
        返回成功灌入的条数，方便排查。
        """
        transport = getattr(self.ctx.client(), "transport", None)
        jar = getattr(transport, "cookies", None)
        if jar is None or not cookies:
            return 0
        adopted = 0
        for item in cookies:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            if not name:
                continue
            domain = str(item.get("domain") or ".unipus.cn")
            try:
                jar.set_cookie(
                    http.cookiejar.Cookie(
                        version=0,
                        name=name,
                        value=str(item.get("value") or ""),
                        port=None,
                        port_specified=False,
                        domain=domain,
                        domain_specified=bool(item.get("domain")),
                        domain_initial_dot=domain.startswith("."),
                        path=str(item.get("path") or "/"),
                        path_specified=True,
                        secure=bool(item.get("secure")),
                        expires=item.get("expires"),
                        discard=False,
                        comment=None,
                        comment_url=None,
                        rest={},
                    )
                )
                adopted += 1
            except Exception:  # noqa: BLE001 - 单条 cookie 坏掉不影响其它
                self.log.debug("灌入 cookie 失败: %s", name, exc_info=True)
        return adopted

    async def _bootstrap_session_from_cookies(self) -> bool:
        """用 cookie 罐里的 ``jwt`` 恢复门户会话。

        为什么需要：账号库不存密码、会话快照也可能没落盘；但 SSO 会话里
        ``.unipus.cn`` 的 ``jwt`` cookie 本身就是门户 JWT。拿它打一次用户信息
        接口就能把 ``open_id``/``school`` 补齐 —— 这是「只有 cookie」时的兜底。
        """
        jwt = self._cookie_value("jwt")
        if not jwt:
            return False
        client = self.client()
        client.session.portal_token = jwt
        try:
            info = await client.fetch_user_info()
        except UnipusError as exc:
            self.log.info("cookie 里的 jwt 不被门户接受（%s），需要重新登录", exc)
            client.session.clear()
            return False
        client.apply_user_info(info)
        return True

    async def is_logged_in(self) -> bool:
        """会话是否有效；没有内存会话时先尝试用 cookie 里的 jwt 恢复。"""
        if self._client is None:
            client = self.client()
            if not client.session.has_portal_token and not await self._bootstrap_session_from_cookies():
                return False
            return await client.is_logged_in()
        if not self._client.session.has_portal_token:
            await self._bootstrap_session_from_cookies()
        return await self._client.is_logged_in()

    # -- 会话持久化 --------------------------------------------------------
    #
    # 原先这里的约定是「只存内存、不写任何含令牌的文件」。但账号库**刻意不存
    # 密码**，于是每次请求都会新建适配器 → 内存会话丢失 → 只剩空密码 →
    # 报「登录失败」。所以必须把会话本身存下来。
    #
    # 存的是**会话**（令牌），不是密码；落盘位置与 cookie 文件同目录、
    # 权限 0600，生命周期与「登录态」一致，登出/删账号时一并删除。

    def export_session(self) -> dict[str, Any] | None:
        session = self.session
        if session is None or not getattr(session, "has_portal_token", False):
            return None
        return {
            "portal_token": session.portal_token,
            "open_id": session.open_id,
            "display_name": session.display_name,
            "school": session.school,
            "app_user_id": session.app_user_id,
        }

    def import_session(self, data: dict[str, Any]) -> bool:
        portal_token = str(data.get("portal_token") or "")
        open_id = str(data.get("open_id") or "")
        if not portal_token or not open_id:
            return False
        session = self.client().session
        session.portal_token = portal_token
        session.open_id = open_id
        session.display_name = str(data.get("display_name") or "")
        session.school = str(data.get("school") or "")
        session.app_user_id = str(data.get("app_user_id") or "")
        return True

    # -- 课程 -------------------------------------------------------------

    async def list_courses(self, *, with_bookshelf: bool = True) -> list[Course]:
        """班级×教材绑定列表。

        ``with_bookshelf=True``（默认）会额外打一次门户书架，只为补
        ``activation`` 激活标记与缺失的 ``resourceId``（规格第 6.4 节）。
        书架失败会照常上抛 —— 不做静默降级。
        """
        client = self.client()
        bindings = list(await client.fetch_course_bindings())
        shelf_instances: set[str] = set()
        if with_bookshelf:
            books = await client.fetch_bookshelf()
            shelf_instances = {
                book.course_instance_id for book in books if book.course_instance_id
            }
            bindings = _merge_bookshelf(bindings, books)
        courses: list[Course] = []
        for binding in bindings:
            course = _to_course(binding)
            # 不在书架里 ≈ 这本书还没激活/没开通（2026-10-20 实测：未激活的两本教材
            # 既不在 CLASS_COURSE 也不在 PERSONAL/EXPIRED；且对其提交返回 100002）
            in_shelf = bool(
                with_bookshelf
                and (binding.course_instance_id in shelf_instances)
            )
            course.raw["in_bookshelf"] = in_shelf
            if with_bookshelf and binding.activated is None and not in_shelf:
                # 没查书架时无从判断，保持 None（未知）；查了且不在书架里才算未激活
                course.raw["activated"] = False
            courses.append(course)
        return courses

    # -- 任务 -------------------------------------------------------------

    async def list_assignments(
        self, course: Course, *, with_state: bool = False
    ) -> list[Assignment]:
        """目录里的分组 → ``Assignment`` 列表。

        ``with_state=True`` 会为**每个**分组各打一次 ``progress/v2``（N 次请求，
        顺序执行，不走并发）来填 ``progress``/``finished``；默认不填，并在
        ``raw`` 里标 ``state_unconfirmed=True``——目录接口本身没有完成度。
        """
        catalog = await self.client().fetch_catalog(_course_instance_id(course))
        assignments: list[Assignment] = []
        for unit in catalog.units:
            for group in unit.groups:
                assignments.append(
                    _to_assignment(course, unit, group, resource_id=catalog.resource_id)
                )
        if with_state:
            assignments = [await self._with_state(item) for item in assignments]
        return assignments

    async def _with_state(self, assignment: Assignment) -> Assignment:
        state = await self.fetch_group_state(assignment)
        assignment.raw.pop(STATE_UNCONFIRMED_KEY, None)
        assignment.raw["group_state"] = state.raw
        assignment.raw["first_pass_datetime"] = state.first_pass_datetime
        assignment.progress = state.score_pct if state.score_pct is not None else 0.0
        assignment.finished = state.finished
        return assignment

    async def fetch_group_state(self, assignment: Assignment) -> GroupState:
        """单任务状态（真源）。

        ⚠️ 只有 ``first_pass.datetime`` 能判断"做过没有"；``state.state``/
        ``score``/``pass`` 都不是班级完成度（规格第 6.4、11.2 节）。
        """
        course_instance_id, group_id = split_assignment_id(assignment.remote_id)
        return await self.client().fetch_group_state(course_instance_id, group_id)

    async def fetch_required_groups(self, course: Course) -> RequiredSet:
        """必修集（``leafs`` 口径）。

        ⚠️ 这个口径按 (实例, openId) 记账、**不随班级变化**；要班级口径需要用
        门户的 ``/api/tla/*``（本阶段未接线，见交付说明）。
        ``missing=True`` 表示 ``leafs`` 为空 —— 那是**信息缺失**，不是"没有必修"。
        """
        client = self.client()
        catalog = await client.fetch_catalog(_course_instance_id(course))
        group_ids = catalog_group_ids(catalog)
        if not group_ids:
            return RequiredSet(scope=SCOPE_UCONTENT_LEAFS, missing=True, raw={})
        return await client.fetch_required_leafs(_course_instance_id(course), group_ids)

    # -- 题目 -------------------------------------------------------------

    async def fetch_questions(self, assignment: Assignment) -> list[Question]:
        """拉题目内容。

        规格 U1 明确：解密后的**子题内部结构**（题干、选项表示）在协议规格里
        不可得。因此这里 ``stem=""``、``options=[]``，把原始 JSON 原样放进
        ``Question.raw``（含 ``inner``），并标 ``stem_unavailable=True``。
        ``remote_id`` 一定填平台题目 ID —— 无题面的题目靠它做指纹（否则入不了库）。
        """
        course_instance_id, group_id = split_assignment_id(assignment.remote_id)
        content = await self.client().fetch_content(course_instance_id, group_id)
        return [_to_question(item) for item in content]

    async def submit(
        self, assignment: Assignment, answers: list[Answer]
    ) -> SubmissionResult:
        """提交一个任务组（通用契约，CLI/流水线用）。

        **默认干跑**：只做两件只读 GET（内容 + 标准答案）构造 plan，绝不发提交
        POST；真发必须显式打开 ``submit_live``。U校园的答案是**服务端标准答案
        原样转发**（规格 §7.3），所以 ``answers`` 参数**不参与平台载荷构造** ——
        它只出现在干跑摘要里做对照（``raw["answers_argument_*"]``）。

        流程（真发时）：内容 → 答案 → 构造 + 本地校验 → POST → 回读
        ``progress/v2``（规格 §8.3：服务端接受 ≠ 达标）。限流
        ``UnipusRateLimited`` 直接上抛给调度层，本层不 sleep、不重试。
        """
        if getattr(self.ctx, "http", None) is None:
            return SubmissionResult(
                assignment_id=assignment.remote_id,
                ok=False,
                message=(
                    f"干跑（submit_live={self.submit_live}）：没有注入 HTTP 客户端，"
                    "连只读的提交计划也构造不了；未发送任何请求。"
                ),
                raw={"dry_run": True, "reason": "no-http"},
            )

        plan = await self._build_plan(assignment.remote_id)
        summary = self._plan_summary(plan, answers=answers)

        if not self.submit_live:
            return SubmissionResult(
                assignment_id=assignment.remote_id,
                ok=False,
                message=(
                    "干跑（submit_live=False）：未发送任何写请求。"
                    f"{plan.summary()}。"
                    f"U校园转发服务端标准答案，answers 参数不参与载荷"
                    f"（收到 {len(answers)} 条，仅作对照）。"
                ),
                raw=summary,
            )

        if plan.blockers:
            message = "本地校验未通过，拒绝提交（未发出写请求）：" + "；".join(plan.blockers)
            self.log.warning("%s", message)
            summary["refused"] = True
            return SubmissionResult(
                assignment_id=assignment.remote_id, ok=False,
                message=message, raw=summary,
            )

        instance_id, group_id = split_assignment_id(assignment.remote_id)
        result, readback, readback_error = await self._post_and_readback(
            instance_id, group_id, plan
        )
        summary.update(
            {
                "dry_run": False,
                "submit_type": plan.submit_type,
                "item_count": plan.item_count,
                "question_count": plan.question_count,
                "warnings": list(plan.warnings),
                "server_accepted": result.accepted,
                "code": result.code,
                "code_type": result.code_type,
                "state": result.state,
                "score": list(result.score),
                "version": result.version,
                "readback": _readback_dict(readback),
                "readback_error": readback_error,
            }
        )
        return SubmissionResult(
            assignment_id=assignment.remote_id,
            ok=result.accepted,
            score=result.score_pct,
            message=_submit_message(result, readback, readback_error),
            raw=summary,
        )

    # -- 控制台的原生提交链路（native_plan / native_submit）-----------------

    async def native_plan(
        self, assignment_id: str, *, answer_overrides: dict[str, list[str]] | None = None
    ) -> dict[str, Any]:
        """干跑：把「打算交什么」渲染成控制台能直接展示的 dict。**不发写请求。**

        只读 GET 内容 + 标准答案，然后做与真实提交**完全相同**的构造与校验
        （同一份逻辑，见 :meth:`_build_plan`）。
        """
        plan = await self._build_plan(assignment_id, answer_overrides=answer_overrides)
        data = self._plan_summary(plan, answers=[])
        data.update(
            {
                "platform": self.name,
                "assignment_id": assignment_id,
                "dry_run": True,
                "can_submit": plan.submittable,
                "answered": sum(1 for row in plan.rows if row["has_standard_answer"]),
                "note": (
                    "干跑结果，没有向平台提交任何内容。"
                    + (
                        f" 本地校验有 {len(plan.blockers)} 处问题，确认后也不会提交。"
                        if plan.blockers
                        else " 本地校验通过，确认后会真发。"
                    )
                ),
            }
        )
        # 控制台的通用提交抽屉按「展示信封」渲染（kind=detail）；这里额外挂一份，
        # 机器字段（can_submit / note / questions…）全部保留，互不影响。
        data.update(_plan_envelope(data, assignment_id))
        return data

    async def native_course_tree(
        self,
        course: Course,
        *,
        with_state: bool = True,
        state_scope: str = "required",
        with_study_record: bool | None = None,
    ) -> dict[str, Any]:
        """教材树：单元 → 分组（+ 必修标记与完成状态）。控制台「刷课」页用。

        数据来源（都是真实接口，不是猜的）：

        - 层级与分组 ID：ucontent 目录（``role=unit`` / ``role=group``）；
        - 「哪些是必修」：门户 ``/api/tla/courseStudyStrategy/detail``（按班策略），
          取每个单元的 ``requiredTask``（就是分组 ID 列表）；
        - 完成状态：``progress/v2``（逐项得分），见 :meth:`native_assignment_state`；
        - 任务页 URL 前缀：``cid`` + ``cloudCurriculaId`` + ``courseResourceId``。

        ``with_state=False`` 只读目录与必修集（少 N 次请求，用于快速展开）。
        ``state_scope`` 控制查多少组的完成状态：``"required"``（默认，只查必修组，
        一本书通常 30 来个，几秒内返回）、``"all"``（全部组，261 组要几十秒）、
        ``"none"``（不查，行为同 ``with_state=False``）。
        """
        instance_id = _course_instance_id(course)
        catalog = await self.client().fetch_catalog(instance_id)
        raw = course.raw if isinstance(course.raw, dict) else {}
        required_ids: dict[str, bool] = {}
        try:
            required_ids = await self._fetch_required_ids(course, catalog)
        except UnipusError as exc:
            self.log.info("读取必修集失败（按「未标记必修」处理）：%s", exc)

        from kedaibiao.platforms.unipus import duration as duration_mod

        page_base = ""
        try:
            page_base = duration_mod.build_task_page_base(
                # 参考实现实测：cid 用真实班级 ID，cloudCurriculaId 用班级课程 ID
                class_id=str(raw.get("class_id") or ""),
                curricula_id=str(raw.get("class_numeric_id") or ""),
                course_resource_id=str(raw.get("course_resource_id") or ""),
            )
        except Exception as exc:  # noqa: BLE001 - 缺字段就不拼前缀，前端会提示
            self.log.info("拼任务页前缀失败：%s", exc)

        units: list[dict[str, Any]] = []
        waiting: list[tuple[dict[str, Any], Any]] = []
        for unit in catalog.units:
            groups: list[dict[str, Any]] = []
            for group in unit.groups:
                base = (group.raw or {}).get("base")
                tab_type = (group.raw or {}).get("tab_type")
                type_key, type_label = parsing.task_type_of(base, tab_type)
                base_parts = [
                    part.strip() for part in str(base or "").split(",") if part.strip()
                ]
                has_subjective_hint = (
                    type_key in parsing.SUBJECTIVE_TYPES
                    or any(part in parsing.SUBJECTIVE_TYPES for part in base_parts)
                )
                entry: dict[str, Any] = {
                    "id": group.group_id,
                    "name": group.name or group.group_id,
                    "unit_id": unit.unit_id,
                    "unit_name": unit.name or unit.unit_id,
                    "required": bool(required_ids.get(group.group_id)),
                    "assignment_id": pack_assignment_id(instance_id, group.group_id),
                    "base": base,
                    "tab_type": tab_type,
                    "type": type_key,
                    "type_label": type_label,
                    "needs_answer": has_subjective_hint,
                    "is_study": type_key in parsing.STUDY_TYPES,
                }
                want_state = with_state and (
                    state_scope == "all" or (state_scope == "required" and entry["required"])
                )
                if want_state:
                    waiting.append((entry, self.native_assignment_state(entry["assignment_id"])))
                groups.append(entry)
            units.append(
                {
                    "id": unit.unit_id,
                    "name": unit.name or unit.unit_id,
                    "groups": groups,
                }
            )

        # 并发读状态：逐组串行会把 33 个必修拖成十几秒（实测 10.4s），
        # 并发 6 路后 1~2 秒。失败单组只记 state_error，不影响整棵树。
        if waiting:
            import asyncio

            semaphore = asyncio.Semaphore(6)

            async def _load(entry: dict[str, Any], coro: Any) -> None:
                async with semaphore:
                    try:
                        state = await coro
                        entry.update(
                            {
                                "finished": state["finished"],
                                "score": state["score"],
                                "total_items": state["total_items"],
                                "correct_items": state["correct_items"],
                                "full_marks": state["full_marks"],
                            }
                        )
                    except (UnipusError, OSError) as exc:
                        entry["state_error"] = f"{type(exc).__name__}: {exc}"

            await asyncio.gather(*(_load(entry, coro) for entry, coro in waiting))
        grade: dict[str, Any] = {}
        study_record: dict[str, Any] = {}

        async def _load_grade() -> dict[str, Any]:
            try:
                return await self.native_grade_ledger(course)
            except (UnipusError, OSError) as exc:
                self.log.info("读取成绩账本失败（不影响教材树）：%s", exc)
                return {}

        want_study_record = with_state if with_study_record is None else bool(with_study_record)

        async def _load_study_record() -> dict[str, Any]:
            if not want_study_record:
                return {}
            try:
                return await self._fetch_study_record(course, units)
            except (UnipusError, OSError) as exc:
                self.log.info("读取学习时长记录失败（不影响教材树）：%s", exc)
                return {}

        import asyncio

        grade, study_record = await asyncio.gather(_load_grade(), _load_study_record())

        req_groups = [g for u in units for g in u["groups"] if g.get("required")]
        history_only_count = sum(
            1 for g in req_groups if g.get("history_finished") and not g.get("finished")
        )
        portal_done_count = sum(
            1 for g in req_groups if g.get("portal_finished") is True
        )

        return {
            "grade": grade,
            "study_record": study_record,
            "course": course.name,
            "course_remote_id": course.remote_id,
            "instance_id": instance_id,
            "class_id": raw.get("class_numeric_id") or raw.get("class_id"),
            "class_name": raw.get("class_name", ""),
            "course_resource_id": raw.get("course_resource_id", ""),
            "strategy_id": raw.get("strategy_id", ""),
            "page_base": page_base,
            # 激活标记：True=已激活 / False=**未激活**（不在书架里，需激活码）
            "activated": raw.get("activated"),
            "in_bookshelf": raw.get("in_bookshelf"),
            "finish_points": raw.get("finish_point_num"),
            "total_points": raw.get("total_point_num"),
            "portal_synced": bool(study_record.get("realtime")),
            "portal_done_count": portal_done_count,
            "history_only_count": history_only_count,
            "units": units,
            "group_count": sum(len(unit["groups"]) for unit in units),
            "required_count": len(req_groups),
        }

    async def _fetch_study_record(
        self, course: Course, units: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """读门户「学习记录」的已累计时长（只读，近实时逐组 + 汇总兜底）。

        - ``unitTaskSituation`` 按单元并发读取，拿到每个分组的近实时 ``duration``（秒）；
          只对 ``required=True`` 的分组求和，实测与门户「必修学习时长」精确到秒一致，
          同时保留全部组之和 ``total_seconds``，让界面能解释「非必修时长不计入考核」。
        - ``totalAndUnitSituation`` 一次请求给汇总值，单单元失败时可作兜底。
        """
        import asyncio
        from kedaibiao.platforms.unipus import duration as duration_mod

        raw = course.raw if isinstance(course.raw, dict) else {}
        resource_id = str(raw.get("course_resource_id") or "").strip()
        client = self.client()
        session = getattr(client, "session", None)
        app_user_id = str(getattr(session, "app_user_id", "") or "").strip()
        open_id = str(getattr(session, "open_id", "") or "").strip()
        if not resource_id or not app_user_id:
            return {}

        summary_info: dict[str, Any] = {}
        unit_summary_map: dict[str, float | None] = {}
        try:
            summary_info = await duration_mod.read_study_total(
                client, resource_id, app_user_id
            )
            for item in summary_info.get("units") or []:
                uid = str(item.get("id") or "").strip()
                if uid:
                    unit_summary_map[uid] = item.get("duration")
        except (UnipusError, OSError) as exc:
            self.log.info("读取学习记录汇总失败（继续读逐单元）：%s", exc)

        unit_rows_map: dict[str, list[dict[str, Any]]] = {}
        if open_id and units:
            semaphore = asyncio.Semaphore(6)

            async def _read_unit(unit_id: str) -> None:
                async with semaphore:
                    try:
                        unit_rows_map[unit_id] = await duration_mod.read_study_unit(
                            client, resource_id, unit_id, app_user_id, open_id
                        )
                    except (UnipusError, OSError) as exc:
                        self.log.info("读取单元 %s 学习记录失败：%s", unit_id, exc)

            await asyncio.gather(
                *(_read_unit(str(u["id"])) for u in units if u.get("id"))
            )

        summary_sec = summary_info.get("duration")
        if not summary_info and not unit_rows_map:
            return {}

        req_total_sec = 0.0
        all_total_sec = 0.0
        unit_records: list[dict[str, Any]] = []
        succeeded_units = 0

        for unit in units:
            uid = str(unit.get("id") or "")
            u_summary = unit_summary_map.get(uid)
            rows = unit_rows_map.get(uid)
            if rows is not None:
                succeeded_units += 1
                dur_by_gid: dict[str, float] = {}
                fp_by_gid: dict[str, float | None] = {}
                u_all = 0.0
                for row in rows:
                    gid = str(row.get("id") or "")
                    if gid:
                        fp_raw = row.get("finish_progress")
                        fp_by_gid[gid] = float(fp_raw) if fp_raw is not None else None
                    dur = row.get("duration")
                    if dur is None:
                        continue
                    val = float(dur)
                    u_all += val
                    if gid:
                        dur_by_gid[gid] = val
                u_req = 0.0
                for group in unit.get("groups") or []:
                    gid = str(group.get("id") or "")
                    if gid in dur_by_gid:
                        group["duration_seconds"] = dur_by_gid[gid]
                        if group.get("required"):
                            u_req += dur_by_gid[gid]
                    if gid in fp_by_gid:
                        fp_val = fp_by_gid[gid]
                        portal_done = fp_val is not None and fp_val >= 100.0
                        group["portal_finish_progress"] = fp_val if fp_val is not None else 0.0
                        group["portal_finished"] = portal_done
                        engine_done = group.get("finished")
                        if engine_done is not None:
                            group["engine_finished"] = bool(engine_done)
                        # 跨学期共用同一本教材时，ucontent 引擎会返回上学期的 finished=True，
                        # 但本学期门户 unitTaskSituation.finish_progress 仍为 null/未满 100。
                        # 以本学期门户真实考核口径为准，避免外层 0% 而教材树里误显 100%。
                        if engine_done and not portal_done:
                            group["history_finished"] = True
                            group["finished"] = False
                            group["full_marks"] = False
                        elif portal_done and engine_done is not None:
                            group["finished"] = True
                req_total_sec += u_req
                all_total_sec += u_all
                unit["duration_seconds"] = u_req
                unit["total_duration_seconds"] = u_all
                unit_records.append(
                    {
                        "id": uid,
                        "name": unit.get("name") or uid,
                        "required_seconds": u_req,
                        "total_seconds": u_all,
                        "summary_seconds": u_summary,
                    }
                )
            else:
                if u_summary is not None:
                    unit["duration_seconds"] = float(u_summary)
                unit_records.append(
                    {
                        "id": uid,
                        "name": unit.get("name") or uid,
                        "required_seconds": u_summary,
                        "total_seconds": u_summary,
                        "summary_seconds": u_summary,
                    }
                )

        if units and succeeded_units == len(units):
            best_req: float | None = req_total_sec
            best_all: float | None = all_total_sec
        elif succeeded_units > 0:
            best_req = max(req_total_sec, float(summary_sec or 0.0))
            best_all = max(all_total_sec, float(summary_sec or 0.0))
        else:
            best_req = summary_sec
            best_all = summary_sec

        return {
            "required_seconds": best_req,
            "total_seconds": best_all,
            "summary_seconds": summary_sec,
            "finish_progress": summary_info.get("finish_progress"),
            "realtime": succeeded_units > 0,
            "units": unit_records,
        }

    # -- AI 版首页的两块：我的考试 / 我的作业（2026-11-30 抓包实测） -------

    async def list_portal_exams(self) -> list[dict[str, Any]]:
        """AI 版「我的考试」列表（只读）。

        与教材任务组是**两套东西**：这里是门户聚合出来的考试（单元作业、
        模考等），``examUrl`` 直接指到 itestcloud 的考试页 —— 也就是说
        考试本体在 iTEST，本适配器只负责把它**列出来**并给出入口。

        实测字段（2026-11-30）：``examId`` / ``examName`` / ``examStatus`` /
        ``examStartTime`` ``examEndTime``（epoch **毫秒**）/ ``examUrl`` /
        ``tagNames`` / ``examLimit`` / ``realEnrollStuCount``。
        """
        body = await self.client().request(
            endpoints.UnipusApp.PORTAL, "GET", endpoints.PORTAL_STUDENT_EXAMS,
            family=endpoints.UnipusApp.PORTAL.value, host_headers=True,
        )
        items = parsing.dig(body, "data", "items") or []
        out: list[dict[str, Any]] = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            out.append({
                "exam_id": str(item.get("examId") or ""),
                "name": str(item.get("examName") or ""),
                "status": item.get("examStatus"),
                "start_at": _ms_to_text(item.get("examStartTime")),
                "end_at": _ms_to_text(item.get("examEndTime")),
                "tags": [str(x) for x in (item.get("tagNames") or [])],
                "url": str(item.get("examUrl") or ""),
                "limit_minutes": item.get("examLimit"),
                "students": item.get("realEnrollStuCount"),
            })
        return out

    async def native_score_v2(self, course: Course) -> dict[str, Any]:
        """新版成绩（``/api/lsa-sc/student/score/user-score``，只读）。

        和旧的 ``aca/achievement/queryUserScore`` 是**两套接口**，页面现在用这套。
        参数是 ``courseInstanceId`` + ``classId``；其中 ``courseInstanceId``
        要的是**数字**（``course.raw["class_numeric_id"]``，例如 342051），
        不是 ``course-v2:...`` 那个字符串实例 ID —— 传错会报「参数校验不通过」。
        """
        raw = course.raw if isinstance(course.raw, dict) else {}
        numeric = raw.get("class_numeric_id") or raw.get("course_instance_id") or 0
        try:
            course_instance_id = int(numeric)
        except (TypeError, ValueError):
            course_instance_id = 0
        payload = {
            "courseInstanceId": course_instance_id,
            "classId": str(raw.get("class_id") or ""),
        }
        return await self.client().request(
            endpoints.UnipusApp.PORTAL, "POST", endpoints.PORTAL_USER_SCORE_V2,
            family=endpoints.UnipusApp.PORTAL.value, host_headers=True, payload=payload,
        )

    async def native_plan_v2(self, course: Course) -> dict[str, Any]:
        """新版考核方案（``/api/lsa-sc/student/plan/detail``，只读）。"""
        raw = course.raw if isinstance(course.raw, dict) else {}
        try:
            course_instance_id = int(raw.get("class_numeric_id") or 0)
        except (TypeError, ValueError):
            course_instance_id = 0
        return await self.client().request(
            endpoints.UnipusApp.PORTAL, "POST", endpoints.PORTAL_PLAN_DETAIL_V2,
            family=endpoints.UnipusApp.PORTAL.value, host_headers=True,
            payload={"courseInstanceId": course_instance_id},
        )

    async def list_student_works(
        self, status: int = 2, *, page: int = 1, size: int = 20
    ) -> list[dict[str, Any]]:
        """学生作业列表（AI 版 ``/api/hwucs/student/work/list``，只读）。

        ``status`` 的语义来自平台自己的校验报错原文：
        **0 = 待作答，1 = 批阅中，2 = 已批阅**。

        与 :meth:`homework_summary` 互补：那个只给子系统入口链接，
        这个才是作业本体（作业号 / 名称 / 截止 / 得分 / 能否重交）。
        """
        body = await self.client().request(
            endpoints.UnipusApp.PORTAL, "POST", endpoints.PORTAL_HOMEWORK_LIST,
            family=endpoints.UnipusApp.PORTAL.value, host_headers=True,
            payload={"status": status, "pageNum": page, "pageSize": size},
        )
        value = body.get("value") if isinstance(body, dict) else {}
        value = value if isinstance(value, dict) else {}
        out: list[dict[str, Any]] = []
        for item in value.get("dataList") or []:
            if not isinstance(item, dict):
                continue
            out.append({
                "work_id": str(item.get("id") or ""),
                "name": str(item.get("name") or ""),
                "status": status,
                "course": str(item.get("courseName") or ""),
                "score": item.get("score"),
                "total_points": item.get("totalPoints"),
                "end_at": _ms_to_text(item.get("endTime")),
                "submit_at": _ms_to_text(item.get("submitTime")),
                "can_answer": bool(item.get("canAnswer")),
                "redo": bool(item.get("redoFlag")),
            })
        return out

    async def homework_summary(self) -> dict[str, Any]:
        """AI 版「我的作业」聚合（只读）。

        它本身不带作业条目 —— 作业散在 UAI / iWrite / iTranslate 三个子系统，
        这里给的是**入口链接 + 预登录地址 + 各子系统可用性**，外加训练统计。
        """
        body = await self.client().request(
            endpoints.UnipusApp.PORTAL, "GET", endpoints.PORTAL_HOMEWORK_AGGREGATION,
            family=endpoints.UnipusApp.PORTAL.value, host_headers=True,
        )
        data = parsing.dig(body, "data") or {}
        homework = data.get("homework") if isinstance(data, dict) else {}
        homework = homework if isinstance(homework, dict) else {}
        training = data.get("training") if isinstance(data, dict) else {}
        training = training if isinstance(training, dict) else {}
        return {
            "total": homework.get("total"),
            "items": homework.get("items") or [],
            "entry_urls": homework.get("listSsoUrls") or {},
            "prelogin_urls": homework.get("preLoginUrls") or {},
            "platform_status": homework.get("platformStatus") or {},
            "training": training.get("stats") or {},
        }

    async def native_grade_ledger(self, course: Course) -> dict[str, Any]:
        """门户的「学习成绩」账本（只读）。

        为什么要它：门户的课程进度由**两个等权项**组成 ——

        - **必修学习时长**（``/api/aca/plan/detail`` 的 ``minHours``/``maxHours``）：
          ``queryUserScore`` 里逐教材给 ``duration``（如 ``00:31:40``）；
        - **教程学习成绩**（任务点）：逐教材给 ``process``（如 ``0/33``）。

        所以「任务都做过、进度还是 0」的常见原因是**学习时长为 0**，
        而不是任务没交。两者都不为 0 才可能出分。
        """
        raw = course.raw if isinstance(course.raw, dict) else {}
        resource_id = str(raw.get("course_resource_id") or "")
        if not resource_id:
            raise UnipusProtocolError("缺少班级教材 ID（courseResourceId），无法读成绩账本")
        info = await self.client().request(
            endpoints.UnipusApp.PORTAL, "GET",
            endpoints.PORTAL_COURSE_RESOURCE_INFO.format(course_resource_id=resource_id),
            family=endpoints.UnipusApp.PORTAL.value,
        )
        detail = parsing.dig(info, "value", "courseResource") or {}
        course_id = detail.get("courseId")
        class_id = detail.get("classId")
        if course_id is None or class_id is None:
            raise UnipusProtocolError("教材详情里没有 courseId/classId，无法读成绩账本")
        payload = {"courseInstanceId": course_id, "classId": str(class_id)}
        plan = await self.client().request(
            endpoints.UnipusApp.PORTAL, "POST", endpoints.PORTAL_PLAN_DETAIL,
            family=endpoints.UnipusApp.PORTAL.value, host_headers=True, payload=payload,
        )
        score = await self.client().request(
            endpoints.UnipusApp.PORTAL, "POST", endpoints.PORTAL_USER_SCORE,
            family=endpoints.UnipusApp.PORTAL.value, host_headers=True, payload=payload,
        )
        items: list[dict[str, Any]] = []
        value = score.get("value") or {}
        for node in value.get("templateScoreList") or []:
            if not isinstance(node, dict):
                continue
            books = [
                {
                    "name": book.get("name"),
                    "process": book.get("process"),
                    "duration": book.get("duration"),
                    "score": book.get("score"),
                    "percent": book.get("percent"),
                }
                for book in (node.get("businessScoreList") or [])
                if isinstance(book, dict)
            ]
            items.append(
                {
                    "name": node.get("name"),
                    "percent": node.get("percent"),
                    "score": node.get("score"),
                    "finish_process": node.get("finishProcess"),
                    "books": books,
                }
            )
        return {
            "course_id": course_id,
            "class_id": str(class_id),
            "items": items,
            "plan": (plan.get("value") or {}),
        }

    async def _fetch_required_ids(self, course: Course, catalog: Any) -> dict[str, bool]:
        """按班必修集：门户策略接口里的 ``requiredTask``（纯分组 ID 字符串）。"""
        raw = course.raw if isinstance(course.raw, dict) else {}
        body = await self.client().request(
            endpoints.UnipusApp.PORTAL,
            "POST",
            endpoints.PORTAL_STUDY_STRATEGY,
            family=endpoints.UnipusApp.PORTAL.value,
            host_headers=True,
            payload={
                "id": raw.get("strategy_id"),
                "strategyId": raw.get("strategy_id"),
                "courseResourceId": raw.get("course_resource_id"),
                "courseId": raw.get("course_resource_id"),
                "resourceId": raw.get("resource_id"),
                "courseInstanceId": raw.get("course_instance_id"),
            },
        )
        units = parsing.dig(body, "value", "courseUnitStrategyList")
        out: dict[str, bool] = {}
        if isinstance(units, list):
            for unit in units:
                for task in (unit.get("requiredTask") or []) if isinstance(unit, dict) else []:
                    if isinstance(task, str) and task:
                        out[task] = True
                    elif isinstance(task, dict):
                        gid = task.get("taskId") or task.get("groupId") or task.get("id")
                        if gid:
                            out[str(gid)] = True
        return out

    async def native_assignment_state(self, assignment_id: str) -> dict[str, Any]:
        """该任务组的完成状态（``progress/v2``，单任务真源）。

        ⚠️ **``score_pct`` 不是正确率，别拿它判「满分」**（2026-10-20 实测，
        261 组统计）：平台对 ``score=[1,1,1,1,1,0,0,0,0,0]`` 也回
        ``score_pct=1``、``score_avg=100``；共有 15 个「没全对但 score_pct=1」的组，
        真实得分率低到 0.22。它更像「是否达到某个平台内部门槛 / 是否完成」。

        所以这里另外算两个**可信**字段：

        - ``total_items`` / ``correct_items``：逐项得分（``state.score`` 里的 0/1）
          的个数与其中得 1 的个数；
        - ``full_marks``：有计分点且**逐项全 1** 才算满分。没有计分点（纯学习/内容组）
          不看分数，用 ``finished`` 表示「平台已记过账」。
        """
        instance_id, group_id = split_assignment_id(assignment_id)
        state = await self.client().fetch_group_state(instance_id, group_id)
        score = list(state.score)
        total = len(score)
        correct = sum(1 for value in score if value == 1)
        finished = bool(state.first_pass_datetime)
        return {
            "finished": finished,
            "first_pass": state.first_pass_datetime,
            # 平台原值，只作参考（语义不可靠，见 docstring）
            "score_pct": state.score_pct,
            "score": score,
            "total_items": total,
            "correct_items": correct,
            "full_marks": bool(total) and correct == total,
            "server_state": state.server_state,
        }

    async def native_submit(
        self, assignment_id: str, *, answer_overrides: dict[str, list[str]] | None = None
    ) -> dict[str, Any]:
        """真交：内容 → 答案 → 构造/校验 → POST → 回读 ``progress/v2``。

        不可逆。服务层只在人工确认后才调到这里；本地校验不通过时**拒绝发出**。
        """
        plan = await self._build_plan(assignment_id, answer_overrides=answer_overrides)
        if plan.blockers:
            raise NotSupportedError(
                "本地校验未通过，拒绝提交（未发出写请求）：" + "；".join(plan.blockers)
            )
        instance_id, group_id = split_assignment_id(assignment_id)
        result, readback, readback_error = await self._post_and_readback(
            instance_id, group_id, plan
        )
        data = {
            "platform": self.name,
            "assignment_id": assignment_id,
            "dry_run": False,
            "submitted": result.accepted,
            "ok": result.accepted,
            "server_finish": readback.finished if readback is not None else None,
            "first_pass": (
                readback.first_pass_datetime if readback is not None else None
            ),
            "readback": _readback_dict(readback),
            "readback_error": readback_error,
            "score_pct": result.score_pct,
            "score": list(result.score),
            "code": result.code,
            "code_type": result.code_type,
            "message": _submit_message(result, readback, readback_error),
            "submit_type": plan.submit_type,
            "question_count": plan.question_count,
            "item_count": plan.item_count,
            "can_submit": plan.submittable,
            "warnings": list(plan.warnings),
            "blockers": list(plan.blockers),
        }
        lines = [
            f"服务端已接受：{'是' if result.accepted else '否'}",
            f"code={result.code!r}（类型 {result.code_type}）",
            f"得分率：{result.score_pct}",
            f"提交类型 {plan.submit_type} · 题目 {plan.question_count} · 计分点 {plan.item_count}",
        ]
        if readback is not None:
            lines.append(
                f"回读 progress/v2：finish={readback.finished} "
                f"score={list(readback.score)} 得分率={readback.score_pct}"
            )
        if readback_error:
            lines.append(f"回读失败：{readback_error}")
        for warning in plan.warnings:
            lines.append(f"⚠️ {warning}")
        data.update(
            {
                "kind": "message",
                "action": "submit",
                "title": f"{assignment_id} · 提交结果",
                "message": "\n".join(lines),
            }
        )
        return data

    # -- 提交辅助（submit / native_* 共用同一份构造逻辑）-------------------

    async def _build_plan(
        self, assignment_id: str, *, answer_overrides: dict[str, list[str]] | None = None
    ) -> submit_mod.SubmitPlan:
        """内容 + 标准答案 → 提交计划（**只读**，不发写请求）。"""
        if getattr(self.ctx, "http", None) is None:
            raise NotSupportedError(
                "U校园提交需要 AdapterContext.http（协议型适配器），当前没有注入"
            )
        instance_id, group_id = split_assignment_id(assignment_id)
        content = await self.client().fetch_content(instance_id, group_id)
        standard = await self.client().fetch_answers(instance_id, group_id)
        session = self.session
        return submit_mod.build_submit_plan(
            course_id=self._course_v2(instance_id),
            group_id=group_id,
            open_id=session.open_id if session is not None else "",
            questions=content,
            standard_answers=standard,
            self_report_scores=self.self_report_scores,
            subjective_placeholder=self.subjective_placeholder,
            answer_overrides=answer_overrides,
        )

    def _plan_summary(
        self, plan: submit_mod.SubmitPlan, *, answers: Sequence[Answer]
    ) -> dict[str, Any]:
        """干跑摘要：plan 视图 + ``answers`` 参数的对照信息。"""
        data = plan.as_dict()
        data["dry_run"] = True
        data["platform"] = self.name
        data["answers_argument_used"] = False
        data["answers_argument_count"] = len(answers)
        data["answers_argument_note"] = (
            "U校园转发服务端标准答案（规格 §7.3），answers 参数不参与平台载荷；"
            "这里只做数量对照。"
        )
        return data

    async def _post_and_readback(
        self, instance_id: str, group_id: str, plan: submit_mod.SubmitPlan
    ) -> tuple[submit_mod.SubmitResult, GroupState | None, str]:
        """POST 提交端点 + 回读 ``progress/v2``（规格 §8.3）。

        - 限流 ``UnipusRateLimited`` **原样上抛**给调度层（不 sleep、不重试）；
        - 回读失败软着陆：不影响「提交请求已被接受」这一事实，只把原因记下来。
        """
        self.log.info("提交 %s/%s：%s", instance_id, group_id, plan.summary())
        for warning in plan.warnings:
            self.log.warning("提交前提示：%s", warning)

        document = await self.client().request(
            endpoints.UnipusApp.UCONTENT,
            "POST",
            endpoints.UCONTENT_SUBMIT,
            family="ucontent",
            payload=plan.payload,
        )
        result = submit_mod.parse_submit_result(document)
        self.log.info(
            "提交响应：code=%r（类型 %s）：%s", result.code, result.code_type, result.summary()
        )

        readback: GroupState | None = None
        readback_error = ""
        try:
            readback = await self.client().fetch_group_state(instance_id, group_id)
            self.log.info(
                "提交后回读 progress/v2：first_pass=%s finished=%s score_pct=%s",
                readback.first_pass_datetime,
                readback.finished,
                readback.score_pct,
            )
        except UnipusRateLimited:
            raise
        except Exception as exc:  # noqa: BLE001 - 回读失败不影响「已被接受」的事实
            readback_error = f"{type(exc).__name__}: {exc}"
            self.log.warning("提交后回读状态失败（不影响提交结果本身）: %s", readback_error)
        return result, readback, readback_error

    def _course_v2(self, instance_id: str) -> str:
        """实例 ID → ``course-v2:...`` 形态（规格 §6.1）。"""
        return ("course-v2:" + instance_id) if not instance_id.startswith("course-v2:") else instance_id

    async def fetch_standard_answers(
        self,
        assignment: Assignment,
        *,
        expected_count: int | None = None,
        expected_child_counts: Sequence[int] | None = None,
    ) -> list[StandardAnswer]:
        """**适配器扩展方法**（不在 ``PlatformAdapter`` 契约里）。

        标准答案由服务端下发，字符串语义未确认（规格 U2），所以**不合成**
        ``core.Answer``：只按内容题序原样返回，供后续 M2 提交时塞进
        ``Answer.raw``。

        两个可选的一致性校验参数（规格第 11.2 节第 2 条要求实现者自己加）：

        - ``expected_count``：题目条数（通常 ``len(await fetch_questions(...))``）；
        - ``expected_child_counts``：**逐题**的子题数（从 ``fetch_questions`` 的
          ``Question.raw["child_count"]`` 取）。

        提交载荷里 ``isCompleted`` 的长度由**内容侧**子题数决定、
        ``thirdPartyJudges`` 由**答案侧**子题数决定，两者不等就会被平台拒
        （``300100`` / 越界）。所以不一致的组必须在这里被判为"不可提交"。
        """
        course_instance_id, group_id = split_assignment_id(assignment.remote_id)
        answers = await self.client().fetch_answers(course_instance_id, group_id)
        if expected_count is not None and len(answers) != expected_count:
            raise UnipusProtocolError(
                f"答案数与内容题数不一致：内容 {expected_count} 题，答案 {len(answers)} 条"
                f"（{assignment.remote_id}）；这组不可提交"
            )
        if expected_child_counts is not None:
            counts = list(expected_child_counts)
            if len(counts) != len(answers):
                raise UnipusProtocolError(
                    f"逐题子题数校验需要 {len(answers)} 个期望值，实际给了 {len(counts)} 个"
                )
            for index, (answer, expected) in enumerate(zip(answers, counts)):
                if len(answer.children) != expected:
                    raise UnipusProtocolError(
                        f"第 {index} 题子题数不一致：内容侧 {expected}，答案侧 "
                        f"{len(answer.children)}（{assignment.remote_id}）；这组不可提交"
                    )
        return list(answers)


# --------------------------------------------------------------------------
# 提交辅助
# --------------------------------------------------------------------------


def _plan_envelope(data: dict[str, Any], assignment_id: str) -> dict[str, Any]:
    """把提交计划的机器字段**另挂**一份展示信封（控制台按 kind 渲染）。

    为什么不让 ``native_plan`` 直接返回信封：流水线也要消费同一份 plan
    （``can_submit`` / ``note`` / ``questions``），机器字段必须保持原样。
    信封键（``kind`` / ``fields`` / ``sections``）与机器字段互不冲突。
    """
    rows: list[dict[str, Any]] = []
    for index, item in enumerate(data.get("questions") or [], start=1):
        stem = str(item.get("stem") or "").strip()
        rows.append(
            {
                "index": index,
                "kind": item.get("kind") or "—",
                "children": item.get("child_count"),
                "stem": (stem[:140] + "…") if len(stem) > 140 else (stem or "（无文字题干）"),
                "answer": item.get("answer") or "—",
                "points": item.get("item_count"),
            }
        )
    blockers = [str(item) for item in (data.get("blockers") or [])]
    warnings = [str(item) for item in (data.get("warnings") or [])]
    return {
        "kind": "detail",
        "action": "submit",
        "title": f"{data.get('group_id') or assignment_id} · 提交计划（干跑）",
        "fields": [
            {"label": "任务号", "value": assignment_id},
            {"label": "分组", "value": data.get("group_id") or "—"},
            {"label": "提交类型", "value": data.get("submit_type")},
            {"label": "题目数", "value": data.get("question_count")},
            {"label": "计分点", "value": data.get("item_count")},
            {"label": "可提交", "value": "是" if data.get("can_submit") else "否"},
            {"label": "结论", "value": data.get("verdict") or "—"},
            {"label": "阻塞项", "value": "；".join(blockers) or "无"},
        ],
        "sections": [
            {
                "label": "题目与将要提交的答案",
                "kind": "table",
                "columns": [
                    {"key": "index", "label": "#"},
                    {"key": "kind", "label": "平台题型"},
                    {"key": "children", "label": "子题"},
                    {"key": "stem", "label": "题干"},
                    {"key": "answer", "label": "将提交的答案"},
                    {"key": "points", "label": "计分点"},
                ],
                "rows": rows,
            },
            {
                "label": "提示",
                "kind": "text",
                "text": "\n".join(warnings) or "无",
            },
        ],
    }


def _readback_dict(state: GroupState | None) -> dict[str, Any] | None:
    """回读 ``progress/v2`` 的摘要（服务端接受 ≠ 达标，规格 §8.3）。"""
    if state is None:
        return None
    return {
        "first_pass": state.first_pass_datetime,
        "finished": state.finished,
        "score": list(state.score),
        "score_pct": state.score_pct,
        "server_state": state.server_state,
        "last_submit": state.last_submit,
    }


def _submit_message(
    result: submit_mod.SubmitResult,
    readback: GroupState | None,
    readback_error: str,
) -> str:
    """提交结果的一句话说明（含「接受 ≠ 达标」的判定）。"""
    parts = [result.summary()]
    if result.accepted:
        if readback is None:
            parts.append(
                "回读 progress/v2 失败，达标情况未知"
                + (f"（{readback_error}）" if readback_error else "")
            )
        elif readback.finished:
            parts.append(f"回读：first_pass={readback.first_pass_datetime}（已记录首做）")
        else:
            parts.append(
                "回读：服务端仍无 first_pass 记录 —— **接受 ≠ 达标**，"
                "成绩是否记下需稍后重读 progress/v2"
            )
        if readback is not None and readback.score_pct is not None:
            parts.append(f"服务端得分率 {readback.score_pct:.0%}")
    return "；".join(parts)


# --------------------------------------------------------------------------
# 翻译辅助
# --------------------------------------------------------------------------


def _merge_bookshelf(
    bindings: list[CourseBinding], books: tuple[BookshelfBook, ...]
) -> list[CourseBinding]:
    """用书架条目补 ``activated`` 与缺失的 ``resourceId``。

    匹配键优先 ``course_instance_id``，退到 ``resource_id``（规格第 6.4 节把
    「有 instanceId 或 resourceId」当作教材节点判据）。
    """
    by_instance = {book.course_instance_id: book for book in books if book.course_instance_id}
    by_resource = {book.resource_id: book for book in books if book.resource_id}
    merged: list[CourseBinding] = []
    for binding in bindings:
        book = by_instance.get(binding.course_instance_id) or by_resource.get(binding.resource_id)
        if book is None:
            merged.append(binding)
            continue
        merged.append(
            replace(
                binding,
                activated=book.activated,
                resource_id=binding.resource_id or book.resource_id,
            )
        )
    return merged


def _course_instance_id(course: Course) -> str:
    instance_id = course.raw.get("course_instance_id") if isinstance(course.raw, dict) else None
    if not instance_id:
        raise UnipusProtocolError(
            f"课程 {course.remote_id!r} 的 raw 里没有 course_instance_id，无法定位实例"
        )
    return str(instance_id)



def _ms_to_text(value: Any) -> str:
    """epoch 毫秒 → ``YYYY-MM-DD HH:MM``（本地时区）；无效值返回空串。"""
    if value is None or isinstance(value, bool):
        return ""
    try:
        stamp = float(value)
    except (TypeError, ValueError):
        return ""
    if stamp <= 0:
        return ""
    if stamp > 1e11:      # 毫秒
        stamp /= 1000.0
    try:
        return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return ""

def _to_course(binding: CourseBinding) -> Course:
    parts = [part for part in (binding.class_name, binding.book_name) if part]
    return Course(
        remote_id=binding.remote_id,
        name=" · ".join(parts) or binding.remote_id,
        # 规格里没有教师与学期字段，留空而不是猜
        teacher="",
        term="",
        raw={
            "class_id": binding.class_id,
            "class_name": binding.class_name,
            "class_numeric_id": binding.class_numeric_id,
            "course_instance_id": binding.course_instance_id,
            "course_resource_id": binding.course_resource_id,
            "resource_id": binding.resource_id,
            "strategy_id": binding.strategy_id,
            "book_name": binding.book_name,
            "finish_point_num": binding.finish_points,
            "total_point_num": binding.total_points,
            "activated": binding.activated,
            "book": binding.raw,
        },
    )


def _to_assignment(
    course: Course, unit: parsing.CatalogUnit, group: parsing.CatalogGroup, *, resource_id: str
) -> Assignment:
    base = (group.raw or {}).get("base")
    tab_type = (group.raw or {}).get("tab_type")
    type_key, type_label = parsing.task_type_of(base, tab_type)
    return Assignment(
        remote_id=pack_assignment_id(_course_instance_id(course), group.group_id),
        title=group.name or group.group_id,
        # 目录节点只有 base/name/role/tab_type/url，判断不出任务类别：
        # 保持默认 HOMEWORK 并在 raw 里标记（lead 已裁决不推断）
        kind=TaskKind.HOMEWORK,
        course_name=course.name,
        deadline=None,  # 规格未提供截止时间
        progress=0.0,
        finished=False,
        questions=[],
        url="",  # 规格未提供前端页面 URL
        raw={
            "course_instance_id": _course_instance_id(course),
            "unit_id": unit.unit_id,
            "unit_name": unit.name,
            "group_id": group.group_id,
            "base": group.base,
            "tab_type": group.tab_type,
            # 平台题型（听力/词汇/阅读/翻译/写作/单元测验/口语…），详情页展示用
            "type": type_key,
            "type_label": type_label,
            "resource_id": resource_id,
            KIND_UNCONFIRMED_KEY: True,
            STATE_UNCONFIRMED_KEY: True,
            "group": group.raw,
        },
    )


def _to_question(item: parsing.ContentQuestion) -> Question:
    #: 旧版规格（U1）说题面不可得；2026-10-20 用真实内容样本联调后已能取到：
    #: ``children[].quesText`` 是子题题干（HTML），``children[].options[]`` 是选项。
    #: 取不到时才退化成「题干不可得」，指纹回落到平台题目 ID。
    stem_unavailable = not item.stem and not item.options
    return Question(
        stem=item.stem,
        type=item.core_type,
        options=list(item.options),
        remote_id=item.instance_id,
        score=None,  # 规格没有题目分值字段
        raw={
            STEM_UNAVAILABLE_KEY: stem_unavailable,
            "unipus_type": item.unipus_type,
            "item_count": item.item_count,
            "child_count": item.child_count,
            "reply_type": item.reply_type,
            "question_type": item.question_type,
            "category": item.category,
            "media_types": list(item.media_types),
            # 提交 progress 的键必须用 contents 下标，不是 type（踩过的坑）
            "media_indexes": list(item.media_indexes),
            "children": [dict(child) for child in item.children],
            "item": item.item,
            "inner": item.inner,
        },
    )
