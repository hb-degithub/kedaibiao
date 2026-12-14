"""热插拔与任务隔离配置加载。

优先级（低 -> 高）：内置默认值 < ``config/default.toml`` < ``config/local.toml``
< 环境变量（``KEDAIBIAO_HOTPLUG_*``）。

配置独立于扁平的 ``Settings``（与 ``tasks/schedule.py`` 同理），避免列表/开关
污染核心运行配置合并逻辑。仅依赖 Python 3.11+ 标准库。
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_BOOL_TRUE = {"1", "true", "yes", "on"}
_BOOL_FALSE = {"0", "false", "no", "off"}
VALID_WORKER_MODES = ("subprocess", "in_process")


class HotplugConfigError(ValueError):
    """热插拔配置项写错了。"""


@dataclass(frozen=True, slots=True)
class HotplugConfig:
    """``[hotplug]`` 节配置。"""

    watch: bool = False
    watch_interval: float = 1.0
    watch_debounce: float = 0.4
    worker_mode: str = "subprocess"
    detach_jobs_on_exit: bool = True
    disabled_modules: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "watch": self.watch,
            "watch_interval": self.watch_interval,
            "watch_debounce": self.watch_debounce,
            "worker_mode": self.worker_mode,
            "detach_jobs_on_exit": self.detach_jobs_on_exit,
            "disabled_modules": list(self.disabled_modules),
        }


def _parse_bool(raw: Any, *, key: str) -> bool:
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in _BOOL_TRUE:
        return True
    if text in _BOOL_FALSE:
        return False
    raise HotplugConfigError(f"hotplug.{key} 必须是布尔值，收到 {raw!r}")


def _parse_float(raw: Any, *, key: str, allow_zero: bool = False) -> float:
    if isinstance(raw, bool):
        raise HotplugConfigError(f"hotplug.{key} 必须是数字，收到 {raw!r}")
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise HotplugConfigError(f"hotplug.{key} 必须是数字，收到 {raw!r}") from exc
    if allow_zero:
        if value < 0:
            raise HotplugConfigError(f"hotplug.{key} 不能为负数，收到 {raw!r}")
    elif value <= 0:
        raise HotplugConfigError(f"hotplug.{key} 必须大于 0，收到 {raw!r}")
    return value


def _parse_disabled(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        items = [x.strip() for x in raw.split(",")]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = [str(x).strip() for x in raw]
    else:
        raise HotplugConfigError(
            f"hotplug.disabled_modules 必须是字符串或数组，收到 {type(raw).__name__}"
        )
    seen: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.append(item)
    return tuple(seen)


def load_hotplug_config(
    root: str | Path = ".",
    environ: Mapping[str, str] | None = None,
) -> HotplugConfig:
    """读取 ``[hotplug]`` 配置并叠加环境变量覆盖。"""
    root_path = Path(root)
    merged: dict[str, Any] = {}
    for rel in ("config/default.toml", "config/local.toml"):
        path = root_path / rel
        if not path.is_file():
            continue
        with path.open("rb") as fh:
            data = tomllib.load(fh)
        section = data.get("hotplug")
        if isinstance(section, dict):
            merged.update(section)

    env = os.environ if environ is None else environ
    if "KEDAIBIAO_HOTPLUG_WATCH" in env:
        merged["watch"] = env["KEDAIBIAO_HOTPLUG_WATCH"]
    if "KEDAIBIAO_HOTPLUG_WATCH_INTERVAL" in env:
        merged["watch_interval"] = env["KEDAIBIAO_HOTPLUG_WATCH_INTERVAL"]
    if "KEDAIBIAO_HOTPLUG_WATCH_DEBOUNCE" in env:
        merged["watch_debounce"] = env["KEDAIBIAO_HOTPLUG_WATCH_DEBOUNCE"]
    if "KEDAIBIAO_HOTPLUG_WORKER_MODE" in env:
        merged["worker_mode"] = env["KEDAIBIAO_HOTPLUG_WORKER_MODE"]
    if "KEDAIBIAO_HOTPLUG_DETACH_JOBS" in env:
        merged["detach_jobs_on_exit"] = env["KEDAIBIAO_HOTPLUG_DETACH_JOBS"]
    if "KEDAIBIAO_HOTPLUG_DISABLED" in env:
        merged["disabled_modules"] = env["KEDAIBIAO_HOTPLUG_DISABLED"]

    watch = _parse_bool(merged.get("watch", False), key="watch")
    watch_interval = _parse_float(
        merged.get("watch_interval", 1.0), key="watch_interval", allow_zero=False
    )
    watch_debounce = _parse_float(
        merged.get("watch_debounce", 0.4), key="watch_debounce", allow_zero=True
    )
    worker_mode = str(merged.get("worker_mode", "subprocess")).strip().lower()
    if worker_mode not in VALID_WORKER_MODES:
        raise HotplugConfigError(
            f"hotplug.worker_mode 只能是 {' / '.join(VALID_WORKER_MODES)}，收到 {worker_mode!r}"
        )
    detach_jobs = _parse_bool(
        merged.get("detach_jobs_on_exit", True), key="detach_jobs_on_exit"
    )
    disabled_modules = _parse_disabled(merged.get("disabled_modules", ()))

    return HotplugConfig(
        watch=watch,
        watch_interval=watch_interval,
        watch_debounce=watch_debounce,
        worker_mode=worker_mode,
        detach_jobs_on_exit=detach_jobs,
        disabled_modules=disabled_modules,
    )


__all__ = [
    "HotplugConfig",
    "HotplugConfigError",
    "VALID_WORKER_MODES",
    "load_hotplug_config",
]
