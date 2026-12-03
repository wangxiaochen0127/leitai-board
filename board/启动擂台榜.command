#!/bin/bash
# 双击运行：启动同步程序并打开擂台榜大屏（应用打不开时用这个）
cd "$(dirname "$0")"
PY=""
for p in "$HOME"/.workbuddy/binaries/python/versions/*/bin/python3 /opt/homebrew/bin/python3 /usr/local/bin/python3 /Library/Frameworks/Python.framework/Versions/Current/bin/python3 /usr/bin/python3; do
  [ -x "$p" ] && "$p" -c 'import http.server, json' >/dev/null 2>&1 && { PY="$p"; break; }
done
if [ -z "$PY" ] && command -v python3 >/dev/null 2>&1 && python3 -c 'import http.server' >/dev/null 2>&1; then PY="$(command -v python3)"; fi
if [ -z "$PY" ]; then
  echo "这台电脑还没有可用的 Python 3。"
  echo "装上 WorkBuddy 并让它运行一次任务（它自带 Python），或到 https://www.python.org/downloads/ 下载安装后，再双击本文件。"
  read -n 1 -s -r -p "按任意键关闭"
  exit 1
fi
echo "这个窗口请保持打开（可以最小化），关掉就停止了。"
echo
"$PY" sync_server.py
echo
read -n 1 -s -r -p "按任意键关闭窗口"
