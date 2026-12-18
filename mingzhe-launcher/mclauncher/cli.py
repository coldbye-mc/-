"""溟辙专用启动器的命令行入口（同时用于 M1/M2 的内核验收）。"""

from __future__ import annotations

import argparse
import sys
import time
import webbrowser
from dataclasses import replace
from pathlib import Path
from typing import Sequence

from . import DISPLAY_NAME, __version__
from .core.accounts import AccountError, AccountStore
from .core.config import Config, ConfigError
from .core.download import (
    DownloadCancelled,
    DownloadError,
    DownloadManager,
    DownloadProgress,
    task_is_satisfied,
)
from .core.installer import InstallError, build_install_plan, finalize_plan
from .core.launch import LaunchError, build_launch_plan, launch_game
from .core.loaders import LoaderError, install_loader, list_loader_versions
from .core.java import (
    JavaError,
    describe_java,
    detect_java_installations,
    download_runtime,
    resolve_java_for_version,
    runtime_component_for_major,
)
from .core.microsoft import MicrosoftAuthError, MicrosoftAuthenticator
from .core.mirror import FetchError, Mirror
from .core.paths import AppPaths
from .core.util import format_bytes
from .core.version import (
    VersionError,
    VersionService,
    list_installed_versions,
    load_local_version_chain,
    read_installed_version,
)

TYPE_LABELS = {
    "release": "正式版",
    "snapshot": "快照版",
    "old_beta": "旧测试版",
    "old_alpha": "旧版",
}


class _ConsoleProgress:
    def __init__(self, title: str = "下载") -> None:
        self.title = title
        self._last = 0.0
        self._shown = False

    def __call__(self, progress: DownloadProgress) -> None:
        now = time.monotonic()
        if self._shown and now - self._last < 0.5:
            return
        self._last = now
        self._shown = True
        line = (
            f"\r{self.title}: {progress.percent:5.1f}%  "
            f"文件 {progress.finished_files}/{progress.total_files}  "
            f"{format_bytes(progress.processed_bytes)}/{format_bytes(progress.total_bytes)}  "
            f"{format_bytes(progress.speed_bps)}/s"
        )
        sys.stdout.write(line)
        sys.stdout.flush()

    def done(self) -> None:
        if self._shown:
            sys.stdout.write("\n")
            sys.stdout.flush()
            self._shown = False


def _context(args: argparse.Namespace) -> tuple[AppPaths, Config, Mirror, Path]:
    paths = AppPaths().ensure()
    paths.configure_temp_env()
    config = Config.load(paths)
    source = getattr(args, "source", None) or config.download_source
    mirror = Mirror(
        source=source,
        mirror_base=config.mirror_base,
        fallback_official=config.fallback_official,
    )
    override = getattr(args, "game_dir", None)
    game_dir = Path(override).expanduser().resolve() if override else Path(config.game_dir)
    return paths, config, mirror, game_dir


def _print_stale_warning(service: VersionService) -> None:
    if service.used_stale_cache and service.last_warning:
        print(f"警告: {service.last_warning}", file=sys.stderr)


def _cmd_versions(args: argparse.Namespace) -> int:
    paths, config, mirror, game_dir = _context(args)
    service = VersionService(paths, mirror)
    manifest = service.load_manifest(refresh=args.refresh)
    _print_stale_warning(service)

    print(f"{DISPLAY_NAME} {__version__}")
    print(f"最新正式版: {manifest.latest_release}    最新快照: {manifest.latest_snapshot}")
    installed = set(list_installed_versions(game_dir))

    if args.type == "release":
        allowed = {"release"}
    elif args.type == "snapshot":
        allowed = {"snapshot"}
    elif args.type == "old":
        allowed = {"old_beta", "old_alpha"}
    else:
        allowed = None
    needle = (args.search or "").lower()

    entries = []
    for entry in manifest.versions:
        if allowed is not None and entry.type not in allowed:
            continue
        if needle and needle not in entry.id.lower():
            continue
        entries.append(entry)
        if args.limit and len(entries) >= args.limit:
            break

    if not entries:
        print("没有符合条件的版本。")
        return 0
    print(f"游戏目录: {game_dir}")
    print(f"{'ID':<18} {'类型':<8} {'发布日期':<12} 状态")
    for entry in entries:
        label = TYPE_LABELS.get(entry.type, entry.type)
        date = entry.release_time[:10] if entry.release_time else "-"
        marker = "已安装" if entry.id in installed else ""
        print(f"{entry.id:<18} {label:<8} {date:<12} {marker}")
    return 0


