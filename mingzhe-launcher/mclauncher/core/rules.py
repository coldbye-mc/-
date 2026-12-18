"""Mojang 版本 JSON 的规则求值（操作系统、架构、特性、参数）。"""

from __future__ import annotations

import platform
import re
import sys
from typing import Any, Iterable, Mapping, Sequence


def current_os_name() -> str:
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "osx"
    return "linux"


def current_arch() -> str:
    machine = platform.machine().lower()
    if machine in ("amd64", "x86_64", "x64"):
        return "x64"
    if machine in ("i386", "i686", "x86"):
        return "x86"
    if machine in ("arm64", "aarch64"):
        return "arm64"
    return machine


def current_os_version() -> str:
    return platform.version()


def _os_matches(
    condition: Mapping[str, Any],
    os_name: str,
    os_arch: str,
    os_version: str,
) -> bool:
    name = condition.get("name")
    if name is not None and name != "all" and name != os_name:
        return False
    arch = condition.get("arch")
    if arch is not None and arch != os_arch:
        return False
    version = condition.get("version")
    if version is not None:
        try:
            if re.search(str(version), os_version or "") is None:
                return False
        except re.error:
            return False
    return True


def _features_match(condition: Mapping[str, Any], features: Mapping[str, bool]) -> bool:
    for key, value in condition.items():
        if bool(features.get(key, False)) != bool(value):
            return False
    return True


def rules_allow(
    rules: Sequence[Mapping[str, Any]] | None,
    *,
    features: Mapping[str, bool] | None = None,
    os_name: str | None = None,
    os_arch: str | None = None,
    os_version: str | None = None,
) -> bool:
    """求值规则数组；没有规则视为允许，最后一条匹配的规则生效。"""
    if not rules:
        return True
    os_name = os_name or current_os_name()
    os_arch = os_arch or current_arch()
    os_version = os_version if os_version is not None else current_os_version()
    features = features or {}
    allowed = False
    for rule in rules:
        if not isinstance(rule, Mapping):
            continue
        action = rule.get("action", "allow")
        if action not in ("allow", "disallow"):
            continue
        os_condition = rule.get("os")
        if isinstance(os_condition, Mapping):
            if not _os_matches(os_condition, os_name, os_arch, os_version):
                continue
        feature_condition = rule.get("features")
        if isinstance(feature_condition, Mapping):
            if not _features_match(feature_condition, features):
                continue
        allowed = action == "allow"
    return allowed


def collect_arguments(
    entries: Sequence[Any] | None,
    *,
    features: Mapping[str, bool] | None = None,
    os_name: str | None = None,
    os_arch: str | None = None,
    os_version: str | None = None,
) -> list[str]:
    """展开 arguments.jvm / arguments.game 这类带规则的参数数组。"""
    if not entries:
        return []
    result: list[str] = []
    for entry in entries:
        if isinstance(entry, str):
            result.append(entry)
            continue
        if not isinstance(entry, Mapping):
            continue
        if not rules_allow(
            entry.get("rules"),
            features=features,
            os_name=os_name,
            os_arch=os_arch,
            os_version=os_version,
        ):
            continue
        value = entry.get("value")
        if isinstance(value, str):
            result.append(value)
        elif isinstance(value, (list, tuple)):
            result.extend(str(item) for item in value)
    return result
