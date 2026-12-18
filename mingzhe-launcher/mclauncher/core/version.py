"""版本清单、版本 JSON、继承合并与 Maven 坐标处理。"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .mirror import OFFICIAL_VERSION_MANIFEST, FetchError, Mirror
from .paths import AppPaths
from .util import atomic_write_bytes


class VersionError(RuntimeError):
    pass


@dataclass(frozen=True)
class VersionEntry:
    id: str
    type: str
    url: str
    time: str = ""
    release_time: str = ""
    sha1: str | None = None
    compliance_level: int | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "VersionEntry":
        entry_id = data.get("id")
        url = data.get("url")
        if not isinstance(entry_id, str) or not isinstance(url, str):
            raise VersionError("版本清单中有缺少 id/url 的条目")
        return cls(
            id=entry_id,
            type=str(data.get("type", "")),
            url=url,
            time=str(data.get("time", "")),
            release_time=str(data.get("releaseTime", "")),
            sha1=data.get("sha1") or None,
            compliance_level=data.get("complianceLevel"),
        )


@dataclass(frozen=True)
class VersionManifest:
    latest_release: str
    latest_snapshot: str
    versions: tuple[VersionEntry, ...]

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "VersionManifest":
        latest = data.get("latest")
        raw_versions = data.get("versions")
        if not isinstance(latest, Mapping) or not isinstance(raw_versions, Sequence):
            raise VersionError("版本清单格式不正确")
        entries = []
        for raw in raw_versions:
            if isinstance(raw, Mapping):
                entries.append(VersionEntry.from_dict(raw))
        if not entries:
            raise VersionError("版本清单没有版本条目")
        return cls(
            latest_release=str(latest.get("release", "")),
            latest_snapshot=str(latest.get("snapshot", "")),
            versions=tuple(entries),
        )


@dataclass
class FetchedVersion:
    entry: VersionEntry
    data: dict[str, Any]
    raw: bytes
    url: str


class VersionService:
    """提供带缓存的版本清单和远程版本 JSON。"""

    def __init__(self, paths: AppPaths, mirror: Mirror, *, manifest_ttl: float = 6 * 3600) -> None:
        self.paths = paths
        self.mirror = mirror
        self.manifest_ttl = manifest_ttl
        self.manifest_cache = paths.cache_dir / "version_manifest_v2.json"
        self.used_stale_cache = False
        self.last_warning: str | None = None

    def _read_manifest_cache(self) -> VersionManifest | None:
        if not self.manifest_cache.exists():
            return None
        try:
            data = json.loads(self.manifest_cache.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        try:
            return VersionManifest.from_dict(data)
        except VersionError:
            return None

    def load_manifest(self, refresh: bool = False) -> VersionManifest:
        self.used_stale_cache = False
        self.last_warning = None
        cached = self._read_manifest_cache()
        if cached is not None and not refresh:
            try:
                age = time.time() - self.manifest_cache.stat().st_mtime
            except OSError:
                age = self.manifest_ttl + 1
            if age <= self.manifest_ttl:
                return cached

        try:
            result = self.mirror.fetch_bytes(
                OFFICIAL_VERSION_MANIFEST,
                timeout=45.0,
                attempts_per_url=1,
                label="版本清单",
            )
            data = json.loads(result.data.decode("utf-8-sig"))
            manifest = VersionManifest.from_dict(data)
        except (FetchError, UnicodeDecodeError, json.JSONDecodeError, VersionError) as exc:
            if cached is not None:
                self.used_stale_cache = True
                self.last_warning = f"无法刷新版本清单，继续使用本地缓存: {exc}"
                return cached
            raise VersionError(f"无法获取版本清单: {exc}") from exc

        atomic_write_bytes(self.manifest_cache, result.data)
        return manifest

    @staticmethod
    def resolve_version_id(manifest: VersionManifest, version_id: str) -> str:
        if version_id in ("latest", "latest-release"):
            return manifest.latest_release
        if version_id == "latest-snapshot":
            return manifest.latest_snapshot
        return version_id

    @staticmethod
    def find_entry(manifest: VersionManifest, version_id: str) -> VersionEntry:
        for entry in manifest.versions:
            if entry.id == version_id:
                return entry
        raise VersionError(f"版本清单中没有找到版本: {version_id}")

    def fetch_version_json(self, entry: VersionEntry) -> FetchedVersion:
        urls = self.mirror.version_json_urls(entry.id, entry.url)
        try:
            result = self.mirror.fetch_bytes(
                urls=urls,
                expected_sha1=entry.sha1,
                timeout=30.0,
                attempts_per_url=1,
                label=f"版本 JSON {entry.id}",
            )
        except FetchError as exc:
            raise VersionError(str(exc)) from exc
        try:
            data = json.loads(result.data.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise VersionError(f"版本 JSON 解析失败: {entry.id}: {exc}") from exc
        if not isinstance(data, dict):
            raise VersionError(f"版本 JSON 格式不正确: {entry.id}")
        if data.get("id") not in (None, entry.id) and "inheritsFrom" not in data:
            raise VersionError(f"版本 JSON 的 id 与请求不一致: {entry.id}")
        return FetchedVersion(entry=entry, data=data, raw=result.data, url=result.url)


def merge_version_data(base: Mapping[str, Any], child: Mapping[str, Any]) -> dict[str, Any]:
    """把子版本（如 Fabric/Forge profile）合并到已解析的父版本上。"""
    merged: dict[str, Any] = dict(base)
    for key, value in child.items():
        if key not in ("libraries", "arguments", "downloads", "minecraftArguments"):
            merged[key] = value

    merged["libraries"] = list(base.get("libraries") or []) + list(child.get("libraries") or [])

    base_args = base.get("arguments") or {}
    child_args = child.get("arguments") or {}
    if isinstance(base_args, Mapping) or isinstance(child_args, Mapping):
        arguments: dict[str, list[Any]] = {}
        for key in ("game", "jvm"):
            left = (base_args.get(key) if isinstance(base_args, Mapping) else None) or []
            right = (child_args.get(key) if isinstance(child_args, Mapping) else None) or []
            if left or right:
                arguments[key] = list(left) + list(right)
        merged["arguments"] = arguments

    downloads: dict[str, Any] = dict(base.get("downloads") or {})
    if isinstance(child.get("downloads"), Mapping):
        downloads.update(child["downloads"])
    merged["downloads"] = downloads

    if "minecraftArguments" in child:
        merged["minecraftArguments"] = child["minecraftArguments"]
    elif "minecraftArguments" not in merged and "minecraftArguments" in base:
        merged["minecraftArguments"] = base["minecraftArguments"]

    merged["id"] = child.get("id", base.get("id"))
    merged.pop("inheritsFrom", None)
    return merged


def resolve_version_chain(
    version_id: str,
    loader: Callable[[str], dict[str, Any]],
    *,
    _stack: tuple[str, ...] = (),
) -> dict[str, Any]:
    """按 inheritsFrom 向上解析并合并。loader 返回原始版本 JSON。"""
    if version_id in _stack:
        raise VersionError("版本继承出现循环: " + " -> ".join(_stack + (version_id,)))
    raw = loader(version_id)
    parent_id = raw.get("inheritsFrom")
    if parent_id:
        if not isinstance(parent_id, str):
            raise VersionError(f"版本 {version_id} 的 inheritsFrom 不正确")
        base = resolve_version_chain(parent_id, loader, _stack=_stack + (version_id,))
        return merge_version_data(base, raw)
    return dict(raw)


def maven_path(coordinate: str, extension: str = "jar") -> str:
    """把 group:artifact:version[:classifier] 转成 Maven 相对路径。"""
    base = coordinate
    ext = extension
    if "@" in base:
        base, ext = base.split("@", 1)
    parts = base.split(":")
    if len(parts) < 3:
        raise VersionError(f"无效的 Maven 坐标: {coordinate}")
    group, artifact, version = parts[:3]
    classifier = parts[3] if len(parts) > 3 and parts[3] else None
    filename = f"{artifact}-{version}"
    if classifier:
        filename += f"-{classifier}"
    filename += "." + ext
    return "/".join(group.split(".") + [artifact, version, filename])


def installed_version_dir(game_dir: Path, version_id: str) -> Path:
    return game_dir / "versions" / version_id


def installed_version_json_path(game_dir: Path, version_id: str) -> Path:
    return installed_version_dir(game_dir, version_id) / f"{version_id}.json"


def read_installed_version(game_dir: Path, version_id: str) -> dict[str, Any]:
    path = installed_version_json_path(game_dir, version_id)
    if not path.exists():
        raise VersionError(f"未安装版本 {version_id}")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise VersionError(f"版本 JSON 无法读取: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise VersionError(f"版本 JSON 格式不正确: {path}")
    return data


def load_local_version_chain(game_dir: Path, version_id: str) -> tuple[dict[str, Any], list[str]]:
    """从本地游戏目录读取版本及其 inheritsFrom 链并合并。"""
    chain: list[str] = []

    def loader(version: str) -> dict[str, Any]:
        data = read_installed_version(game_dir, version)
        chain.append(version)
        return data

    merged = resolve_version_chain(version_id, loader)
    return merged, chain


def list_installed_versions(game_dir: Path) -> list[str]:
    versions_dir = game_dir / "versions"
    if not versions_dir.is_dir():
        return []
    result = []
    for child in versions_dir.iterdir():
        if child.is_dir() and (child / f"{child.name}.json").is_file():
            result.append(child.name)
    return sorted(result)