def _cmd_installed(args: argparse.Namespace) -> int:
    paths, config, mirror, game_dir = _context(args)
    versions = list_installed_versions(game_dir)
    print(f"游戏目录: {game_dir}")
    if not versions:
        print("还没有安装任何版本。")
        return 0
    for version_id in versions:
        try:
            data = read_installed_version(game_dir, version_id)
        except VersionError as exc:
            print(f"{version_id}  (读取失败: {exc})")
            continue
        parent = data.get("inheritsFrom")
        base_data = data
        if isinstance(parent, str) and parent:
            try:
                base_data = read_installed_version(game_dir, parent)
            except VersionError:
                base_data = data
        raw_type = str(data.get("type") or base_data.get("type") or "")
        version_type = TYPE_LABELS.get(raw_type, raw_type)
        java_major = ((data.get("javaVersion") or base_data.get("javaVersion") or {}).get("majorVersion", "?"))
        extra = f" 继承 {parent}" if isinstance(parent, str) and parent else ""
        print(f"{version_id}  {version_type}  Java {java_major}{extra}")
    return 0


def _cmd_install(args: argparse.Namespace) -> int:
    paths, config, mirror, game_dir = _context(args)
    workers = args.workers if args.workers is not None else config.max_workers
    if workers < 1:
        raise ValueError("--workers 必须大于 0")
    if args.dry_run and args.loader:
        raise ValueError("--dry-run 暂不支持与 --loader 同时使用；先 dry-run 原版，或直接执行集成安装。")
    if args.loader_version and not args.loader:
        raise ValueError("--loader-version 需要配合 --loader 使用。")

    service = VersionService(paths, mirror)
    manifest = service.load_manifest(refresh=args.refresh)
    _print_stale_warning(service)
    requested = VersionService.resolve_version_id(manifest, args.version)
    entry = VersionService.find_entry(manifest, requested)
    fetched = service.fetch_version_json(entry)

    print(f"{DISPLAY_NAME} {__version__}")
    print(f"目标版本: {entry.id} ({TYPE_LABELS.get(entry.type, entry.type)})")
    print(f"游戏目录: {game_dir} (全新目录，不复用任何现有 .minecraft)")
    print(f"下载源: {'BMCLAPI 镜像，失败回退官方' if mirror.source == 'bmclapi' else '仅官方源'}")

    plan = build_install_plan(
        entry.id,
        fetched.data,
        game_dir,
        mirror,
        raw_version_json=fetched.raw,
        fetch_missing_asset_index=True,
    )
    print(f"安装计划: {plan.file_count} 个文件，{format_bytes(plan.total_bytes)}")
    if args.dry_run:
        missing = [task for task in plan.tasks if not task_is_satisfied(task)]
        missing_bytes = sum(task.size or 0 for task in missing)
        print(f"dry-run: 已就绪 {plan.file_count - len(missing)} 个，需下载 {len(missing)} 个 / {format_bytes(missing_bytes)}")
        return 0

    manager = DownloadManager(workers=workers, timeout=20.0, attempts_per_url=2)
    progress = _ConsoleProgress("下载")
    try:
        summary = manager.download(plan.tasks, progress=progress)
    finally:
        progress.done()
    finalize_plan(plan)
    print(
        f"版本文件已安装: {entry.id}；"
        f"新下载 {summary.completed_files} 个，已存在 {summary.skipped_files} 个，"
        f"共 {format_bytes(summary.total_bytes)}，用时 {summary.elapsed:.1f} 秒"
    )

    if args.skip_java:
        print("已按 --skip-java 跳过 Java 环境检查。")
    else:
        java_progress = _ConsoleProgress("Java 运行时")
        try:
            java = resolve_java_for_version(
                fetched.data,
                paths,
                config,
                mirror,
                allow_download=True,
                workers=workers,
                progress=java_progress,
            )
        except JavaError as exc:
            print(f"版本文件已安装，但 Java 环境自动配置失败: {exc}", file=sys.stderr)
            return 1
        finally:
            java_progress.done()
        print(f"Java 环境: {describe_java(java)}")

    if args.loader:
        loader_progress = _ConsoleProgress("加载器")
        def loader_status(message: str) -> None:
            loader_progress.done()
            print(message, flush=True)

        try:
            result = install_loader(
                args.loader,
                entry.id,
                args.loader_version,
                paths=paths,
                service=service,
                mirror=mirror,
                game_dir=game_dir,
                config=config,
                manager=manager,
                progress=loader_progress,
                log=loader_status,
            )
        finally:
            loader_progress.done()
        print(
            f"加载器安装完成: {entry.id} + {result.kind} {result.loader_version}"
            f" -> 版本 {result.version_id}"
        )

    print("安装完成。")
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    paths, config, mirror, game_dir = _context(args)
    version_data = read_installed_version(game_dir, args.version)
    plan = build_install_plan(
        args.version,
        version_data,
        game_dir,
        mirror,
        raw_version_json=None,
        fetch_missing_asset_index=False,
    )
    missing = [task for task in plan.tasks if not task_is_satisfied(task)]
    print(f"校验版本: {args.version}    文件: {plan.file_count}    总计: {format_bytes(plan.total_bytes)}")
    if missing:
        print(f"缺失或损坏 {len(missing)} 个文件，约 {format_bytes(sum(task.size or 0 for task in missing))}:")
        for task in missing[:20]:
            print(f"  - {task.label or task.dest}")
        if len(missing) > 20:
            print(f"  ... 还有 {len(missing) - 20} 个")
        print("重新执行 install 可补齐。")
        return 1
    print("校验通过，所有文件均存在且通过 SHA1/大小检查。")
    return 0


