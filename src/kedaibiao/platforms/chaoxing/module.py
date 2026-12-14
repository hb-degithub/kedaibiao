"""超星学习通（chaoxing）热插拔模块清单与工厂。"""

from __future__ import annotations

from pathlib import Path

from kedaibiao.core.modules import JobHandlerSpec, ModuleBundle, ModuleManifest
from kedaibiao.platforms.chaoxing.actions import get_actions
from kedaibiao.platforms.chaoxing.adapter import ChaoxingAdapter

MANIFEST = ModuleManifest(
    id="chaoxing",
    kind="platform",
    display_name="超星学习通",
    entry_module="kedaibiao.platforms.chaoxing.module",
    package_prefixes=("kedaibiao.platforms.chaoxing",),
    ui_entry="workspaces/chaoxing.js",
    watch_paths=(str(Path(__file__).resolve().parent),),
    priority=20,
)


def build_module() -> ModuleBundle:
    return ModuleBundle(
        manifest=MANIFEST,
        adapter_cls=ChaoxingAdapter,
        actions=get_actions(),
        job_handlers=(
            JobHandlerSpec(
                job_type="chaoxing.exam",
                entrypoint="kedaibiao.platforms.chaoxing.jobs:run_chaoxing_worker",
            ),
            JobHandlerSpec(
                job_type="chaoxing.quiz",
                entrypoint="kedaibiao.platforms.chaoxing.jobs:run_chaoxing_worker",
            ),
            JobHandlerSpec(
                job_type="chaoxing.study",
                entrypoint="kedaibiao.platforms.chaoxing.jobs:run_chaoxing_worker",
            ),
        ),
    )


__all__ = ["MANIFEST", "build_module"]
