"""启动参数生成与游戏进程管理。"""

from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from .. import __version__
from .config import Config
from .java import JavaInfo
from .microsoft import MicrosoftAccountSession
from .paths import AppPaths
from .rules import collect_arguments, current_arch, current_os_name, rules_allow
from .version import maven_path

LAUNCHER_BRAND = "MingZheLauncher"
_PLACEHOLDER_RE = re.compile(r"\$\{([^}]+)\}")


class LaunchError(RuntimeError):
    pass


@dataclass
class LaunchPlan:
    version_id: str
    command: list[str]
    game_dir: Path
    java: JavaInfo
    classpath: list[Path]
    natives_dir: Path
    log_config: Path | None = None


@dataclass
class GameProcess:
    process: subprocess.Popen
    log_path: Path
    version_id: str

    @property
    def pid(self) -> int:
        return int(self.process.pid)

    def poll(self) -> int | None:
        return self.process.poll()

    def wait(self, timeout: float | None = None) -> int:
        return int(self.process.wait(timeout=timeout))

    def terminate(self) -> None:
        self.process.terminate()

    def read_log_tail(self, max_bytes: int = 64 * 1024) -> str:
        try:
            data = self.log_path.read_bytes()
        except OSError:
            return ""
        if len(data) > max_bytes:
            data = data[-max_bytes:]
        return data.decode("utf-8", errors="replace")


def _library_artifact_relative(library: Mapping[str, Any]) -> str | None:
    downloads = library.get("downloads")
    artifact = downloads.get("artifact") if isinstance(downloads, Mapping) else None
    name = library.get("name")
    if isinstance(artifact, Mapping):
        relative = artifact.get("path")
        if isinstance(relative, str) and relative:
            return relative
        if isinstance(name, str) and name:
            return maven_path(name)
        return None
    if isinstance(library.get("natives"), Mapping):
        # 旧版 natives library 的分类器 jar 只用于解压到 natives 目录。
        return None
    if isinstance(name, str) and name:
        return maven_path(name)
    return None


def find_client_jar(game_dir: Path, chain_ids: Sequence[str]) -> Path:
    for version_id in chain_ids:
        candidate = game_dir / "versions" / version_id / f"{version_id}.jar"
        if candidate.is_file():
            return candidate
    raise LaunchError("找不到客户端 JAR；请先安装该版本或重新运行 install。")


def _features(config: Config) -> dict[str, bool]:
    return {
        "is_demo_user": False,
        "has_custom_resolution": bool(config.width and config.height),
        "has_quick_plays_support": False,
        "is_quick_play_singleplayer": False,
        "is_quick_play_multiplayer": False,
        "is_quick_play_realms": False,
    }


def _substitute(tokens: Sequence[str], placeholders: Mapping[str, str]) -> list[str]:
    unknown: set[str] = set()

    def replace(match: re.Match[str]) -> str:
        key = "${" + match.group(1) + "}"
        if key not in placeholders:
            unknown.add(key)
            return match.group(0)
        return placeholders[key]

    result = [_PLACEHOLDER_RE.sub(replace, token) for token in tokens]
    if unknown:
        raise LaunchError("无法解析启动参数占位符: " + ", ".join(sorted(unknown)))
    return result