def _cmd_java_list(args: argparse.Namespace) -> int:
    paths, config, mirror, game_dir = _context(args)
    infos = detect_java_installations(paths)
    print(f"{DISPLAY_NAME} Java 环境")
    print(f"运行时目录: {paths.runtime_dir}")
    if not infos:
        print("没有检测到可用的 Java。安装版本时会自动下载官方运行时。")
        return 0
    for info in infos:
        print("  " + describe_java(info))
    return 0


def _cmd_java_install(args: argparse.Namespace) -> int:
    paths, config, mirror, game_dir = _context(args)
    target = args.target.strip()
    if target.isdigit():
        component = runtime_component_for_major(mirror, int(target))
    else:
        component = target
    if not component:
        raise ValueError("请提供 Java 主版本号或运行时组件名")
    workers = args.workers if args.workers is not None else config.max_workers
    progress = _ConsoleProgress(f"Java 运行时 {component}")
    try:
        info = download_runtime(component, paths, mirror, workers=workers, progress=progress)
    finally:
        progress.done()
    print(f"Java 运行时已就绪: {describe_java(info)}")
    return 0


def _cmd_where(args: argparse.Namespace) -> int:
    paths, config, mirror, game_dir = _context(args)
    print(f"应用根目录: {paths.root}")
    print(f"配置文件: {paths.config_file}")
    print(f"游戏目录: {game_dir}")
    print(f"Java 运行时目录: {paths.runtime_dir}")
    print(f"缓存目录: {paths.cache_dir}")
    print(f"下载源: {mirror.source}")
    return 0


def _cmd_loader_list(args: argparse.Namespace) -> int:
    paths, config, mirror, game_dir = _context(args)
    versions = list_loader_versions(args.loader_type, args.mc_version, mirror)
    if not versions:
        print(f"{args.loader_type} 在 {args.mc_version} 上没有可用版本。")
        return 0
    print(f"{args.loader_type} 可用于 {args.mc_version}: {len(versions)} 个版本")
    shown = versions if args.limit <= 0 else versions[: args.limit]
    for version in shown:
        stable = "稳定" if version.stable else "测试"
        print(f"  {version.version:<18} {stable}")
    if len(shown) < len(versions):
        print(f"  …… 还有 {len(versions) - len(shown)} 个")
    return 0


