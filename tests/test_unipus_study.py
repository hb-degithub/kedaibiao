"""U校园「任务模式学习计时」动作（``unipus/study``）测试 —— 完全离线。

覆盖四块：

1. **注册表**：``study`` 是写操作（``mutates=True``）、``course`` 必填、
   ``seconds``/``limit`` 是 int；并且没有动到 ``unipus/duration``、``unipus/submit``；
2. **目标选择**：只挑「必修 + 学习类」；``limit`` 截断；``unit`` 过滤；
   拿不到 micro 的组**跳过并警告**（绝不拿单元 id 顶替 ``tag2``）；
3. **干跑**：一条连接都不建（把 ``run_task_duration`` 换成「一调就记」的假函数）；
4. **真跑**：逐组 start/stop 之后读学习记录，把**计时前后**的 ``duration`` 并排列出。

全部用假适配器/假客户端，不发任何网络请求、不建 WS 连接。
"""

from __future__ import annotations

import copy
import unittest
from unittest import mock

from kedaibiao.api import actions
from kedaibiao.api.actions import ActionInputError, load_builtin_actions
from kedaibiao.core.models import Course
from kedaibiao.platforms.unipus import duration, endpoints
from kedaibiao.platforms.unipus.client import UnipusSession

COURSE = Course(
    remote_id="res-1",
    name="视听说教程2 · 三B班",
    raw={
        "course_resource_id": "res-1",
        "class_id": "cls-1",
        "class_numeric_id": "9001",
    },
)

PAGE_BASE = (
    "https://ucontent.unipus.cn/_explorationpc_default/pc.html"
    "?cid=cls-1&cloudCurriculaId=9001&source=cloud&courseResourceId=res-1"
)

#: 教材树（真实形状：adapter.native_course_tree 的返回）
TREE = {
    "instance_id": "course-v2:inst+book+2024",
    "page_base": PAGE_BASE,
    "units": [
        {
            "id": "u1",
            "name": "Unit 1",
            "groups": [
                {
                    "id": "g1", "name": "阅读", "unit_id": "u1",
                    "required": True, "type": "rich-text-read", "is_study": True,
                },
                {
                    "id": "g2", "name": "听力", "unit_id": "u1",
                    "required": True, "type": "audio-learn", "is_study": True,
                },
                {
                    "id": "g3", "name": "单元测验", "unit_id": "u1",
                    "required": True, "type": "exit-ticket", "is_study": False,
                },
                {
                    "id": "g4", "name": "口语", "unit_id": "u1",
                    "required": False, "type": "oral", "is_study": False,
                },
            ],
        },
        {
            "id": "u2",
            "name": "Unit 2",
            "groups": [
                {
                    "id": "g5", "name": "视频", "unit_id": "u2",
                    "required": True, "type": "video-point-read", "is_study": True,
                },
            ],
        },
        {
            "id": "u3",
            "name": "Unit 3",
            "groups": [
                {
                    "id": "g6", "name": "无 micro 的阅读", "unit_id": "u3",
                    "required": True, "type": "rich-text-read", "is_study": True,
                },
            ],
        },
    ],
}

#: 单元 → 真实 micro（u3 故意没有，用来验证「跳过并警告」）
MICROS = {"u1": ["m1"], "u2": ["m2"], "u3": []}

GROUP_UNIT = {group["id"]: group["unit_id"] for unit in TREE["units"] for group in unit["groups"]}


