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

BIND_HOST="$(get_listen | awk '{print $1}')"
PORT="$(get_listen | awk '{print $2}')"

# ⚠️ 「监听地址」≠「访问地址」，两者必须分开：
#    - BIND_HOST 传给 app.py --host，0.0.0.0 表示监听所有网卡（合法）
#    - PROBE_HOST 用于 curl 探活，0.0.0.0 不是一个可路由的目标地址，
#      用它探活会得到 000（连接失败），把「健康」误判成「不健康」。
#      因此探活一律用回环地址；监听 0.0.0.0 时本机就是 127.0.0.1。
case "$BIND_HOST" in
  0.0.0.0|::|"*"|"") PROBE_HOST="127.0.0.1" ;;
  *)                  PROBE_HOST="$BIND_HOST" ;;
esac

URL="http://${PROBE_HOST}:${PORT}/api/overview"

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

# 端口是否已被占用（不关心是谁占的）
port_busy() {
  [ -n "$(port_owner 2>/dev/null)" ]
}

# 列出占用该端口的进程 PID（跨平台：netstat + tasklist/ps）
port_owner() {
  python - "$PORT" <<'PY'
import os, re, subprocess, sys

# 输出统一走 UTF-8 字节，避开中文 Windows 控制台默认 GBK 导致的
# UnicodeEncodeError（进程名里带非 GBK 字符时会让整段诊断输出崩掉）。
def out(s):
    try:
        sys.stdout.buffer.write((s + "\n").encode("utf-8", "replace"))
    except Exception:
        pass

port = sys.argv[1]
try:
    if os.name == "nt":
        raw = subprocess.run(["netstat", "-ano"], capture_output=True,
                             errors="replace").stdout
    else:
        raw = subprocess.run(["ss", "-lntp"], capture_output=True,
                             errors="replace").stdout
except Exception:
    sys.exit(0)

text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else (raw or "")

pids = []
for line in text.splitlines():
    if "listen" not in line.lower():
        continue
    # 端口后必须跟空白/行尾，避免 :5000 误配 :50001
    if not re.search(r":%s(?![\d])" % re.escape(port), line):
        continue
    if os.name == "nt":
        m = re.search(r"LISTENING\s+(\d+)", line)
        if m and m.group(1) not in pids:
            pids.append(m.group(1))
    else:
        m = re.search(r"pid=(\d+)", line)
        if m and m.group(1) not in pids:
            pids.append(m.group(1))

for pid in pids:
    name = "?"
    try:
        if os.name == "nt":
            t = subprocess.run(["tasklist", "/FI", "PID eq %s" % pid, "/NH"],
                               capture_output=True, errors="replace").stdout
            t = t.decode("utf-8", "replace") if isinstance(t, bytes) else (t or "")
            parts = t.split()
            if parts:
                name = parts[0]
        else:
            name = open("/proc/%s/comm" % pid).read().strip()
    except Exception:
        pass
    out("PID %s (%s)" % (pid, name))
PY
}

# 通过端口定位并清理可能残留的进程（Windows/git-bash 兜底）
kill_by_port() {
  local port="$1"
  # 用 python 跨平台探测端口进程（利用系统 netstat）
  python - "$port" <<'PY'
import os, re, subprocess, sys

def out(s):
    # 同上：走 UTF-8 字节输出，避开中文 Windows 控制台 GBK 编码崩溃
    try:
        sys.stdout.buffer.write((s + "\n").encode("utf-8", "replace"))
    except Exception:
        pass

port = sys.argv[1]
try:
    if os.name == "nt":
        raw = subprocess.run(["netstat", "-ano"], capture_output=True,
                             errors="replace").stdout
    else:
        raw = subprocess.run(["ss", "-lntp"], capture_output=True,
                             errors="replace").stdout
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else (raw or "")
    pids = set()
    killed_self = []
    for line in text.splitlines():
        if "listen" not in line.lower():
            continue
        # 端口号后不能再跟数字，避免 :5000 误配 :50001
        if not re.search(r":%s(?![\d])" % re.escape(port), line):
            continue
        if os.name == "nt":
            m = re.search(r"LISTENING\s+(\d+)", line)
        else:
            m = re.search(r"pid=(\d+)", line)
        if not m:
            continue
        pid = int(m.group(1))
        # 绝不杀自己/自己的父进程（git-bash 下 PID 空间与 Windows 不同，
        # 但同一进程组的误杀仍要防）
        if pid in (os.getpid(), os.getppid()):
            killed_self.append(pid)
            continue
        pids.add(pid)
    for pid in sorted(pids):
        try:
            os.kill(pid, 9)
            out("已停止残留进程 PID %d" % pid)
        except Exception as e:
            out("停止 PID %d 失败: %s" % (pid, e))
    if killed_self:
        out("跳过自身进程 %s" % killed_self)
except Exception as e:
    out("端口清理跳过: %s" % e)
PY
}

