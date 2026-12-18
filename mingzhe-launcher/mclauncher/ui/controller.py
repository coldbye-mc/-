"""图形界面使用的状态与操作控制器。

这个模块不导入 pywebview，便于用普通 Python/单元测试直接验证；
真正的窗口由 ``mclauncher.ui.app`` 创建。
"""

from __future__ import annotations

import json
import os
import threading
import time
import webbrowser
from collections import deque
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable, Mapping

from .. import DISPLAY_NAME, __version__
from ..core.accounts import AccountError, AccountStore
from ..core.config import Config, ConfigError
from ..core.download import DownloadManager, DownloadProgress
from ..core.java import (
    JavaError,
    detect_java_installations,
    download_runtime,
    resolve_java_for_version,
    runtime_component_for_major,
)
from ..core.launch import build_launch_plan, launch_game
from ..core.loaders import LoaderError, install_loader, list_loader_versions
from ..core.microsoft import AuthCancelled, MicrosoftAuthError, MicrosoftAuthenticator
from ..core.mirror import Mirror
from ..core.operations import install_vanilla
from ..core.paths import AppPaths
from ..core.util import format_bytes
from ..core.version import (
    VersionError,
    VersionService,
    list_installed_versions,
    load_local_version_chain,
    read_installed_version,
)

LOADER_KINDS = ("fabric", "quilt", "forge", "neoforge")
LOADER_TYPES = ("vanilla",) + LOADER_KINDS


def _loader_label(version_id: str, data: Mapping[str, Any]) -> str:
    lower = version_id.lower()
    main_class = str(data.get("mainClass") or "").lower()
    if "fabric" in lower or "fabric" in main_class:
        return "Fabric"
    if "quilt" in lower or "quilt" in main_class:
        return "Quilt"
    if "neoforge" in lower or "neoforge" in main_class:
        return "NeoForge"
    if "forge" in lower or "launchwrapper" in main_class:
        return "Forge"
    return "原版"