class FakeClient:
    """假 ``UnipusClient``：按路径造响应，并把学习时长存在内存里（可被「计时」改动）。"""

    def __init__(
        self,
        *,
        open_id: str = "open-1",
        app_user_id: str = "app-1",
        durations: dict[str, float | None] | None = None,
    ) -> None:
        self.session = UnipusSession(
            portal_token="jwt",
            open_id=open_id,
            app_user_id=app_user_id,
            school="示例大学",
        )
        self.durations = dict(durations or {"g1": None, "g2": 61.0, "g5": 100.0})
        self.micro_calls: list[str] = []
        self.study_calls: list[str] = []

    def auth_headers(self, app: object, *, host_headers: bool = False) -> dict[str, str]:
        return {endpoints.UCONTENT_AUTH_HEADER: "annotator-token"}

    async def request(
        self,
        app: object,
        method: str,
        path: str,
        *,
        family: str,
        path_params: dict[str, object] | None = None,
        query: dict[str, object] | None = None,
        payload: dict[str, object] | None = None,
        host_headers: bool = False,
    ) -> object:
        if path == endpoints.UCONTENT_UNIT_PROGRESS:
            unit_id = str((path_params or {}).get("unit_id") or "")
            self.micro_calls.append(unit_id)
            return {
                "code": 0,
                "rt": {"micros": {f"{unit_id}/{micro}": {} for micro in MICROS.get(unit_id, [])}},
            }
        if path == endpoints.PORTAL_STUDY_RECORD_UNIT:
            unit_id = str((query or {}).get("nodeId") or "")
            self.study_calls.append(unit_id)
            groups = [
                group_id
                for group_id, owner in GROUP_UNIT.items()
                if owner == unit_id and group_id in self.durations
            ]
            return {
                "code": 1,
                "value": {
                    "list": [
                        {
                            "role": "group",
                            "nodeId": group_id,
                            "name": group_id,
                            "duration": self.durations.get(group_id),
                            "finishProgress": 1,
                        }
                        for group_id in groups
                    ]
                },
            }
        raise AssertionError(f"未预期的请求：{method} {path}")


class FakeAdapter:
    """动作层用到的三个方法，其余一律不实现（越界调用会 AttributeError）。"""

    name = "unipus"

    def __init__(self, client: FakeClient) -> None:
        self._client = client
        self.tree_calls: list[bool] = []

    def client(self) -> FakeClient:
        return self._client

    async def list_courses(self) -> list[Course]:
        return [COURSE]

    async def native_course_tree(
        self, course: Course, *, with_state: bool = True, state_scope: str = "required"
    ) -> dict[str, object]:
        assert course is COURSE
        self.tree_calls.append(with_state)
        return copy.deepcopy(TREE)


def _fake_run(records: list[tuple[object, ...]], client: FakeClient):
    """假的 ``duration.run_task_duration``：不建连接，但把「记账」写回假客户端。"""

    def run(open_id, token, targets, *, seconds, page_base, confirm=False, **kwargs):
        records.append((open_id, token, [t.group for t in targets], seconds, page_base, confirm))
        plan = duration.TaskDurationPlan(
            url="wss://ucontent.unipus.cn/unipusio/",
            page_base=page_base,
            targets=tuple(targets),
            requested_seconds=seconds,
        )
        report = duration.TaskDurationReport(plan=plan, dry_run=False, connected=True)
        report.starts_sent = len(targets)
        report.stops_sent = len(targets)
        for index, target in enumerate(targets):
            report.records.append(
                duration.TaskTargetRecord(
                    index=index,
                    target=target,
                    start_timer_ms=1_000,
                    stop_timer_ms=1_000 + int(seconds * 1000),
                    start_ack=duration.TaskAck(
                        index=index * 2, code=0, msg="ok", ok=True, concurrent=1
                    ),
                    stop_ack=duration.TaskAck(index=index * 2 + 1, code=0, msg="ok", ok=True),
                )
            )
            current = client.durations.get(target.group) or 0.0
            client.durations[target.group] = current + seconds
        return report

    return run


def _handler():
    return actions.get_handler("unipus", "study")


def _table(env: dict) -> dict:
    return next(section for section in env["sections"] if section["kind"] == "table")


def _fields(env: dict) -> dict[str, str]:
    return {item["label"]: item["value"] for item in env["fields"]}


def _text(env: dict) -> str:
    return "\n".join(
        section.get("text", "") for section in env["sections"] if section["kind"] == "text"
    )


