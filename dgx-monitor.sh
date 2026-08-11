#!/bin/bash
# =============================================================================
# DGX Spark 监控仪表盘 — 一键启动脚本
#
# 用法（git-bash / bash 环境）:
#   ./dgx-monitor.sh              # 交互菜单：根据运行状态动态给出可用选项
#   ./dgx-monitor.sh start-bg     # 后台启动
#   ./dgx-monitor.sh start-fg     # 前台启动（Ctrl+C 停止）
#   ./dgx-monitor.sh restart      # 重启（后台）
#   ./dgx-monitor.sh stop         # 停止
#   ./dgx-monitor.sh status       # 状态
# =============================================================================
set -euo pipefail

SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SELF"

PIDFILE="$SELF/.dgx-monitor.pid"
LOGFILE="$SELF/.dgx-monitor.log"

# 从 config.json（走 python）读取监听 host/port
get_listen() {
  python - "$SELF/config.json" <<'PY'
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as f:
        c = json.load(f)
    l = c.get("listen", {})
    print(f"{l.get('host', '127.0.0.1')} {l.get('port', 5000)}")
except Exception:
    print("127.0.0.1 5000")
PY
}

read_host() { get_listen | awk '{print $1}'; }
read_port() { get_listen | awk '{print $2}'; }

HOST="$(read_host)"
PORT="$(read_port)"
URL="http://${HOST}:${PORT}/api/overview"

# 是否有 pid 记录且进程存活
pid_alive() {
  [ -f "$PIDFILE" ] || return 1
  local pid
  pid="$(cat "$PIDFILE" 2>/dev/null || echo '')"
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}

# 服务是否真的可访问（HTTP 探活）
healthy() {
  curl -s -o /dev/null -w '%{http_code}' --max-time 3 "$URL" 2>/dev/null | grep -q '^2'
}

# 通过端口定位并清理可能残留的进程（Windows/git-bash 兜底）
kill_by_port() {
  local port="$1"
  # 用 python 跨平台探测端口进程（利用系统 netstat）
  python - "$port" <<'PY'
import os, re, subprocess, sys
port = sys.argv[1]
try:
    out = (subprocess.run(["netstat","-ano"], capture_output=True, text=True).stdout or "")
    pids=set()
    for line in out.splitlines():
        if line.lower().find("listening")<0: continue
        m=re.search(r":%s\s.*LISTENING\s+(\d+)"%re.escape(port), line)
        if m: pids.add(m.group(1).strip())
    for pid in pids:
        try:
            os.kill(int(pid), 9)
            print("已停止残留进程 PID", pid)
        except Exception as e:
            print("停止 PID", pid, "失败:", e)
except Exception as e:
    print("端口清理跳过:", e)
PY
}

start_background() {
  if pid_alive; then
    echo "!! 已有运行实例 (PID $(cat "$PIDFILE"))，请先 stop 或选择 restart。"
    return 1
  fi
  # 量：后台运行，日志留档
  nohup python app.py --host "$HOST" --port "$PORT" >> "$LOGFILE" 2>&1 &
  echo "$!" > "$PIDFILE"
  echo "==> 后台已启动 PID $(cat "$PIDFILE")，监听 ${HOST}:${PORT}"
  echo "    日志: $LOGFILE  (菜单/status 可查健康状态)"
  # 短暂等待确认起来
  sleep 3
  health 2>/dev/null || true
}

start_foreground() {
  if pid_alive; then
    echo "!! 已有后台运行实例 (PID $(cat "$PIDFILE"))，请先 stop。前台需无运行实例。"
    return 1
  fi
  echo "==> 前台启动（Ctrl+C 停止），监听 ${HOST}:${PORT}"
  exec python app.py --host "$HOST" --port "$PORT"
}

stop() {
  if pid_alive; then
    local pid pid2
    pid="$(cat "$PIDFILE")"
    echo "==> 停止 PID $pid"
    kill "$pid" 2>/dev/null || true
    sleep 2
    if kill -0 "$pid" 2>/dev/null; then
      echo "==> 进程未退出，强制结束..."
      kill -9 "$pid" 2>/dev/null || true
    fi
    rm -f "$PIDFILE"
    echo "==> 已停止（PID $pid），清理 PID 文件"
  else
    rm -f "$PIDFILE"
    echo "==> 无运行实例（PID 文件清理）"
  fi
  # 兜底：清理该端口残留
  kill_by_port "$PORT"
  echo "==> 停止完成"
}

status() {
  if pid_alive; then
    local pid code
    pid="$(cat "$PIDFILE")"
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "$URL" 2>/dev/null || echo 000)"
    echo "● 运行中: PID $pid, 地址 ${HOST}:${PORT}, /api/overview => ${code}"
  else
    echo "○ 未运行"
  fi
}

health() { status; }

menu() {
  local choice
  while true; do
    echo
    echo "========================="
    echo " DGX Spark 监控 启动器"
    echo " 监听: ${HOST}:${PORT}"
    echo "========================="
    if pid_alive; then
      echo " 当前: ● 运行中 (PID $(cat "$PIDFILE" 2>/dev/null || echo '?'))"
      echo "   1) 🔄 重启（后台）"
      echo "   2) ⏹ 停止"
      echo "   3) 📋 查看状态"
      echo "   0) 退出"
      hint="1-3"
    else
      echo " 当前: ○ 未运行"
      echo "   1) ▶ 前台启动（占用此终端）"
      echo "   2) ⚙ 后台启动"
      echo "   0) 退出"
      hint="1-2"
    fi
    read -r -p " 请选择 [$hint]: " choice
    case "$choice" in
      1) if pid_alive; then restart; else
           read -r -p " 前台或后台？(f=前台/b=后台): " m
           if [ "$m" = "b" ] || [ "$m" = "B" ]; then start_background; else start_foreground; fi
         fi ;;
      2) if pid_alive; then stop; else start_background; fi ;;
      3) if pid_alive; then status; else echo " (无效选项)"; fi ;;
      0|"") exit 0 ;;
      *) echo " (请输入有效数字)" ;;
    esac
  done
}

restart() {
  local pid="$(cat "$PIDFILE" 2>/dev/null || echo '')"
  echo "==> 重启实例 (旧 PID ${pid:-无})"
  stop
  sleep 1
  start_background
}

CMD="${1:-menu}"
case "$CMD" in
  menu|"")       menu ;;
  start-bg)      start_background ;;
  start-fg)      start_foreground ;;
  restart)       restart ;;
  stop)          stop ;;
  status)        status ;;
  *) echo "用法: $0 [start-bg|start-fg|restart|stop|status]"; exit 1 ;;
esac
