"""作业与课程智能提醒轮询 + 飞书远程控制执行引擎。

职责拆分清晰：

1. :class:`MonitorConfig` —— 配置数据模型，持久化在 ``app_settings``（``monitor.*``），
   控制台保存后实时热生效，密钥字段只写不读；
2. :class:`MonitorStateStore` —— SQLite 持久化提醒去重表、消息去重表与审计日志，
   服务重启后不会把旧待办重复轰炸一遍；
3. :class:`SmartMonitor` ——
   - 后台轮询线程：按间隔复用 ``ConsoleService.sync_account_progress`` 巡检各平台
     活跃账号的未完成作业（含新作业发现 + 临近/紧急截止分级预警）与课程学习进度；
   - 飞书远程控制线程：免公网 IP 定时拉取飞书目标群指令（同时支持 HTTP 事件/卡片回调
     直达同一分发器），支持 ``巡检`` / ``待办`` / ``状态`` / ``干跑 A1`` / ``完成 A1`` /
     ``刷课 C1`` / ``刷课 东软`` / ``刷课 U校园`` / ``停止 <job_id>``；
   - 异步任务回执：由飞书远程触发的后台任务结束时，自动推送结果卡片到飞书。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from kedaibiao.config.overrides import OverrideStore
from kedaibiao.notify.feishu import (
    FeishuClient,
    FeishuConfig,
    ParsedCommand,
    build_reminder_card,
    build_result_card,
    format_grouped_assignments,
    format_grouped_courses,
    lark_oapi_available,
    parse_feishu_command,
)

log = logging.getLogger(__name__)

DEFAULT_PLATFORMS: tuple[str, ...] = (
    "unipus",
    "neusoft",
    "chaoxing",
    "itest",
    "pigai",
    "pinco",
)

PLATFORM_LABELS: dict[str, str] = {
    "unipus": "U校园",
    "neusoft": "东软智慧教育",
    "chaoxing": "学习通",
    "itest": "iTEST",
    "pigai": "批改网",
    "pinco": "希沃品课",
}

_STAGE_RANK = {"new": 1, "progress": 1, "soon": 2, "urgent": 3}

_SECRET_KEYS = ("webhook_secret", "app_secret", "verification_token")


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    raw = str(value).strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def _as_float(value: Any, default: float, *, low: float, high: float) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, num))


def _as_int(value: Any, default: int, *, low: int, high: int) -> int:
    try:
        num = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, num))


def _parse_csv(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, (list, tuple, set)):
        items = [str(x).strip() for x in raw]
    else:
        items = [x.strip() for x in str(raw or "").replace("，", ",").split(",")]
    seen: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.append(item)
    return tuple(seen)


def _mask_secret(secret: str) -> str:
    s = (secret or "").strip()
    if not s:
        return ""
    if len(s) <= 6:
        return "***"
    return f"{s[:3]}…{s[-3:]}"


def _parse_deadline_dt(text: Any) -> datetime | None:
    raw = str(text or "").strip()
    if not raw or raw in ("—", "-", "None"):
        return None
    normalized = raw.replace("T", " ").replace("/", "-")
    if normalized.endswith("Z"):
        normalized = normalized[:-1]
    # 去掉时区尾巴，按本地时间比较（与平台返回一致）
    if "+" in normalized[10:]:
        normalized = normalized[:10] + normalized[10:].split("+", 1)[0]
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
    ):
        try:
            return datetime.strptime(normalized[: len(fmt) + 2].strip(), fmt)
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.replace(tzinfo=None)
    except ValueError:
        return None


def in_quiet_hours(quiet_spec: str, now_dt: datetime | None = None) -> bool:
    """判断当前时间是否处于免打扰时段（如 ``23:00-07:30``）。"""
    spec = (quiet_spec or "").strip()
    if not spec or "-" not in spec:
        return False
    left, right = spec.split("-", 1)
    try:
        sh, sm = (int(x) for x in left.strip().split(":", 1))
        eh, em = (int(x) for x in right.strip().split(":", 1))
    except ValueError:
        return False
    cur = now_dt or datetime.now()
    now_m = cur.hour * 60 + cur.minute
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    if start_m == end_m:
        return False
    if start_m < end_m:
        return start_m <= now_m < end_m
    return now_m >= start_m or now_m < end_m


@dataclass(slots=True)
class MonitorConfig:
    """智能提醒轮询 + 飞书配置。"""

    enabled: bool = False
    interval_minutes: int = 30
    platforms: tuple[str, ...] = DEFAULT_PLATFORMS
    remind_assignments: bool = True
    remind_courses: bool = True
    deadline_soon_hours: float = 24.0
    deadline_urgent_hours: float = 6.0
    cooldown_hours: float = 12.0
    quiet_hours: str = ""
    feishu: FeishuConfig = field(default_factory=FeishuConfig)

    @classmethod
    def load(
        cls,
        overrides: Mapping[str, str],
        environ: Mapping[str, str] | None = None,
    ) -> MonitorConfig:
        env = environ or {}

        def get(key: str, env_key: str = "", default: str = "") -> str:
            full = f"monitor.{key}"
            if full in overrides:
                return str(overrides[full])
            if env_key and env_key in env:
                return str(env[env_key])
            return default

        raw_plats = get("platforms", "", "")
        plats = _parse_csv(raw_plats) if raw_plats else DEFAULT_PLATFORMS
        plats = tuple(p for p in plats if p in DEFAULT_PLATFORMS) or DEFAULT_PLATFORMS

        feishu = FeishuConfig(
            webhook_url=get("feishu.webhook_url", "KEDAIBIAO_FEISHU_WEBHOOK_URL", "").strip(),
            webhook_secret=get("feishu.webhook_secret", "KEDAIBIAO_FEISHU_WEBHOOK_SECRET", "").strip(),
            app_id=get("feishu.app_id", "KEDAIBIAO_FEISHU_APP_ID", "").strip(),
            app_secret=get("feishu.app_secret", "KEDAIBIAO_FEISHU_APP_SECRET", "").strip(),
            receive_id=get("feishu.receive_id", "KEDAIBIAO_FEISHU_RECEIVE_ID", "").strip(),
            receive_id_type=(
                get("feishu.receive_id_type", "KEDAIBIAO_FEISHU_RECEIVE_ID_TYPE", "chat_id").strip()
                or "chat_id"
            ),
            verification_token=get(
                "feishu.verification_token", "KEDAIBIAO_FEISHU_VERIFICATION_TOKEN", ""
            ).strip(),
            remote_control_enabled=_as_bool(
                get("feishu.remote_control_enabled", "KEDAIBIAO_FEISHU_REMOTE_CONTROL", "0"),
                False,
            ),
            long_connection_enabled=_as_bool(
                get("feishu.long_connection_enabled", "KEDAIBIAO_FEISHU_LONG_CONNECTION", "1"),
                True,
            ),
            poll_commands_enabled=_as_bool(
                get("feishu.poll_commands_enabled", "KEDAIBIAO_FEISHU_POLL_COMMANDS", "1"),
                True,
            ),
            command_poll_interval=_as_float(
                get("feishu.command_poll_interval", "", "6"),
                6.0,
                low=3.0,
                high=60.0,
            ),
            allowed_open_ids=_parse_csv(
                get("feishu.allowed_open_ids", "KEDAIBIAO_FEISHU_ALLOWED_OPEN_IDS", "")
            ),
            allow_remote_submit=_as_bool(
                get("feishu.allow_remote_submit", "KEDAIBIAO_FEISHU_ALLOW_REMOTE_SUBMIT", "0"),
                False,
            ),
            console_base_url=get(
                "feishu.console_base_url", "KEDAIBIAO_CONSOLE_BASE_URL", ""
            ).strip(),
        )
        return cls(
            enabled=_as_bool(get("enabled", "KEDAIBIAO_MONITOR_ENABLED", "0"), False),
            interval_minutes=_as_int(get("interval_minutes", "", "30"), 30, low=5, high=1440),
            platforms=plats,
            remind_assignments=_as_bool(get("remind_assignments", "", "1"), True),
            remind_courses=_as_bool(get("remind_courses", "", "1"), True),
            deadline_soon_hours=_as_float(
                get("deadline_soon_hours", "", "24"), 24.0, low=1.0, high=720.0
            ),
            deadline_urgent_hours=_as_float(
                get("deadline_urgent_hours", "", "6"), 6.0, low=0.5, high=168.0
            ),
            cooldown_hours=_as_float(
                get("cooldown_hours", "", "12"), 12.0, low=0.5, high=168.0
            ),
            quiet_hours=get("quiet_hours", "", "").strip(),
            feishu=feishu,
        )

    def to_public_dict(self) -> dict[str, Any]:
        """脱敏后的前端展示结构（密钥只返回是否已配置与脱敏预览）。"""
        f = self.feishu
        return {
            "enabled": self.enabled,
            "interval_minutes": self.interval_minutes,
            "platforms": list(self.platforms),
            "remind_assignments": self.remind_assignments,
            "remind_courses": self.remind_courses,
            "deadline_soon_hours": self.deadline_soon_hours,
            "deadline_urgent_hours": self.deadline_urgent_hours,
            "cooldown_hours": self.cooldown_hours,
            "quiet_hours": self.quiet_hours,
            "feishu": {
                "webhook_url": f.webhook_url,
                "webhook_secret_configured": bool(f.webhook_secret),
                "webhook_secret_preview": _mask_secret(f.webhook_secret),
                "app_id": f.app_id,
                "app_secret_configured": bool(f.app_secret),
                "app_secret_preview": _mask_secret(f.app_secret),
                "receive_id": f.receive_id,
                "receive_id_type": f.receive_id_type,
                "verification_token_configured": bool(f.verification_token),
                "verification_token_preview": _mask_secret(f.verification_token),
                "remote_control_enabled": f.remote_control_enabled,
                "long_connection_enabled": f.long_connection_enabled,
                "lark_oapi_available": lark_oapi_available(),
                "can_long_connect": f.can_long_connect,
                "poll_commands_enabled": f.poll_commands_enabled,
                "command_poll_interval": f.command_poll_interval,
                "allowed_open_ids": list(f.allowed_open_ids),
                "allow_remote_submit": f.allow_remote_submit,
                "console_base_url": f.console_base_url,
                "has_sender": f.has_any_sender,
                "can_poll_commands": f.can_poll_commands,
            },
        }


def save_monitor_config(
    store: OverrideStore, payload: Mapping[str, Any]
) -> None:
    """将控制台表单写入 ``app_settings``（空密钥不覆盖已有密钥，支持显式 ``clear_*``）。"""
    to_put: dict[str, str] = {}
    to_del: list[str] = []

    simple_bool = ("enabled", "remind_assignments", "remind_courses")
    for k in simple_bool:
        if k in payload:
            to_put[f"monitor.{k}"] = "1" if _as_bool(payload[k]) else "0"
    if "interval_minutes" in payload:
        to_put["monitor.interval_minutes"] = str(
            _as_int(payload["interval_minutes"], 30, low=5, high=1440)
        )
    if "platforms" in payload:
        plats = [p for p in _parse_csv(payload["platforms"]) if p in DEFAULT_PLATFORMS]
        to_put["monitor.platforms"] = ",".join(plats or DEFAULT_PLATFORMS)
    for k, low, high, default in (
        ("deadline_soon_hours", 1.0, 720.0, 24.0),
        ("deadline_urgent_hours", 0.5, 168.0, 6.0),
        ("cooldown_hours", 0.5, 168.0, 12.0),
    ):
        if k in payload:
            to_put[f"monitor.{k}"] = str(_as_float(payload[k], default, low=low, high=high))
    if "quiet_hours" in payload:
        qh = str(payload["quiet_hours"] or "").strip()
        if qh:
            to_put["monitor.quiet_hours"] = qh
        else:
            to_del.append("monitor.quiet_hours")

    f_raw = payload.get("feishu") if isinstance(payload.get("feishu"), Mapping) else {}
    for k in ("webhook_url", "app_id", "receive_id", "receive_id_type", "console_base_url"):
        if k in f_raw:
            val = str(f_raw[k] or "").strip()
            if val:
                to_put[f"monitor.feishu.{k}"] = val
            else:
                to_del.append(f"monitor.feishu.{k}")
    for k in ("remote_control_enabled", "long_connection_enabled", "poll_commands_enabled", "allow_remote_submit"):
        if k in f_raw:
            to_put[f"monitor.feishu.{k}"] = "1" if _as_bool(f_raw[k]) else "0"
    if "command_poll_interval" in f_raw:
        to_put["monitor.feishu.command_poll_interval"] = str(
            _as_float(f_raw["command_poll_interval"], 6.0, low=3.0, high=60.0)
        )
    if "allowed_open_ids" in f_raw:
        ids = _parse_csv(f_raw["allowed_open_ids"])
        if ids:
            to_put["monitor.feishu.allowed_open_ids"] = ",".join(ids)
        else:
            to_del.append("monitor.feishu.allowed_open_ids")
    for sk in _SECRET_KEYS:
        if f_raw.get(f"clear_{sk}"):
            to_del.append(f"monitor.feishu.{sk}")
        elif sk in f_raw:
            val = str(f_raw[sk] or "").strip()
            if val:
                to_put[f"monitor.feishu.{sk}"] = val

    if to_put:
        store.put_many(to_put)
    if to_del:
        store.delete(to_del)


class MonitorStateStore:
    """提醒去重、飞书消息去重与历史记录的 SQLite 持久化层。"""

    def __init__(self, db_path: str | Path) -> None:
        self.path = Path(db_path)

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.path, timeout=30.0)
        try:
            con.execute("PRAGMA busy_timeout=10000")
            con.execute(
                "CREATE TABLE IF NOT EXISTS monitor_alerts ("
                "  alert_key TEXT PRIMARY KEY,"
                "  stage TEXT NOT NULL,"
                "  last_notified_at REAL NOT NULL,"
                "  payload_json TEXT NOT NULL"
                ")"
            )
            con.execute(
                "CREATE TABLE IF NOT EXISTS monitor_events ("
                "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "  created_at TEXT NOT NULL,"
                "  kind TEXT NOT NULL,"
                "  title TEXT NOT NULL,"
                "  detail TEXT NOT NULL,"
                "  ok INTEGER NOT NULL"
                ")"
            )
            con.execute(
                "CREATE TABLE IF NOT EXISTS monitor_seen_messages ("
                "  message_id TEXT PRIMARY KEY,"
                "  processed_at REAL NOT NULL"
                ")"
            )
            con.commit()
        except Exception:
            con.close()
            raise
        return con

    def should_notify(
        self, alert_key: str, stage: str, *, cooldown_seconds: float, now: float | None = None
    ) -> bool:
        """判断是否应触发提醒：首次发现、升级到更紧急阶段、或超过冷却时间。"""
        ts = time.time() if now is None else now
        with closing(self._connect()) as con:
            row = con.execute(
                "SELECT stage, last_notified_at FROM monitor_alerts WHERE alert_key=?",
                (alert_key,),
            ).fetchone()
        if row is None:
            return True
        prev_stage, prev_ts = str(row[0]), float(row[1])
        if _STAGE_RANK.get(stage, 0) > _STAGE_RANK.get(prev_stage, 0):
            return True
        return (ts - prev_ts) >= cooldown_seconds

    def record_notified(
        self,
        entries: list[tuple[str, str, dict[str, Any]]],
        *,
        now: float | None = None,
    ) -> None:
        if not entries:
            return
        ts = time.time() if now is None else now
        rows = [
            (k, st, ts, json.dumps(meta, ensure_ascii=False))
            for k, st, meta in entries
        ]
        with closing(self._connect()) as con, con:
            con.executemany(
                "INSERT INTO monitor_alerts (alert_key, stage, last_notified_at, payload_json) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(alert_key) DO UPDATE SET stage=excluded.stage, "
                "last_notified_at=excluded.last_notified_at, payload_json=excluded.payload_json",
                rows,
            )

    def mark_message_seen(self, message_id: str) -> bool:
        """原子标记飞书消息已处理；返回 True 表示首次见到，False 表示重复。"""
        mid = (message_id or "").strip()
        if not mid:
            return True
        now = time.time()
        with closing(self._connect()) as con, con:
            cur = con.execute(
                "INSERT OR IGNORE INTO monitor_seen_messages (message_id, processed_at) "
                "VALUES (?, ?)",
                (mid, now),
            )
            # 清理 7 天前旧消息记录
            con.execute(
                "DELETE FROM monitor_seen_messages WHERE processed_at < ?",
                (now - 7 * 86400,),
            )
            return cur.rowcount > 0

    def add_event(self, kind: str, title: str, detail: str = "", *, ok: bool = True) -> None:
        with closing(self._connect()) as con, con:
            con.execute(
                "INSERT INTO monitor_events (created_at, kind, title, detail, ok) "
                "VALUES (?, ?, ?, ?, ?)",
                (_now_iso(), kind, title[:200], detail[:2000], 1 if ok else 0),
            )
            con.execute(
                "DELETE FROM monitor_events WHERE id NOT IN "
                "(SELECT id FROM monitor_events ORDER BY id DESC LIMIT 80)"
            )

    def recent_events(self, limit: int = 30) -> list[dict[str, Any]]:
        with closing(self._connect()) as con:
            rows = con.execute(
                "SELECT id, created_at, kind, title, detail, ok "
                "FROM monitor_events ORDER BY id DESC LIMIT ?",
                (max(1, min(80, int(limit))),),
            ).fetchall()
        return [
            {
                "id": int(r[0]),
                "created_at": str(r[1]),
                "kind": str(r[2]),
                "title": str(r[3]),
                "detail": str(r[4]),
                "ok": bool(r[5]),
            }
            for r in rows
        ]


class SmartMonitor:
    """智能提醒轮询器 + 飞书双向远程控制器。"""

    def __init__(self, service: Any, db_path: str | Path) -> None:
        self._service = service
        self._overrides = OverrideStore(db_path)
        self._state = MonitorStateStore(db_path)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._scan_thread: threading.Thread | None = None
        self._cmd_thread: threading.Thread | None = None
        self._ws_thread: threading.Thread | None = None
        self._ws_loop: Any = None
        self._ws_sig: str = ""
        self._last_ws_error: str = ""
        self._last_seen_sender: dict[str, Any] = {}
        self._scan_lock = threading.Lock()
        self._last_scan_at: str = ""
        self._last_scan_ok: bool | None = None
        self._last_scan_summary: str = ""
        self._last_scan_error: str = ""
        self._last_cmd_poll_at: str = ""
        self._last_cmd_poll_error: str = ""
        self._cmd_cursor_sec: int = int(time.time())
        #: 当前最新一次巡检得到的短编号映射（A1/A2... 与 C1/C2...）
        self._assignments: list[dict[str, Any]] = []
        self._courses: list[dict[str, Any]] = []
        self._by_code: dict[str, dict[str, Any]] = {}
        self._feishu_client: FeishuClient | None = None
        self._feishu_sig: str = ""

    # -- 配置与客户端 -----------------------------------------------------

    def config(self) -> MonitorConfig:
        raw = self._overrides.all("monitor.")
        return MonitorConfig.load(raw, environ=getattr(self._service, "environ", None))

    def feishu_client(self, cfg: MonitorConfig | None = None) -> FeishuClient:
        active = cfg or self.config()
        f = active.feishu
        sig = f"{f.webhook_url}|{f.webhook_secret}|{f.app_id}|{f.app_secret}|{f.receive_id}|{f.receive_id_type}"
        with self._lock:
            if self._feishu_client is None or self._feishu_sig != sig:
                self._feishu_client = FeishuClient(f)
                self._feishu_sig = sig
            return self._feishu_client

    def save_config(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        save_monitor_config(self._overrides, payload)
        # 刷新客户端缓存并按最新开关热启停后台线程
        with self._lock:
            self._feishu_client = None
            self._feishu_sig = ""
        self.reconcile_threads()
        return self.status()

    # -- 线程生命周期 -----------------------------------------------------

    def start(self) -> None:
        self._stop.clear()
        self.reconcile_threads()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._stop_ws_client()
        for attr in ("_scan_thread", "_cmd_thread", "_ws_thread"):
            th = getattr(self, attr)
            if th is not None and th.is_alive():
                th.join(timeout=timeout)
            setattr(self, attr, None)

    def _stop_ws_client(self) -> None:
        with self._lock:
            ws_loop = self._ws_loop
            self._ws_loop = None
            self._ws_sig = ""
        if ws_loop is not None:
            try:
                ws_loop.call_soon_threadsafe(ws_loop.stop)
            except Exception:  # noqa: BLE001
                pass

    def reconcile_threads(self) -> None:
        """根据当前配置热启/热停轮询线程、飞书官方长连接与群消息轮询线程。"""
        cfg = self.config()
        with self._lock:
            if cfg.enabled and (self._scan_thread is None or not self._scan_thread.is_alive()):
                self._stop.clear()
                self._scan_thread = threading.Thread(
                    target=self._scan_loop, name="kedaibiao-monitor-scan", daemon=True
                )
                self._scan_thread.start()
                log.info("智能提醒轮询已启动（每 %d 分钟）", cfg.interval_minutes)

            want_ws_sig = f"{cfg.feishu.app_id}:{cfg.feishu.app_secret}" if cfg.feishu.can_long_connect else ""
            if not want_ws_sig:
                if self._ws_loop is not None:
                    self._stop_ws_client()
            elif want_ws_sig != self._ws_sig or self._ws_thread is None or not self._ws_thread.is_alive():
                if self._ws_loop is not None:
                    self._stop_ws_client()
                self._stop.clear()
                self._ws_sig = want_ws_sig
                self._last_ws_error = ""
                self._ws_thread = threading.Thread(
                    target=self._ws_loop_runner,
                    args=(cfg.feishu.app_id.strip(), cfg.feishu.app_secret.strip(), want_ws_sig),
                    name="kedaibiao-feishu-ws",
                    daemon=True,
                )
                self._ws_thread.start()
                log.info("飞书官方 WebSocket 长连接客户端已启动（app_id=%s）", cfg.feishu.app_id.strip())

            if cfg.feishu.can_poll_commands and (
                self._cmd_thread is None or not self._cmd_thread.is_alive()
            ):
                self._stop.clear()
                # 只看启动之后的新消息，不重放历史群聊
                self._cmd_cursor_sec = int(time.time())
                self._cmd_thread = threading.Thread(
                    target=self._command_poll_loop,
                    name="kedaibiao-feishu-cmd-poll",
                    daemon=True,
                )
                self._cmd_thread.start()
                log.info(
                    "飞书远程指令轮询已启动（chat_id=%s，每 %.0fs）",
                    cfg.feishu.receive_id,
                    cfg.feishu.command_poll_interval,
                )

    def _ws_loop_runner(self, app_id: str, app_secret: str, sig: str) -> None:
        """在独立守护线程中运行飞书官方 ``lark_oapi.ws.Client`` 长连接。"""
        import asyncio
        import lark_oapi as lark
        import lark_oapi.ws.client as lark_ws_mod
        from lark_oapi.event.callback.model.p2_card_action_trigger import (
            P2CardActionTriggerResponse,
        )

        def _on_message(data: Any) -> None:
            try:
                ev = getattr(data, "event", None)
                msg = getattr(ev, "message", None)
                sender = getattr(ev, "sender", None)
                sid_obj = getattr(sender, "sender_id", None)
                payload = {
                    "header": {
                        "event_type": "im.message.receive_v1",
                        "token": self.config().feishu.verification_token,
                    },
                    "event": {
                        "sender": {
                            "sender_id": {
                                "open_id": str(getattr(sid_obj, "open_id", "") or ""),
                            }
                        },
                        "message": {
                            "message_id": str(getattr(msg, "message_id", "") or ""),
                            "chat_id": str(getattr(msg, "chat_id", "") or ""),
                            "chat_type": str(getattr(msg, "chat_type", "") or ""),
                            "message_type": str(getattr(msg, "message_type", "") or ""),
                            "content": str(getattr(msg, "content", "") or ""),
                        },
                    },
                }
                self.handle_feishu_event(payload)
            except Exception as exc:  # noqa: BLE001
                log.warning("飞书长连接消息事件处理异常: %s", exc)

        def _on_card(data: Any) -> Any:
            try:
                ev = getattr(data, "event", None)
                action = getattr(ev, "action", None)
                operator = getattr(ev, "operator", None)
                ctx = getattr(ev, "context", None)
                payload = {
                    "header": {"token": self.config().feishu.verification_token},
                    "event": {
                        "operator": {"open_id": str(getattr(operator, "open_id", "") or "")},
                        "context": {"open_chat_id": str(getattr(ctx, "open_chat_id", "") or "")},
                        "action": {"value": getattr(action, "value", None) or {}},
                    },
                }
                res = self.handle_feishu_card_action(payload)
                return P2CardActionTriggerResponse(res if isinstance(res, dict) else {})
            except Exception as exc:  # noqa: BLE001
                log.warning("飞书长连接卡片回调异常: %s", exc)
                return P2CardActionTriggerResponse(
                    {"toast": {"type": "error", "content": f"处理失败：{exc}"}}
                )

        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            lark_ws_mod.loop = loop
            with self._lock:
                if self._ws_sig != sig or self._stop.is_set():
                    loop.close()
                    return
                self._ws_loop = loop
            handler = (
                lark.EventDispatcherHandler.builder("", "")
                .register_p2_im_message_receive_v1(_on_message)
                .register_p2_card_action_trigger(_on_card)
                .build()
            )
            ws_client = lark.ws.Client(
                app_id,
                app_secret,
                event_handler=handler,
                log_level=lark.LogLevel.WARNING,
                auto_reconnect=True,
            )
            self._state.add_event("feishu-ws", "飞书官方长连接已启动", f"app_id={app_id}", ok=True)
            ws_client.start()
        except Exception as exc:  # noqa: BLE001
            self._last_ws_error = f"{type(exc).__name__}: {exc}"
            log.warning("飞书官方长连接退出: %s", self._last_ws_error)
            self._state.add_event("feishu-ws", "飞书官方长连接异常", self._last_ws_error, ok=False)
        finally:
            with self._lock:
                if self._ws_sig == sig:
                    self._ws_loop = None

    def _scan_loop(self) -> None:
        # 首次启动等待 8 秒，避开控制台启动瞬间
        if self._stop.wait(8.0):
            return
        while not self._stop.is_set():
            cfg = self.config()
            if not cfg.enabled:
                break
            try:
                self.scan_once(force_notify=False, trigger="auto")
            except Exception:  # noqa: BLE001
                log.exception("智能提醒轮询本轮出错")
            interval_sec = max(60.0, float(cfg.interval_minutes) * 60.0)
            # 分片 sleep 以便配置修改/停止能快速响应
            deadline = time.monotonic() + interval_sec
            while not self._stop.is_set() and time.monotonic() < deadline:
                if not self.config().enabled:
                    return
                self._stop.wait(min(5.0, max(0.5, deadline - time.monotonic())))

    def _command_poll_loop(self) -> None:
        while not self._stop.is_set():
            cfg = self.config()
            if not cfg.feishu.can_poll_commands:
                break
            try:
                self.poll_feishu_commands_once(cfg)
            except Exception as exc:  # noqa: BLE001
                self._last_cmd_poll_error = str(exc)
                log.warning("飞书指令轮询失败: %s", exc)
            self._stop.wait(max(3.0, cfg.feishu.command_poll_interval))

    def poll_feishu_commands_once(self, cfg: MonitorConfig | None = None) -> int:
        """主动拉取一次飞书目标群新消息并执行远程指令。"""
        active = cfg or self.config()
        if not active.feishu.can_poll_commands:
            return 0
        client = self.feishu_client(active)
        # 往前多回看 10 秒防边界漏消息，靠 monitor_seen_messages 精确去重
        since = max(0, self._cmd_cursor_sec - 10)
        messages = client.list_chat_messages(active.feishu.receive_id, start_time_sec=since)
        self._last_cmd_poll_at = _now_iso()
        self._last_cmd_poll_error = ""
        handled = 0
        for msg in messages:
            mid = msg.get("message_id") or ""
            ctime_ms = int(msg.get("create_time_ms") or 0)
            if ctime_ms > 0:
                self._cmd_cursor_sec = max(self._cmd_cursor_sec, ctime_ms // 1000)
            if mid and not self._state.mark_message_seen(mid):
                continue
            cmd = parse_feishu_command(msg.get("text") or "")
            if cmd is None:
                continue
            sender_id = str(msg.get("sender_id") or "")
            if not active.feishu.is_sender_allowed(sender_id):
                self._state.add_event(
                    "feishu-cmd",
                    f"拒绝未授权指令：{cmd.raw}",
                    f"sender={sender_id}",
                    ok=False,
                )
                continue
            handled += 1
            threading.Thread(
                target=self._run_command_and_reply,
                args=(cmd,),
                kwargs={
                    "sender_id": sender_id,
                    "reply_to_message_id": mid,
                    "receive_id": msg.get("chat_id") or active.feishu.receive_id,
                    "receive_id_type": "chat_id",
                },
                name=f"kedaibiao-feishu-cmd-{handled}",
                daemon=True,
            ).start()
        return handled

    # -- 智能巡检 ---------------------------------------------------------

    def _super_viewer(self) -> Any:
        from kedaibiao.api.service import Viewer

        return Viewer(user_id=0, is_superadmin=True, username="monitor")

    def scan_once(
        self,
        *,
        force_notify: bool = False,
        trigger: str = "manual",
    ) -> dict[str, Any]:
        """执行一轮全平台作业与课程进度智能巡检，并按规则推送飞书提醒。"""
        if not self._scan_lock.acquire(blocking=False):
            return {
                "ok": False,
                "busy": True,
                "error": "已有巡检正在运行中，请稍候再试",
            }
        try:
            cfg = self.config()
            viewer = self._super_viewer()
            raw_accounts = self._service.accounts(viewer)
            accounts = raw_accounts.get("accounts") if isinstance(raw_accounts, dict) else []
            targets = [
                a
                for a in (accounts or [])
                if a.get("is_active") and str(a.get("platform") or "") in cfg.platforms
            ]

            now_dt = datetime.now()
            now_ts = time.time()
            cooldown_sec = cfg.cooldown_hours * 3600.0
            quiet = in_quiet_hours(cfg.quiet_hours, now_dt)

            assignments: list[dict[str, Any]] = []
            courses: list[dict[str, Any]] = []
            account_errors: list[str] = []

            for acct in targets:
                plat = str(acct.get("platform") or "")
                aid = int(acct.get("id") or 0)
                acct_label = str(acct.get("label") or acct.get("username") or aid)
                try:
                    sync_res = self._service.sync_account_progress(viewer, aid)
                except Exception as exc:  # noqa: BLE001
                    account_errors.append(f"{PLATFORM_LABELS.get(plat, plat)}({acct_label}): {exc}")
                    continue
                prog = (
                    sync_res.get("progress")
                    if isinstance(sync_res, dict) and isinstance(sync_res.get("progress"), dict)
                    else sync_res
                )
                if not sync_res or not sync_res.get("ok") or not isinstance(prog, dict):
                    err = str((sync_res or {}).get("error") or (prog or {}).get("error") or "同步失败")
                    account_errors.append(f"{PLATFORM_LABELS.get(plat, plat)}({acct_label}): {err}")
                    continue

                if cfg.remind_assignments:
                    for item in prog.get("pending_assignments") or []:
                        dl = _parse_deadline_dt(item.get("deadline"))
                        hours_left: float | None = None
                        if dl is not None:
                            hours_left = round((dl - now_dt).total_seconds() / 3600.0, 2)
                        if hours_left is not None and hours_left <= cfg.deadline_urgent_hours:
                            stage = "urgent"
                        elif hours_left is not None and hours_left <= cfg.deadline_soon_hours:
                            stage = "soon"
                        else:
                            stage = "new"
                        assignments.append(
                            {
                                "type": "assignment",
                                "platform": plat,
                                "platform_label": PLATFORM_LABELS.get(plat, plat),
                                "account_id": aid,
                                "account_label": acct_label,
                                "item_id": str(item.get("id") or ""),
                                "title": str(item.get("title") or item.get("id") or "未命名作业"),
                                "course_name": str(item.get("course_name") or ""),
                                "course_id": str(item.get("course_id") or ""),
                                "kind": str(item.get("kind") or "homework"),
                                "deadline": str(item.get("deadline") or ""),
                                "hours_left": hours_left,
                                "stage": stage,
                                "alert_key": f"a:{plat}:{aid}:{item.get('id') or item.get('title')}",
                            }
                        )

                if cfg.remind_courses:
                    for c in prog.get("courses") or []:
                        done = c.get("done")
                        total = c.get("total")
                        if not (isinstance(done, (int, float)) and isinstance(total, (int, float)) and total > 0):
                            continue
                        pending = max(0, int(total) - int(done))
                        supported_pending = c.get("supported_pending")
                        if isinstance(supported_pending, int) and supported_pending <= 0 and plat == "neusoft":
                            # 东软仅剩图片类不可自动刷资源时不当作可刷课程反复提醒
                            continue
                        if pending <= 0:
                            continue
                        pct = round(int(done) / int(total) * 100)
                        courses.append(
                            {
                                "type": "course",
                                "platform": plat,
                                "platform_label": PLATFORM_LABELS.get(plat, plat),
                                "account_id": aid,
                                "account_label": acct_label,
                                "item_id": str(c.get("id") or c.get("name") or ""),
                                "title": str(c.get("name") or c.get("id") or "未命名课程"),
                                "done": int(done),
                                "total": int(total),
                                "pending": int(supported_pending if isinstance(supported_pending, int) else pending),
                                "progress_pct": pct,
                                "progress_text": f"{int(done)}/{int(total)} ({pct}%)",
                                "stage": "progress",
                                "alert_key": f"c:{plat}:{aid}:{c.get('id') or c.get('name')}",
                            }
                        )

            # 作业按紧迫程度（剩余小时最少优先）排序；课程按待刷数量倒序排序
            assignments.sort(
                key=lambda x: (
                    -_STAGE_RANK.get(x["stage"], 0),
                    x["hours_left"] if x["hours_left"] is not None else 10**9,
                )
            )
            courses.sort(key=lambda x: (-int(x.get("pending") or 0), x["progress_pct"]))

            by_code: dict[str, dict[str, Any]] = {}
            for idx, item in enumerate(assignments, start=1):
                code = f"A{idx}"
                item["code"] = code
                by_code[code] = item
            for idx, item in enumerate(courses, start=1):
                code = f"C{idx}"
                item["code"] = code
                by_code[code] = item

            with self._lock:
                self._assignments = assignments
                self._courses = courses
                self._by_code = by_code

            # 筛出本轮需要推送的条目（force_notify 时全部纳入）
            notify_assignments: list[dict[str, Any]] = []
            notify_courses: list[dict[str, Any]] = []
            to_record: list[tuple[str, str, dict[str, Any]]] = []
            for item in assignments:
                if force_notify or self._state.should_notify(
                    item["alert_key"], item["stage"], cooldown_seconds=cooldown_sec, now=now_ts
                ):
                    notify_assignments.append(item)
                    to_record.append((item["alert_key"], item["stage"], {"title": item["title"]}))
            for item in courses:
                if force_notify or self._state.should_notify(
                    item["alert_key"], item["stage"], cooldown_seconds=cooldown_sec, now=now_ts
                ):
                    notify_courses.append(item)
                    to_record.append((item["alert_key"], item["stage"], {"title": item["title"]}))

            has_urgent = any(a.get("stage") == "urgent" for a in notify_assignments)
            should_push = force_notify or bool(notify_assignments or notify_courses)
            if not force_notify and quiet and not has_urgent:
                should_push = False

            summary = (
                f"巡检 {len(targets)} 个活跃账号：待办作业 **{len(assignments)}** 项"
                f"（紧急 {sum(1 for a in assignments if a['stage'] == 'urgent')} 项），"
                f"未完成课程 **{len(courses)}** 门。"
            )
            if account_errors:
                summary += f"\n⚠️ 部分账号同步异常：{'; '.join(account_errors[:3])}"

            feishu_result: dict[str, Any] = {"ok": False, "skipped": True, "error": ""}
            if should_push and cfg.feishu.has_any_sender:
                card_title = (
                    "🚨 课代表紧急截止提醒"
                    if has_urgent
                    else ("🔔 课代表作业与课程巡检提醒" if (notify_assignments or notify_courses) else "✅ 课代表巡检完成：暂无待办")
                )
                card = build_reminder_card(
                    title=card_title,
                    summary=summary,
                    assignments=notify_assignments if not force_notify else assignments,
                    courses=notify_courses if not force_notify else courses,
                    urgent=has_urgent,
                    console_base_url=cfg.feishu.console_base_url,
                    allow_remote_submit=cfg.feishu.allow_remote_submit,
                    include_buttons=cfg.feishu.has_app_target,
                )
                feishu_result = self.feishu_client(cfg).send_card(card)
                if feishu_result.get("ok"):
                    self._state.record_notified(to_record, now=now_ts)
                    self._state.add_event(
                        "remind",
                        f"已推送飞书提醒（{', '.join(feishu_result.get('channels') or [])}）",
                        summary,
                        ok=True,
                    )
                else:
                    self._state.add_event(
                        "remind",
                        "飞书提醒推送失败",
                        str(feishu_result.get("error") or ""),
                        ok=False,
                    )
            else:
                reason = (
                    "免打扰时段内跳过普通提醒"
                    if (quiet and not has_urgent and (notify_assignments or notify_courses))
                    else ("未配置飞书推送渠道" if should_push else "无新增/到期提醒项")
                )
                self._state.add_event(
                    "scan",
                    f"巡检完成（{trigger}，{reason}）",
                    summary,
                    ok=not account_errors,
                )

            self._last_scan_at = _now_iso()
            self._last_scan_ok = True
            self._last_scan_summary = summary
            self._last_scan_error = "; ".join(account_errors)
            return {
                "ok": True,
                "scanned_at": self._last_scan_at,
                "accounts_checked": len(targets),
                "assignments_total": len(assignments),
                "courses_total": len(courses),
                "notified_assignments": len(notify_assignments),
                "notified_courses": len(notify_courses),
                "pushed": bool(feishu_result.get("ok")),
                "feishu": feishu_result,
                "summary": summary,
                "errors": account_errors,
                "assignments": assignments,
                "courses": courses,
            }
        except Exception as exc:  # noqa: BLE001
            self._last_scan_at = _now_iso()
            self._last_scan_ok = False
            self._last_scan_error = f"{type(exc).__name__}: {exc}"
            self._state.add_event("scan", "巡检失败", self._last_scan_error, ok=False)
            raise
        finally:
            self._scan_lock.release()

    # -- 飞书远程指令分发与执行 -------------------------------------------

    def handle_feishu_event(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """处理飞书事件订阅 HTTP 回调（``POST /api/feishu/events``）。"""
        cfg = self.config()
        if payload.get("encrypt"):
            return {
                "error": "当前仅支持明文事件回调，请在飞书后台清空 Encrypt Key 并使用 Verification Token",
                "status": 400,
            }
        header = payload.get("header") if isinstance(payload.get("header"), Mapping) else {}
        token = str(payload.get("token") or header.get("token") or "").strip()
        expected = cfg.feishu.verification_token.strip()
        if expected and token != expected:
            return {"error": "verification_token 校验失败", "status": 403}

        if payload.get("type") == "url_verification" and "challenge" in payload:
            return {"challenge": payload["challenge"]}

        if not cfg.feishu.remote_control_enabled:
            return {"ok": True, "ignored": "remote_control_disabled"}

        event_type = str(header.get("event_type") or "")
        if event_type != "im.message.receive_v1":
            return {"ok": True, "ignored": event_type or "unknown"}

        event = payload.get("event") if isinstance(payload.get("event"), Mapping) else {}
        message = event.get("message") if isinstance(event.get("message"), Mapping) else {}
        sender = event.get("sender") if isinstance(event.get("sender"), Mapping) else {}
        sender_id_obj = sender.get("sender_id") if isinstance(sender.get("sender_id"), Mapping) else {}
        sender_open_id = str(sender_id_obj.get("open_id") or "")
        message_id = str(message.get("message_id") or "")
        chat_id = str(message.get("chat_id") or "")
        chat_type = str(message.get("chat_type") or "").lower()

        if sender_open_id or chat_id:
            with self._lock:
                self._last_seen_sender = {
                    "open_id": sender_open_id,
                    "chat_id": chat_id,
                    "chat_type": chat_type,
                    "at": _now_iso(),
                }

        if message_id and not self._state.mark_message_seen(message_id):
            return {"ok": True, "duplicate": True}

        if str(message.get("message_type") or "") != "text":
            return {"ok": True, "ignored": "non_text"}
        raw_content = str(message.get("content") or "")
        text = ""
        try:
            parsed = json.loads(raw_content)
            if isinstance(parsed, dict):
                text = str(parsed.get("text") or "")
        except json.JSONDecodeError:
            text = raw_content

        cmd = parse_feishu_command(text)

        # 首次零配置自动绑定：只要还未填 receive_id，给机器人发任意消息即自动识别并保存推送目标与 open_id
        if not cfg.feishu.receive_id and (sender_open_id or chat_id):
            bind_type, bind_id = (
                ("open_id", sender_open_id)
                if (chat_type == "p2p" and sender_open_id) or not chat_id
                else ("chat_id", chat_id)
            )
            patch_feishu: dict[str, Any] = {
                "receive_id_type": bind_type,
                "receive_id": bind_id,
            }
            if sender_open_id and not cfg.feishu.allowed_open_ids:
                patch_feishu["allowed_open_ids"] = sender_open_id
            self.save_config({"feishu": patch_feishu})
            cfg = self.config()
            self._state.add_event(
                "feishu-bind",
                f"自动识别并绑定飞书推送目标（{bind_type}）",
                f"receive_id={bind_id} open_id={sender_open_id}",
                ok=True,
            )
            confirm_body = (
                f"已自动识别并保存飞书推送配置，无需手动查 ID：\n"
                f"- 推送目标：`{bind_type}` = `{bind_id}`\n"
                f"- 你的 `open_id`：`{sender_open_id or '未返回'}`\n\n"
                f"现在可以直接发送 `巡检`、`待办`、`帮助`，或在群里发 `绑定` 切换推送群。"
            )
            threading.Thread(
                target=self._send_reply_card,
                kwargs={
                    "title": "✅ 已自动识别并绑定飞书配置",
                    "body": confirm_body,
                    "template": "green",
                    "reply_to_message_id": message_id,
                    "receive_id": bind_id,
                    "receive_id_type": bind_type,
                },
                name="kedaibiao-feishu-autobind",
                daemon=True,
            ).start()
            if cmd is None or cmd.action in ("bind", "whoami"):
                return {"ok": True, "auto_bound": True, "receive_id": bind_id, "receive_id_type": bind_type}

        if cmd is None:
            return {"ok": True, "ignored": "not_command"}

        if not cfg.feishu.is_sender_allowed(sender_open_id):
            self._state.add_event(
                "feishu-cmd",
                f"拒绝未授权回调指令：{cmd.raw}",
                f"open_id={sender_open_id}",
                ok=False,
            )
            return {"ok": True, "ignored": "unauthorized_sender"}

        if cmd.action == "whoami":
            body = (
                f"- 你的 `open_id`：`{sender_open_id or '未获取'}`\n"
                f"- 当前会话 `chat_id`：`{chat_id or '未获取'}`（类型：`{chat_type or '未知'}`）\n"
                f"- 当前绑定推送目标：`{cfg.feishu.receive_id_type}` = `{cfg.feishu.receive_id or '未设置'}`"
            )
            threading.Thread(
                target=self._send_reply_card,
                kwargs={
                    "title": "🪪 当前飞书身份与会话 ID",
                    "body": body,
                    "template": "blue",
                    "reply_to_message_id": message_id,
                    "receive_id": chat_id or sender_open_id,
                    "receive_id_type": "chat_id" if chat_id else "open_id",
                },
                name="kedaibiao-feishu-whoami",
                daemon=True,
            ).start()
            return {"ok": True}

        if cmd.action == "bind":
            want_me = bool(cmd.args and cmd.args[0].lower() in ("me", "我", "私聊"))
            bind_type, bind_id = (
                ("open_id", sender_open_id)
                if (want_me or chat_type == "p2p" or not chat_id) and sender_open_id
                else ("chat_id", chat_id)
            )
            if bind_id:
                patch_feishu = {"receive_id_type": bind_type, "receive_id": bind_id}
                if sender_open_id and not cfg.feishu.allowed_open_ids:
                    patch_feishu["allowed_open_ids"] = sender_open_id
                self.save_config({"feishu": patch_feishu})
                self._state.add_event(
                    "feishu-bind",
                    f"已手动绑定飞书推送目标（{bind_type}）",
                    f"receive_id={bind_id} open_id={sender_open_id}",
                    ok=True,
                )
                threading.Thread(
                    target=self._send_reply_card,
                    kwargs={
                        "title": "✅ 推送目标已更新",
                        "body": f"后续提醒将推送到 `{bind_type}` = `{bind_id}`\n你的 `open_id`：`{sender_open_id}`",
                        "template": "green",
                        "reply_to_message_id": message_id,
                        "receive_id": bind_id,
                        "receive_id_type": bind_type,
                    },
                    name="kedaibiao-feishu-bind",
                    daemon=True,
                ).start()
            return {"ok": True}

        threading.Thread(
            target=self._run_command_and_reply,
            args=(cmd,),
            kwargs={
                "sender_id": sender_open_id,
                "reply_to_message_id": message_id,
                "receive_id": chat_id or sender_open_id or cfg.feishu.receive_id,
                "receive_id_type": "chat_id" if chat_id else ("open_id" if sender_open_id else cfg.feishu.receive_id_type),
            },
            name="kedaibiao-feishu-event-cmd",
            daemon=True,
        ).start()
        return {"ok": True}

    def handle_feishu_card_action(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """处理飞书卡片按钮点击回调（``POST /api/feishu/card``）。"""
        cfg = self.config()
        if payload.get("encrypt"):
            return {
                "error": "当前仅支持明文卡片回调，请在飞书后台清空 Encrypt Key",
                "status": 400,
            }
        token = str(
            payload.get("token")
            or (payload.get("header") or {}).get("token")
            or ""
        ).strip()
        expected = cfg.feishu.verification_token.strip()
        if expected and token != expected:
            return {"error": "verification_token 校验失败", "status": 403}

        if payload.get("type") == "url_verification" and "challenge" in payload:
            return {"challenge": payload["challenge"]}

        if not cfg.feishu.remote_control_enabled:
            return {"toast": {"type": "warning", "content": "控制台尚未开启飞书远程控制"}}

        # 兼容卡片回调 1.0 (action.value) 与 2.0 (event.action.value)
        event = payload.get("event") if isinstance(payload.get("event"), Mapping) else {}
        action_obj = (
            event.get("action")
            if isinstance(event.get("action"), Mapping)
            else (payload.get("action") if isinstance(payload.get("action"), Mapping) else {})
        )
        value = action_obj.get("value") if isinstance(action_obj.get("value"), Mapping) else {}
        cmd_text = str(value.get("cmd") or "").strip()
        operator = (
            event.get("operator")
            if isinstance(event.get("operator"), Mapping)
            else {}
        )
        open_id = str(operator.get("open_id") or payload.get("open_id") or "")
        chat_id = str(
            (event.get("context") or {}).get("open_chat_id")
            or payload.get("open_chat_id")
            or cfg.feishu.receive_id
            or ""
        )

        if not cfg.feishu.is_sender_allowed(open_id):
            return {"toast": {"type": "error", "content": "你不在远程控制白名单内"}}

        cmd = parse_feishu_command(cmd_text)
        if cmd is None:
            return {"toast": {"type": "warning", "content": f"无法识别的按钮指令：{cmd_text}"}}

        threading.Thread(
            target=self._run_command_and_reply,
            args=(cmd,),
            kwargs={
                "sender_id": open_id,
                "receive_id": chat_id or cfg.feishu.receive_id,
                "receive_id_type": "chat_id" if chat_id else cfg.feishu.receive_id_type,
            },
            name="kedaibiao-feishu-card-cmd",
            daemon=True,
        ).start()
        return {"toast": {"type": "info", "content": f"已受理：{cmd.raw}，结果将推送到飞书"}}

    def execute_command_text(
        self,
        text: str,
        *,
        sender_id: str = "console",
        push_feishu: bool = False,
    ) -> dict[str, Any]:
        """直接执行一条飞书指令文本（供控制台测试或内部调用）。"""
        cmd = parse_feishu_command(text)
        if cmd is None:
            return {
                "ok": False,
                "title": "未识别的指令",
                "body": "支持：`巡检`、`待办`、`状态`、`干跑 A1`、`完成 A1`、`刷课 C1`、`刷课 东软`、`刷课 U校园`、`停止 <任务号>`、`帮助`",
                "template": "orange",
            }
        res = self._execute_command(cmd, sender_id=sender_id)
        if push_feishu:
            cfg = self.config()
            if cfg.feishu.has_any_sender:
                card = build_result_card(
                    res["title"],
                    res["body"],
                    template=res.get("template", "blue"),
                    console_base_url=cfg.feishu.console_base_url,
                )
                self.feishu_client(cfg).send_card(card)
        return res

    def _send_reply_card(
        self,
        *,
        title: str,
        body: str,
        template: str = "blue",
        reply_to_message_id: str = "",
        receive_id: str = "",
        receive_id_type: str = "chat_id",
    ) -> None:
        cfg = self.config()
        if not (cfg.feishu.has_app or cfg.feishu.has_webhook):
            return
        card = build_result_card(
            title,
            body,
            template=template,
            console_base_url=cfg.feishu.console_base_url,
        )
        try:
            self.feishu_client(cfg).send_card(
                card,
                receive_id=receive_id or None,
                receive_id_type=receive_id_type or None,
                reply_to_message_id=reply_to_message_id,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("飞书回执卡片发送失败: %s", exc)

    def _run_command_and_reply(
        self,
        cmd: ParsedCommand,
        *,
        sender_id: str = "",
        reply_to_message_id: str = "",
        receive_id: str = "",
        receive_id_type: str = "chat_id",
    ) -> None:
        cfg = self.config()
        try:
            res = self._execute_command(cmd, sender_id=sender_id)
        except Exception as exc:  # noqa: BLE001
            log.exception("执行飞书远程指令失败: %s", cmd.raw)
            res = {
                "ok": False,
                "title": f"❌ 指令执行失败：{cmd.raw}",
                "body": f"{type(exc).__name__}: {exc}",
                "template": "red",
            }
        if res.get("already_sent"):
            return
        if cfg.feishu.has_any_sender:
            card = build_result_card(
                res["title"],
                res["body"],
                template=res.get("template", "blue"),
                console_base_url=cfg.feishu.console_base_url,
            )
            self.feishu_client(cfg).send_card(
                card,
                receive_id=receive_id or None,
                receive_id_type=receive_id_type or None,
                reply_to_message_id=reply_to_message_id,
            )

    def _execute_command(self, cmd: ParsedCommand, *, sender_id: str = "") -> dict[str, Any]:
        cfg = self.config()
        viewer = self._super_viewer()
        act = cmd.action

        if act == "help":
            body = (
                "**可用远程指令**\n"
                "- `巡检`：立即检测全部平台待办作业与课程完成度并推送卡片\n"
                "- `待办`：查看当前编号清单（`A1`/`A2` 作业，`C1`/`C2` 课程）\n"
                "- `状态`：查看运行中与最近完成的后台任务\n"
                "- `干跑 A1`：试跑指定作业，预览答题计划（不真提交）\n"
                "- `完成 A1`：完成指定作业或课程（是否真交受控制台「允许远程真提交」开关控制）\n"
                "- `刷课 C1 [数量]`：刷指定课程资源（东软/U校园）\n"
                "- `刷课 东软` / `刷课 U校园`：一键刷该平台全部未完成课程\n"
                "- `绑定` / `绑定我` / `我的id`：把当前群或私聊绑定为推送目标，或查看你的 `open_id`\n"
                "- `停止 <job_id>`：终止运行中的后台任务"
            )
            return {"ok": True, "title": "📖 课代表飞书远程控制指南", "body": body, "template": "blue"}

        if act == "scan":
            res = self.scan_once(force_notify=True, trigger="feishu")
            if res.get("busy"):
                return {"ok": False, "title": "⏳ 正在巡检中", "body": res["error"], "template": "orange"}
            return {
                "ok": True,
                "title": "✅ 巡检完成",
                "body": res.get("summary") or "巡检完成",
                "template": "green",
                "already_sent": bool(res.get("pushed")),
            }

        if act == "list":
            with self._lock:
                a_list = list(self._assignments)
                c_list = list(self._courses)
            if not a_list and not c_list:
                return {
                    "ok": True,
                    "title": "📋 当前暂无缓存待办",
                    "body": "发送「巡检」可立即拉取最新作业与课程完成度。",
                    "template": "blue",
                }
            sections: list[str] = []
            sections.extend(format_grouped_assignments(a_list, max_per_course=15, max_total=50))
            c_block = format_grouped_courses(c_list, max_per_platform=15, max_total=30)
            if c_block:
                sections.append(c_block)
            return {"ok": True, "title": "📋 当前可控制编号清单（已按平台/课程分组）", "body": "\n\n".join(sections), "template": "blue"}

        if act == "status":
            jobs_res = self._service.jobs(viewer=viewer) if hasattr(self._service, "jobs") else {}
            jobs = jobs_res.get("jobs") if isinstance(jobs_res, dict) else (jobs_res or [])
            if not jobs:
                return {"ok": True, "title": "⚡ 后台任务状态", "body": "当前没有运行中或历史任务。", "template": "blue"}
            lines = []
            for j in jobs[:10]:
                icon = "🔄" if j.get("status") == "running" else ("✅" if j.get("status") == "succeeded" else "❌")
                lines.append(
                    f"- {icon} `{j.get('job_id')}` **{j.get('title') or j.get('kind')}** — {j.get('summary') or j.get('status')}"
                )
            return {"ok": True, "title": "⚡ 后台任务状态", "body": "\n".join(lines), "template": "blue"}

        if act == "cancel":
            if not cmd.args:
                return {"ok": False, "title": "缺少任务号", "body": "用法：`停止 <job_id>`（先发 `状态` 查看任务号）", "template": "orange"}
            jid = cmd.args[0]
            res = self._service.cancel_job(jid)
            self._state.add_event("feishu-cmd", f"远程停止任务 {jid}", f"sender={sender_id}", ok=True)
            return {
                "ok": True,
                "title": f"🛑 已请求停止任务 `{jid}`",
                "body": str(res.get("summary") or res.get("status") or "已发送停止信号"),
                "template": "orange",
            }

        if act in ("dry_run", "complete", "brush"):
            if not cmd.args:
                return {
                    "ok": False,
                    "title": "缺少目标编号或平台",
                    "body": "示例：`干跑 A1`、`完成 A1`、`刷课 C1`、`刷课 东软`、`刷课 U校园`",
                    "template": "orange",
                }
            target_raw = cmd.args[0]
            limit_arg = 0
            if len(cmd.args) >= 2 and cmd.args[1].isdigit():
                limit_arg = int(cmd.args[1])

            # 平台级整批刷课：刷课 东软 / 刷课 U校园
            low = target_raw.lower()
            if act in ("brush", "complete") and low in ("东软", "neusoft", "u校园", "unipus", "全部"):
                return self._execute_platform_brush(
                    low,
                    confirm=cfg.feishu.allow_remote_submit,
                    limit_per_course=limit_arg,
                    sender_id=sender_id,
                    viewer=viewer,
                )

            code = target_raw.upper()
            with self._lock:
                item = self._by_code.get(code)
            if item is None:
                return {
                    "ok": False,
                    "title": f"找不到编号 `{code}`",
                    "body": "请先发 `巡检` 或 `待办` 获取最新编号。",
                    "template": "orange",
                }
            if item["type"] == "course":
                return self._execute_course_item(
                    item,
                    confirm=(act != "dry_run") and cfg.feishu.allow_remote_submit,
                    limit=limit_arg,
                    sender_id=sender_id,
                    viewer=viewer,
                )
            return self._execute_assignment_item(
                item,
                confirm=(act != "dry_run") and cfg.feishu.allow_remote_submit,
                sender_id=sender_id,
                viewer=viewer,
            )

        return {"ok": False, "title": "暂不支持该指令", "body": cmd.raw, "template": "orange"}

    def _execute_assignment_item(
        self,
        item: dict[str, Any],
        *,
        confirm: bool,
        sender_id: str,
        viewer: Any,
    ) -> dict[str, Any]:
        plat = item["platform"]
        aid = item["item_id"]
        title = item["title"]
        code = item["code"]
        acct_id = item.get("account_id")

        self._state.add_event(
            "feishu-cmd",
            f"远程{'完成' if confirm else '干跑'}作业 {code}",
            f"[{plat}] {title} (sender={sender_id})",
            ok=True,
        )

        # 异步专用平台（批改网 / iTEST / 超星）
        if plat == "pigai":
            if not confirm:
                return {
                    "ok": True,
                    "title": f"📝 {code} 批改网作文预览",
                    "body": f"作文 **{title}**（编号 `{aid}`）需走评分循环提交；请在控制台开启「允许远程真提交」后再发 `完成 {code}`。",
                    "template": "blue",
                }
            job = self._service.start_grade_loop(
                "pigai", aid, target_score=85.0, max_attempts=3, viewer=viewer, account_id=acct_id
            )
            self._watch_job_and_notify(job["job_id"], f"批改网 · {title}")
            return {
                "ok": True,
                "title": f"🚀 已启动批改网自动写作循环（{code}）",
                "body": f"任务号：`{job['job_id']}`\n作文：**{title}**\n完成后将自动推送结果卡片。",
                "template": "blue",
            }

        if plat == "itest":
            if not confirm:
                return {
                    "ok": True,
                    "title": f"📝 {code} iTEST 考试预览",
                    "body": f"考试 **{title}**（ID `{aid}`）；请在控制台开启「允许远程真提交」后再发 `完成 {code}` 启动自动化。",
                    "template": "blue",
                }
            job = self._service.start_itest_auto(aid, viewer=viewer, account_id=acct_id)
            self._watch_job_and_notify(job["job_id"], f"iTEST · {title}")
            return {
                "ok": True,
                "title": f"🚀 已启动 iTEST 自动考试（{code}）",
                "body": f"任务号：`{job['job_id']}`\n考试：**{title}**\n完成后将自动推送结果卡片。",
                "template": "blue",
            }

        if plat == "chaoxing":
            kind = "exam" if item.get("kind") == "exam" else "quiz"
            job = self._service.start_chaoxing_job(
                kind,
                {
                    "course": item.get("course_id") or item.get("course_name") or "",
                    "assignment_id": aid,
                    "confirm": confirm,
                },
                viewer=viewer,
                account_id=acct_id,
            )
            self._watch_job_and_notify(job["job_id"], f"学习通 · {title}")
            return {
                "ok": True,
                "title": f"🚀 已启动学习通任务（{code}）",
                "body": f"任务号：`{job['job_id']}`\n标题：**{title}**（{'真提交' if confirm else '干跑'}）\n完成后将自动推送结果卡片。",
                "template": "blue",
            }

        # 通用协议提交（U校园 / 东软 / 希沃品课）
        res = self._service.submit_assignment(plat, aid, viewer=viewer, confirm=confirm)
        summary = str(res.get("summary") or res.get("message") or res.get("title") or "已执行")
        mode_text = "真提交" if confirm else "干跑预览（未开启远程真提交或指令为干跑）"
        return {
            "ok": True,
            "title": f"{'✅' if confirm else '🔍'} {code} [{item['platform_label']}] {mode_text}",
            "body": f"作业：**{title}**\n结果：{summary}",
            "template": "green" if confirm else "blue",
        }

    def _execute_course_item(
        self,
        item: dict[str, Any],
        *,
        confirm: bool,
        limit: int,
        sender_id: str,
        viewer: Any,
    ) -> dict[str, Any]:
        plat = item["platform"]
        cid = item["item_id"]
        title = item["title"]
        code = item["code"]
        acct_id = item.get("account_id")

        self._state.add_event(
            "feishu-cmd",
            f"远程刷课 {code}",
            f"[{plat}] {title} (limit={limit}, confirm={confirm}, sender={sender_id})",
            ok=True,
        )

        if plat == "neusoft":
            want = limit if limit > 0 else max(1, int(item.get("pending") or 5))
            if not confirm:
                return {
                    "ok": True,
                    "title": f"🔍 {code} 东软课程预览",
                    "body": (
                        f"课程：**{title}**（当前进度 {item.get('progress_text')}，待刷 {item.get('pending')} 项）\n"
                        f"开启控制台「允许远程真提交」后，回复 `刷课 {code}` 即可自动刷完这 {want} 个资源。"
                    ),
                    "template": "blue",
                }
            env = self._service.run_action(
                "neusoft", "study", {"course": cid, "limit": want}, viewer=viewer
            )
            fields = env.get("fields") or []
            stat = " ｜ ".join(f"{f.get('label')}: {f.get('value')}" for f in fields)
            return {
                "ok": True,
                "title": f"✅ 东软刷课完成（{code}）",
                "body": f"课程：**{title}**\n本次上限：{want} 个资源\n{stat or env.get('title') or ''}",
                "template": "green",
            }

        if plat == "unipus":
            job = self._service.start_brush(
                "unipus",
                course=cid or title,
                confirm=confirm,
                submit_pending=True,
                only_required=True,
                viewer=viewer,
                account_id=acct_id,
            )
            self._watch_job_and_notify(job["job_id"], f"U校园刷课 · {title}")
            return {
                "ok": True,
                "title": f"🚀 已启动 U校园刷课（{code}）",
                "body": f"任务号：`{job['job_id']}`\n课程：**{title}**（{'真提交' if confirm else '干跑'}）\n完成后将自动推送结果卡片。",
                "template": "blue",
            }

        return {
            "ok": False,
            "title": f"暂不支持远程刷该平台课程（{code}）",
            "body": f"平台 `{plat}` 暂不支持远程自动刷课，请前往控制台操作。",
            "template": "orange",
        }

    def _execute_platform_brush(
        self,
        target: str,
        *,
        confirm: bool,
        limit_per_course: int,
        sender_id: str,
        viewer: Any,
    ) -> dict[str, Any]:
        if target in ("u校园", "unipus"):
            job = self._service.start_unipus_auto_complete_all(
                confirm=confirm,
                do_tasks=True,
                do_duration=True,
                only_required=True,
                viewer=viewer,
            )
            self._state.add_event(
                "feishu-cmd",
                "远程一键全清 U校园",
                f"job={job['job_id']} confirm={confirm} sender={sender_id}",
                ok=True,
            )
            self._watch_job_and_notify(job["job_id"], "U校园一键全清")
            return {
                "ok": True,
                "title": "🚀 已启动 U校园一键全清",
                "body": f"任务号：`{job['job_id']}`（{'真提交' if confirm else '干跑模式'}）\n完成后将自动推送汇总卡片。",
                "template": "blue",
            }

        if target in ("东软", "neusoft"):
            with self._lock:
                neu_courses = [c for c in self._courses if c["platform"] == "neusoft"]
            if not neu_courses:
                self.scan_once(force_notify=False, trigger="feishu-pre-brush")
                with self._lock:
                    neu_courses = [c for c in self._courses if c["platform"] == "neusoft"]
            if not neu_courses:
                return {
                    "ok": True,
                    "title": "✅ 东软暂无待刷课程",
                    "body": "所有东软课程的可自动刷视频/文档资源均已完成。",
                    "template": "green",
                }
            if not confirm:
                lines = [f"- `{c['code']}` {c['title']}（{c['progress_text']}，待刷 {c['pending']} 项）" for c in neu_courses]
                return {
                    "ok": True,
                    "title": f"🔍 东软待刷课程预览（共 {len(neu_courses)} 门）",
                    "body": "\n".join(lines) + "\n\n开启控制台「允许远程真提交」后发 `刷课 东软` 即可依次自动刷完。",
                    "template": "blue",
                }
            lines: list[str] = []
            for c in neu_courses:
                want = limit_per_course if limit_per_course > 0 else max(1, int(c.get("pending") or 5))
                try:
                    env = self._service.run_action(
                        "neusoft", "study", {"course": c["item_id"], "limit": want}, viewer=viewer
                    )
                    fields = env.get("fields") or []
                    stat = " / ".join(f"{f.get('label')}:{f.get('value')}" for f in fields)
                    lines.append(f"- ✅ {c['title']}（上限 {want}）：{stat}")
                except Exception as exc:  # noqa: BLE001
                    lines.append(f"- ❌ {c['title']}：{exc}")
            self._state.add_event(
                "feishu-cmd",
                f"远程批量刷东软课程（{len(neu_courses)} 门）",
                "\n".join(lines),
                ok=True,
            )
            return {
                "ok": True,
                "title": f"✅ 东软批量刷课完成（{len(neu_courses)} 门）",
                "body": "\n".join(lines),
                "template": "green",
            }

        return {
            "ok": False,
            "title": "请指定具体平台或编号",
            "body": "支持：`刷课 东软`、`刷课 U校园` 或 `刷课 C1`",
            "template": "orange",
        }

    def _watch_job_and_notify(self, job_id: str, label: str) -> None:
        """监听后台任务结束，自动推送完成回执卡片到飞书。"""

        def _watch() -> None:
            deadline = time.monotonic() + 7200.0
            while not self._stop.is_set() and time.monotonic() < deadline:
                try:
                    snap = self._service.job(job_id)
                except Exception:  # noqa: BLE001
                    return
                status = str(snap.get("status") or "")
                if status != "running":
                    cfg = self.config()
                    ok = status == "succeeded"
                    summary = str(snap.get("summary") or snap.get("error") or status)
                    logs = snap.get("logs") or []
                    tail = "\n".join(
                        f"- {entry.get('text') or entry.get('msg') or entry}"
                        if isinstance(entry, dict)
                        else f"- {entry}"
                        for entry in logs[-5:]
                    )
                    body = f"任务号：`{job_id}`\n状态：**{status}**\n摘要：{summary}"
                    if tail:
                        body += f"\n\n**最近日志**\n{tail}"
                    self._state.add_event(
                        "job-notify",
                        f"远程任务{'完成' if ok else '结束'}：{label}",
                        summary,
                        ok=ok,
                    )
                    if cfg.feishu.has_any_sender:
                        card = build_result_card(
                            f"{'✅' if ok else '⚠️'} 远程任务结束 · {label}",
                            body,
                            template="green" if ok else "red",
                            console_base_url=cfg.feishu.console_base_url,
                        )
                        self.feishu_client(cfg).send_card(card)
                    return
                self._stop.wait(3.0)

        threading.Thread(
            target=_watch, name=f"kedaibiao-feishu-watch-{job_id}", daemon=True
        ).start()

    # -- 测试与辅助接口 ---------------------------------------------------

    def test_feishu(self) -> dict[str, Any]:
        cfg = self.config()
        card = build_result_card(
            "🔔 课代表飞书连通测试成功",
            (
                f"时间：{_now_iso()}\n"
                f"智能轮询：{'已开启' if cfg.enabled else '未开启'}（每 {cfg.interval_minutes} 分钟）\n"
                f"远程控制：{'已开启' if cfg.feishu.remote_control_enabled else '未开启'}"
                f"（远程真提交：{'允许' if cfg.feishu.allow_remote_submit else '干跑保护'}）\n\n"
                "若已开启自建应用群消息监听，可直接在群里回复 `帮助` 或 `巡检` 测试远程控制。"
            ),
            template="green",
            console_base_url=cfg.feishu.console_base_url,
        )
        res = self.feishu_client(cfg).send_card(card)
        self._state.add_event(
            "test",
            "飞书连通测试" + ("成功" if res.get("ok") else "失败"),
            str(res.get("error") or ", ".join(res.get("channels") or [])),
            ok=bool(res.get("ok")),
        )
        return res

    def list_feishu_chats(self) -> list[dict[str, Any]]:
        return self.feishu_client().list_chats()

    def autodiscover_feishu(self, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """一键自动识别飞书机器人信息、所在群、群成员 open_id 与手机号/邮箱对应 open_id。

        用户只需填好 ``App ID`` 与 ``App Secret``，调用本接口会自动保存凭据、开启长连接，
        并在 ``receive_id`` / ``allowed_open_ids`` 为空时自动填入识别结果。
        """
        raw = payload if isinstance(payload, Mapping) else {}
        pre_feishu: dict[str, Any] = {}
        for k in ("app_id", "app_secret", "console_base_url"):
            val = str(raw.get(k) or "").strip()
            if val:
                pre_feishu[k] = val
        auto_enable = raw.get("auto_enable", True)
        if auto_enable:
            pre_feishu["remote_control_enabled"] = True
            if lark_oapi_available():
                pre_feishu["long_connection_enabled"] = True
        if pre_feishu:
            self.save_config({"feishu": pre_feishu})

        cfg = self.config()
        if not cfg.feishu.has_app:
            raise RuntimeError("请先填写飞书自建应用的 App ID 和 App Secret")

        client = self.feishu_client(cfg)
        warnings: list[str] = []

        # 1. 校验凭据并读取机器人信息
        client.get_tenant_access_token(force_refresh=True)
        bot_info: dict[str, Any] = {}
        try:
            bot_info = client.get_bot_info()
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"读取机器人名称失败（不影响使用）：{exc}")

        # 2. 拉取机器人所在的群聊及群成员（自动拿 chat_id 和成员 open_id）
        chats: list[dict[str, Any]] = []
        members: list[dict[str, Any]] = []
        seen_oids: set[str] = set()
        try:
            chats = client.list_chats()
            for ch in chats[:5]:
                try:
                    mems = client.list_chat_members(ch["chat_id"])
                    ch["members"] = mems
                    for m in mems:
                        oid = m["open_id"]
                        if oid not in seen_oids:
                            seen_oids.add(oid)
                            members.append({**m, "chat_name": ch["name"]})
                except Exception as exc:  # noqa: BLE001
                    warnings.append(f"拉取群「{ch['name']}」成员失败：{exc}")
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"拉取机器人所在群失败：{exc}")

        # 3. 若用户填了手机号或邮箱，直接反查 open_id
        contact = str(raw.get("contact") or "").strip()
        lookup_users: list[dict[str, Any]] = []
        if contact:
            try:
                lookup_users = client.lookup_user_open_id(contact)
                if not lookup_users:
                    warnings.append(f"未查到「{contact}」对应的飞书用户（请确认已开通 contact:user.id:readonly 且手机号/邮箱正确）")
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"按手机号/邮箱查 open_id 失败：{exc}")

        with self._lock:
            last_seen = dict(self._last_seen_sender)

        # 4. 自动回填未配置的 receive_id 与 allowed_open_ids
        applied: dict[str, Any] = {}
        auto_apply = bool(raw.get("auto_apply", True))
        if auto_apply:
            patch_feishu: dict[str, Any] = {}
            if not cfg.feishu.receive_id:
                if lookup_users:
                    patch_feishu["receive_id_type"] = "open_id"
                    patch_feishu["receive_id"] = lookup_users[0]["open_id"]
                elif last_seen.get("chat_type") == "p2p" and last_seen.get("open_id"):
                    patch_feishu["receive_id_type"] = "open_id"
                    patch_feishu["receive_id"] = last_seen["open_id"]
                elif len(chats) == 1:
                    patch_feishu["receive_id_type"] = "chat_id"
                    patch_feishu["receive_id"] = chats[0]["chat_id"]
                elif last_seen.get("chat_id"):
                    patch_feishu["receive_id_type"] = "chat_id"
                    patch_feishu["receive_id"] = last_seen["chat_id"]
                elif len(members) == 1:
                    patch_feishu["receive_id_type"] = "open_id"
                    patch_feishu["receive_id"] = members[0]["open_id"]

            if not cfg.feishu.allowed_open_ids:
                if lookup_users:
                    patch_feishu["allowed_open_ids"] = lookup_users[0]["open_id"]
                elif last_seen.get("open_id"):
                    patch_feishu["allowed_open_ids"] = last_seen["open_id"]
                elif len(members) == 1:
                    patch_feishu["allowed_open_ids"] = members[0]["open_id"]

            if patch_feishu:
                self.save_config({"feishu": patch_feishu})
                applied = dict(patch_feishu)
                self._state.add_event(
                    "feishu-autodiscover",
                    "已自动识别并填入飞书配置",
                    ", ".join(f"{k}={v}" for k, v in applied.items()),
                    ok=True,
                )

        return {
            "ok": True,
            "bot": bot_info,
            "chats": chats,
            "members": members,
            "lookup_users": lookup_users,
            "last_seen_sender": last_seen,
            "applied": applied,
            "warnings": warnings,
            "status": self.status(),
        }

    def status(self) -> dict[str, Any]:
        cfg = self.config()
        with self._lock:
            assignments = list(self._assignments)
            courses = list(self._courses)
            scan_running = self._scan_thread is not None and self._scan_thread.is_alive()
            cmd_running = self._cmd_thread is not None and self._cmd_thread.is_alive()
            ws_running = self._ws_thread is not None and self._ws_thread.is_alive()
            last_seen = dict(self._last_seen_sender)
        return {
            "config": cfg.to_public_dict(),
            "runtime": {
                "scan_thread_running": scan_running,
                "cmd_poll_thread_running": cmd_running,
                "ws_thread_running": ws_running,
                "last_ws_error": self._last_ws_error,
                "last_seen_sender": last_seen,
                "last_scan_at": self._last_scan_at,
                "last_scan_ok": self._last_scan_ok,
                "last_scan_summary": self._last_scan_summary,
                "last_scan_error": self._last_scan_error,
                "last_cmd_poll_at": self._last_cmd_poll_at,
                "last_cmd_poll_error": self._last_cmd_poll_error,
            },
            "assignments": assignments,
            "courses": courses,
            "events": self._state.recent_events(30),
        }


__all__ = [
    "DEFAULT_PLATFORMS",
    "MonitorConfig",
    "MonitorStateStore",
    "SmartMonitor",
    "in_quiet_hours",
    "save_monitor_config",
]