start_background() {
  if pid_alive; then
    echo "!! 已有运行实例 (PID $(cat "$PIDFILE"))，请先 stop 或选择 restart。"
    return 1
  fi
  # 启动前先确认端口没被别的进程占着，否则会「报已启动但实际没监听」
  if port_busy; then
    echo "!! 端口 ${PORT} 已被占用，无法启动。占用进程："
    port_owner
    echo "   请先释放端口（或改 config.json 的 listen.port）。"
    return 1
  fi

  : > "$LOGFILE"                      # 每次启动清空日志，便于定位本次失败原因
  nohup python app.py --host "$BIND_HOST" --port "$PORT" >> "$LOGFILE" 2>&1 &
  local pid="$!"
  echo "$pid" > "$PIDFILE"

  # 轮询等待真正可访问（最多 ~10s）。不能只看「进程还在」——进程可能
  # 起得来但端口没监听（依赖缺失、端口冲突等），那样会误报「已启动」。
  local i
  for i in $(seq 1 20); do
    if health; then
      echo "==> 后台已启动 PID ${pid}，地址 http://${PROBE_HOST}:${PORT}/"
      echo "    日志: $LOGFILE"
      echo "    可关闭本窗口，服务会继续在后台运行（用 stop 停止）。"
      return 0
    fi
    # 进程已经死了就不必再等
    if ! kill -0 "$pid" 2>/dev/null; then
      break
    fi
    sleep 0.5
  done

  # 启动失败：清理残留，打印日志末尾帮助定位
  echo "!! 启动失败：进程未能在 ${PORT} 端口提供服务。"
  kill -0 "$pid" 2>/dev/null && kill "$pid" 2>/dev/null || true
  rm -f "$PIDFILE"
  if [ -s "$LOGFILE" ]; then
    echo "---- 日志末尾 ----"
    tail -n 15 "$LOGFILE"
    echo "------------------"
  fi
  return 1
}

start_foreground() {
  if pid_alive; then
    echo "!! 已有后台运行实例 (PID $(cat "$PIDFILE"))，请先 stop。前台需无运行实例。"
    return 1
  fi
  if port_busy; then
    echo "!! 端口 ${PORT} 已被占用，无法前台启动。占用进程："
    port_owner
    return 1
  fi
  echo "==> 前台启动（Ctrl+C 停止），监听 ${BIND_HOST}:${PORT}"
  exec python app.py --host "$BIND_HOST" --port "$PORT"
}

stop() {
  if pid_alive; then
    local pid
    pid="$(cat "$PIDFILE")"
    echo "==> 停止 PID $pid"
    kill "$pid" 2>/dev/null || true
    # 轮询等待退出（最多 ~5s），不固定 sleep：慢机器上 2s 可能不够，
    # 会导致紧接着的 restart 撞上「端口仍被占用」。
    local i
    for i in $(seq 1 50); do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.1
    done
    if kill -0 "$pid" 2>/dev/null; then
      echo "==> 进程未退出，强制结束..."
      kill -9 "$pid" 2>/dev/null || true
      sleep 0.5
    fi
    rm -f "$PIDFILE"
    echo "==> 已停止（PID $pid），清理 PID 文件"
  else
    rm -f "$PIDFILE"
    echo "==> 无运行实例（PID 文件清理）"
  fi
  # 兜底：清理该端口残留（覆盖「进程还在但 PID 文件丢了」的情况）
  kill_by_port "$PORT"
  # 等端口真正释放，否则 restart 会立刻撞端口占用
  local j
  for j in $(seq 1 30); do
    port_busy || break
    sleep 0.1
  done
  if port_busy; then
    echo "!! 端口 ${PORT} 仍被占用："
    port_owner
    # 必须返回非 0：restart 紧接着要重新 bind，端口没释放就是失败。
    # 旧实现无论成败都返回 0，于是 restart 会「报重启成功」但实际没起来。
    return 1
  fi
  echo "==> 停止完成（端口 ${PORT} 已释放）"
  return 0
}

