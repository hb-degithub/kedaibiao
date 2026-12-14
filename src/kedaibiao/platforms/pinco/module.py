"""希沃品课（pinco）热插拔模块清单与工厂。"""

from __future__ import annotations

from pathlib import Path

from kedaibiao.core.modules import ModuleBundle, ModuleManifest
from kedaibiao.platforms.pinco.actions import get_actions
from kedaibiao.platforms.pinco.adapter import PincoAdapter

MANIFEST = ModuleManifest(
    id="pinco",
    kind="platform",
    display_name="希沃品课",
    entry_module="kedaibiao.platforms.pinco.module",
    package_prefixes=("kedaibiao.platforms.pinco",),
    ui_entry="workspaces/pinco.js",
    watch_paths=(str(Path(__file__).resolve().parent),),
    priority=60,
)


def build_module() -> ModuleBundle:
    return ModuleBundle(
        manifest=MANIFEST,
        adapter_cls=PincoAdapter,
        actions=get_actions(),
    )


__all__ = ["MANIFEST", "build_module"]
