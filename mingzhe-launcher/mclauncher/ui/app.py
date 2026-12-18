"""创建 pywebview 桌面窗口。"""

from __future__ import annotations

import base64
import os
import sys
from pathlib import Path
from typing import Any

from .. import DISPLAY_NAME
from ..core.paths import AppPaths
from .controller import AppController


def _show_error(message: str, title: str = DISPLAY_NAME) -> None:
    try:
        if os.name == "nt":
            import ctypes

            ctypes.windll.user32.MessageBoxW(0, message, title, 0x10)
            return
    except Exception:
        pass
    print(message, file=sys.stderr)


def _build_html(paths: AppPaths, html_dir: Path | None = None) -> str:
    asset_dir = Path(__file__).with_name("web")
    index_dir = html_dir or asset_dir
    index = (index_dir / "index.html").read_text(encoding="utf-8")
    styles = (asset_dir / "styles.css").read_text(encoding="utf-8")
    script = (asset_dir / "app.js").read_text(encoding="utf-8")
    icon_path = paths.root / "assets" / "icon.png"
    icon_uri = ""
    try:
        if icon_path.is_file():
            data = base64.b64encode(icon_path.read_bytes()).decode("ascii")
            icon_uri = "data:image/png;base64," + data
    except OSError:
        icon_uri = ""
    return (
        index.replace("__MZ_STYLES__", styles)
        .replace("__MZ_SCRIPT__", script)
        .replace("__MZ_ICON__", icon_uri)
    )


def run_window(
    paths: AppPaths,
    controller: Any,
    *,
    title: str = DISPLAY_NAME,
    html_dir: Path | None = None,
    storage_name: str = "webview",
    app_id: str = "MingZheLauncher",
) -> int:
    paths.configure_temp_env()
    web_data = paths.data_dir / storage_name
    web_data.mkdir(parents=True, exist_ok=True)
    # WebView2 会把缓存、用户数据和临时文件写到这个目录；强制放到 F 盘。
    os.environ["WEBVIEW2_USER_DATA_FOLDER"] = str(web_data)
    try:
        import webview
    except ImportError as exc:
        _show_error(
            "缺少图形界面依赖 pywebview。\n\n"
            "请使用 F:\\MingZheLauncher\\.venv\\Scripts\\python.exe 运行，"
            "或重新安装界面依赖。\n\n"
            f"详细信息：{exc}",
            title,
        )
        return 1

    try:
        html = _build_html(paths, html_dir)
        icon_path = paths.root / "assets" / "icon.ico"
        if os.name == "nt":
            try:
                import ctypes

                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
            except Exception:
                pass
        window = webview.create_window(
            title,
            html=html,
            js_api=controller,
            width=1280,
            height=800,
            min_size=(1000, 660),
            resizable=True,
            background_color="#0b1016",
            text_select=True,
        )
        controller.window = window
        # js_api 生成器会递归遍历公开属性；不要让 pywebview 扫描 Window 对象及其 .NET 原生属性。
        window._serializable = False
        webview.start(
            icon=str(icon_path) if icon_path.is_file() else None,
            private_mode=False,
            storage_path=str(web_data),
            debug=bool(os.environ.get("MZ_UI_DEBUG")),
        )
        return 0
    except Exception as exc:  # noqa: BLE001
        _show_error(f"启动图形界面失败：{exc}", title)
        return 1


def main() -> int:
    paths = AppPaths().ensure()
    paths.configure_temp_env()
    try:
        controller = AppController(paths)
    except Exception as exc:  # noqa: BLE001
        _show_error(f"启动界面前加载配置失败：{exc}")
        return 1
    return run_window(
        paths,
        controller,
        title=DISPLAY_NAME,
        storage_name="webview",
        app_id="MingZheLauncher",
    )


if __name__ == "__main__":
    raise SystemExit(main())
