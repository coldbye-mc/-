@echo off
setlocal
set "ROOT=F:\MingZheLauncher"
set "TEMP=%ROOT%\tmp"
set "TMP=%ROOT%\tmp"
set "PYTHONDONTWRITEBYTECODE=1"
set "WEBVIEW2_USER_DATA_FOLDER=%ROOT%\data\webview"
set "MZ_UI_DEBUG=1"
cd /d "%ROOT%"
"%ROOT%\.venv\Scripts\python.exe" -m mclauncher.ui.app
echo.
echo 启动器已退出，退出码 %ERRORLEVEL%。
pause
endlocal