status() {
  if pid_alive; then
    local pid code
    pid="$(cat "$PIDFILE")"
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "$URL" 2>/dev/null || echo 000)"
    echo "● 运行中: PID $pid, 地址 ${PROBE_HOST}:${PORT}, /api/overview => ${code}"
  elif port_busy; then
    # PID 文件丢了但端口还在服务：说明有游离进程（手动 kill、异常退出后残留等），
    # 这种情况最容易被误判成「未运行」，从而又启一个撞端口。
    echo "⚠ 端口 ${PORT} 已被占用，但无 PID 记录（游离进程）："
    port_owner
    if healthy; then
      echo "  该端口响应正常，看起来就是本服务在跑。用 stop 可清理。"
    fi
  else
    echo "○ 未运行"
  fi
}

# 「启动探活」专用：必须做真实 HTTP 探活（见 start_background）。
#
# ⚠️ 这里**绝不能**写成 `health() { status; }`：status() 只负责「打印」，
#    它恒返回 0，于是 start_background 的探活循环第一轮就成功，即使进程
#    已经崩掉 / 端口从未监听也会报「已启动」。这正是 AGENTS.md 反复强调的
#    「不能只看进程还在」。判定必须落在 healthy()（curl 拿 HTTP 状态码）。
health() { healthy; }

# 「当前是否在运行」的判定：PID 记录存活 **或** 端口被占用。
# 只看 PID 文件会漏掉游离进程（PID 文件丢失但服务还在跑），
# 于是菜单给「启动」选项、点了却撞端口——这是最容易误导人的情形。
running_now() {
  pid_alive || port_busy
}

menu() {
  local choice
  while true; do
    echo
    echo "========================="
    echo " DGX Spark 监控 启动器"
    echo " 监听: ${BIND_HOST}:${PORT}"
    echo "========================="
    if running_now; then
      if pid_alive; then
        echo " 当前: ● 运行中 (PID $(cat "$PIDFILE" 2>/dev/null || echo '?'))"
      else
        echo " 当前: ● 运行中 (游离进程，无 PID 记录)"
      fi
      echo "   1) 🔄 重启（后台）"
      echo "   2) ⏹ 停止"
      echo "   3) 📋 查看状态"
      echo "   0) 退出"
      read -r -p " 请选择 [1-3]: " choice
      case "$choice" in
        1) restart ;;
        2) stop ;;
        3) status ;;
        0|"") exit 0 ;;
        *) echo " (请输入有效数字)" ;;
      esac
    else
      echo " 当前: ○ 未运行"
      echo "   1) ▶ 前台启动（占用此终端）"
      echo "   2) ⚙ 后台启动"
      echo "   0) 退出"
      read -r -p " 请选择 [1-2]: " choice
      case "$choice" in
        1) start_foreground ;;
        2) start_background ;;
        0|"") exit 0 ;;
        *) echo " (请输入有效数字)" ;;
      esac
    fi
  done
}

restart() {
  local pid="$(cat "$PIDFILE" 2>/dev/null || echo '')"
  echo "==> 重启实例 (旧 PID ${pid:-无})"
  if ! stop; then
    echo "!! 端口未释放，重启中止（避免撞端口后误报已启动）。"
    return 1
  fi
  start_background
}

# status 的退出码契约（与 start.ps1 一致）：0=在运行，3=未运行。
# 判定用 running_now（PID 存活 **或** 端口被占用），不能只看 PID 文件——
# 游离进程（PID 文件丢失但服务还在跑）会被误判成「未运行」。
status_action() {
  status
  if running_now; then return 0; else return 3; fi
}

CMD="${1:-menu}"
case "$CMD" in
  menu|"")       menu ;;
  start-bg)      start_background ;;
  start-fg)      start_foreground ;;
  restart)       restart ;;
  stop)          stop ;;
  status)        status_action ;;
  *) echo "用法: $0 [start-bg|start-fg|restart|stop|status]"; exit 1 ;;
esac
