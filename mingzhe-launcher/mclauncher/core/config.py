"""启动器配置（保存在应用数据目录，默认位于 F 盘）。"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from .mirror import DEFAULT_DOWNLOAD_SOURCE, DEFAULT_MIRROR_BASE
from .paths import AppPaths
from .util import atomic_write_text


class ConfigError(RuntimeError):
    pass


@dataclass
class Config:
    game_dir: str
    download_source: str = DEFAULT_DOWNLOAD_SOURCE
    mirror_base: str = DEFAULT_MIRROR_BASE
    fallback_official: bool = True
    max_workers: int = 8
    java_path: str | None = None
    java_prefer_managed: bool = True
    client_id: str | None = None
    memory_mb: int = 2048
    width: int | None = None
    height: int | None = None
    extra_jvm_args: list[str] = field(default_factory=list)

    @classmethod
    def default(cls, paths: AppPaths) -> "Config":
        return cls(game_dir=str(paths.game_dir))

    @classmethod
    def load(cls, paths: AppPaths, *, create: bool = True) -> "Config":
        config_path = paths.config_file
        if not config_path.exists():
            if not create:
                raise ConfigError(f"配置文件不存在: {config_path}")
            paths.ensure()
            config = cls.default(paths)
            config.save(paths)
            return config
        try:
            raw = json.loads(config_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ConfigError(f"配置文件无法读取: {config_path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"配置文件格式不正确: {config_path}")

        known = {field.name for field in fields(cls)}
        data: dict[str, Any] = {key: value for key, value in raw.items() if key in known}

        game_dir = data.get("game_dir") or str(paths.game_dir)
        game_dir_path = Path(str(game_dir)).expanduser()
        if not game_dir_path.is_absolute():
            game_dir_path = paths.root / game_dir_path
        data["game_dir"] = str(game_dir_path.resolve())

        source = data.get("download_source", DEFAULT_DOWNLOAD_SOURCE)
        if source not in ("bmclapi", "official"):
            raise ConfigError(f"不支持的下载源: {source}")
        data["download_source"] = source

        mirror_base = data.get("mirror_base", DEFAULT_MIRROR_BASE)
        if not isinstance(mirror_base, str) or not mirror_base.startswith(("http://", "https://")):
            raise ConfigError("mirror_base 必须是 http(s) 地址")
        data["mirror_base"] = mirror_base

        workers = data.get("max_workers", 8)
        if not isinstance(workers, int) or isinstance(workers, bool) or not (1 <= workers <= 64):
            raise ConfigError("max_workers 必须是 1 到 64 的整数")
        data["max_workers"] = workers

        for key in ("fallback_official", "java_prefer_managed"):
            if key in data and not isinstance(data[key], bool):
                raise ConfigError(f"{key} 必须是布尔值")

        java_path = data.get("java_path")
        if java_path is not None and not isinstance(java_path, str):
            raise ConfigError("java_path 必须是字符串或 null")
        data["java_path"] = java_path or None

        client_id = data.get("client_id")
        if client_id is not None and not isinstance(client_id, str):
            raise ConfigError("client_id 必须是字符串或 null")
        data["client_id"] = client_id.strip() or None if isinstance(client_id, str) else None

        memory_mb = data.get("memory_mb", 2048)
        if not isinstance(memory_mb, int) or isinstance(memory_mb, bool) or not (256 <= memory_mb <= 65536):
            raise ConfigError("memory_mb 必须是 256 到 65536 的整数")
        data["memory_mb"] = memory_mb

        for key in ("width", "height"):
            value = data.get(key)
            if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 1):
                raise ConfigError(f"{key} 必须是正整数或 null")
            data[key] = value
        if (data.get("width") is None) != (data.get("height") is None):
            raise ConfigError("width 和 height 必须同时设置或同时为 null")

        extra_jvm_args = data.get("extra_jvm_args", [])
        if not isinstance(extra_jvm_args, list) or not all(isinstance(item, str) for item in extra_jvm_args):
            raise ConfigError("extra_jvm_args 必须是字符串数组")
        data["extra_jvm_args"] = list(extra_jvm_args)

        return cls(**data)

    def save(self, paths: AppPaths) -> None:
        paths.ensure()
        payload = json.dumps(asdict(self), ensure_ascii=False, indent=2) + "\n"
        atomic_write_text(paths.config_file, payload)
