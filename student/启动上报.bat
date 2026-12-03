@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "NODE="
for /d %%D in ("%USERPROFILE%\.workbuddy\binaries\node\versions\*") do (
  if exist "%%D\node.exe" set "NODE=%%D\node.exe"
  if exist "%%D\bin\node.exe" set "NODE=%%D\bin\node.exe"
)
if not defined NODE ( where node >nul 2>nul && set "NODE=node" )
if not defined NODE (
  echo 没找到可用的 Node。请先打开 WorkBuddy 让它完整运行一次任务，再双击本文件。
  pause
  exit /b 1
)
"%NODE%" token-reporter.js
echo.
echo 上报已停止。
pause
