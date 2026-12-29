"""飞书双向提醒与远程控制客户端（纯标准库实现，零第三方依赖）。

支持两种接入形态（可单独使用，也可同时配置）：

1. **群自定义机器人 Webhook**（``webhook_url`` + 可选 ``webhook_secret`` 签名）：
   零门槛推送飞书互动卡片（作业/课程提醒、截止预警、任务完成回执）。
2. **飞书自建应用机器人**（``app_id`` + ``app_secret`` + ``receive_id``）：
   - 推送带交互按钮的飞书卡片，并支持在原消息下线程回复；
   - **免公网 IP 指令轮询**：通过 ``GET /open-apis/im/v1/messages`` 定时拉取目标群新消息，
     内网/校园网/NAT 环境下无需 frp/域名即可在飞书里发指令远程控制刷课与交作业；
   - **同时兼容 HTTP 事件与卡片回调**（``/api/feishu/events``、``/api/feishu/card``），
     配置了公网穿透时可直接点飞书卡片按钮一键触发。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)

FEISHU_API_BASE = "https://open.feishu.cn/open-apis"

#: 去除飞书群 @机器人 占位符（如 ``@_user_1``）
_MENTION_RE = re.compile(r"@_user_\d+\s*")


def lark_oapi_available() -> bool:
    """检查当前环境是否安装了可选的官方 ``lark-oapi`` 长连接 SDK。"""
    try:
        import lark_oapi  # noqa: F401
        return True
    except ImportError:
        return False


@dataclass(slots=True)
class FeishuConfig:
    """飞书提醒与远程控制配置。"""

    webhook_url: str = ""
    webhook_secret: str = ""
    app_id: str = ""
    app_secret: str = ""
    receive_id: str = ""
    receive_id_type: str = "chat_id"
    verification_token: str = ""
    remote_control_enabled: bool = False
    long_connection_enabled: bool = True
    poll_commands_enabled: bool = True
    command_poll_interval: float = 6.0
    allowed_open_ids: tuple[str, ...] = ()
    allow_remote_submit: bool = False
    console_base_url: str = ""

    @property
    def has_webhook(self) -> bool:
        return bool(self.webhook_url.strip())

    @property
    def has_app(self) -> bool:
        return bool(self.app_id.strip() and self.app_secret.strip())

    @property
    def has_app_target(self) -> bool:
        return self.has_app and bool(self.receive_id.strip())

    @property
    def has_any_sender(self) -> bool:
        return self.has_app_target or self.has_webhook

    @property
    def can_long_connect(self) -> bool:
        return (
            self.remote_control_enabled
            and self.long_connection_enabled
            and self.has_app
            and lark_oapi_available()
        )

    @property
    def can_poll_commands(self) -> bool:
        return (
            self.remote_control_enabled
            and self.poll_commands_enabled
            and self.has_app_target
            and self.receive_id_type == "chat_id"
        )

    def is_sender_allowed(self, open_id: str) -> bool:
        """白名单为空时放行目标群内成员；配了白名单则严格匹配 open_id。"""
        if not self.allowed_open_ids:
            return True
        clean = (open_id or "").strip()
        return bool(clean) and clean in self.allowed_open_ids


@dataclass(slots=True)
class ParsedCommand:
    """解析后的飞书远程控制指令。"""

    action: str
    args: list[str] = field(default_factory=list)
    raw: str = ""


def sign_webhook(timestamp: int, secret: str) -> str:
    """飞书自定义机器人 HMAC-SHA256 签名算法。"""
    string_to_sign = f"{int(timestamp)}\n{secret}"
    digest = hmac.new(
        string_to_sign.encode("utf-8"), b"", digestmod=hashlib.sha256
    ).digest()
    return base64.b64encode(digest).decode("ascii")


def clean_message_text(raw_text: str) -> str:
    """清洗飞书文本消息中的 @占位符 与多余空白。"""
    text = _MENTION_RE.sub("", raw_text or "")
    return " ".join(text.strip().split())


def parse_feishu_command(raw_text: str) -> ParsedCommand | None:
    """将飞书聊天文本解析为远程控制指令；普通闲聊返回 ``None`` 静默忽略。"""
    cleaned = clean_message_text(raw_text)
    if not cleaned:
        return None
    if cleaned.startswith(("/", "／")):
        cleaned = cleaned[1:].strip()
    if not cleaned:
        return None

    parts = cleaned.split()
    head = parts[0].lower()
    rest = [p.lstrip("#") for p in parts[1:] if p.lstrip("#")]

    # 支持不加空格的紧贴写法，如 "完成A1" / "刷课C1" / "干跑A2"
    for prefix, action in (
        ("完成", "complete"),
        ("执行", "complete"),
        ("刷课", "brush"),
        ("干跑", "dry_run"),
        ("预览", "dry_run"),
        ("停止", "cancel"),
        ("取消", "cancel"),
    ):
        if head.startswith(prefix) and len(parts[0]) > len(prefix):
            tail = parts[0][len(prefix) :].lstrip("#")
            if tail:
                return ParsedCommand(action=action, args=[tail, *rest], raw=cleaned)

    if head in ("帮助", "help", "?", "？", "指令", "菜单"):
        return ParsedCommand("help", rest, cleaned)
    if head in ("巡检", "检查", "刷新", "提醒", "check", "scan", "poll"):
        return ParsedCommand("scan", rest, cleaned)
    if head in ("待办", "列表", "作业", "课程", "list", "todo"):
        return ParsedCommand("list", rest, cleaned)
    if head in ("状态", "任务", "进度", "status", "jobs"):
        return ParsedCommand("status", rest, cleaned)
    if head in ("干跑", "预览", "试跑", "dry", "dryrun", "preview"):
        return ParsedCommand("dry_run", rest, cleaned)
    if head in ("完成", "做", "执行", "提交", "do", "run", "complete", "submit"):
        return ParsedCommand("complete", rest, cleaned)
    if head in ("刷课", "刷", "学习", "brush", "study"):
        return ParsedCommand("brush", rest, cleaned)
    if head in ("停止", "取消", "中止", "stop", "cancel"):
        return ParsedCommand("cancel", rest, cleaned)
    if head in ("绑定", "绑定这里", "绑定当前", "bind"):
        return ParsedCommand("bind", rest, cleaned)
    if head in ("绑定我", "绑定私聊", "bindme"):
        return ParsedCommand("bind", ["me", *rest], cleaned)
    if head in ("我的id", "查id", "id", "whoami"):
        return ParsedCommand("whoami", rest, cleaned)
    return None


def _http_json(
    method: str,
    url: str,
    *,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 12.0,
) -> dict[str, Any]:
    req_headers = {"Accept": "application/json", **(headers or {})}
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
    req = urllib.request.Request(  # noqa: S310 - 仅发往飞书 Open API 或用户显式配置的 Webhook
        url, data=data, headers=req_headers, method=method.upper()
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(f"HTTP {exc.code}: {body[:240] or exc.reason}") from exc
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"{type(exc).__name__}: {exc}") from exc

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"响应非 JSON: {raw[:160]}") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError(f"响应格式异常: {type(parsed).__name__}")
    return parsed


class FeishuClient:
    """飞书 Webhook + 自建应用 Open API 客户端。"""

    def __init__(self, config: FeishuConfig, *, timeout: float = 12.0) -> None:
        self.config = config
        self.timeout = timeout
        self._lock = threading.Lock()
        self._tenant_token = ""
        self._token_expire_at = 0.0

    def get_tenant_access_token(self, *, force_refresh: bool = False) -> str:
        if not self.config.has_app:
            raise RuntimeError("未配置飞书自建应用 App ID / App Secret")
        now = time.monotonic()
        with self._lock:
            if not force_refresh and self._tenant_token and now < self._token_expire_at:
                return self._tenant_token
        res = _http_json(
            "POST",
            f"{FEISHU_API_BASE}/auth/v3/tenant_access_token/internal",
            payload={
                "app_id": self.config.app_id.strip(),
                "app_secret": self.config.app_secret.strip(),
            },
            timeout=self.timeout,
        )
        code = int(res.get("code", -1))
        if code != 0 or not res.get("tenant_access_token"):
            raise RuntimeError(f"获取 tenant_access_token 失败: code={code} {res.get('msg', '')}")
        token = str(res["tenant_access_token"])
        expire = max(60, int(res.get("expire", 7200)) - 180)
        with self._lock:
            self._tenant_token = token
            self._token_expire_at = time.monotonic() + expire
        return token

    def _app_request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{FEISHU_API_BASE}{path}"
        if query:
            qs = urllib.parse.urlencode(
                {k: str(v) for k, v in query.items() if v is not None and v != ""}
            )
            if qs:
                url = f"{url}?{qs}"
        token = self.get_tenant_access_token()
        res = _http_json(
            method,
            url,
            payload=payload,
            headers={"Authorization": f"Bearer {token}"},
            timeout=self.timeout,
        )
        # token 过期自动刷新重试一次
        if int(res.get("code", 0)) in (99991663, 99991664):
            token = self.get_tenant_access_token(force_refresh=True)
            res = _http_json(
                method,
                url,
                payload=payload,
                headers={"Authorization": f"Bearer {token}"},
                timeout=self.timeout,
            )
        code = int(res.get("code", -1))
        if code != 0:
            raise RuntimeError(f"飞书接口错误 {path}: code={code} {res.get('msg', '')}")
        return res

    def send_webhook_card(self, card: dict[str, Any]) -> dict[str, Any]:
        if not self.config.has_webhook:
            raise RuntimeError("未配置飞书 Webhook URL")
        payload: dict[str, Any] = {"msg_type": "interactive", "card": card}
        secret = self.config.webhook_secret.strip()
        if secret:
            ts = int(time.time())
            payload["timestamp"] = str(ts)
            payload["sign"] = sign_webhook(ts, secret)
        res = _http_json("POST", self.config.webhook_url.strip(), payload=payload, timeout=self.timeout)
        code = int(res.get("code", res.get("StatusCode", 0)) or 0)
        if code != 0:
            raise RuntimeError(
                f"飞书 Webhook 发送失败: code={code} {res.get('msg') or res.get('StatusMessage') or ''}"
            )
        return res

    def send_app_card(
        self,
        card: dict[str, Any],
        *,
        receive_id: str | None = None,
        receive_id_type: str | None = None,
        reply_to_message_id: str = "",
    ) -> dict[str, Any]:
        content = json.dumps(card, ensure_ascii=False)
        if reply_to_message_id:
            return self._app_request(
                "POST",
                f"/im/v1/messages/{urllib.parse.quote(reply_to_message_id)}/reply",
                payload={"msg_type": "interactive", "content": content},
            )
        rid = (receive_id or self.config.receive_id or "").strip()
        rtype = (receive_id_type or self.config.receive_id_type or "chat_id").strip()
        if not rid:
            raise RuntimeError("未配置飞书接收目标 receive_id（chat_id / open_id）")
        return self._app_request(
            "POST",
            "/im/v1/messages",
            query={"receive_id_type": rtype},
            payload={"receive_id": rid, "msg_type": "interactive", "content": content},
        )

    def send_card(
        self,
        card: dict[str, Any],
        *,
        receive_id: str | None = None,
        receive_id_type: str | None = None,
        reply_to_message_id: str = "",
    ) -> dict[str, Any]:
        """优先用自建应用发送（支持按钮回调与线程回复），未配应用时走群 Webhook。"""
        errors: list[str] = []
        channels: list[str] = []
        message_id = ""
        if self.config.has_app and (receive_id or self.config.receive_id or reply_to_message_id):
            try:
                res = self.send_app_card(
                    card,
                    receive_id=receive_id,
                    receive_id_type=receive_id_type,
                    reply_to_message_id=reply_to_message_id,
                )
                channels.append("app")
                message_id = str((res.get("data") or {}).get("message_id") or "")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"app: {exc}")
        if not channels and self.config.has_webhook:
            try:
                self.send_webhook_card(card)
                channels.append("webhook")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"webhook: {exc}")
        if not channels and not errors:
            errors.append("未配置飞书 Webhook 或自建应用接收目标")
        return {
            "ok": bool(channels),
            "channels": channels,
            "message_id": message_id,
            "error": "; ".join(errors),
        }

    def get_bot_info(self) -> dict[str, Any]:
        """获取当前自建应用机器人基本信息（顺带校验 App ID / App Secret 是否有效）。"""
        res = self._app_request("GET", "/bot/v3/info")
        bot = res.get("bot") if isinstance(res.get("bot"), dict) else {}
        return {
            "app_name": str(bot.get("app_name") or ""),
            "open_id": str(bot.get("open_id") or ""),
            "activate_status": bot.get("activate_status"),
        }

    def list_chats(self, *, page_size: int = 50) -> list[dict[str, Any]]:
        """获取机器人已加入的飞书群列表，供控制台一键选择 chat_id。"""
        res = self._app_request("GET", "/im/v1/chats", query={"page_size": page_size})
        items = (res.get("data") or {}).get("items") or []
        out: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("chat_id") or "").strip()
            if not cid:
                continue
            out.append(
                {
                    "chat_id": cid,
                    "name": str(item.get("name") or cid),
                    "description": str(item.get("description") or ""),
                    "chat_mode": str(item.get("chat_mode") or ""),
                }
            )
        return out

    def list_chat_members(self, chat_id: str, *, page_size: int = 50) -> list[dict[str, Any]]:
        """获取群内用户成员列表（返回每个用户的 ``open_id`` 与姓名，无需通讯录权限）。"""
        cid = (chat_id or "").strip()
        if not cid:
            return []
        res = self._app_request(
            "GET",
            f"/im/v1/chats/{urllib.parse.quote(cid)}/members",
            query={"member_id_type": "open_id", "page_size": page_size},
        )
        items = (res.get("data") or {}).get("items") or []
        out: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            oid = str(item.get("member_id") or "").strip()
            if not oid:
                continue
            out.append(
                {
                    "open_id": oid,
                    "name": str(item.get("name") or oid),
                    "chat_id": cid,
                }
            )
        return out

    def lookup_user_open_id(self, contact: str) -> list[dict[str, Any]]:
        """通过手机号或邮箱查询用户 ``open_id``（需 ``contact:user.id:readonly`` 权限）。"""
        raw = (contact or "").strip()
        if not raw:
            return []
        payload: dict[str, Any] = {}
        if "@" in raw:
            payload["emails"] = [raw]
        else:
            payload["mobiles"] = [raw]
        res = self._app_request(
            "POST",
            "/contact/v3/users/batch_get_id",
            query={"user_id_type": "open_id"},
            payload=payload,
        )
        items = (res.get("data") or {}).get("user_list") or []
        out: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            uid = str(item.get("user_id") or "").strip()
            if not uid:
                continue
            out.append(
                {
                    "open_id": uid,
                    "contact": str(item.get("mobile") or item.get("email") or raw),
                }
            )
        return out

    def list_chat_messages(
        self,
        chat_id: str,
        *,
        start_time_sec: int,
        page_size: int = 30,
    ) -> list[dict[str, Any]]:
        """拉取群聊中 ``start_time_sec`` 之后的文本消息（免公网 IP 轮询远程指令用）。"""
        res = self._app_request(
            "GET",
            "/im/v1/messages",
            query={
                "container_id_type": "chat",
                "container_id": chat_id,
                "start_time": int(start_time_sec),
                "sort_type": "ByCreateTimeAsc",
                "page_size": page_size,
            },
        )
        items = (res.get("data") or {}).get("items") or []
        messages: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("deleted"):
                continue
            sender = item.get("sender") or {}
            # 跳过机器人自己或其它应用发出的消息，防止自激循环
            if str(sender.get("sender_type") or "").lower() != "user":
                continue
            if str(item.get("msg_type") or "") != "text":
                continue
            body_raw = str((item.get("body") or {}).get("content") or "")
            text = ""
            if body_raw:
                try:
                    parsed = json.loads(body_raw)
                    if isinstance(parsed, dict):
                        text = str(parsed.get("text") or "")
                except json.JSONDecodeError:
                    text = body_raw
            if not text.strip():
                continue
            messages.append(
                {
                    "message_id": str(item.get("message_id") or ""),
                    "chat_id": str(item.get("chat_id") or chat_id),
                    "sender_id": str(sender.get("id") or ""),
                    "sender_id_type": str(sender.get("id_type") or ""),
                    "create_time_ms": int(str(item.get("create_time") or "0") or 0),
                    "text": text,
                }
            )
        return messages


# --------------------------------------------------------------------------
# 飞书互动卡片构建器
# --------------------------------------------------------------------------


def _fmt_remaining(hours: float | None) -> str:
    if hours is None:
        return ""
    if hours < 0:
        return f"已逾期 {abs(hours):.1f}h"
    if hours < 1:
        return f"剩 {max(1, int(hours * 60))} 分钟"
    if hours < 24:
        return f"剩 {hours:.1f} 小时"
    return f"剩 {hours / 24:.1f} 天"


def _stage_badge(stage: str) -> str:
    if stage == "urgent":
        return "🔴"
    if stage == "soon":
        return "🟡"
    return "•"


def format_grouped_assignments(
    assignments: list[dict[str, Any]],
    *,
    max_per_course: int = 4,
    max_total: int = 16,
) -> list[str]:
    """按「紧迫截止置顶 → 平台 → 课程」把待办作业整理成清晰的飞书 Markdown 块。"""
    if not assignments:
        return []

    blocks: list[str] = []
    urgent_items = [a for a in assignments if a.get("stage") in ("urgent", "soon")]
    normal_items = [a for a in assignments if a.get("stage") not in ("urgent", "soon")]

    # 1. 有紧迫/临近截止的单独置顶展示
    if urgent_items:
        lines = [f"**🚨 临近 / 紧急截止（{len(urgent_items)} 项）**"]
        for item in urgent_items[:8]:
            code = item.get("code") or ""
            plat = item.get("platform_label") or item.get("platform") or ""
            cname = (item.get("course_name") or "").strip()
            aname = (item.get("title") or "").strip()
            rem = _fmt_remaining(item.get("hours_left"))
            flag = _stage_badge(str(item.get("stage") or ""))
            scope = f"{plat} · {cname}" if cname else plat
            rem_part = f" · {rem}" if rem else ""
            lines.append(f"{flag} **[{code}]** [{scope}] {aname}{rem_part}")
        if len(urgent_items) > 8:
            lines.append(f"…其余 {len(urgent_items) - 8} 项临近截止，回复「待办」查看全部")
        blocks.append("\n".join(lines))

    # 2. 其余待办按「平台 → 课程」分组，去掉每行重复的平台名、课程名与“无截止时间”噪音
    if normal_items:
        plat_groups: dict[str, dict[str, list[dict[str, Any]]]] = {}
        plat_counts: dict[str, int] = {}
        for item in normal_items:
            plat = str(item.get("platform_label") or item.get("platform") or "其他平台").strip()
            cname = str(item.get("course_name") or "未分课程").strip() or "未分课程"
            plat_groups.setdefault(plat, {}).setdefault(cname, []).append(item)
            plat_counts[plat] = plat_counts.get(plat, 0) + 1

        # 平台顺序：作业少的精细平台和主平台均衡展示（按条目数倒序）
        sorted_plats = sorted(plat_groups.keys(), key=lambda p: (-plat_counts[p], p))
        header = f"**📝 待办作业 / 考试（共 {len(normal_items)} 项）**"
        if len(sorted_plats) > 1:
            dist = " · ".join(f"{p} {plat_counts[p]}" for p in sorted_plats)
            header += f"\n{dist}"

        lines = [header]
        shown = 0
        hidden_total = 0
        for plat in sorted_plats:
            courses_map = plat_groups[plat]
            if shown >= max_total:
                hidden_total += plat_counts[plat]
                continue
            lines.append(f"\n**▸ {plat}（{plat_counts[plat]} 项）**")
            sorted_courses = sorted(
                courses_map.items(),
                key=lambda kv: (-len(kv[1]), kv[0]),
            )
            for cname, items in sorted_courses:
                if shown >= max_total:
                    hidden_total += len(items)
                    continue
                lines.append(f"📘 **{cname}**（{len(items)} 项）")
                course_quota = min(max_per_course, max_total - shown)
                for item in items[:course_quota]:
                    code = item.get("code") or ""
                    aname = (item.get("title") or "").strip()
                    rem = _fmt_remaining(item.get("hours_left"))
                    rem_part = f" · {rem}" if rem else ""
                    lines.append(f"• **[{code}]** {aname}{rem_part}")
                    shown += 1
                omitted = len(items) - course_quota
                if omitted > 0:
                    hidden_total += omitted
                    lines.append(f"  …本课还有 {omitted} 项")
        if hidden_total > 0:
            lines.append(f"\n…其余 {hidden_total} 项可在飞书回复「待办」查看完整清单")
        blocks.append("\n".join(lines))

    return blocks


def format_grouped_courses(
    courses: list[dict[str, Any]],
    *,
    max_per_platform: int = 6,
    max_total: int = 12,
) -> str:
    """按「平台」分组整理未完成课程进度，格式清爽无冗余符号。"""
    if not courses:
        return ""

    plat_groups: dict[str, list[dict[str, Any]]] = {}
    for item in courses:
        plat = str(item.get("platform_label") or item.get("platform") or "其他平台").strip()
        plat_groups.setdefault(plat, []).append(item)

    sorted_plats = sorted(plat_groups.keys(), key=lambda p: (-len(plat_groups[p]), p))
    lines = [f"**📚 未完成课程学习进度（共 {len(courses)} 门）**"]
    shown = 0
    hidden_total = 0
    for plat in sorted_plats:
        items = plat_groups[plat]
        if shown >= max_total:
            hidden_total += len(items)
            continue
        lines.append(f"\n**▸ {plat}（{len(items)} 门）**")
        quota = min(max_per_platform, max_total - shown)
        for item in items[:quota]:
            code = item.get("code") or ""
            cname = (item.get("title") or "").strip()
            prog = (item.get("progress_text") or "").strip()
            pending = item.get("pending")
            pend_part = f" · 剩 {pending} 项" if isinstance(pending, int) and pending > 0 else ""
            prog_part = f" · {prog}" if prog else ""
            lines.append(f"• **[{code}]** {cname}{prog_part}{pend_part}")
            shown += 1
        omitted = len(items) - quota
        if omitted > 0:
            hidden_total += omitted
            lines.append(f"  …该平台还有 {omitted} 门课")
    if hidden_total > 0:
        lines.append(f"\n…其余 {hidden_total} 门课程可回复「待办」查看")
    return "\n".join(lines)


def build_reminder_card(
    *,
    title: str,
    summary: str,
    assignments: list[dict[str, Any]],
    courses: list[dict[str, Any]],
    urgent: bool = False,
    console_base_url: str = "",
    allow_remote_submit: bool = False,
    include_buttons: bool = True,
) -> dict[str, Any]:
    """构造作业 + 课程进度智能提醒飞书互动卡片（按紧迫度 / 平台 / 课程分层排布）。"""
    template = "red" if urgent else ("orange" if (assignments or courses) else "green")
    elements: list[dict[str, Any]] = [
        {"tag": "div", "text": {"tag": "lark_md", "content": summary}}
    ]

    for block in format_grouped_assignments(assignments, max_per_course=4, max_total=14):
        elements.append({"tag": "hr"})
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": block}})

    course_block = format_grouped_courses(courses, max_per_platform=5, max_total=10)
    if course_block:
        elements.append({"tag": "hr"})
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": course_block}})

    submit_hint = (
        "已开启远程真提交"
        if allow_remote_submit
        else "当前为干跑保护（仅规划不真交，可在控制台开启远程真提交）"
    )
    elements.append({"tag": "hr"})
    elements.append(
        {
            "tag": "note",
            "elements": [
                {
                    "tag": "plain_text",
                    "content": (
                        "远程指令：回复「完成 A1」「干跑 A1」「刷课 C1」「刷课 东软」「刷课 U校园」「巡检」「任务」"
                        f" ｜ {submit_hint}"
                    ),
                }
            ],
        }
    )

    if include_buttons:
        actions: list[dict[str, Any]] = []
        # 精选最紧迫的作业 / 课程生成快捷交互按钮（需自建应用卡片回调；Webhook 端只放链接按钮以免点报错）
        for item in assignments[:2]:
            code = item.get("code") or ""
            if code:
                actions.append(
                    {
                        "tag": "button",
                        "text": {
                            "tag": "plain_text",
                            "content": f"{'完成' if allow_remote_submit else '干跑'} {code}",
                        },
                        "type": "primary" if allow_remote_submit else "default",
                        "value": {
                            "cmd": f"{'complete' if allow_remote_submit else 'dry_run'} {code}"
                        },
                    }
                )
        for item in courses[:2]:
            code = item.get("code") or ""
            if code:
                actions.append(
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": f"刷课 {code}"},
                        "type": "primary",
                        "value": {"cmd": f"brush {code}"},
                    }
                )
        actions.append(
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "立即巡检"},
                "type": "default",
                "value": {"cmd": "scan"},
            }
        )
        base = (console_base_url or "").strip().rstrip("/")
        if base.startswith(("http://", "https://")):
            actions.append(
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "打开控制台"},
                    "type": "default",
                    "url": f"{base}/",
                }
            )
        if actions:
            elements.append({"tag": "action", "actions": actions})
    else:
        base = (console_base_url or "").strip().rstrip("/")
        if base.startswith(("http://", "https://")):
            elements.append(
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "打开本地控制台"},
                            "type": "primary",
                            "url": f"{base}/",
                        }
                    ],
                }
            )

    return {
        "config": {"wide_screen_mode": True, "enable_forward": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": template,
        },
        "elements": elements,
    }


def build_result_card(
    title: str,
    body_md: str,
    *,
    template: str = "blue",
    console_base_url: str = "",
) -> dict[str, Any]:
    """构造飞书指令回执 / 任务完成通知卡片。"""
    elements: list[dict[str, Any]] = [
        {"tag": "div", "text": {"tag": "lark_md", "content": body_md}}
    ]
    base = (console_base_url or "").strip().rstrip("/")
    if base.startswith(("http://", "https://")):
        elements.append(
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "打开控制台"},
                        "type": "default",
                        "url": f"{base}/",
                    }
                ],
            }
        )
    return {
        "config": {"wide_screen_mode": True, "enable_forward": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": template,
        },
        "elements": elements,
    }


__all__ = [
    "FEISHU_API_BASE",
    "FeishuClient",
    "FeishuConfig",
    "ParsedCommand",
    "build_reminder_card",
    "build_result_card",
    "clean_message_text",
    "lark_oapi_available",
    "parse_feishu_command",
    "sign_webhook",
]
