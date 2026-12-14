"""批改网（pigai）热插拔模块清单与工厂。"""

from __future__ import annotations

from pathlib import Path

from kedaibiao.core.modules import JobHandlerSpec, ModuleBundle, ModuleManifest
from kedaibiao.platforms.pigai.actions import get_actions
from kedaibiao.platforms.pigai.adapter import PigaiAdapter

MANIFEST = ModuleManifest(
    id="pigai",
    kind="platform",
    display_name="批改网",
    entry_module="kedaibiao.platforms.pigai.module",
    package_prefixes=("kedaibiao.platforms.pigai",),
    ui_entry="workspaces/pigai.js",
    watch_paths=(str(Path(__file__).resolve().parent),),
    priority=30,
)


def build_module() -> ModuleBundle:
    return ModuleBundle(
        manifest=MANIFEST,
        adapter_cls=PigaiAdapter,
        actions=get_actions(),
        job_handlers=(
            JobHandlerSpec(
                job_type="pigai.grade_loop",
                entrypoint="kedaibiao.platforms.pigai.jobs:run_grade_loop_worker",
            ),
        ),
    )


__all__ = ["MANIFEST", "build_module"]