def build_launch_plan(
    *,
    version_id: str,
    version_data: Mapping[str, Any],
    chain_ids: Sequence[str],
    game_dir: Path,
    java: JavaInfo,
    session: MicrosoftAccountSession,
    config: Config,
) -> LaunchPlan:
    """把合并后的版本 JSON 变成完整的 Java 启动命令。"""
    main_class = version_data.get("mainClass")
    if not isinstance(main_class, str) or not main_class:
        raise LaunchError("版本 JSON 缺少 mainClass")
    features = _features(config)
    os_name = current_os_name()
    os_arch = current_arch()

    classpath: list[Path] = []
    seen: set[str] = set()
    libraries = version_data.get("libraries") or []
    if not isinstance(libraries, Sequence):
        raise LaunchError("版本 JSON 的 libraries 不是数组")
    for library in libraries:
        if not isinstance(library, Mapping):
            continue
        if not rules_allow(library.get("rules"), features=features, os_name=os_name, os_arch=os_arch):
            continue
        relative = _library_artifact_relative(library)
        if not relative:
            continue
        path = game_dir / "libraries" / relative
        key = os.path.normcase(str(path))
        if key not in seen:
            seen.add(key)
            classpath.append(path)
    client_jar = find_client_jar(game_dir, chain_ids)
    client_key = os.path.normcase(str(client_jar))
    if client_key not in seen:
        classpath.append(client_jar)
    missing = [str(path) for path in classpath if not path.is_file()]
    if missing:
        raise LaunchError("缺少启动所需文件: " + ", ".join(missing[:3]) + (" ..." if len(missing) > 3 else ""))

    natives_dir = game_dir / "versions" / version_id / "natives"
    natives_dir.mkdir(parents=True, exist_ok=True)
    classpath_string = os.pathsep.join(str(path) for path in classpath)

    asset_index = version_data.get("assetIndex")
    asset_index_id = asset_index.get("id") if isinstance(asset_index, Mapping) else "legacy"
    width = int(config.width) if config.width else 854
    height = int(config.height) if config.height else 480

    logging = version_data.get("logging")
    client_logging = logging.get("client") if isinstance(logging, Mapping) else None
    logging_template = client_logging.get("argument") if isinstance(client_logging, Mapping) else None
    logging_file = client_logging.get("file") if isinstance(client_logging, Mapping) else None
    log_config: Path | None = None
    logging_arg: str | None = None
    if isinstance(logging_file, Mapping) and logging_file.get("id"):
        log_config = game_dir / "assets" / "log_configs" / str(logging_file["id"])
        if isinstance(logging_template, str) and logging_template:
            if not log_config.is_file():
                raise LaunchError(f"缺少日志配置: {log_config}；请重新运行 install。")
            logging_arg = logging_template

    placeholders = {
        "${auth_player_name}": session.profile.name,
        "${version_name}": version_id,
        "${game_directory}": str(game_dir),
        "${assets_root}": str(game_dir / "assets"),
        "${game_assets}": str(game_dir / "assets"),
        "${assets_index_name}": str(asset_index_id),
        "${auth_uuid}": session.profile.uuid,
        "${auth_access_token}": session.minecraft_access_token,
        "${user_type}": "msa",
        "${version_type}": str(version_data.get("type") or "release"),
        "${user_properties}": "{}",
        "${clientid}": session.client_id,
        "${auth_xuid}": session.xuid or "0",
        "${resolution_width}": str(width),
        "${resolution_height}": str(height),
        "${natives_directory}": str(natives_dir),
        "${launcher_name}": LAUNCHER_BRAND,
        "${launcher_version}": __version__,
        "${classpath}": classpath_string,
        "${library_directory}": str(game_dir / "libraries"),
        "${classpath_separator}": os.pathsep,
        "${path}": str(log_config) if log_config is not None else "",
        "${quickPlayPath}": "",
        "${quickPlaySingleplayer}": "",
        "${quickPlayMultiplayer}": "",
        "${quickPlayRealms}": "",
    }

    arguments = version_data.get("arguments")
    if isinstance(arguments, Mapping):
        jvm_entries = arguments.get("jvm")
        game_entries = arguments.get("game")
        jvm_args = collect_arguments(
            jvm_entries,
            features=features,
            os_name=os_name,
            os_arch=os_arch,
        )
        game_args = collect_arguments(
            game_entries,
            features=features,
            os_name=os_name,
            os_arch=os_arch,
        )
        jvm_args = _substitute([f"-Xmx{config.memory_mb}M"] + jvm_args, placeholders)
        game_args = _substitute(game_args, placeholders)
        if "-cp" not in jvm_args and "-classpath" not in jvm_args:
            jvm_args.extend(["-cp", classpath_string])
        if logging_arg is not None:
            jvm_args.append(_substitute([logging_arg], placeholders)[0])
        jvm_args.extend(str(item) for item in config.extra_jvm_args)
    else:
        legacy_arguments = version_data.get("minecraftArguments")
        if not isinstance(legacy_arguments, str) or not legacy_arguments:
            raise LaunchError("版本 JSON 既没有 arguments 也没有 minecraftArguments")
        game_args = _substitute(legacy_arguments.split(), placeholders)
        base_jvm = [
            f"-Xmx{config.memory_mb}M",
            f"-Djava.library.path={natives_dir}",
            "-cp",
            classpath_string,
            f"-Dminecraft.launcher.brand={LAUNCHER_BRAND}",
            f"-Dminecraft.launcher.version={__version__}",
        ]
        jvm_args = _substitute(base_jvm, placeholders)
        if logging_arg is not None:
            jvm_args.append(_substitute([logging_arg], placeholders)[0])
        jvm_args.extend(str(item) for item in config.extra_jvm_args)

    command = [str(java.executable)] + jvm_args + [main_class] + game_args
    return LaunchPlan(
        version_id=version_id,
        command=command,
        game_dir=game_dir,
        java=java,
        classpath=classpath,
        natives_dir=natives_dir,
        log_config=log_config,
    )


def launch_game(plan: LaunchPlan, paths: AppPaths) -> GameProcess:
    """启动 Java 进程；游戏输出写入 F 盘日志文件，不写入控制台。"""
    paths.logs_dir.mkdir(parents=True, exist_ok=True)
    safe_version = re.sub(r"[^0-9A-Za-z_.-]+", "_", plan.version_id) or "game"
    log_path = paths.logs_dir / f"game-{safe_version}-{time.strftime('%Y%m%d-%H%M%S')}.log"
    env = os.environ.copy()
    env["TMP"] = str(paths.tmp_dir)
    env["TEMP"] = str(paths.tmp_dir)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    log_handle = open(log_path, "wb")
    try:
        process = subprocess.Popen(
            plan.command,
            cwd=str(plan.game_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
        )
    except OSError as exc:
        raise LaunchError(f"无法启动 Java 进程: {exc}") from exc
    finally:
        log_handle.close()
    return GameProcess(process=process, log_path=log_path, version_id=plan.version_id)
