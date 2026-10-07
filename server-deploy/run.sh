#!/usr/bin/env bash
set -euo pipefail
umask 077
pids=()
cleanup() { trap - TERM INT EXIT; kill -TERM "${pids[@]}" 2>/dev/null || true; wait || true; }
trap cleanup TERM INT EXIT
Xvfb :99 -screen 0 1440x1000x24 -nolisten tcp & pids+=("$!")
for i in $(seq 1 50); do
  if xdpyinfo -display :99 >/dev/null 2>&1; then break; fi
  sleep .2
done
xdpyinfo -display :99 >/dev/null
openbox & pids+=("$!")
# VNC 只监听容器回环地址；唯一外部入口是带管理员认证的 Nginx。
x11vnc -display :99 -localhost -rfbport 5900 -nopw -forever -shared & pids+=("$!")
websockify --web=/usr/share/novnc/ 127.0.0.1:6080 127.0.0.1:5900 & pids+=("$!")
python /app/server_manager.py & pids+=("$!")
nginx -c /app/nginx.conf -g 'daemon off;' & pids+=("$!")
# 任一基础进程退出时结束整个容器，由 Docker 的重启策略恢复。
wait -n "${pids[@]}"
exit 1
