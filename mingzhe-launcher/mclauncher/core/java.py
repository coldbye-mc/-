"""Java 检测与自动管理。

优先使用启动器自己安装在 runtime 目录里的运行时，其次使用本机已有的
JDK/JRE；如果当前版本要求的 Java 主版本找不到，就从 BMCLAPI 镜像下载
Mojang 官方运行时，并逐文件校验 SHA1。启动器不会修改系统全局 JAVA_HOME。
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from .config import Config
from .download import DownloadManager, DownloadTask
from .mirror import FetchError, Mirror
from .paths import AppPaths
from .rules import current_arch, current_os_name
from .util import atomic_write_text

JAVA_RUNTIME_INDEX_URL = (
    "https://launchermeta.mojang.com/v1/products/java-runtime/"
    "2ec0cc96c44e5a76b9c8b7c39df7210883d12871/all.json"
)
RUNTIME_MARKER = "mclauncher-runtime.json"
_JAVA_HOME_ENV = "JAVA_HOME"
_VERSION_RE = re.compile(r"version\s+\"([^\"]+)\"")
_RELEASE_LINE_RE = re.compile(r'^([A-Z0-9_]+)\s*=\s*(.*?)\s*$')


class JavaError(RuntimeError):
    pass


class JavaResolutionError(JavaError):
    pass


@dataclass(frozen=True)
class JavaInfo:
    home: Path
    executable: Path
    version: str
    major: int
    vendor: str
    arch: str
    source: str  # "managed" 或 "local"
    component: str | None = None

    @property
    def is_managed(self) -> bool:
        return self.source == "managed"


def java_major_from_version(version: str) -> int:
    text = str(version).strip()
    match = re.match(r"^(?:1\.)?(\d+)", text)
    if not match:
        raise ValueError(f"无法识别 Java 版本: {version}")
    return int(match.group(1))


def _version_sort_key(version: str) -> tuple[int, ...]:
    numbers = [int(part) for part in re.findall(r"\d+", version)]
    return tuple(numbers) if numbers else (0,)


def _strip_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _read_release_info(home: Path) -> dict[str, str]:
    release = home / "release"
    if not release.is_file():
        return {}
    try:
        text = release.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    result: dict[str, str] = {}
    for line in text.splitlines():
        match = _RELEASE_LINE_RE.match(line.strip())
        if match:
            result[match.group(1)] = _strip_quotes(match.group(2))
    return result


def _run_java_version(java_exe: Path) -> tuple[str, str] | None:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            [str(java_exe), "-version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creationflags,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    output = (completed.stderr or "") + "\n" + (completed.stdout or "")
    match = _VERSION_RE.search(output)
    if not match:
        return None
    version = match.group(1)
    vendor = ""
    for line in output.splitlines():
        line = line.strip()
        if "Runtime Environment" in line or "64-Bit Server VM" in line:
            vendor = line
            break
    return version, vendor


def probe_java_home(home: str | Path, source: str = "local", component: str | None = None) -> JavaInfo | None:
    home_path = Path(home).expanduser().resolve()
    exe_name = "java.exe" if os.name == "nt" else "java"
    executable = home_path / "bin" / exe_name
    if not executable.is_file():
        return None
    release = _read_release_info(home_path)
    version = release.get("JAVA_VERSION")
    vendor = release.get("IMPLEMENTOR") or release.get("IMPLEMENTOR_VERSION") or ""
    arch = release.get("OS_ARCH") or platform.machine()
    if not version:
        probed = _run_java_version(executable)
        if probed is None:
            return None
        version, vendor_line = probed
        vendor = vendor or vendor_line or "未知"
    try:
        major = java_major_from_version(version)
    except ValueError:
        return None
    return JavaInfo(
        home=home_path,
        executable=executable,
        version=version,
        major=major,
        vendor=vendor or "未知",
        arch=arch,
        source=source,
        component=component,
    )


def _home_from_user_path(value: str) -> Path | None:
    path = Path(value).expanduser()
    if path.is_dir():
        if (path / "bin" / ("java.exe" if os.name == "nt" else "java")).is_file():
            return path.resolve()
        return None
    if path.is_file() and path.name.lower() in ("java.exe", "javaw.exe", "java"):
        parent = path.resolve().parent
        if parent.name.lower() == "bin":
            return parent.parent
        return parent
    return None


def _fixed_drive_roots() -> list[Path]:
    if os.name == "nt":
        try:
            bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        except Exception:
            bitmask = 0
        roots: list[Path] = []
        for index in range(26):
            if not (bitmask & (1 << index)):
                continue
            letter = chr(ord("A") + index)
            drive = f"{letter}:\\"
            try:
                drive_type = ctypes.windll.kernel32.GetDriveTypeW(drive)
            except Exception:
                drive_type = 0
            if drive_type == 3:  # DRIVE_FIXED
                roots.append(Path(drive))
        return roots
    return [Path("/")]


def _managed_java_candidates(paths: AppPaths) -> list[tuple[Path, str, str]]:
    result: list[tuple[Path, str, str]] = []
    runtime_dir = paths.runtime_dir
    if not runtime_dir.is_dir():
        return result
    try:
        component_dirs = list(runtime_dir.iterdir())
    except OSError:
        return result
    for component_dir in component_dirs:
        if not component_dir.is_dir():
            continue
        try:
            version_dirs = list(component_dir.iterdir())
        except OSError:
            continue
        for version_dir in version_dirs:
            if not version_dir.is_dir():
                continue
            if not (version_dir / RUNTIME_MARKER).is_file():
                continue
            result.append((version_dir, "managed", component_dir.name))
    return result


def _local_java_candidates() -> list[Path]:
    found: list[Path] = []
    seen: set[str] = set()

    def add(candidate: Path | None) -> None:
        if candidate is None:
            return
        try:
            resolved = candidate.resolve()
        except OSError:
            return
        key = os.path.normcase(str(resolved))
        if key not in seen:
            seen.add(key)
            found.append(resolved)

    # JAVA_HOME
    java_home = os.environ.get(_JAVA_HOME_ENV)
    if java_home:
        home = _home_from_user_path(java_home)
        add(home)

    # PATH 中的 java；解析 Windows 的 javapath 符号链接。
    which_java = shutil.which("java") or shutil.which("java.exe")
    if which_java:
        path = Path(which_java)
        try:
            real = path.resolve()
        except OSError:
            real = path
        add(real.parent.parent)

    # 常见 JDK/JRE 安装位置。
    home_dir = Path.home()
    idea_jdks = home_dir / ".jdks"
    if idea_jdks.is_dir():
        try:
            for child in idea_jdks.iterdir():
                if child.is_dir():
                    add(child)
        except OSError:
            pass

    if os.name == "nt":
        program_roots: list[Path] = []
        for env_name in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
            value = os.environ.get(env_name)
            if value:
                program_roots.append(Path(value))
        vendor_names = (
            "Java",
            "AdoptOpenJDK",
            "Eclipse Adoptium",
            "Eclipse Foundation",
            "Microsoft",
            "Zulu",
            "BellSoft",
            "Amazon Corretto",
            "Semeru",
            "Red Hat",
            "JetBrains",
        )
        for root in program_roots:
            if not root.is_dir():
                continue
            for vendor in vendor_names:
                vendor_dir = root / vendor
                if not vendor_dir.is_dir():
                    continue
                try:
                    children = list(vendor_dir.iterdir())
                except OSError:
                    continue
                for child in children:
                    if child.is_dir():
                        add(child)
        drive_root_pattern = re.compile(r"(jdk|jre|java|openjdk|temurin|corretto|zulu|semeru)", re.IGNORECASE)
        for root in _fixed_drive_roots():
            try:
                children = list(root.iterdir())
            except OSError:
                continue
            for child in children:
                if child.is_dir() and drive_root_pattern.search(child.name):
                    add(child)
    else:
        for parent in (Path("/usr/lib/jvm"), Path("/Library/Java/JavaVirtualMachines")):
            if parent.is_dir():
                try:
                    for child in parent.iterdir():
                        if child.is_dir():
                            add(child)
                            mac_home = child / "Contents" / "Home"
                            if mac_home.is_dir():
                                add(mac_home)
                except OSError:
                    pass

    # 最后再过滤：只有真正含有 bin/java 的目录才算候选。
    result: list[Path] = []
    for home in found:
        exe = home / "bin" / ("java.exe" if os.name == "nt" else "java")
        if exe.is_file():
            result.append(home)
    return result


def detect_java_installations(paths: AppPaths, *, include_managed: bool = True) -> list[JavaInfo]:
    """列出启动器管理的运行时和本机检测到的 Java。"""
    infos: list[JavaInfo] = []
    seen: set[str] = set()

    def add_candidate(home: Path, source: str, component: str | None = None) -> None:
        try:
            resolved = home.resolve()
        except OSError:
            return
        key = os.path.normcase(str(resolved))
        if key in seen:
            return
        info = probe_java_home(resolved, source=source, component=component)
        if info is not None:
            seen.add(key)
            infos.append(info)

    if include_managed:
        for home, source, component in _managed_java_candidates(paths):
            add_candidate(home, source, component)
    for home in _local_java_candidates():
        add_candidate(home, "local")
    infos.sort(key=lambda item: (item.source != "managed", -item.major, item.home.name.lower()))
    return infos


def _runtime_platform_key() -> str:
    os_name = current_os_name()
    arch = current_arch()
    if os_name == "windows":
        key = {"x64": "windows-x64", "x86": "windows-x86", "arm64": "windows-arm64"}.get(arch)
    elif os_name == "osx":
        key = {"x64": "mac-os", "arm64": "mac-os-arm64"}.get(arch)
    else:
        key = {"x64": "linux", "x86": "linux-i386"}.get(arch)
    if not key:
        raise JavaError(f"没有适用于当前平台的官方 Java 运行时: {os_name}/{arch}")
    return key


def _runtime_major(version_name: str) -> int | None:
    match = re.match(r"^(?:1\.)?(\d+)", str(version_name).strip())
    return int(match.group(1)) if match else None


def _safe_path_segment(value: str, what: str) -> str:
    if not isinstance(value, str) or not value or value in (".", "..") or any(sep in value for sep in ("/", "\\", ":")):
        raise JavaError(f"不安全的{what}: {value!r}")
    return value


def _load_runtime_index(mirror: Mirror) -> tuple[dict[str, Any], str]:
    try:
        data, url = mirror.fetch_json(
            JAVA_RUNTIME_INDEX_URL,
            timeout=45.0,
            label="Java 运行时清单",
        )
    except FetchError as exc:
        raise JavaError(str(exc)) from exc
    if not isinstance(data, dict):
        raise JavaError("Java 运行时清单格式不正确")
    return data, url


def _component_entries(index: Mapping[str, Any], component: str) -> list[Mapping[str, Any]]:
    platform_key = _runtime_platform_key()
    platform_entries = index.get(platform_key)
    if not isinstance(platform_entries, Mapping):
        raise JavaError(f"Java 运行时清单缺少平台: {platform_key}")
    entries = platform_entries.get(component)
    if not isinstance(entries, Sequence) or not entries:
        raise JavaError(f"找不到 Java 运行时组件: {component} ({platform_key})")
    return [entry for entry in entries if isinstance(entry, Mapping)]


def _component_version_name(entry: Mapping[str, Any]) -> str:
    version = entry.get("version")
    if isinstance(version, Mapping):
        name = version.get("name")
        if isinstance(name, str) and name:
            return name
    return "unknown"


def find_runtime_component_for_major(index: Mapping[str, Any], major: int) -> str | None:
    platform_key = _runtime_platform_key()
    platform_entries = index.get(platform_key)
    if not isinstance(platform_entries, Mapping):
        return None
    best: tuple[tuple[int, ...], str] | None = None
    for component, entries in platform_entries.items():
        if component == "minecraft-java-exe":
            continue
        if not isinstance(entries, Sequence):
            continue
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            name = _component_version_name(entry)
            if _runtime_major(name) != major:
                continue
            key = _version_sort_key(name)
            if best is None or key > best[0]:
                best = (key, component)
    return best[1] if best else None


def runtime_component_for_major(mirror: Mirror, major: int) -> str:
    """按 Java 主版本在当前平台的运行时清单中选一个组件。"""
    index, _ = _load_runtime_index(mirror)
    component = find_runtime_component_for_major(index, major)
    if component is None:
        raise JavaError(f"官方 Java 运行时清单中找不到 Java {major}")
    return component


def _runtime_entry_version_major(index: Mapping[str, Any], component: str) -> int | None:
    try:
        entries = _component_entries(index, component)
    except JavaError:
        return None
    for entry in entries:
        major = _runtime_major(_component_version_name(entry))
        if major is not None:
            return major
    return None


def download_runtime(
    component: str,
    paths: AppPaths,
    mirror: Mirror,
    *,
    workers: int = 8,
    progress=None,
    cancel_event=None,
) -> JavaInfo:
    """下载并安装一个 Mojang 官方 Java 运行时组件。"""
    _safe_path_segment(component, "组件名")
    index, _ = _load_runtime_index(mirror)
    entries = _component_entries(index, component)
    entry = entries[0]
    version_name = _component_version_name(entry)
    _safe_path_segment(version_name, "运行时版本")
    manifest_info = entry.get("manifest")
    if not isinstance(manifest_info, Mapping) or not manifest_info.get("url"):
        raise JavaError(f"Java 运行时 {component} 缺少 manifest 信息")
    try:
        manifest_bytes = mirror.fetch_bytes(
            str(manifest_info["url"]),
            expected_sha1=manifest_info.get("sha1"),
            expected_size=manifest_info.get("size"),
            timeout=60.0,
            label=f"Java 运行时 manifest {component}",
        ).data
        manifest = json.loads(manifest_bytes.decode("utf-8-sig"))
    except (FetchError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise JavaError(f"无法获取 Java 运行时 manifest {component}: {exc}") from exc
    files = manifest.get("files") if isinstance(manifest, Mapping) else None
    if not isinstance(files, Mapping):
        raise JavaError("Java 运行时 manifest 缺少 files")

    root = (paths.runtime_dir / component / version_name).resolve()
    runtime_root = paths.runtime_dir.resolve()
    if not root.is_relative_to(runtime_root):
        raise JavaError("Java 运行时目标路径越界")
    root.mkdir(parents=True, exist_ok=True)

    tasks: list[DownloadTask] = []
    links: list[tuple[Path, str]] = []
    for relative, file_info in files.items():
        if not isinstance(file_info, Mapping):
            continue
        rel_text = str(relative).replace("\\", "/")
        parts = [part for part in rel_text.split("/") if part]
        if not parts or rel_text.startswith("/") or any(part in (".", "..") for part in parts):
            raise JavaError(f"Java 运行时包含不安全路径: {relative!r}")
        target = root.joinpath(*parts)
        if not target.resolve().is_relative_to(root):
            raise JavaError(f"Java 运行时路径越界: {relative!r}")
        file_type = file_info.get("type")
        if file_type == "directory":
            target.mkdir(parents=True, exist_ok=True)
            continue
        if file_type == "link":
            link_target = file_info.get("target")
            if isinstance(link_target, str):
                links.append((target, link_target))
            continue
        if file_type != "file":
            continue
        downloads = file_info.get("downloads")
        raw = downloads.get("raw") if isinstance(downloads, Mapping) else None
        if not isinstance(raw, Mapping) or not raw.get("url"):
            raise JavaError(f"Java 运行时文件缺少下载信息: {relative}")
        tasks.append(
            DownloadTask(
                dest=target,
                urls=tuple(mirror.urls(str(raw["url"]))),
                sha1=raw.get("sha1"),
                size=raw.get("size"),
                executable=bool(file_info.get("executable")),
                label=f"runtime/{component}/{relative}",
            )
        )

    DownloadManager(workers=workers).download(tasks, progress=progress, cancel_event=cancel_event)

    for dest, link_target in links:
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            if dest.exists() or dest.is_symlink():
                if dest.is_dir() and not dest.is_symlink():
                    shutil.rmtree(dest)
                else:
                    dest.unlink()
            os.symlink(link_target, dest)
        except OSError as exc:
            if os.name == "nt":
                raise JavaError(f"无法创建运行时链接 {dest}: {exc}") from exc
            raise JavaError(f"无法创建运行时链接 {dest}: {exc}") from exc

    executable = root / "bin" / ("java.exe" if os.name == "nt" else "java")
    if not executable.is_file():
        raise JavaError(f"Java 运行时安装不完整，缺少 {executable}")
    info = probe_java_home(root, source="managed", component=component)
    if info is None:
        raise JavaError("Java 运行时已下载但无法识别版本")
    marker = json.dumps(
        {
            "component": component,
            "version": version_name,
            "installed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        },
        ensure_ascii=False,
        indent=2,
    ) + "\n"
    atomic_write_text(root / RUNTIME_MARKER, marker)
    return info


def _select_matching(candidates: Sequence[JavaInfo], major: int, prefer_managed: bool) -> JavaInfo | None:
    matching = [candidate for candidate in candidates if candidate.major == major]
    if not matching:
        return None

    def sort_key(info: JavaInfo) -> tuple[int, tuple[int, ...]]:
        source_rank = 0 if (info.is_managed == prefer_managed) else 1
        return source_rank, tuple(-part for part in _version_sort_key(info.version))

    matching.sort(key=sort_key)
    return matching[0]


def _requested_java(version_data: Mapping[str, Any]) -> tuple[int, str | None]:
    java_version = version_data.get("javaVersion")
    if isinstance(java_version, Mapping):
        major_value = java_version.get("majorVersion")
        major = int(major_value) if isinstance(major_value, (int, str)) and str(major_value).isdigit() else 8
        component = java_version.get("component")
        return major, component if isinstance(component, str) and component else None
    return 8, None


def resolve_java_for_version(
    version_data: Mapping[str, Any],
    paths: AppPaths,
    config: Config,
    mirror: Mirror,
    *,
    allow_download: bool = True,
    workers: int | None = None,
    progress=None,
    cancel_event=None,
) -> JavaInfo:
    """为某个 Minecraft 版本找到可用的 Java，必要时自动下载。"""
    required_major, component = _requested_java(version_data)

    if config.java_path:
        manual_home = _home_from_user_path(config.java_path)
        if manual_home is None:
            raise JavaResolutionError(f"手动配置的 Java 路径无效: {config.java_path}")
        manual = probe_java_home(manual_home, source="local")
        if manual is None:
            raise JavaResolutionError(f"无法识别手动配置的 Java: {config.java_path}")
        if manual.major != required_major:
            raise JavaResolutionError(
                f"手动配置的 Java 主版本为 {manual.major}，但该版本需要 Java {required_major}"
            )
        return manual

    candidates = detect_java_installations(paths)
    selected = _select_matching(candidates, required_major, config.java_prefer_managed)
    if selected is not None:
        return selected

    if not allow_download:
        available = "、".join(sorted({str(candidate.major) for candidate in candidates})) or "无"
        raise JavaResolutionError(
            f"当前版本需要 Java {required_major}，本机未找到匹配版本（已有主版本: {available}）"
        )

    index, _ = _load_runtime_index(mirror)
    chosen_component: str | None = None
    if component and _runtime_entry_version_major(index, component) == required_major:
        chosen_component = component
    if chosen_component is None:
        chosen_component = find_runtime_component_for_major(index, required_major)
    if chosen_component is None:
        raise JavaResolutionError(f"官方 Java 运行时清单中找不到 Java {required_major}")
    try:
        return download_runtime(
            chosen_component,
            paths,
            mirror,
            workers=workers or config.max_workers,
            progress=progress,
            cancel_event=cancel_event,
        )
    except JavaError as exc:
        raise JavaResolutionError(str(exc)) from exc


def describe_java(info: JavaInfo) -> str:
    kind = "启动器管理" if info.is_managed else "本机"
    component = f" / {info.component}" if info.component else ""
    return f"Java {info.major} ({info.version}) [{kind}{component}] {info.home}"
