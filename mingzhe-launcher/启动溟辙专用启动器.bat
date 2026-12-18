@echo off
setlocal
set "ROOT=F:\MingZheLauncher"
set "TEMP=%ROOT%\tmp"
set "TMP=%ROOT%\tmp"
set "PYTHONDONTWRITEBYTECODE=1"
set "WEBVIEW2_USER_DATA_FOLDER=%ROOT%\data\webview"
cd /d "%ROOT%"
if not exist "%ROOT%\.venv\Scripts\pythonw.exe" (
  echo 找不到 F 盘虚拟环境中的界面运行环境。
  echo 请确认 F:\MingZheLauncher\.venv 存在。
  pause
  exit /b 1
)
start "" "%ROOT%\.venv\Scripts\pythonw.exe" -m mclauncher.ui.app
endlocal
