"""iTEST（itest）热插拔模块清单与工厂。"""

from __future__ import annotations

from pathlib import Path

from kedaibiao.core.modules import JobHandlerSpec, ModuleBundle, ModuleManifest
from kedaibiao.platforms.itest.actions import get_actions
from kedaibiao.platforms.itest.adapter import ItestAdapter

MANIFEST = ModuleManifest(
    id="itest",
    kind="platform",
    display_name="iTEST 智能测评",
    entry_module="kedaibiao.platforms.itest.module",
    package_prefixes=("kedaibiao.platforms.itest",),
    ui_entry="workspaces/itest.js",
    watch_paths=(str(Path(__file__).resolve().parent),),
    priority=40,
)


def build_module() -> ModuleBundle:
    return ModuleBundle(
        manifest=MANIFEST,
        adapter_cls=ItestAdapter,
        actions=get_actions(),
        job_handlers=(
            JobHandlerSpec(
                job_type="itest.auto",
                entrypoint="kedaibiao.platforms.itest.jobs:run_itest_auto_worker",
            ),
        ),
    )


__all__ = ["MANIFEST", "build_module"]