def _cmd_loader_install(args: argparse.Namespace) -> int:
    paths, config, mirror, game_dir = _context(args)
    workers = args.workers if args.workers is not None else config.max_workers
    if workers < 1:
        raise ValueError("--workers 必须大于 0")
    service = VersionService(paths, mirror)
    manager = DownloadManager(workers=workers, timeout=20.0, attempts_per_url=2)
    progress = _ConsoleProgress("下载")

    def status(message: str) -> None:
        progress.done()
        print(message, flush=True)

    try:
        result = install_loader(
            args.loader_type,
            args.mc_version,
            args.loader_version,
            paths=paths,
            service=service,
            mirror=mirror,
            game_dir=game_dir,
            config=config,
            manager=manager,
            progress=progress,
            log=status,
        )
    finally:
        progress.done()
    print(
        f"加载器安装完成: {args.mc_version} + {result.kind} {result.loader_version}"
        f" -> 版本 {result.version_id}"
    )
    if args.skip_java:
        print("已按 --skip-java 跳过 Java 环境检查。")
    else:
        merged, _ = load_local_version_chain(game_dir, result.version_id)
        java_progress = _ConsoleProgress("Java 运行时")
        try:
            java = resolve_java_for_version(
                merged,
                paths,
                config,
                mirror,
                allow_download=True,
                workers=workers,
                progress=java_progress,
            )
        except JavaError as exc:
            print(f"加载器文件已安装，但 Java 环境自动配置失败: {exc}", file=sys.stderr)
            return 1
        finally:
            java_progress.done()
        print(f"Java 环境: {describe_java(java)}")
    return 0


def _cmd_launch(args: argparse.Namespace) -> int:
    paths, config, mirror, game_dir = _context(args)
    overrides = {}
    if args.memory_mb is not None:
        if not (256 <= args.memory_mb <= 65536):
            raise ValueError("--memory-mb 必须在 256 到 65536 之间")
        overrides["memory_mb"] = args.memory_mb
    if args.width is not None or args.height is not None:
        if not args.width or not args.height:
            raise ValueError("--width 和 --height 必须同时提供")
        overrides["width"] = args.width
        overrides["height"] = args.height
    launch_config = replace(config, **overrides) if overrides else config

    version_data, chain_ids = load_local_version_chain(game_dir, args.version)
    print(f"版本: {args.version}    游戏目录: {game_dir}")

    java_progress = _ConsoleProgress("Java 运行时")
    try:
        java = resolve_java_for_version(
            version_data,
            paths,
            launch_config,
            mirror,
            allow_download=True,
            workers=launch_config.max_workers,
            progress=java_progress,
        )
    finally:
        java_progress.done()
    print(f"Java: {describe_java(java)}")

    store = AccountStore(paths)
    record = store.active_account()
    if record is None:
        print("错误: 还没有登录正版账号。请先运行 login 完成 Microsoft 正版登录。", file=sys.stderr)
        return 2
    refresh_token = store.decrypt_refresh_token(record)
    print(f"正在刷新账号登录状态: {record.name} ({record.uuid})")
    auth = MicrosoftAuthenticator(record.client_id)
    session = auth.login_with_refresh_token(refresh_token)
    store.update_tokens(
        record.uuid,
        session.microsoft_refresh_token,
        xuid=session.xuid,
        name=session.profile.name,
    )
    print(f"正版会话就绪: {session.profile.name} ({session.profile.uuid})")

    plan = build_launch_plan(
        version_id=args.version,
        version_data=version_data,
        chain_ids=chain_ids,
        game_dir=game_dir,
        java=java,
        session=session,
        config=launch_config,
    )
    process = launch_game(plan, paths)
    print(f"游戏已启动: PID {process.pid}    日志: {process.log_path}")
    if args.no_wait:
        return 0
    exit_code = process.wait()
    print(f"游戏已退出，退出码: {exit_code}")
    if exit_code != 0:
        tail = process.read_log_tail()
        if tail.strip():
            print("---- 日志末尾 ----")
            print(tail[-4000:])
    return 0 if exit_code == 0 else 1