class AppController:
    """供 pywebview 的 ``js_api`` 和各页面调用的应用层。"""

    def __init__(self, paths: AppPaths | None = None) -> None:
        self.paths = (paths or AppPaths()).ensure()
        self.paths.configure_temp_env()
        self.window: Any = None
        self._lock = threading.RLock()
        self._busy = False
        self._busy_label = ""
        self._login_cancel: threading.Event | None = None
        self._activity: deque[str] = deque(maxlen=3000)
        self._java_cache: list[dict[str, Any]] | None = None
        self._game_processes: list[Any] = []
        self._config_error: str | None = None
        try:
            self.config = Config.load(self.paths)
        except ConfigError as exc:
            self.config = Config.default(self.paths)
            self._config_error = str(exc)
        # pywebview 的 JS API 生成器会递归遍历 js_api 的所有公开属性；
        # 标记为不可序列化，避免它去扫描 Paths/Config 等非接口对象。
        self.paths._serializable = False
        self.config._serializable = False
        self._write_log("启动器界面启动")

    # ------------------------------------------------------------------ 基础
    @property
    def _game_dir(self) -> Path:
        return Path(self.config.game_dir).expanduser()

    def _mirror(self, source: str | None = None) -> Mirror:
        return Mirror(
            source=source or self.config.download_source,
            mirror_base=self.config.mirror_base,
            fallback_official=self.config.fallback_official,
        )

    def _emit(self, event: Mapping[str, Any]) -> None:
        if self.window is None:
            return
        try:
            payload = json.dumps(dict(event), ensure_ascii=False)
            self.window.evaluate_js(f"window.mzPush && window.mzPush({payload});")
        except Exception:
            pass

    def _write_log(self, text: str) -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{stamp}] {text}"
        with self._lock:
            self._activity.append(line)
        try:
            path = self.paths.logs_dir / f"launcher-{time.strftime('%Y%m%d')}.log"
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass

    def _message(self, text: str) -> None:
        self._write_log(text)
        self._emit({"type": "message", "text": text})

    def _progress_callback(self, phase: str = "下载") -> Callable[[DownloadProgress], None]:
        def callback(progress: DownloadProgress) -> None:
            self._emit(
                {
                    "type": "progress",
                    "phase": phase,
                    "percent": progress.percent,
                    "finished_files": progress.finished_files,
                    "total_files": progress.total_files,
                    "processed_bytes": progress.processed_bytes,
                    "total_bytes": progress.total_bytes,
                    "speed_bps": progress.speed_bps,
                }
            )

        return callback

    def _is_busy(self) -> bool:
        with self._lock:
            return self._busy

    def _busy_message(self) -> str:
        with self._lock:
            label = self._busy_label
        return f"正在{label}，请等待当前任务完成。"

    def _start_task(self, label: str, target: Callable[[], None]) -> dict[str, Any]:
        with self._lock:
            if self._busy:
                return {"ok": False, "error": self._busy_message()}
            self._busy = True
            self._busy_label = label
        self._emit({"type": "busy", "busy": True, "label": label})

        def runner() -> None:
            ok = False
            try:
                target()
                ok = True
            except AuthCancelled as exc:
                message = str(exc) or "已取消登录"
                self._write_log(f"已取消: {message}")
                self._emit({"type": "error", "message": message})
            except Exception as exc:  # noqa: BLE001 - 后台任务要把错误发回界面
                message = str(exc) or exc.__class__.__name__
                self._write_log(f"错误: {message}")
                self._emit({"type": "error", "message": message})
            finally:
                with self._lock:
                    self._busy = False
                    self._busy_label = ""
                self._emit({"type": "task_done", "ok": ok, "label": label})

        threading.Thread(target=runner, daemon=True, name=f"mz-{label}").start()
        return {"ok": True}

    # ------------------------------------------------------------------ 状态
    def _java_payload(self, refresh: bool = False) -> list[dict[str, Any]]:
        if self._java_cache is None or refresh:
            try:
                infos = detect_java_installations(self.paths)
                self._java_cache = [
                    {
                        "major": info.major,
                        "version": info.version,
                        "vendor": info.vendor,
                        "home": str(info.home),
                        "executable": str(info.executable),
                        "source": info.source,
                        "component": info.component,
                        "managed": info.is_managed,
                    }
                    for info in infos
                ]
            except Exception:
                self._java_cache = []
        return list(self._java_cache)

    def _installed_payload(self) -> list[dict[str, Any]]:
        game_dir = self._game_dir
        result: list[dict[str, Any]] = []
        for version_id in list_installed_versions(game_dir):
            try:
                data = read_installed_version(game_dir, version_id)
            except VersionError:
                continue
            parent = data.get("inheritsFrom")
            base_data = data
            if isinstance(parent, str) and parent:
                try:
                    base_data = read_installed_version(game_dir, parent)
                except VersionError:
                    base_data = data
            java_version = data.get("javaVersion") or base_data.get("javaVersion") or {}
            version_type = str(data.get("type") or base_data.get("type") or "")
            result.append(
                {
                    "id": version_id,
                    "loader": _loader_label(version_id, data),
                    "inherits_from": parent if isinstance(parent, str) else None,
                    "type": version_type,
                    "java": java_version.get("majorVersion"),
                }
            )
        return result

    @staticmethod
    def _account_payload(record, active_uuid: str | None) -> dict[str, Any]:
        return {
            "uuid": record.uuid,
            "name": record.name,
            "xuid": record.xuid,
            "active": record.uuid == active_uuid,
            "added_at": record.added_at,
        }

    def get_state(self, refresh_java: bool = False) -> dict[str, Any]:
        try:
            with self._lock:
                busy = self._busy
                busy_label = self._busy_label
            store = AccountStore(self.paths)
            try:
                accounts = store.list_accounts()
                active = store.active_account()
            except AccountError:
                accounts = []
                active = None
            active_uuid = active.uuid if active is not None else None
            with self._lock:
                activity = list(self._activity)
            return {
                "ok": True,
                "app": {"name": DISPLAY_NAME, "version": __version__},
                "config": asdict(self.config),
                "installed": self._installed_payload(),
                "accounts": [self._account_payload(record, active_uuid) for record in accounts],
                "java": self._java_payload(refresh=refresh_java),
                "busy": busy,
                "busy_label": busy_label,
                "config_error": self._config_error,
                "activity": activity,
                "game_dir": str(self._game_dir),
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def get_versions(self, refresh: bool = False) -> dict[str, Any]:
        try:
            mirror = self._mirror()
            service = VersionService(self.paths, mirror)
            manifest = service.load_manifest(refresh=refresh)
            installed = set(list_installed_versions(self._game_dir))
            result = [
                {
                    "id": entry.id,
                    "type": entry.type,
                    "release_time": entry.release_time,
                    "installed": entry.id in installed,
                }
                for entry in manifest.versions
            ]
            return {
                "ok": True,
                "latest_release": manifest.latest_release,
                "latest_snapshot": manifest.latest_snapshot,
                "versions": result,
                "warning": service.last_warning if service.used_stale_cache else None,
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def get_loader_versions(self, kind: str, mc_version: str) -> dict[str, Any]:
        try:
            kind = (kind or "").lower()
            if kind not in LOADER_KINDS:
                return {"ok": True, "versions": []}
            versions = list_loader_versions(kind, mc_version, self._mirror())
            return {
                "ok": True,
                "versions": [
                    {"version": item.version, "stable": item.stable}
                    for item in versions
                ],
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------ 安装
    def install(
        self,
        version_id: str,
        loader: str | None = None,
        loader_version: str | None = None,
    ) -> dict[str, Any]:
        version_id = (version_id or "").strip()
        if not version_id:
            return {"ok": False, "error": "没有选择要安装的版本。"}
        loader = (loader or "").strip().lower() or None
        if loader == "vanilla":
            loader = None
        if loader is not None and loader not in LOADER_KINDS:
            return {"ok": False, "error": f"不支持的加载器: {loader}"}
        if self._is_busy():
            return {"ok": False, "error": self._busy_message()}

        def work() -> None:
            paths = self.paths
            config = self.config
            game_dir = self._game_dir
            mirror = self._mirror()
            service = VersionService(paths, mirror)
            manager = DownloadManager(
                workers=config.max_workers,
                timeout=20.0,
                attempts_per_url=2,
            )
            progress = self._progress_callback("下载")
            if loader:
                manifest = service.load_manifest()
                concrete = VersionService.resolve_version_id(manifest, version_id)
                VersionService.find_entry(manifest, concrete)
                self._message(f"开始安装：{concrete} + {loader}")
                result = install_loader(
                    loader,
                    concrete,
                    loader_version or None,
                    paths=paths,
                    service=service,
                    mirror=mirror,
                    game_dir=game_dir,
                    config=config,
                    manager=manager,
                    progress=progress,
                    log=self._message,
                )
                installed_id = result.version_id
                java_data, _ = load_local_version_chain(game_dir, installed_id)
            else:
                self._message(f"开始安装原版：{version_id}")
                fetched_data, _, _ = install_vanilla(
                    version_id,
                    service=service,
                    mirror=mirror,
                    game_dir=game_dir,
                    manager=manager,
                    progress=progress,
                )
                installed_id = str(fetched_data.get("id") or version_id)
                java_data = fetched_data
            self._message(f"版本文件已安装：{installed_id}")
            java = resolve_java_for_version(
                java_data,
                paths,
                config,
                mirror,
                allow_download=True,
                workers=config.max_workers,
                progress=self._progress_callback("Java 环境"),
            )
            self._java_cache = None
            self._message(f"Java 环境已就绪：Java {java.major}（{java.version}）")
            self._emit(
                {
                    "type": "installed",
                    "version_id": installed_id,
                    "loader": loader or "vanilla",
                }
            )
            self._message(f"安装完成：{installed_id}")

        result = self._start_task("安装版本", work)
        if result.get("ok"):
            self._message(f"安装任务已开始：{version_id}")
        return result

    def download_java(self, major: int) -> dict[str, Any]:
        try:
            major_int = int(major)
        except (TypeError, ValueError):
            return {"ok": False, "error": "Java 主版本号不正确。"}
        if not (8 <= major_int <= 99):
            return {"ok": False, "error": "Java 主版本号超出范围。"}
        if self._is_busy():
            return {"ok": False, "error": self._busy_message()}

        def work() -> None:
            mirror = self._mirror()
            component = runtime_component_for_major(mirror, major_int)
            self._message(f"开始下载 Java {major_int}（{component}）")
            info = download_runtime(
                component,
                self.paths,
                mirror,
                workers=self.config.max_workers,
                progress=self._progress_callback("Java 运行时"),
            )
            self._java_cache = None
            self._message(f"Java 运行时已就绪：Java {info.major}（{info.version}）")
            self._emit({"type": "java_installed", "major": info.major, "version": info.version})

        return self._start_task("下载 Java", work)

    # ------------------------------------------------------------------ 账号
    def login(self, client_id: str | None = None) -> dict[str, Any]:
        if self._is_busy():
            return {"ok": False, "error": self._busy_message()}
        configured = (self.config.client_id or "").strip()
        requested = (client_id or "").strip()
        if requested and requested != configured:
            return {"ok": False, "error": "此版本只使用内置的 Microsoft Client ID，不能通过界面更换。"}
        cid = configured
        if not cid:
            return {"ok": False, "error": "此版本尚未配置 Microsoft Client ID，无法开始登录。"}

        def work() -> None:
            auth = MicrosoftAuthenticator(cid)
            device = auth.request_device_code()
            self._emit(
                {
                    "type": "login_code",
                    "user_code": device.user_code,
                    "verification_uri": device.verification_uri,
                    "message": device.message,
                    "client_id": cid,
                }
            )
            self._message(f"请在浏览器输入代码 {device.user_code} 完成 Microsoft 授权")
            try:
                webbrowser.open(device.verification_uri)
            except Exception:
                pass
            cancel = threading.Event()
            self._login_cancel = cancel
            try:
                session = auth.complete_device_login(device, cancel_event=cancel)
            finally:
                self._login_cancel = None
            store = AccountStore(self.paths)
            record = store.add_account(
                uuid=session.profile.uuid,
                name=session.profile.name,
                client_id=session.client_id,
                refresh_token=session.microsoft_refresh_token,
                xuid=session.xuid,
            )
            self._message(f"登录成功：{record.name}（{record.uuid}）")
            self._emit(
                {
                    "type": "login_success",
                    "account": self._account_payload(record, record.uuid),
                }
            )

        result = self._start_task("登录正版账号", work)
        return result

    def cancel_login(self) -> dict[str, Any]:
        cancel = self._login_cancel
        if cancel is None:
            return {"ok": False, "error": "当前没有正在等待的登录。"}
        cancel.set()
        return {"ok": True}

    def remove_account(self, uuid: str) -> dict[str, Any]:
        if self._is_busy():
            return {"ok": False, "error": self._busy_message()}
        try:
            AccountStore(self.paths).remove_account(uuid)
            return {"ok": True}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def set_active_account(self, uuid: str) -> dict[str, Any]:
        if self._is_busy():
            return {"ok": False, "error": self._busy_message()}
        try:
            AccountStore(self.paths).set_active(uuid)
            return {"ok": True}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------ 启动
    def _ensure_java(self, version_data: Mapping[str, Any]) -> Any:
        mirror = self._mirror()
        return resolve_java_for_version(
            version_data,
            self.paths,
            self.config,
            mirror,
            allow_download=True,
            workers=self.config.max_workers,
            progress=self._progress_callback("Java 环境"),
        )

    def launch(self, version_id: str) -> dict[str, Any]:
        version_id = (version_id or "").strip()
        if not version_id:
            return {"ok": False, "error": "没有选择要启动的版本。"}
        if self._is_busy():
            return {"ok": False, "error": self._busy_message()}

        def work() -> None:
            paths = self.paths
            config = self.config
            game_dir = self._game_dir
            version_data, chain_ids = load_local_version_chain(game_dir, version_id)
            self._message(f"准备启动：{version_id}")
            java = self._ensure_java(version_data)
            self._java_cache = None
            self._message(f"Java：{java.major}（{java.version}）")
            store = AccountStore(paths)
            record = store.active_account()
            if record is None:
                raise RuntimeError("还没有登录正版账号。请先在“账号”页面完成 Microsoft 登录。")
            self._message(f"正在刷新正版会话：{record.name}")
            refresh_token = store.decrypt_refresh_token(record)
            auth = MicrosoftAuthenticator(record.client_id)
            session = auth.login_with_refresh_token(refresh_token)
            store.update_tokens(
                record.uuid,
                session.microsoft_refresh_token,
                xuid=session.xuid,
                name=session.profile.name,
            )
            self._message("正版会话已刷新")
            plan = build_launch_plan(
                version_id=version_id,
                version_data=version_data,
                chain_ids=chain_ids,
                game_dir=game_dir,
                java=java,
                session=session,
                config=config,
            )
            process = launch_game(plan, paths)
            self._game_processes.append(process)
            self._emit(
                {
                    "type": "launch_started",
                    "version_id": version_id,
                    "pid": process.pid,
                    "log_path": str(process.log_path),
                }
            )
            self._message(f"游戏已启动：{version_id}（PID {process.pid}）")

            def monitor() -> None:
                try:
                    exit_code = process.wait()
                except Exception:
                    exit_code = -1
                self._emit(
                    {
                        "type": "launch_exit",
                        "version_id": version_id,
                        "code": exit_code,
                        "log_path": str(process.log_path),
                    }
                )
                self._write_log(f"游戏退出：{version_id}，退出码 {exit_code}")

            threading.Thread(target=monitor, daemon=True, name="mz-game-monitor").start()

        return self._start_task("启动游戏", work)

    # ------------------------------------------------------------------ 日志
    def get_activity_log(self) -> dict[str, Any]:
        with self._lock:
            lines = list(self._activity)
        return {"ok": True, "text": "\n".join(lines)}

    def get_game_log(self) -> dict[str, Any]:
        try:
            candidates = sorted(
                (path for path in self.paths.logs_dir.glob("game-*.log") if path.is_file()),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )
            if not candidates:
                return {"ok": True, "name": None, "text": "", "files": []}
            latest = candidates[0]
            raw = latest.read_bytes()
            return {
                "ok": True,
                "name": latest.name,
                "text": raw[-64 * 1024 :].decode("utf-8", errors="replace"),
                "files": [path.name for path in candidates[:20]],
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def open_directory(self, kind: str) -> dict[str, Any]:
        mapping = {
            "root": self.paths.root,
            "data": self.paths.data_dir,
            "logs": self.paths.logs_dir,
            "game": self._game_dir,
            "runtime": self.paths.runtime_dir,
            "cache": self.paths.cache_dir,
            "docs": self.paths.root / "docs",
            "design": self.paths.design_dir,
        }
        target = mapping.get((kind or "").lower())
        if target is None:
            return {"ok": False, "error": f"未知目录类型: {kind}"}
        try:
            target.mkdir(parents=True, exist_ok=True)
            if hasattr(os, "startfile"):
                os.startfile(str(target))  # type: ignore[attr-defined]
            else:
                webbrowser.open(target.as_uri())
            return {"ok": True}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------ 设置
    def save_settings(self, values: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(values, Mapping):
            return {"ok": False, "error": "设置数据格式不正确。"}
        if self._is_busy():
            return {"ok": False, "error": self._busy_message()}
        if "client_id" in values:
            current_client_id = (self.config.client_id or "").strip()
            requested_client_id = values.get("client_id")
            if isinstance(requested_client_id, str):
                requested_client_id = requested_client_id.strip()
            if (requested_client_id or None) != (current_client_id or None):
                return {"ok": False, "error": "正式版不允许通过设置修改 Microsoft Client ID。"}
        try:
            data = asdict(self.config)
            allowed = set(data)
            for key, value in values.items():
                if key in allowed:
                    data[key] = value

            game_dir = str(data.get("game_dir") or "").strip()
            if not game_dir:
                return {"ok": False, "error": "游戏目录不能为空。"}
            game_path = Path(game_dir).expanduser()
            if not game_path.is_absolute():
                game_path = self.paths.root / game_path
            game_path = game_path.resolve()
            drive = game_path.drive.rstrip(":\\").upper()
            if os.name == "nt" and drive == "C":
                return {"ok": False, "error": "为了遵守“不写 C 盘”的要求，游戏目录不能设置在 C 盘。"}
            data["game_dir"] = str(game_path)

            source = str(data.get("download_source") or "").lower()
            if source not in ("bmclapi", "official"):
                return {"ok": False, "error": "下载源只能是 bmclapi 或 official。"}
            data["download_source"] = source

            mirror_base = str(data.get("mirror_base") or "").strip()
            if not mirror_base.startswith(("http://", "https://")):
                return {"ok": False, "error": "镜像地址必须是 http(s) 地址。"}
            data["mirror_base"] = mirror_base

            for key in ("fallback_official", "java_prefer_managed"):
                if not isinstance(data.get(key), bool):
                    return {"ok": False, "error": f"{key} 必须是布尔值。"}

            workers = data.get("max_workers")
            if not isinstance(workers, int) or isinstance(workers, bool) or not (1 <= workers <= 64):
                return {"ok": False, "error": "并发线程数必须是 1 到 64 的整数。"}
            memory = data.get("memory_mb")
            if not isinstance(memory, int) or isinstance(memory, bool) or not (256 <= memory <= 65536):
                return {"ok": False, "error": "内存必须是 256 到 65536 的整数。"}

            java_path = data.get("java_path")
            if java_path is not None and not isinstance(java_path, str):
                return {"ok": False, "error": "Java 路径格式不正确。"}
            data["java_path"] = (java_path or "").strip() or None

            client_id = data.get("client_id")
            if client_id is not None and not isinstance(client_id, str):
                return {"ok": False, "error": "Client ID 格式不正确。"}
            data["client_id"] = (client_id or "").strip() or None

            for key in ("width", "height"):
                value = data.get(key)
                if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 1):
                    return {"ok": False, "error": f"{key} 必须是正整数或空。"}
            if (data.get("width") is None) != (data.get("height") is None):
                return {"ok": False, "error": "窗口宽度和高度必须同时设置或同时为空。"}

            extra = data.get("extra_jvm_args")
            if isinstance(extra, str):
                extra = [line.strip() for line in extra.splitlines() if line.strip()]
            if not isinstance(extra, list) or not all(isinstance(item, str) for item in extra):
                return {"ok": False, "error": "额外 JVM 参数必须是字符串列表。"}
            data["extra_jvm_args"] = extra

            new_config = Config(**data)
            new_config.save(self.paths)
            self.config = new_config
            self._java_cache = None
            self._config_error = None
            return {"ok": True, "config": asdict(new_config)}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
