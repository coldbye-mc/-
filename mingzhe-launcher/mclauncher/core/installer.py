"""原版版本安装规划、执行和校验。"""

from __future__ import annotations

import json
import os
import shutil
import stat
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from .download import DownloadManager, DownloadTask, task_is_satisfied
from .mirror import FetchError, Mirror
from .paths import AppPaths
from .rules import current_arch, current_os_name, rules_allow
from .util import atomic_write_bytes, sha1_file
from .version import maven_path

ASSET_BASE_URL = "https://resources.download.minecraft.net"
DEFAULT_LIBRARIES_URL = "https://libraries.minecraft.net/"


class InstallError(RuntimeError):
    pass


@dataclass
class NativeExtractionTask:
    jar_path: Path
    dest_dir: Path
    excludes: tuple[str, ...] = ()
    label: str = ""


@dataclass
class InstallPlan:
    version_id: str
    version_data: dict[str, Any]
    game_dir: Path
    tasks: list[DownloadTask]
    extractions: list[NativeExtractionTask]
    asset_index_id: str | None = None
    asset_index_bytes: bytes | None = None
    asset_index_path: Path | None = None
    version_json_path: Path | None = None
    version_json_bytes: bytes | None = None
    total_bytes: int = 0

    @property
    def file_count(self) -> int:
        return len(self.tasks)


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _library_base_url(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _artifact_url(base: str | None, relative_path: str) -> str:
    if base:
        return base.rstrip("/") + "/" + relative_path
    return DEFAULT_LIBRARIES_URL + relative_path


class _TaskCollector:
    def __init__(self) -> None:
        self.tasks: list[DownloadTask] = []
        self._by_dest: dict[str, DownloadTask] = {}

    def add(self, task: DownloadTask) -> None:
        key = os.path.normcase(str(task.dest))
        previous = self._by_dest.get(key)
        if previous is not None:
            if previous.sha1 == task.sha1 and previous.size == task.size:
                return
            raise InstallError(f"同一文件出现冲突的下载信息: {task.dest}")
        self._by_dest[key] = task
        self.tasks.append(task)


def _asset_index_local_valid(path: Path, sha1: str | None, size: int | None) -> bool:
    try:
        if not path.is_file():
            return False
        if size is not None and path.stat().st_size != size:
            return False
        if sha1 and sha1_file(path) != sha1.lower():
            return False
        return True
    except OSError:
        return False


def build_install_plan(
    version_id: str,
    version_data: Mapping[str, Any],
    game_dir: Path,
    mirror: Mirror,
    *,
    raw_version_json: bytes | None = None,
    fetch_missing_asset_index: bool = True,
) -> InstallPlan:
    """根据版本 JSON 生成完整文件清单（不下载文件）。

    对 1.21.8 这类现代版本，assets 使用标准 objects 目录结构；旧版
    的 virtual/legacy 资源复制会在后续版本兼容中处理。
    """
    if not isinstance(version_data, Mapping):
        raise InstallError("版本 JSON 不是对象")
    os_name = current_os_name()
    os_arch = current_arch()
    version_dir = game_dir / "versions" / version_id
    libraries_dir = game_dir / "libraries"
    collector = _TaskCollector()
    extractions: list[NativeExtractionTask] = []

    downloads = version_data.get("downloads")
    client = downloads.get("client") if isinstance(downloads, Mapping) else None
    if not isinstance(client, Mapping) or not client.get("url"):
        raise InstallError("版本 JSON 缺少客户端 JAR 下载信息")
    client_url = str(client["url"])
    client_task = DownloadTask(
        dest=version_dir / f"{version_id}.jar",
        urls=tuple(mirror.urls(client_url)),
        sha1=client.get("sha1"),
        size=_int_or_none(client.get("size")),
        label=f"{version_id}.jar",
    )
    collector.add(client_task)

    # ---------- libraries ----------
    raw_libraries = version_data.get("libraries") or []
    if not isinstance(raw_libraries, Sequence):
        raise InstallError("版本 JSON 的 libraries 不是数组")
    for library in raw_libraries:
        if not isinstance(library, Mapping):
            continue
        if not rules_allow(library.get("rules"), os_name=os_name, os_arch=os_arch):
            continue
        name = str(library.get("name") or "")
        lib_downloads = library.get("downloads")
        if not isinstance(lib_downloads, Mapping):
            lib_downloads = {}
        classifiers = lib_downloads.get("classifiers")
        has_native_defs = isinstance(library.get("natives"), Mapping) or (
            isinstance(classifiers, Mapping) and bool(classifiers)
        )

        artifact = lib_downloads.get("artifact")
        if isinstance(artifact, Mapping):
            relative = artifact.get("path")
            if not isinstance(relative, str) or not relative:
                if name:
                    relative = maven_path(name)
                else:
                    relative = None
            if relative:
                official_url = artifact.get("url")
                if not isinstance(official_url, str) or not official_url:
                    if name:
                        base_url = _library_base_url(library.get("url"))
                        official_url = _artifact_url(base_url, relative)
                    else:
                        official_url = None
                if official_url:
                    collector.add(
                        DownloadTask(
                            dest=libraries_dir / relative,
                            urls=tuple(mirror.urls(str(official_url))),
                            sha1=artifact.get("sha1") or library.get("sha1"),
                            size=_int_or_none(artifact.get("size")) if artifact.get("size") is not None else _int_or_none(library.get("size")),
                            label=f"libraries/{relative}",
                        )
                    )
        elif name and not has_native_defs:
            # Fabric 等 profile 常用的 “url 基址 + Maven 坐标” 形式。
            try:
                relative = maven_path(name)
            except Exception:
                relative = None
            if relative:
                base_url = _library_base_url(library.get("url"))
                collector.add(
                    DownloadTask(
                        dest=libraries_dir / relative,
                        urls=tuple(mirror.urls(_artifact_url(base_url, relative))),
                        sha1=library.get("sha1"),
                        size=_int_or_none(library.get("size")),
                        label=f"libraries/{relative}",
                    )
                )

        natives = library.get("natives")
        if isinstance(natives, Mapping):
            classifier_template = natives.get(os_name)
            if isinstance(classifier_template, str) and classifier_template:
                bits = "32" if os_arch == "x86" else "64"
                classifier = classifier_template.replace("${arch}", bits)
                classifiers = lib_downloads.get("classifiers")
                info = classifiers.get(classifier) if isinstance(classifiers, Mapping) else None
                if isinstance(info, Mapping):
                    relative = info.get("path")
                    if not isinstance(relative, str) or not relative:
                        if name:
                            parts = name.split(":")
                            base_name = ":".join(parts[:3]) if len(parts) >= 4 else name
                            try:
                                relative = maven_path(base_name + ":" + classifier)
                            except Exception:
                                relative = None
                        else:
                            relative = None
                    if relative:
                        official_url = info.get("url")
                        if not isinstance(official_url, str) or not official_url:
                            official_url = _artifact_url(_library_base_url(library.get("url")), relative)
                        jar_path = libraries_dir / relative
                        collector.add(
                            DownloadTask(
                                dest=jar_path,
                                urls=tuple(mirror.urls(str(official_url))),
                                sha1=info.get("sha1"),
                                size=_int_or_none(info.get("size")),
                                label=f"libraries/{relative}",
                            )
                        )
                        extract = library.get("extract")
                        excludes_raw = extract.get("exclude") if isinstance(extract, Mapping) else None
                        excludes = tuple(str(item) for item in excludes_raw) if isinstance(excludes_raw, Sequence) and not isinstance(excludes_raw, str) else ()
                        extractions.append(
                            NativeExtractionTask(
                                jar_path=jar_path,
                                dest_dir=version_dir / "natives",
                                excludes=excludes,
                                label=name,
                            )
                        )

    # ---------- logging config ----------
    logging = version_data.get("logging")
    client_logging = logging.get("client") if isinstance(logging, Mapping) else None
    logging_file = client_logging.get("file") if isinstance(client_logging, Mapping) else None
    if isinstance(logging_file, Mapping) and logging_file.get("url"):
        file_id = str(logging_file.get("id") or "client-log.xml")
        collector.add(
            DownloadTask(
                dest=game_dir / "assets" / "log_configs" / file_id,
                urls=tuple(mirror.urls(str(logging_file["url"]))),
                sha1=logging_file.get("sha1"),
                size=_int_or_none(logging_file.get("size")),
                label=file_id,
            )
        )

    # ---------- asset index and assets ----------
    asset_index = version_data.get("assetIndex")
    asset_index_id: str | None = None
    asset_index_bytes: bytes | None = None
    asset_index_path: Path | None = None
    if isinstance(asset_index, Mapping) and asset_index.get("id"):
        asset_index_id = str(asset_index["id"])
        index_url = asset_index.get("url")
        if not isinstance(index_url, str) or not index_url:
            raise InstallError("版本 JSON 的 assetIndex 缺少 URL")
        index_sha1 = asset_index.get("sha1")
        index_size = _int_or_none(asset_index.get("size"))
        asset_index_path = game_dir / "assets" / "indexes" / f"{asset_index_id}.json"
        index_ok = _asset_index_local_valid(asset_index_path, index_sha1, index_size)
        if not index_ok:
            if not fetch_missing_asset_index:
                raise InstallError(f"资产索引缺失或校验失败: {asset_index_path}")
            try:
                fetched = mirror.fetch_bytes(
                    index_url,
                    expected_sha1=index_sha1,
                    expected_size=index_size,
                    timeout=30.0,
                    attempts_per_url=1,
                    label=f"资产索引 {asset_index_id}",
                )
            except FetchError as exc:
                raise InstallError(str(exc)) from exc
            asset_index_bytes = fetched.data
            try:
                index_data = json.loads(fetched.data.decode("utf-8-sig"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise InstallError(f"资产索引解析失败: {exc}") from exc
        else:
            try:
                index_data = json.loads(asset_index_path.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise InstallError(f"资产索引读取失败: {exc}") from exc

        objects = index_data.get("objects") if isinstance(index_data, Mapping) else None
        if objects is not None and not isinstance(objects, Mapping):
            raise InstallError("资产索引的 objects 格式不正确")
        seen_hashes: set[str] = set()
        if isinstance(objects, Mapping):
            for logical_name, info in objects.items():
                if not isinstance(info, Mapping):
                    continue
                asset_hash = str(info.get("hash") or "").lower()
                if not asset_hash or asset_hash in seen_hashes:
                    continue
                seen_hashes.add(asset_hash)
                official_url = f"{ASSET_BASE_URL}/{asset_hash[:2]}/{asset_hash}"
                collector.add(
                    DownloadTask(
                        dest=game_dir / "assets" / "objects" / asset_hash[:2] / asset_hash,
                        urls=tuple(mirror.urls(official_url)),
                        sha1=asset_hash,
                        size=_int_or_none(info.get("size")),
                        label=f"assets/objects/{asset_hash[:2]}/{asset_hash}",
                    )
                )

    plan = InstallPlan(
        version_id=version_id,
        version_data=dict(version_data),
        game_dir=game_dir,
        tasks=collector.tasks,
        extractions=extractions,
        asset_index_id=asset_index_id,
        asset_index_bytes=asset_index_bytes,
        asset_index_path=asset_index_path,
        version_json_path=version_dir / f"{version_id}.json",
        version_json_bytes=raw_version_json,
    )
    plan.total_bytes = sum(task.size or 0 for task in plan.tasks)
    return plan


def extract_natives(plan: InstallPlan) -> None:
    for extraction in plan.extractions:
        jar = extraction.jar_path
        if not jar.is_file():
            raise InstallError(f"缺少 natives 文件: {jar}")
        root = extraction.dest_dir.resolve()
        root.mkdir(parents=True, exist_ok=True)
        try:
            with zipfile.ZipFile(jar) as archive:
                for info in archive.infolist():
                    if info.is_dir():
                        continue
                    name = info.filename.replace("\\", "/")
                    if any(name == prefix.rstrip("/") or name.startswith(prefix) for prefix in extraction.excludes):
                        continue
                    target = (root / name).resolve()
                    if not target.is_relative_to(root):
                        raise InstallError(f"natives 压缩包包含非法路径: {name}")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info) as source, open(target, "wb") as destination:
                        shutil.copyfileobj(source, destination)
        except zipfile.BadZipFile as exc:
            raise InstallError(f"natives 压缩包损坏: {jar}: {exc}") from exc


def finalize_plan(plan: InstallPlan) -> None:
    """在文件下载成功后写入版本 JSON、资产索引并解压 natives。"""
    if plan.version_json_path is not None and plan.version_json_bytes is not None:
        atomic_write_bytes(plan.version_json_path, plan.version_json_bytes)
    if plan.asset_index_path is not None and plan.asset_index_bytes is not None:
        atomic_write_bytes(plan.asset_index_path, plan.asset_index_bytes)
    if plan.extractions:
        extract_natives(plan)


def install_plan(
    plan: InstallPlan,
    manager: DownloadManager,
    *,
    progress=None,
    cancel_event=None,
) -> None:
    manager.download(plan.tasks, progress=progress, cancel_event=cancel_event)
    finalize_plan(plan)


def missing_tasks(plan: InstallPlan) -> list[DownloadTask]:
    return [task for task in plan.tasks if not task_is_satisfied(task)]