def _cmd_login(args: argparse.Namespace) -> int:
    paths, config, mirror, game_dir = _context(args)
    client_id = (args.client_id or config.client_id or "").strip()
    if not client_id:
        print("错误: 缺少 Microsoft 应用 Client ID。", file=sys.stderr)
        print("请先在 Microsoft Entra 注册应用取得 Client ID，并完成 Minecraft AppID 审核；", file=sys.stderr)
        print("也可以用 --client-id 传入。", file=sys.stderr)
        return 2
    if args.client_id and args.client_id.strip() != config.client_id:
        config.client_id = client_id
        config.save(paths)

    try:
        auth = MicrosoftAuthenticator(client_id)
        device = auth.request_device_code()
    except MicrosoftAuthError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1

    print(f"请在浏览器打开: {device.verification_uri}")
    print(f"输入代码: {device.user_code}")
    print("等待 Microsoft 授权……按 Ctrl+C 取消。")
    if not args.no_browser:
        try:
            webbrowser.open(device.verification_uri)
        except Exception:
            pass
    try:
        session = auth.complete_device_login(device)
    except MicrosoftAuthError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已取消登录。", file=sys.stderr)
        return 130

    store = AccountStore(paths)
    try:
        record = store.add_account(
            uuid=session.profile.uuid,
            name=session.profile.name,
            client_id=session.client_id,
            refresh_token=session.microsoft_refresh_token,
            xuid=session.xuid,
        )
    except AccountError as exc:
        print(f"错误: 登录成功但保存账号失败: {exc}", file=sys.stderr)
        return 1
    print(f"登录成功: {record.name} ({record.uuid})")
    print("刷新令牌已用 Windows DPAPI 加密保存到 F 盘账号文件。")
    return 0


def _cmd_accounts_list(args: argparse.Namespace) -> int:
    paths, config, mirror, game_dir = _context(args)
    store = AccountStore(paths)
    try:
        accounts = store.list_accounts()
        active = store.active_account()
    except AccountError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    if not accounts:
        print("还没有保存正版账号。先运行 login 登录。")
        return 0
    active_uuid = active.uuid if active else None
    print(f"已保存账号: {len(accounts)} 个")
    for record in accounts:
        marker = "*" if record.uuid == active_uuid else " "
        print(f"{marker} {record.name}  {record.uuid}  Client ID: {record.client_id}")
    return 0


def _cmd_accounts_remove(args: argparse.Namespace) -> int:
    paths, config, mirror, game_dir = _context(args)
    store = AccountStore(paths)
    try:
        store.remove_account(args.uuid)
    except AccountError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    print(f"已移除账号: {args.uuid}")
    return 0


