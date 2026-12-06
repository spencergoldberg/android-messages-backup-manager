@echo off
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_windows.ps1" %*
if %errorlevel% neq 0 (
  echo.
  echo Installation failed. See message above.
  pause
  exit /b %errorlevel%
)
pause
