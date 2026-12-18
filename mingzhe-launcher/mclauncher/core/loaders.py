"""Fabric / Quilt 等基于 profile JSON 的 mod 加载器安装。

Forge / NeoForge 的安装器协议不同，稍后在本模块扩展。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import quote

from .config import Config
from .download import DownloadManager, DownloadTask
from .installer import (
    InstallPlan,
    NativeExtractionTask,
    _TaskCollector,
    _artifact_url,
    _library_base_url,
    _int_or_none,
    extract_natives,
)
from .java import JavaInfo, resolve_java_for_version
from .mirror import FetchError, Mirror
from .operations import ensure_vanilla_installed
from .paths import AppPaths
from .rules import current_arch, current_os_name, rules_allow
from .util import atomic_write_bytes, sha1_file
from .version import VersionService, maven_path


class LoaderError(RuntimeError):
    pass


@dataclass(frozen=True)
class LoaderVersion:
    kind: str
    mc_version: str
    version: str
    stable: bool
    official_installer_url: str | None = None
    installer_sha1: str | None = None


@dataclass
class LoaderInstallResult:
    kind: str
    mc_version: str
    loader_version: str
    version_id: str
    version_dir: Path
    library_count: int
    skipped_libraries: int


def _version_key(version: str) -> tuple[int, ...]:
    parts = [int(piece) for piece in re.findall(r"\d+", version)]
    return tuple(parts) if parts else (0,)


def _meta_urls(mirror: Mirror, mirror_path: str, official_url: str) -> list[str]:
    if mirror.source == "official":
        return [official_url]
    result = [mirror.base + mirror_path]
    if mirror.fallback_official:
        result.append(official_url)
    return result


def _fetch_json(mirror: Mirror, mirror_path: str, official_url: str, label: str) -> Any:
    try:
        payload, _ = mirror.fetch_json(
            urls=_meta_urls(mirror, mirror_path, official_url),
            timeout=30.0,
            label=label,
        )
    except FetchError as exc:
        raise LoaderError(str(exc)) from exc
    return payload


def _parse_loader_versions(payload: Any, kind: str, mc_version: str) -> list[LoaderVersion]:
    if not isinstance(payload, list):
        raise LoaderError(f"加载器版本列表格式不正确: {kind}")
    result: list[LoaderVersion] = []
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        loader = item.get("loader")
        if not isinstance(loader, Mapping):
            continue
        version = loader.get("version")
        if not isinstance(version, str) or not version:
            continue
        stable = loader.get("stable", item.get("stable", True))
        result.append(
            LoaderVersion(
                kind=kind,
                mc_version=mc_version,
                version=version,
                stable=bool(stable),
            )
        )
    return result


def _fetch_bmclapi_json(mirror: Mirror, path: str, label: str) -> Any:
    try:
        payload, _ = mirror.fetch_json(
            urls=[mirror.base + path],
            timeout=30.0,
            label=label,
        )
    except FetchError as exc:
        raise LoaderError(str(exc)) from exc
    return payload


def _list_forge_versions(mc_version: str, mirror: Mirror) -> list[LoaderVersion]:
    payload = _fetch_bmclapi_json(
        mirror,
        f"/forge/minecraft/{quote(mc_version, safe='')}",
        "Forge 版本列表",
    )
    if not isinstance(payload, list):
        raise LoaderError("Forge 版本列表格式不正确")
    result: list[LoaderVersion] = []
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        version = item.get("version")
        if not isinstance(version, str) or not version:
            continue
        mc = item.get("mcversion")
        if isinstance(mc, str) and mc and mc != mc_version:
            continue
        coordinate = f"{mc_version}-{version}"
        installer_sha1 = None
        files = item.get("files")
        if isinstance(files, list):
            for file_info in files:
                if not isinstance(file_info, Mapping):
                    continue
                if file_info.get("category") == "installer" and file_info.get("format") == "jar":
                    value = file_info.get("hash")
                    if isinstance(value, str) and len(value) == 40:
                        installer_sha1 = value
                    break
        result.append(
            LoaderVersion(
                kind="forge",
                mc_version=mc_version,
                version=version,
                stable="beta" not in version.lower() and "alpha" not in version.lower(),
                official_installer_url=(
                    f"https://maven.minecraftforge.net/net/minecraftforge/forge/{coordinate}/"
                    f"forge-{coordinate}-installer.jar"
                ),
                installer_sha1=installer_sha1,
            )
        )
    return result


def _list_neoforge_versions(mc_version: str, mirror: Mirror) -> list[LoaderVersion]:
    payload = _fetch_bmclapi_json(
        mirror,
        f"/neoforge/list/{quote(mc_version, safe='')}",
        "NeoForge 版本列表",
    )
    if not isinstance(payload, list):
        raise LoaderError("NeoForge 版本列表格式不正确")
    result: list[LoaderVersion] = []
    for item in payload:
        if not isinstance(item, Mapping):
            continue
        version = item.get("version")
        installer_path = item.get("installerPath")
        if not isinstance(version, str) or not version:
            continue
        if not isinstance(installer_path, str) or not installer_path.startswith("/maven/"):
            continue
        official_url = "https://maven.neoforged.net/releases/" + installer_path[len("/maven/") :]
        result.append(
            LoaderVersion(
                kind="neoforge",
                mc_version=mc_version,
                version=version,
                stable="beta" not in version.lower() and "alpha" not in version.lower(),
                official_installer_url=official_url,
            )
        )
    return result


def list_loader_versions(kind: str, mc_version: str, mirror: Mirror) -> list[LoaderVersion]:
    """列出兼容指定 Minecraft 版本的加载器版本。"""
    kind = kind.lower()
    mc_quoted = quote(mc_version, safe="")
    if kind == "fabric":
        official = f"https://meta.fabricmc.net/v2/versions/loader/{mc_quoted}"
        mirror_path = f"/fabric-meta/v2/versions/loader/{mc_quoted}"
        payload = _fetch_json(mirror, mirror_path, official, f"{kind} 加载器版本列表")
        result = _parse_loader_versions(payload, kind, mc_version)
    elif kind == "quilt":
        official = f"https://meta.quiltmc.org/v3/versions/loader/{mc_quoted}"
        mirror_path = f"/quilt-meta/v3/versions/loader/{mc_quoted}"
        payload = _fetch_json(mirror, mirror_path, official, f"{kind} 加载器版本列表")
        result = _parse_loader_versions(payload, kind, mc_version)
    elif kind == "forge":
        result = _list_forge_versions(mc_version, mirror)
    elif kind == "neoforge":
        result = _list_neoforge_versions(mc_version, mirror)
    else:
        raise LoaderError(f"暂不支持列出该加载器版本: {kind}")
    return sorted(result, key=lambda item: _version_key(item.version), reverse=True)


def select_loader_version(
    versions: Sequence[LoaderVersion],
    requested: str | None = None,
) -> LoaderVersion:
    if not versions:
        raise LoaderError("没有可用的加载器版本")
    if requested:
        for item in versions:
            if item.version == requested:
                return item
        raise LoaderError(f"加载器版本不存在: {requested}")
    stable = [item for item in versions if item.stable]
    pool = stable or list(versions)
    return max(pool, key=lambda item: _version_key(item.version))


def _fetch_profile(kind: str, mc_version: str, loader_version: str, mirror: Mirror) -> tuple[bytes, dict[str, Any]]:
    mc_quoted = quote(mc_version, safe="")
    loader_quoted = quote(loader_version, safe="")
    if kind == "fabric":
        official = f"https://meta.fabricmc.net/v2/versions/loader/{mc_quoted}/{loader_quoted}/profile/json"
        mirror_path = f"/fabric-meta/v2/versions/loader/{mc_quoted}/{loader_quoted}/profile/json"
    elif kind == "quilt":
        official = f"https://meta.quiltmc.org/v3/versions/loader/{mc_quoted}/{loader_quoted}/profile/json"
        mirror_path = f"/quilt-meta/v3/versions/loader/{mc_quoted}/{loader_quoted}/profile/json"
    else:
        raise LoaderError(f"暂不支持该加载器: {kind}")
    try:
        fetched = mirror.fetch_bytes(
            urls=_meta_urls(mirror, mirror_path, official),
            timeout=30.0,
            label=f"{kind} profile {mc_version}/{loader_version}",
        )
        data = json.loads(fetched.data.decode("utf-8-sig"))
    except FetchError as exc:
        raise LoaderError(str(exc)) from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LoaderError(f"加载器 profile JSON 解析失败: {exc}") from exc
    if not isinstance(data, dict):
        raise LoaderError("加载器 profile JSON 格式不正确")
    return fetched.data, data


def _quick_plan_profile_libraries(
    libraries: Any,
    game_dir: Path,
    version_id: str,
    mirror: Mirror,
) -> tuple[list[DownloadTask], list[NativeExtractionTask]]:
    """为 profile 中的 libraries 生成普通依赖下载任务。"""
    collector = _TaskCollector()
    extractions: list[NativeExtractionTask] = []
    if libraries is None:
        return [], []
    if not isinstance(libraries, Sequence):
        raise LoaderError("加载器 profile 的 libraries 不是数组")
    os_name = current_os_name()
    os_arch = current_arch()
    libraries_dir = game_dir / "libraries"
    for library in libraries:
        if not isinstance(library, Mapping):
            continue
        if not rules_allow(library.get("rules"), os_name=os_name, os_arch=os_arch):
            continue
        name = str(library.get("name") or "")
        downloads = library.get("downloads")
        if not isinstance(downloads, Mapping):
            downloads = {}
        artifact = downloads.get("artifact")
        classifiers = downloads.get("classifiers")
        has_native_defs = isinstance(library.get("natives"), Mapping) or (
            isinstance(classifiers, Mapping) and bool(classifiers)
        )
        if isinstance(artifact, Mapping):
            relative = artifact.get("path")
            if not isinstance(relative, str) or not relative:
                if name:
                    try:
                        relative = maven_path(name)
                    except Exception:
                        relative = None
            if relative:
                url = artifact.get("url")
                if not isinstance(url, str) or not url:
                    url = _artifact_url(_library_base_url(library.get("url")), relative) if name else None
                if url:
                    collector.add(
                        DownloadTask(
                            dest=libraries_dir / relative,
                            urls=tuple(mirror.urls(str(url))),
                            sha1=artifact.get("sha1") or library.get("sha1"),
                            size=_int_or_none(artifact.get("size")) if artifact.get("size") is not None else _int_or_none(library.get("size")),
                            label=f"libraries/{relative}",
                        )
                    )
        elif name and not has_native_defs:
            try:
                relative = maven_path(name)
            except Exception:
                relative = None
            if relative:
                base = _library_base_url(library.get("url"))
                collector.add(
                    DownloadTask(
                        dest=libraries_dir / relative,
                        urls=tuple(mirror.urls(_artifact_url(base, relative))),
                        sha1=library.get("sha1"),
                        size=_int_or_none(library.get("size")),
                        label=f"libraries/{relative}",
                    )
                )
        natives = library.get("natives")
        if isinstance(natives, Mapping):
            template = natives.get(os_name)
            if isinstance(template, str) and template:
                bits = "32" if os_arch == "x86" else "64"
                classifier = template.replace("${arch}", bits)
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
                        url = info.get("url")
                        if not isinstance(url, str) or not url:
                            url = _artifact_url(_library_base_url(library.get("url")), relative)
                        jar_path = libraries_dir / relative
                        collector.add(
                            DownloadTask(
                                dest=jar_path,
                                urls=tuple(mirror.urls(str(url))),
                                sha1=info.get("sha1") or library.get("sha1"),
                                size=_int_or_none(info.get("size")) if info.get("size") is not None else _int_or_none(library.get("size")),
                                label=f"libraries/{relative}",
                            )
                        )
                        extract = library.get("extract")
                        excludes_raw = extract.get("exclude") if isinstance(extract, Mapping) else None
                        excludes = (
                            tuple(str(item) for item in excludes_raw)
                            if isinstance(excludes_raw, Sequence) and not isinstance(excludes_raw, str)
                            else ()
                        )
                        extractions.append(
                            NativeExtractionTask(
                                jar_path=jar_path,
                                dest_dir=game_dir / "versions" / version_id / "natives",
                                excludes=excludes,
                                label=name,
                            )
                        )
    # 部分 profile 没有随条目给出 SHA1；这里不阻止下载，后续可补 .sha1 校验。
    return collector.tasks, extractions


def _safe_version_id(raw: Any, fallback: str) -> str:
    if isinstance(raw, str) and raw and not any(ch in raw for ch in ("/", "\\", ":", "..")):
        return raw
    return fallback


def _emit(log: Callable[[str], None] | None, message: str) -> None:
    if log is None:
        return
    try:
        log(message)
    except Exception:
        pass


def _install_profile_loader(
    kind: str,
    mc_version: str,
    loader_version: str,
    *,
    paths: AppPaths,
    service: VersionService,
    mirror: Mirror,
    game_dir: Path,
    config: Config,
    manager: DownloadManager,
    progress=None,
    cancel_event=None,
    log: Callable[[str], None] | None = None,
) -> LoaderInstallResult:
    # 先确保原版已安装；同一份 Manager/进度回调会用于需要补下的原版文件。
    _emit(log, f"正在确保原版 {mc_version} 已安装……")
    ensure_vanilla_installed(
        mc_version,
        service=service,
        mirror=mirror,
        game_dir=game_dir,
        manager=manager,
        progress=progress,
        cancel_event=cancel_event,
    )
    _emit(log, f"正在获取 {kind} {loader_version} 的 profile……")
    profile_bytes, profile = _fetch_profile(kind, mc_version, loader_version, mirror)
    if profile.get("inheritsFrom") != mc_version:
        raise LoaderError("加载器 profile 的 inheritsFrom 与目标 Minecraft 版本不一致")
    fallback_id = f"{kind}-loader-{loader_version}-{mc_version}"
    version_id = _safe_version_id(profile.get("id"), fallback_id)
    profile["id"] = version_id
    # 确保保存的 JSON 里 id 与文件夹一致。
    profile_bytes = json.dumps(profile, ensure_ascii=False, indent=2).encode("utf-8")
    tasks, extractions = _quick_plan_profile_libraries(profile.get("libraries") or [], game_dir, version_id, mirror)
    _emit(log, f"正在下载 {kind} 的 {len(tasks)} 个依赖库……")
    summary = manager.download(tasks, progress=progress, cancel_event=cancel_event)
    if extractions:
        extract_natives(
            InstallPlan(
                version_id=version_id,
                version_data=profile,
                game_dir=game_dir,
                tasks=[],
                extractions=extractions,
            )
        )
    version_dir = game_dir / "versions" / version_id
    atomic_write_bytes(version_dir / f"{version_id}.json", profile_bytes)
    return LoaderInstallResult(
        kind=kind,
        mc_version=mc_version,
        loader_version=loader_version,
        version_id=version_id,
        version_dir=version_dir,
        library_count=summary.completed_files + summary.skipped_files,
        skipped_libraries=summary.skipped_files,
    )


def install_fabric(
    mc_version: str,
    loader_version: str | None = None,
    *,
    paths: AppPaths,
    service: VersionService,
    mirror: Mirror,
    game_dir: Path,
    config: Config,
    manager: DownloadManager,
    progress=None,
    cancel_event=None,
    log: Callable[[str], None] | None = None,
) -> LoaderInstallResult:
    versions = list_loader_versions("fabric", mc_version, mirror)
    selected = select_loader_version(versions, loader_version)
    return _install_profile_loader(
        "fabric",
        mc_version,
        selected.version,
        paths=paths,
        service=service,
        mirror=mirror,
        game_dir=game_dir,
        config=config,
        manager=manager,
        progress=progress,
        cancel_event=cancel_event,
        log=log,
    )


def install_quilt(
    mc_version: str,
    loader_version: str | None = None,
    *,
    paths: AppPaths,
    service: VersionService,
    mirror: Mirror,
    game_dir: Path,
    config: Config,
    manager: DownloadManager,
    progress=None,
    cancel_event=None,
    log: Callable[[str], None] | None = None,
) -> LoaderInstallResult:
    versions = list_loader_versions("quilt", mc_version, mirror)
    selected = select_loader_version(versions, loader_version)
    return _install_profile_loader(
        "quilt",
        mc_version,
        selected.version,
        paths=paths,
        service=service,
        mirror=mirror,
        game_dir=game_dir,
        config=config,
        manager=manager,
        progress=progress,
        cancel_event=cancel_event,
        log=log,
    )


def _safe_path_component(value: str) -> str:
    return re.sub(r"[^0-9A-Za-z._+-]+", "_", value) or "_"


def _fetch_sha1_sidecar(mirror: Mirror, official_url: str, label: str) -> str | None:
    try:
        fetched = mirror.fetch_bytes(
            urls=mirror.urls(official_url + ".sha1"),
            timeout=20.0,
            attempts_per_url=1,
            label=label,
        )
    except FetchError:
        return None
    match = re.search(rb"[0-9a-fA-F]{40}", fetched.data)
    return match.group(0).decode("ascii").lower() if match else None


def _download_loader_installer(
    version: LoaderVersion,
    *,
    paths: AppPaths,
    mirror: Mirror,
    manager: DownloadManager,
    progress=None,
    log: Callable[[str], None] | None = None,
) -> Path:
    if not version.official_installer_url:
        raise LoaderError(f"{version.kind} {version.version} 没有可用的安装器地址")
    official_url = version.official_installer_url
    filename = _safe_path_component(official_url.rsplit("/", 1)[-1])
    dest = paths.cache_dir / "installers" / version.kind / filename
    sha1 = version.installer_sha1
    if not sha1:
        sha1 = _fetch_sha1_sidecar(mirror, official_url, f"{version.kind} 安装器 SHA1")
        if sha1 is None:
            _emit(log, f"警告: 无法获取 {version.kind} 安装器 SHA1，仍将下载。")
    _emit(log, f"正在下载 {version.kind} 安装器 {version.version}……")
    manager.download(
        [
            DownloadTask(
                dest=dest,
                urls=tuple(mirror.urls(official_url)),
                sha1=sha1,
                label=f"{version.kind} installer {version.version}",
            )
        ],
        progress=progress,
    )
    if not dest.is_file():
        raise LoaderError(f"加载器安装器下载失败: {dest}")
    return dest


def _read_zip_json(archive: zipfile.ZipFile, entry: str) -> tuple[Any, bytes]:
    name = entry.lstrip("/")
    try:
        raw = archive.read(name)
    except KeyError as exc:
        raise LoaderError(f"安装器中缺少文件: {entry}") from exc
    try:
        return json.loads(raw.decode("utf-8-sig")), raw
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LoaderError(f"安装器文件解析失败: {entry}: {exc}") from exc


def _read_jar_main_class(jar_path: Path) -> str | None:
    try:
        with zipfile.ZipFile(jar_path) as archive:
            text = archive.read("META-INF/MANIFEST.MF").decode("utf-8", errors="replace")
    except (OSError, KeyError, zipfile.BadZipFile):
        return None
    lines: list[str] = []
    for line in text.splitlines():
        if line.startswith(" ") and lines:
            lines[-1] += line[1:]
        else:
            lines.append(line)
    for line in lines:
        if line.startswith("Main-Class:"):
            return line.split(":", 1)[1].strip() or None
    return None


def _extract_installer_entry(archive: zipfile.ZipFile, work_dir: Path, entry_name: str) -> str:
    relative = entry_name.lstrip("/").replace("\\", "/")
    parts = [part for part in relative.split("/") if part]
    if not parts or any(part in (".", "..") for part in parts):
        raise LoaderError(f"安装器数据路径不安全: {entry_name!r}")
    try:
        data = archive.read(relative)
    except KeyError as exc:
        raise LoaderError(f"安装器内缺少数据文件: {entry_name}") from exc
    root = work_dir.resolve()
    target = root.joinpath(*parts).resolve()
    if not target.is_relative_to(root):
        raise LoaderError(f"安装器数据路径越界: {entry_name!r}")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return str(target)


_DATA_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z0-9_.-]+)\}")
_LIBRARY_REF_RE = re.compile(r"\[([^\[\]]+)\]")


def _expand_placeholders(text: str, variables: Mapping[str, str]) -> tuple[str, set[str]]:
    missing: set[str] = set()

    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in variables:
            return variables[key]
        missing.add(key)
        return match.group(0)

    return _DATA_PLACEHOLDER_RE.sub(replace, text), missing


def _library_ref_path(inner: str, game_dir: Path) -> str:
    return str(game_dir / "libraries" / maven_path(inner.strip()))


def _resolve_installer_value(
    text: str,
    variables: Mapping[str, str],
    game_dir: Path,
    archive: zipfile.ZipFile,
    work_dir: Path,
) -> str:
    if text.startswith("[") and text.endswith("]"):
        try:
            return _library_ref_path(text[1:-1], game_dir)
        except Exception as exc:
            raise LoaderError(f"无法解析安装器库引用: {text}") from exc
    if text.startswith("/"):
        return _extract_installer_entry(archive, work_dir, text)
    return text


def _resolve_installer_data(
    raw_data: Any,
    base_variables: Mapping[str, str],
    *,
    game_dir: Path,
    archive: zipfile.ZipFile,
    work_dir: Path,
) -> dict[str, str]:
    if raw_data is None:
        return dict(base_variables)
    if not isinstance(raw_data, Mapping):
        raise LoaderError("安装器的 data 字段格式不正确")
    variables = dict(base_variables)
    pending: dict[str, str] = {}
    for key, spec in raw_data.items():
        if not isinstance(key, str):
            continue
        value: Any
        if isinstance(spec, Mapping):
            value = spec.get("client")
        else:
            value = spec
        if not isinstance(value, str):
            continue
        text = value.strip()
        if len(text) >= 2 and text[0] == "'" and text[-1] == "'":
            variables[key] = text[1:-1]
        else:
            pending[key] = text
    for _ in range(30):
        if not pending:
            break
        progressed = False
        for key, raw in list(pending.items()):
            expanded, missing = _expand_placeholders(raw, variables)
            if missing:
                continue
            resolved = _resolve_installer_value(expanded, variables, game_dir, archive, work_dir)
            variables[key] = resolved
            del pending[key]
            progressed = True
        if not progressed:
            break
    if pending:
        raise LoaderError("无法解析安装器数据占位符: " + ", ".join(sorted(pending)))
    for value in variables.values():
        try:
            path = Path(value)
        except (TypeError, ValueError):
            continue
        if path.is_absolute():
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
    return variables


def _expand_processor_arg(value: str, variables: Mapping[str, str], game_dir: Path) -> str:
    text, missing = _expand_placeholders(str(value), variables)
    if missing:
        raise LoaderError("处理器参数缺少占位符: " + ", ".join("{" + key + "}" for key in sorted(missing)))

    def replace_library(match: re.Match[str]) -> str:
        try:
            return _library_ref_path(match.group(1), game_dir)
        except Exception:
            return match.group(0)

    return _LIBRARY_REF_RE.sub(replace_library, text)


def _normalize_expected_sha(value: str) -> str | None:
    text = str(value).strip().strip("'\"")
    if re.fullmatch(r"[0-9a-fA-F]{40}", text):
        return text.lower()
    return None


def _run_client_processors(
    install_profile: Mapping[str, Any],
    variables: Mapping[str, str],
    *,
    game_dir: Path,
    paths: AppPaths,
    java: JavaInfo,
    log: Callable[[str], None] | None = None,
) -> None:
    raw_processors = install_profile.get("processors") or []
    if not isinstance(raw_processors, Sequence) or isinstance(raw_processors, str):
        raise LoaderError("安装器的 processors 字段格式不正确")
    selected: list[Mapping[str, Any]] = []
    for processor in raw_processors:
        if not isinstance(processor, Mapping):
            continue
        sides = processor.get("sides")
        if sides is None:
            selected.append(processor)
        elif isinstance(sides, str):
            if sides == "client":
                selected.append(processor)
        elif isinstance(sides, Sequence) and "client" in sides:
            selected.append(processor)

    paths.tmp_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["TEMP"] = str(paths.tmp_dir)
    env["TMP"] = str(paths.tmp_dir)
    env["JAVA_HOME"] = str(java.home)
    env["PATH"] = str(java.executable.parent) + os.pathsep + env.get("PATH", "")
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

    total = len(selected)
    for index, processor in enumerate(selected, 1):
        jar_coordinate = processor.get("jar")
        if not isinstance(jar_coordinate, str) or not jar_coordinate:
            raise LoaderError("处理器缺少 jar 坐标")
        try:
            jar_path = game_dir / "libraries" / maven_path(jar_coordinate)
        except Exception as exc:
            raise LoaderError(f"处理器 jar 坐标无效: {jar_coordinate}") from exc
        if not jar_path.is_file():
            raise LoaderError(f"缺少处理器 JAR: {jar_coordinate} ({jar_path})")
        main_class = _read_jar_main_class(jar_path)
        if not main_class:
            raise LoaderError(f"处理器 JAR 没有 Main-Class: {jar_path}")

        raw_classpath = processor.get("classpath") or []
        if not isinstance(raw_classpath, Sequence) or isinstance(raw_classpath, str):
            raise LoaderError("处理器的 classpath 字段格式不正确")
        classpath: list[Path] = []
        seen: set[str] = set()
        for coordinate in [jar_coordinate] + [str(item) for item in raw_classpath]:
            try:
                path = game_dir / "libraries" / maven_path(coordinate)
            except Exception as exc:
                raise LoaderError(f"处理器 classpath 坐标无效: {coordinate}") from exc
            if not path.is_file():
                raise LoaderError(f"缺少处理器依赖: {coordinate} ({path})")
            key = os.path.normcase(str(path))
            if key not in seen:
                seen.add(key)
                classpath.append(path)

        raw_args = processor.get("args") or []
        if not isinstance(raw_args, Sequence) or isinstance(raw_args, str):
            raise LoaderError("处理器的 args 字段格式不正确")
        args = [_expand_processor_arg(str(item), variables, game_dir) for item in raw_args]
        _emit(log, f"执行处理器 {index}/{total}: {main_class}")
        command = [str(java.executable), "-cp", os.pathsep.join(str(item) for item in classpath), main_class] + args
        try:
            completed = subprocess.run(
                command,
                cwd=str(game_dir),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=1800,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
            )
        except subprocess.TimeoutExpired as exc:
            raise LoaderError(f"处理器超时: {main_class}") from exc
        except OSError as exc:
            raise LoaderError(f"无法运行处理器 {main_class}: {exc}") from exc
        if completed.returncode != 0:
            output = (completed.stdout or "")[-2500:]
            raise LoaderError(f"处理器失败（{index}/{total}，{main_class}），退出码 {completed.returncode}:\n{output}")

        outputs = processor.get("outputs")
        if isinstance(outputs, Mapping):
            for output_expr, expected_expr in outputs.items():
                output_path = Path(_expand_processor_arg(str(output_expr), variables, game_dir))
                expected_text = _expand_processor_arg(str(expected_expr), variables, game_dir)
                expected_sha1 = _normalize_expected_sha(expected_text)
                if not output_path.is_file():
                    raise LoaderError(f"处理器没有生成预期输出: {output_path}")
                if expected_sha1 and sha1_file(output_path) != expected_sha1:
                    raise LoaderError(f"处理器输出 SHA1 校验失败: {output_path}")


def _validate_client_outputs(variables: Mapping[str, str]) -> None:
    # 只校验客户端安装实际生成的文件；MC_UNPACKED 等仅服务端生成的条目不能要求存在。
    for key in ("PATCHED", "MC_OFF", "MOJMAPS", "MC_SLIM", "MC_EXTRA"):
        base_value = variables.get(key)
        if not isinstance(base_value, str):
            continue
        path = Path(base_value)
        expected = _normalize_expected_sha(variables.get(key + "_SHA", ""))
        if not path.is_file():
            raise LoaderError(f"客户端处理器输出缺失（{key}）: {path}")
        if expected is not None and sha1_file(path) != expected:
            raise LoaderError(f"客户端处理器输出 SHA1 校验失败（{key}）: {path}")


def _install_forge_like(
    kind: str,
    mc_version: str,
    loader_version: str | None,
    *,
    paths: AppPaths,
    service: VersionService,
    mirror: Mirror,
    game_dir: Path,
    config: Config,
    manager: DownloadManager,
    progress=None,
    cancel_event=None,
    log: Callable[[str], None] | None = None,
) -> LoaderInstallResult:
    versions = list_loader_versions(kind, mc_version, mirror)
    selected = select_loader_version(versions, loader_version)
    _emit(log, f"已选择 {kind} {selected.version}")
    _emit(log, f"正在确保原版 {mc_version} 已安装……")
    base_data = ensure_vanilla_installed(
        mc_version,
        service=service,
        mirror=mirror,
        game_dir=game_dir,
        manager=manager,
        progress=progress,
        cancel_event=cancel_event,
    )
    base_jar = game_dir / "versions" / mc_version / f"{mc_version}.jar"
    if not base_jar.is_file():
        raise LoaderError(f"缺少原版客户端 JAR: {base_jar}")
    installer_path = _download_loader_installer(
        selected,
        paths=paths,
        mirror=mirror,
        manager=manager,
        progress=progress,
        log=log,
    )

    with zipfile.ZipFile(installer_path) as archive:
        install_profile, _ = _read_zip_json(archive, "install_profile.json")
        if not isinstance(install_profile, Mapping):
            raise LoaderError("加载器 install_profile.json 格式不正确")
        profile_mc = install_profile.get("minecraft")
        if isinstance(profile_mc, str) and profile_mc and profile_mc != mc_version:
            raise LoaderError(f"安装器面向的 Minecraft 版本不一致: {profile_mc} != {mc_version}")
        version_json_entry = install_profile.get("json") or "/version.json"
        if not isinstance(version_json_entry, str):
            raise LoaderError("安装器的 version JSON 路径无效")
        version_json, version_json_raw = _read_zip_json(archive, version_json_entry)
        if not isinstance(version_json, Mapping):
            raise LoaderError("安装器的 version JSON 格式不正确")
        if isinstance(version_json.get("inheritsFrom"), str) and version_json.get("inheritsFrom") != mc_version:
            raise LoaderError("安装器 version JSON 的 inheritsFrom 与目标版本不一致")
        fallback_id = str(install_profile.get("version") or f"{kind}-{selected.version}-{mc_version}")
        version_id = _safe_version_id(version_json.get("id"), fallback_id)
        if version_id != version_json.get("id"):
            modified = dict(version_json)
            modified["id"] = version_id
            version_json_raw = json.dumps(modified, ensure_ascii=False, indent=2).encode("utf-8")
        libraries: list[Any] = []
        for key in ("libraries",):
            for source in (install_profile, version_json):
                value = source.get(key)
                if isinstance(value, Sequence) and not isinstance(value, str):
                    libraries.extend(value)

        # 先解析安装器数据，找出由处理器生成的文件路径，避免把“待生成”的库
        # （如 Forge 的 patched client jar）误当成可下载文件去请求 404。
        work_dir = paths.tmp_dir / "loader-work" / (
            f"{kind}-{_safe_path_component(mc_version)}-{_safe_path_component(selected.version)}-{uuid.uuid4().hex[:8]}"
        )
        work_dir.mkdir(parents=True, exist_ok=True)
        base_variables = {
            "SIDE": "client",
            "MINECRAFT_JAR": str(base_jar),
            "INSTALLER": str(installer_path),
            "ROOT": str(game_dir),
            "LIBRARY_DIR": str(game_dir / "libraries"),
            "MINECRAFT_VERSION": mc_version,
        }
        with zipfile.ZipFile(installer_path) as archive:
            variables = _resolve_installer_data(
                install_profile.get("data"),
                base_variables,
                game_dir=game_dir,
                archive=archive,
                work_dir=work_dir,
            )
        libraries_root = (game_dir / "libraries").resolve()
        generated_paths: set[str] = set()
        for value in variables.values():
            try:
                resolved = Path(value).resolve()
                if resolved.is_relative_to(libraries_root):
                    generated_paths.add(os.path.normcase(str(resolved)))
            except (OSError, ValueError):
                continue
        for processor in install_profile.get("processors") or []:
            if not isinstance(processor, Mapping):
                continue
            outputs = processor.get("outputs")
            if not isinstance(outputs, Mapping):
                continue
            for output_expr in outputs:
                try:
                    output_path = Path(_expand_processor_arg(str(output_expr), variables, game_dir)).resolve()
                    generated_paths.add(os.path.normcase(str(output_path)))
                except (LoaderError, OSError, ValueError):
                    continue

        tasks, extractions = _quick_plan_profile_libraries(libraries, game_dir, version_id, mirror)
        if generated_paths:
            tasks = [task for task in tasks if os.path.normcase(str(task.dest.resolve())) not in generated_paths]
        _emit(log, f"正在下载 {kind} 安装库与运行时库（{len(tasks)} 个文件）……")
        summary = manager.download(tasks, progress=progress, cancel_event=cancel_event)
        if extractions:
            extract_natives(
                InstallPlan(
                    version_id=version_id,
                    version_data=dict(version_json),
                    game_dir=game_dir,
                    tasks=[],
                    extractions=extractions,
                )
            )

    _emit(log, "正在准备 Java 运行环境……")
    java = resolve_java_for_version(
        base_data,
        paths,
        config,
        mirror,
        allow_download=True,
        workers=manager.workers,
        progress=progress,
        cancel_event=cancel_event,
    )
    _emit(log, f"处理器将使用 Java {java.major}（{java.version}）")

    _run_client_processors(
        install_profile,
        variables,
        game_dir=game_dir,
        paths=paths,
        java=java,
        log=log,
    )
    _emit(log, "正在校验处理器输出……")
    _validate_client_outputs(variables)

    shutil.rmtree(work_dir, ignore_errors=True)
    version_dir = game_dir / "versions" / version_id
    atomic_write_bytes(version_dir / f"{version_id}.json", version_json_raw)
    _emit(log, f"{kind} 安装完成: {version_id}")
    return LoaderInstallResult(
        kind=kind,
        mc_version=mc_version,
        loader_version=selected.version,
        version_id=version_id,
        version_dir=version_dir,
        library_count=summary.completed_files + summary.skipped_files,
        skipped_libraries=summary.skipped_files,
    )


def install_forge(
    mc_version: str,
    loader_version: str | None = None,
    *,
    paths: AppPaths,
    service: VersionService,
    mirror: Mirror,
    game_dir: Path,
    config: Config,
    manager: DownloadManager,
    progress=None,
    cancel_event=None,
    log: Callable[[str], None] | None = None,
) -> LoaderInstallResult:
    return _install_forge_like(
        "forge",
        mc_version,
        loader_version,
        paths=paths,
        service=service,
        mirror=mirror,
        game_dir=game_dir,
        config=config,
        manager=manager,
        progress=progress,
        cancel_event=cancel_event,
        log=log,
    )


def install_neoforge(
    mc_version: str,
    loader_version: str | None = None,
    *,
    paths: AppPaths,
    service: VersionService,
    mirror: Mirror,
    game_dir: Path,
    config: Config,
    manager: DownloadManager,
    progress=None,
    cancel_event=None,
    log: Callable[[str], None] | None = None,
) -> LoaderInstallResult:
    return _install_forge_like(
        "neoforge",
        mc_version,
        loader_version,
        paths=paths,
        service=service,
        mirror=mirror,
        game_dir=game_dir,
        config=config,
        manager=manager,
        progress=progress,
        cancel_event=cancel_event,
        log=log,
    )


def install_loader(
    kind: str,
    mc_version: str,
    loader_version: str | None = None,
    **kwargs: Any,
) -> LoaderInstallResult:
    kind = kind.lower()
    if kind == "fabric":
        return install_fabric(mc_version, loader_version, **kwargs)
    if kind == "quilt":
        return install_quilt(mc_version, loader_version, **kwargs)
    if kind == "forge":
        return install_forge(mc_version, loader_version, **kwargs)
    if kind == "neoforge":
        return install_neoforge(mc_version, loader_version, **kwargs)
    raise LoaderError(f"暂不支持自动安装该加载器: {kind}")
