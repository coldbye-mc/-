r"""应用目录约定。

所有启动器主动产生的文件都放在一个应用根目录下，默认是
``F:\MingZheLauncher``。测试或便携运行时可以用环境变量
``MZ_LAUNCHER_HOME`` 覆盖它。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ENV_HOME = "MZ_LAUNCHER_HOME"


def detect_app_root() -> Path:
    """返回当前应用根目录。"""
    env = os.environ.get(ENV_HOME)
    if env:
        return Path(env).expanduser().resolve()
    if getattr(sys, "frozen", False) and getattr(sys, "executable", None):
        return Path(sys.executable).resolve().parent
    # mclauncher/core/paths.py -> 上两级就是项目根目录
    return Path(__file__).resolve().parents[2]


class AppPaths:
    """启动器使用的全部目录。默认全部位于 F 盘。"""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root).expanduser().resolve() if root else detect_app_root()

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def config_file(self) -> Path:
        return self.data_dir / "config.json"

    @property
    def cache_dir(self) -> Path:
        return self.root / "cache"

    @property
    def tmp_dir(self) -> Path:
        return self.root / "tmp"

    @property
    def runtime_dir(self) -> Path:
        return self.root / "runtime"

    @property
    def game_dir(self) -> Path:
        return self.root / "game"

    @property
    def design_dir(self) -> Path:
        return self.root / "design"

    def ensure(self) -> "AppPaths":
        """创建应用自身需要的目录，不会读取或复用任何已有游戏目录。"""
        for directory in (
            self.root,
            self.data_dir,
            self.logs_dir,
            self.cache_dir,
            self.tmp_dir,
            self.runtime_dir,
            self.game_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        return self

    def configure_temp_env(self) -> None:
        """把本进程及其子进程的临时目录指向 F 盘的项目目录。"""
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        for key in ("TMP", "TEMP", "TMPDIR"):
            os.environ[key] = str(self.tmp_dir)
