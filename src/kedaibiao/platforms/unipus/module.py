"""U校园 AI 版（unipus）热插拔模块清单与工厂。"""

from __future__ import annotations

from pathlib import Path

from kedaibiao.core.modules import JobHandlerSpec, ModuleBundle, ModuleManifest
from kedaibiao.platforms.unipus.actions import get_actions
from kedaibiao.platforms.unipus.adapter import UnipusAdapter

MANIFEST = ModuleManifest(
    id="unipus",
    kind="platform",
    display_name="U校园 AI 版",
    entry_module="kedaibiao.platforms.unipus.module",
    package_prefixes=("kedaibiao.platforms.unipus",),
    ui_entry="workspaces/unipus.js",
    watch_paths=(str(Path(__file__).resolve().parent),),
    priority=10,
)


def build_module() -> ModuleBundle:
    return ModuleBundle(
        manifest=MANIFEST,
        adapter_cls=UnipusAdapter,
        actions=get_actions(),
        job_handlers=(
            JobHandlerSpec(
                job_type="unipus.brush",
                entrypoint="kedaibiao.platforms.unipus.jobs:run_brush_worker",
            ),
            JobHandlerSpec(
                job_type="unipus.auto_complete_all",
                entrypoint="kedaibiao.platforms.unipus.jobs:run_auto_complete_all_worker",
            ),
            JobHandlerSpec(
                job_type="unipus.batch_submit",
                entrypoint="kedaibiao.platforms.unipus.jobs:run_batch_submit_worker",
            ),
        ),
    )


__all__ = ["MANIFEST", "build_module"]
