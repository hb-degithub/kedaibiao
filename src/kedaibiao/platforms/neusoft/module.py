"""东软智慧教育（neusoft）热插拔模块清单与工厂。"""

from __future__ import annotations

from pathlib import Path

from kedaibiao.core.modules import ModuleBundle, ModuleManifest
from kedaibiao.platforms.neusoft.actions import get_actions
from kedaibiao.platforms.neusoft.adapter import NeusoftAdapter

MANIFEST = ModuleManifest(
    id="neusoft",
    kind="platform",
    display_name="东软智慧教育",
    entry_module="kedaibiao.platforms.neusoft.module",
    package_prefixes=("kedaibiao.platforms.neusoft",),
    ui_entry="workspaces/neusoft.js",
    watch_paths=(str(Path(__file__).resolve().parent),),
    priority=50,
)


def build_module() -> ModuleBundle:
    return ModuleBundle(
        manifest=MANIFEST,
        adapter_cls=NeusoftAdapter,
        actions=get_actions(),
    )


__all__ = ["MANIFEST", "build_module"]
