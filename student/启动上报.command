#!/bin/bash
# 双击运行（Mac）：用 WorkBuddy 自带的 Node 启动 token 上报程序
cd "$(dirname "$0")"
NODE=""
for p in "$HOME"/.workbuddy/binaries/node/versions/*/bin/node; do
  [ -x "$p" ] && NODE="$p"
done
if [ -z "$NODE" ] && command -v node >/dev/null 2>&1; then NODE="$(command -v node)"; fi
if [ -z "$NODE" ]; then
  echo "没找到可用的 Node。"
  echo "请先打开 WorkBuddy 让它完整运行一次任务（它会自动装好运行环境），再双击本文件。"
  read -n 1 -s -r -p "按任意键关闭"
  exit 1
fi
"$NODE" token-reporter.js
echo
read -n 1 -s -r -p "上报已停止。按任意键关闭窗口"
