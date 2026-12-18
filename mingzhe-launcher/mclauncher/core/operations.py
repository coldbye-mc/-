"""高层的安装操作（供命令行和后续界面复用）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .download import DownloadManager, DownloadSummary
from .installer import InstallPlan, build_install_plan, finalize_plan
from .mirror import Mirror
from .version import (
    VersionService,
    installed_version_json_path,
    read_installed_version,
)


def install_vanilla(
    version_id: str,
    *,
    service: VersionService,
    mirror: Mirror,
    game_dir: Path,
    manager: DownloadManager,
    progress=None,
    cancel_event=None,
) -> tuple[dict[str, Any], InstallPlan, DownloadSummary]:
    """下载并安装一个原版版本；返回版本数据、安装计划和下载摘要。"""
    manifest = service.load_manifest()
    resolved = VersionService.resolve_version_id(manifest, version_id)
    entry = VersionService.find_entry(manifest, resolved)
    fetched = service.fetch_version_json(entry)
    plan = build_install_plan(
        entry.id,
        fetched.data,
        game_dir,
        mirror,
        raw_version_json=fetched.raw,
        fetch_missing_asset_index=True,
    )
    summary = manager.download(plan.tasks, progress=progress, cancel_event=cancel_event)
    finalize_plan(plan)
    return fetched.data, plan, summary


def ensure_vanilla_installed(
    version_id: str,
    *,
    service: VersionService,
    mirror: Mirror,
    game_dir: Path,
    manager: DownloadManager,
    progress=None,
    cancel_event=None,
) -> dict[str, Any]:
    """如果原版版本已安装则直接返回；否则自动安装。"""
    if installed_version_json_path(game_dir, version_id).is_file():
        return read_installed_version(game_dir, version_id)
    data, _, _ = install_vanilla(
        version_id,
        service=service,
        mirror=mirror,
        game_dir=game_dir,
        manager=manager,
        progress=progress,
        cancel_event=cancel_event,
    )
    return data
