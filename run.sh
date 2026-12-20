#!/usr/bin/env bash
# 启动 SOCKS(4/5) -> HTTP CONNECT 桥，供 Meteor Client 接 DevSidecar。
#
#   ./run.sh                 后台运行，日志追加到 bridge.log
#   ./run.sh -f              前台运行（Ctrl-C 退出）
#   ./run.sh -p 7890         传任意 socks2http.py 参数
#   ./run.sh -f --listen 0.0.0.0   允许局域网内其它机器（如 Windows 上的 MC）使用
set -euo pipefail
cd "$(dirname "$0")"

PY="${PYTHON:-python3}"
FORE=0
ARGS=()
for a in "$@"; do
    case "$a" in
        -f|--foreground) FORE=1 ;;
        *) ARGS+=("$a") ;;
    esac
done

if [ "$FORE" = 1 ]; then
    exec "$PY" -u socks2http.py "${ARGS[@]}"
fi

nohup "$PY" -u socks2http.py "${ARGS[@]}" >> bridge.log 2>&1 &
PID=$!
sleep 0.8
if ! kill -0 "$PID" 2>/dev/null; then
    echo "启动失败，最近的日志：" >&2
    tail -n 15 bridge.log >&2
    exit 1
fi
echo "已启动，PID $PID。日志：$(pwd)/bridge.log"
ss -tlnp 2>/dev/null | grep -E ':(1080)\b' || true