def _configure_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, OSError):
            pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mclauncher",
        description=f"{DISPLAY_NAME} {__version__} 命令行（内核验收用）",
    )
    parser.add_argument("--version", action="version", version=f"{DISPLAY_NAME} {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    def add_source_flags(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--source", choices=("bmclapi", "official"), help="下载源覆盖（默认使用配置文件）")
        sub.add_argument("--game-dir", help="游戏目录覆盖（默认使用配置文件）")

    versions = subparsers.add_parser("versions", help="列出官方版本")
    add_source_flags(versions)
    versions.add_argument("--type", choices=("release", "snapshot", "old", "all"), default="release")
    versions.add_argument("--search", help="按版本 ID 搜索")
    versions.add_argument("--limit", type=int, default=30, help="最多显示多少条；<=0 表示全部")
    versions.add_argument("--refresh", action="store_true", help="强制刷新版本清单")
    versions.set_defaults(func=_cmd_versions)

    installed = subparsers.add_parser("installed", help="列出已安装的版本")
    installed.add_argument("--game-dir", help="游戏目录覆盖")
    installed.set_defaults(func=_cmd_installed)

    install = subparsers.add_parser("install", help="下载并安装一个原版版本")
    install.add_argument("version", help="版本 ID，或 latest / latest-release / latest-snapshot")
    add_source_flags(install)
    install.add_argument("--workers", type=int, help="下载线程数（默认取配置）")
    install.add_argument("--refresh", action="store_true", help="强制刷新版本清单")
    install.add_argument("--dry-run", action="store_true", help="只生成计划并显示需要下载多少文件，不写游戏文件")
    install.add_argument("--skip-java", action="store_true", help="跳过 Java 环境检查/自动下载")
    install.add_argument("--loader", choices=("fabric", "quilt", "forge", "neoforge"), help="安装原版后自动安装的 mod 加载器")
    install.add_argument("--loader-version", help="加载器版本；省略时选择最新稳定版")
    install.set_defaults(func=_cmd_install)

    verify = subparsers.add_parser("verify", help="校验已安装版本的文件")
    verify.add_argument("version")
    verify.add_argument("--game-dir", help="游戏目录覆盖")
    verify.set_defaults(func=_cmd_verify)

    launch = subparsers.add_parser("launch", help="用已登录的正版账号启动一个已安装版本")
    launch.add_argument("version")
    launch.add_argument("--game-dir", help="游戏目录覆盖")
    launch.add_argument("--memory-mb", type=int, help="最大内存（MB），默认取配置")
    launch.add_argument("--width", type=int, help="窗口宽度（需和 --height 同时提供）")
    launch.add_argument("--height", type=int, help="窗口高度（需和 --width 同时提供）")
    launch.add_argument("--no-wait", action="store_true", help="启动后立即返回，不等待游戏退出")
    launch.set_defaults(func=_cmd_launch)

    java = subparsers.add_parser("java", help="Java 环境管理")
    java_sub = java.add_subparsers(dest="java_command", required=True)
    java_list = java_sub.add_parser("list", help="列出检测到的 Java")
    java_list.add_argument("--game-dir", help="游戏目录覆盖")
    java_list.set_defaults(func=_cmd_java_list)
    java_install = java_sub.add_parser("install", help="从镜像下载官方 Java 运行时")
    java_install.add_argument("target", help="Java 主版本号（如 21）或运行时组件名（如 java-runtime-delta）")
    java_install.add_argument("--workers", type=int, help="下载线程数（默认取配置）")
    java_install.add_argument("--game-dir", help="游戏目录覆盖")
    java_install.add_argument("--source", choices=("bmclapi", "official"), help="下载源覆盖（默认使用配置文件）")
    java_install.set_defaults(func=_cmd_java_install)

    login = subparsers.add_parser("login", help="使用 Microsoft 正版账号登录（需要已审核的 Client ID）")
    login.add_argument("--client-id", help="Microsoft Entra 应用的 Application (client) ID；省略时使用配置")
    login.add_argument("--no-browser", action="store_true", help="不要自动打开浏览器")
    login.set_defaults(func=_cmd_login)

    accounts = subparsers.add_parser("accounts", help="查看或移除已保存的正版账号")
    accounts_sub = accounts.add_subparsers(dest="accounts_command", required=True)
    accounts_list = accounts_sub.add_parser("list", help="列出已保存账号")
    accounts_list.set_defaults(func=_cmd_accounts_list)
    accounts_remove = accounts_sub.add_parser("remove", help="移除一个保存的账号")
    accounts_remove.add_argument("uuid")
    accounts_remove.set_defaults(func=_cmd_accounts_remove)

    loader = subparsers.add_parser("loader", help="mod 加载器（Fabric / Quilt / Forge / NeoForge）")
    loader_sub = loader.add_subparsers(dest="loader_command", required=True)
    loader_list = loader_sub.add_parser("list", help="列出兼容的加载器版本")
    loader_list.add_argument("mc_version")
    loader_list.add_argument("--type", dest="loader_type", choices=("fabric", "quilt", "forge", "neoforge"), required=True)
    loader_list.add_argument("--limit", type=int, default=30, help="最多显示多少条；<=0 表示全部")
    add_source_flags(loader_list)
    loader_list.set_defaults(func=_cmd_loader_list)
    loader_install = loader_sub.add_parser("install", help="自动安装原版（如缺失）并安装加载器")
    loader_install.add_argument("mc_version")
    loader_install.add_argument("--type", dest="loader_type", choices=("fabric", "quilt", "forge", "neoforge"), required=True)
    loader_install.add_argument("--loader-version", help="加载器版本；省略时选择最新稳定版")
    add_source_flags(loader_install)
    loader_install.add_argument("--workers", type=int, help="下载线程数（默认取配置）")
    loader_install.add_argument("--skip-java", action="store_true", help="跳过 Java 环境检查/自动下载")
    loader_install.set_defaults(func=_cmd_loader_install)

    where = subparsers.add_parser("where", help="显示启动器使用的目录")
    where.add_argument("--game-dir", help="游戏目录覆盖")
    where.set_defaults(func=_cmd_where)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _configure_console()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = args.func(args)
        return int(result or 0)
    except DownloadCancelled as exc:
        print(f"已取消: {exc}", file=sys.stderr)
        return 130
    except KeyboardInterrupt:
        print("已中断。", file=sys.stderr)
        return 130
    except (ConfigError, VersionError, InstallError, LoaderError, JavaError, LaunchError, FetchError, DownloadError, MicrosoftAuthError, AccountError, OSError, ValueError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
