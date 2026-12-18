"""BMCLAPI 镜像改写与 HTTP 获取。

版本 JSON 中自带的是 Mojang/Forge/Fabric 的官方下载地址，使用镜像时
需要按域名改写；镜像失败或缺少文件时再回退官方地址。认证接口不会经过
这个模块，避免把任何账号凭据发往第三方镜像。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from http.client import HTTPException
from typing import Any, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

from .. import __version__
from .util import sha1_bytes

DEFAULT_MIRROR_BASE = "https://bmclapi2.bangbang93.com"
DEFAULT_DOWNLOAD_SOURCE = "bmclapi"
OFFICIAL_VERSION_MANIFEST = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
USER_AGENT = f"MingZheLauncher/{__version__}"

_MAVEN_HOSTS = {
    "libraries.minecraft.net",
    "maven.minecraftforge.net",
    "maven.neoforged.net",
    "maven.fabricmc.net",
    "repo1.maven.org",
    "repo.maven.apache.org",
}


class FetchError(RuntimeError):
    """通过镜像和官方地址都未能获得可用内容。"""


@dataclass(frozen=True)
class FetchResult:
    data: bytes
    url: str


def _with_query(parts, url_path: str) -> str:
    return url_path + (f"?{parts.query}" if parts.query else "")


class Mirror:
    """下载源策略：默认镜像优先、官方回退。"""

    def __init__(
        self,
        source: str = DEFAULT_DOWNLOAD_SOURCE,
        *,
        mirror_base: str = DEFAULT_MIRROR_BASE,
        fallback_official: bool = True,
    ) -> None:
        if source not in ("bmclapi", "official"):
            raise ValueError(f"未知下载源: {source}")
        self.source = source
        self.base = mirror_base.rstrip("/")
        self.fallback_official = fallback_official

    def rewrite(self, official_url: str) -> str | None:
        """把已知官方地址改写成 BMCLAPI 地址；未知域名返回 None。"""
        parts = urlsplit(official_url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return None
        host = parts.netloc.lower()
        path = parts.path or "/"

        if host in (
            "piston-meta.mojang.com",
            "launchermeta.mojang.com",
            "piston-data.mojang.com",
        ):
            return self.base + _with_query(parts, path)

        if host == "resources.download.minecraft.net":
            return self.base + _with_query(parts, "/assets" + path)

        if host in _MAVEN_HOSTS:
            maven_path = path
            if host in ("repo1.maven.org", "repo.maven.apache.org") and maven_path.startswith("/maven2/"):
                maven_path = maven_path[len("/maven2") :]
            elif host == "maven.neoforged.net" and maven_path.startswith("/releases/"):
                maven_path = maven_path[len("/releases") :]
            elif host == "maven.neoforged.net" and maven_path.startswith("/snapshots/"):
                maven_path = maven_path[len("/snapshots") :]
            return self.base + _with_query(parts, "/maven" + maven_path)

        return None

    def urls(self, official_url: str) -> list[str]:
        """返回一个文件应依次尝试的地址。"""
        if not official_url:
            return []
        if self.source == "official":
            return [official_url]
        candidates: list[str] = []
        mirrored = self.rewrite(official_url)
        if mirrored:
            candidates.append(mirrored)
        if self.fallback_official or not candidates:
            candidates.append(official_url)
        return list(dict.fromkeys(candidates))

    def version_json_urls(self, version_id: str, official_url: str) -> list[str]:
        """BMCLAPI 有专门的版本 JSON 路径，同时保留同路径改写作为备选。"""
        if self.source == "official":
            return [official_url]
        candidates = [f"{self.base}/version/{quote(version_id, safe='')}/json"]
        mirrored = self.rewrite(official_url)
        if mirrored:
            candidates.append(mirrored)
        if self.fallback_official:
            candidates.append(official_url)
        return list(dict.fromkeys(candidates))

    def fetch_bytes(
        self,
        official_url: str | None = None,
        *,
        urls: Sequence[str] | None = None,
        expected_sha1: str | None = None,
        expected_size: int | None = None,
        timeout: float = 30.0,
        attempts_per_url: int = 2,
        label: str | None = None,
    ) -> FetchResult:
        """获取一份小文件/元数据，校验大小和 SHA1，失败会换下一个地址。"""
        if urls is None:
            if not official_url:
                raise ValueError("必须提供 official_url 或 urls")
            candidate_urls = self.urls(official_url)
        else:
            candidate_urls = list(dict.fromkeys(urls))
        if not candidate_urls:
            raise FetchError("没有可用的下载地址")

        want_sha1 = expected_sha1.lower() if expected_sha1 else None
        errors: list[str] = []
        for url in candidate_urls:
            for attempt in range(1, attempts_per_url + 1):
                try:
                    request = Request(url, headers={"User-Agent": USER_AGENT})
                    with urlopen(request, timeout=timeout) as response:
                        data = response.read()
                    if expected_size is not None and len(data) != expected_size:
                        raise FetchError(f"大小不符（期望 {expected_size}，实际 {len(data)}）")
                    if want_sha1 and sha1_bytes(data) != want_sha1:
                        raise FetchError("SHA1 校验不符")
                    return FetchResult(data=data, url=url)
                except HTTPError as exc:
                    errors.append(f"{url} -> HTTP {exc.code}")
                    if exc.code not in (408, 429, 500, 502, 503, 504):
                        break
                except (FetchError, URLError, TimeoutError, OSError, ValueError, HTTPException) as exc:
                    errors.append(f"{url} -> {type(exc).__name__}: {exc}")
                if attempt < attempts_per_url:
                    time.sleep(min(0.4 * attempt, 1.5))

        description = label or official_url or candidate_urls[0]
        message = f"获取失败: {description}"
        if errors:
            message += "；" + " | ".join(errors[-6:])
        raise FetchError(message)

    def fetch_json(
        self,
        official_url: str | None = None,
        *,
        urls: Sequence[str] | None = None,
        expected_sha1: str | None = None,
        expected_size: int | None = None,
        timeout: float = 30.0,
        label: str | None = None,
    ) -> tuple[Any, str]:
        result = self.fetch_bytes(
            official_url,
            urls=urls,
            expected_sha1=expected_sha1,
            expected_size=expected_size,
            timeout=timeout,
            label=label,
        )
        try:
            payload = json.loads(result.data.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FetchError(f"JSON 解析失败: {label or result.url}: {exc}") from exc
        return payload, result.url