class StudyRegistryTest(unittest.TestCase):
    def setUp(self) -> None:
        load_builtin_actions()

    def test_study_is_registered_as_mutating(self) -> None:
        specs = {spec.name: spec for spec in actions.register_platform("unipus")}
        self.assertIn("study", specs)
        self.assertTrue(specs["study"].mutates)
        self.assertIn("写操作", specs["study"].label)
        required = {param.name for param in specs["study"].params if param.required}
        self.assertEqual(required, {"course"})
        types = {param.name: param.type for param in specs["study"].params}
        self.assertEqual(types["seconds"], "int")
        self.assertEqual(types["limit"], "int")
        self.assertEqual(types["unit"], "string")

    def test_existing_actions_are_untouched(self) -> None:
        names = {spec.name for spec in actions.register_platform("unipus")}
        for name in ("duration", "submit", "answers", "progress", "exams", "homework"):
            self.assertIn(name, names)
        self.assertTrue(actions.has_action("unipus", "study"))


class StudyDryRunTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        load_builtin_actions()
        self.client = FakeClient()
        self.adapter = FakeAdapter(self.client)
        self.planned: list[tuple[object, ...]] = []
        patcher = mock.patch.object(
            duration, "run_task_duration", _fake_run(self.planned, self.client)
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_lists_required_study_groups_only(self) -> None:
        env = await _handler()(self.adapter, {"course": "res-1"})
        self.assertEqual(env["kind"], "detail")
        rows = _table(env)["rows"]
        self.assertEqual([row["group"] for row in rows], ["g1", "g2", "g5"])
        by_group = {row["group"]: row for row in rows}
        self.assertEqual(by_group["g1"]["micro"], "m1", "tag2 必须是真实 micro")
        self.assertEqual(by_group["g5"]["micro"], "m2")
        self.assertEqual(by_group["g1"]["seconds"], 60, "默认每组 60 秒")
        self.assertEqual(by_group["g1"]["unit"], "u1")
        self.assertEqual(self.planned, [], "干跑不能真的跑计时")
        # u3 也探一次（它的组是真候选），拿不到 micro 才跳过；同单元只请求一次
        self.assertEqual(self.client.micro_calls, ["u1", "u2", "u3"])
        self.assertIn("跳过", _text(env))
        self.assertIn("读不到 micro", _text(env))

    async def test_fields_explain_the_plan(self) -> None:
        env = await _handler()(self.adapter, {"course": "res-1"})
        fields = _fields(env)
        self.assertEqual(fields["课程实例"], "course-v2:inst+book+2024")
        self.assertEqual(fields["班级教材 ID"], "res-1")
        self.assertEqual(fields["每组秒数"], "60s")
        self.assertEqual(fields["预计总耗时"], "3.0 分钟", "3 组 × 60 秒")
        self.assertIn("未建立任何连接", fields["干跑"])
        self.assertIn("干跑", env["label"])

    async def test_seconds_and_limit_are_honoured(self) -> None:
        env = await _handler()(self.adapter, {"course": "res-1", "seconds": "30", "limit": "2"})
        rows = _table(env)["rows"]
        self.assertEqual([row["group"] for row in rows], ["g1", "g2"])
        self.assertEqual({row["seconds"] for row in rows}, {30})

    async def test_unit_filter_keeps_one_unit(self) -> None:
        env = await _handler()(self.adapter, {"course": "res-1", "unit": "u2"})
        rows = _table(env)["rows"]
        self.assertEqual([row["group"] for row in rows], ["g5"])

    async def test_unknown_unit_raises(self) -> None:
        with self.assertRaises(ActionInputError):
            await _handler()(self.adapter, {"course": "res-1", "unit": "u9"})

    async def test_missing_course_raises(self) -> None:
        with self.assertRaises(ActionInputError):
            await _handler()(self.adapter, {})

    async def test_unknown_course_raises(self) -> None:
        with self.assertRaises(ActionInputError):
            await _handler()(self.adapter, {"course": "nope"})

    async def test_bad_seconds_raises(self) -> None:
        for bad in ("5", "2000", "abc", "-1"):
            with self.subTest(seconds=bad), self.assertRaises(ActionInputError):
                await _handler()(self.adapter, {"course": "res-1", "seconds": bad})

    async def test_bad_limit_raises(self) -> None:
        for bad in ("-1", "51", "abc"):
            with self.subTest(limit=bad), self.assertRaises(ActionInputError):
                await _handler()(self.adapter, {"course": "res-1", "limit": bad})

    async def test_missing_app_user_id_raises(self) -> None:
        client = FakeClient(app_user_id="")
        adapter = FakeAdapter(client)
        with self.assertRaises(ActionInputError) as caught:
            await _handler()(adapter, {"course": "res-1"})
        self.assertIn("app_user_id", str(caught.exception))

    async def test_non_study_course_falls_back_with_warning(self) -> None:
        tree = copy.deepcopy(TREE)
        for unit in tree["units"]:
            for group in unit["groups"]:
                group["is_study"] = False
                group["type"] = "exit-ticket"
        adapter = FakeAdapter(self.client)
        with mock.patch.object(adapter, "native_course_tree", return_value=tree):
            env = await _handler()(adapter, {"course": "res-1"})
        rows = _table(env)["rows"]
        self.assertTrue(rows, "学习类为空时要退化为必修组，而不是直接报错")
        self.assertIn("没有学习类必修组", _text(env))


class StudyRunTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        load_builtin_actions()
        self.client = FakeClient()
        self.adapter = FakeAdapter(self.client)
        self.planned: list[tuple[object, ...]] = []
        patcher = mock.patch.object(
            duration, "run_task_duration", _fake_run(self.planned, self.client)
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_confirm_runs_with_measured_payload(self) -> None:
        await _handler()(
            self.adapter,
            {"course": "res-1", "seconds": "30", "limit": "2", "confirm": "true"},
        )
        self.assertEqual(len(self.planned), 1, "confirm=true 必须真的跑一轮")
        open_id, token, groups, seconds, page_base, confirm = self.planned[0]
        self.assertEqual(open_id, "open-1")
        self.assertEqual(token, "annotator-token", "WS 用的是 annotator token，不是门户 JWT")
        self.assertEqual(groups, ["g1", "g2"])
        self.assertEqual(seconds, 30)
        self.assertEqual(page_base, PAGE_BASE)
        self.assertTrue(confirm)
        self.assertEqual(self.client.study_calls, ["u1", "u1"], "计时前后各读一次")

    async def test_compare_rows_show_before_and_after(self) -> None:
        env = await _handler()(
            self.adapter, {"course": "res-1", "seconds": "30", "limit": "2", "confirm": "true"}
        )
        rows = {row["group"]: row for row in _table(env)["rows"]}
        # g1 原本 null → 30 秒
        self.assertEqual(rows["g1"]["before"], "—（null）")
        self.assertEqual(rows["g1"]["after"], "30 秒")
        self.assertEqual(rows["g1"]["delta"], "新增 +30 秒")
        # g2 原本 61 → 91
        self.assertEqual(rows["g2"]["before"], "61 秒")
        self.assertEqual(rows["g2"]["after"], "91 秒")
        self.assertEqual(rows["g2"]["delta"], "+30 秒")
        self.assertEqual(rows["g1"]["timer"], "30")
        self.assertEqual(rows["g1"]["ack"], "ok/ok")

    async def test_fields_report_acks_and_timer_delta(self) -> None:
        env = await _handler()(
            self.adapter, {"course": "res-1", "seconds": "30", "limit": "2", "confirm": "true"}
        )
        fields = _fields(env)
        self.assertEqual(fields["ack"], "4/4 条 code=0")
        self.assertEqual(fields["timer 差合计"], "60s")
        self.assertEqual(fields["连接"], "已建立")
        self.assertIn("已执行", env["label"])

    async def test_skipped_target_is_not_compared(self) -> None:
        # limit 覆盖到 u3（无 micro）时，只跳过它，其它组照跑
        env = await _handler()(self.adapter, {"course": "res-1", "confirm": "true"})
        table = _table(env)
        self.assertEqual([row["group"] for row in table["rows"]], ["g1", "g2", "g5"])
        self.assertIn("无 micro 的阅读", _text(env))
        self.assertEqual(self.planned[0][2], ["g1", "g2", "g5"])

    async def test_no_target_raises(self) -> None:
        tree = copy.deepcopy(TREE)
        for unit in tree["units"]:
            unit["groups"] = []
        adapter = FakeAdapter(self.client)
        with (
            mock.patch.object(adapter, "native_course_tree", return_value=tree),
            self.assertRaises(ActionInputError),
        ):
            await _handler()(adapter, {"course": "res-1"})


if __name__ == "__main__":
    unittest.main()
