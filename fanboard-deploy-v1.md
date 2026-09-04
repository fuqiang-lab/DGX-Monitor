# FanBoard 主机上报服务 · 部署文档（可交给 AI 一键部署）

> 本文件是 FanBoard 风扇控制板「主机端上报服务」的**自包含部署文档**。
> 把它下载后**直接交给 AI 助手**，AI 即可按下文在你的 DGX Spark 上完成部署，部署后设备会自动获取主机 IP，无需手动填写。

---

## 给 AI 的部署指令（请原样复制给 AI）

```
请帮我在 DGX Spark 主机（Ubuntu/DGX OS，root 或 sudo 权限）上完成 FanBoard 主机上报服务的部署。

第 0 步（必做，先问清拓扑再动手）：
  先向用户确认：这台主机是「单机」（只监控本机这一台）还是「双机/多机」（Host A 和 Host B 都要在主板屏幕上显示）？
  - 如果用户说有两台机器/双机，请立即追问：① 哪一台用 USB 连接主板（记为 A，上报端）；② 另一台 B 的 IP 是多少；③ A↔B 是否在同一局域网、可互相访问。收集到后再继续，不要按单机流程擅自部署。
  - 如果是单机，无需额外参数，直接执行下述步骤。

1. 先用 `whoami` 获取当前用户名，并确认当前账号是否在 sudoers 中（有 sudo 权限）。后续如需 sudo 密码，
   请立即停下来向我询问，不要卡住、不要猜测或跳过。
2. 将本文件「① 上报脚本」代码块里的完整 Python 脚本写入 /opt/fanboard/fanboard_agent.py
   （先 sudo mkdir -p /opt/fanboard，再以 root 写文件；脚本为纯标准库实现，无第三方依赖）。
3. 创建加固版系统级 systemd 单元 /etc/systemd/system/fanboard-agent.service，内容见下文「② systemd 单元」，
   ExecStart 指向 /opt/fanboard/fanboard_agent.py，保证开机自启、崩溃自动重启（Restart=always）、
   低优先级运行（Nice=10 / IOWeight=10）并启用沙箱加固（ProtectSystem/ProtectHome/PrivateTmp）。
   - 双机时：两台 DGX 都要各部署一次本服务；USB 连主板那台（A）的 ExecStart 必须追加
     `--host-b <B_IP>`（例如 `--host-b 192.168.1.53`），否则 A 只会上报本机、B 不会显示。B 那台保持默认参数即可。
4. 先清理旧的用户级单元（避免与系统级双实例争抢 8080）：
   systemctl --user disable --now fanboard-agent.service 2>/dev/null || true
   loginctl disable-linger <用户名> 2>/dev/null || true
   sudo systemctl stop fanboard-agent.service 2>/dev/null || true
   sudo systemctl disable fanboard-agent.service 2>/dev/null || true
5. 重载 systemd 并启用、启动该服务：sudo systemctl daemon-reload && sudo systemctl enable --now fanboard-agent.service
   - 双机场景 A 台：如需给 ExecStart 补 `--host-b <B_IP>`，请用
     `sudo systemctl edit --full fanboard-agent.service` 修改 ExecStart 行后再执行本步。
6. 验证：curl -s -m3 http://127.0.0.1:8080/api/status 应返回 JSON（含本机 ip/cpu/gpu/mem/power）。
   - 双机场景 A 台：该 JSON 的 hosts 应包含 A、B 两台的信息；若只有本机，说明 `--host-b` 未生效或 A↔B 网络不通，请检查后重试。
7. 额外写入「④ 退出仅USB模式恢复脚本」到 /opt/fanboard/fanboard_recover.py（可选；装了之后用户可用一行命令让主板退出仅USB模式重开热点）。

请逐步执行并把每一步的命令与结果反馈给我；如遇到路径、权限或端口占用问题请说明并给出解决办法。
```

---

## 要做什么 / 效果

- 部署后，这台 DGX Spark 会运行上报服务：
  - **HTTP 通道**（WiFi 轮询）：`GET /api/status` 返回本机状态与 IP，主板据此**自动获取主机 IP**。
  - **USB 通道**：通过 USB 串口每秒上报聚合数据，主板"插线即取 IP"。
- 因此部署完成后，在配网页「绑定主机 IP」两栏留空保存即可，无需手动填 IP。
- 系统级服务（`WantedBy=multi-user.target`）开机自动运行，**无需 SSH 登录**。

---

## 双机部署场景（两台 DGX Spark）

监控**两台** DGX Spark（Host A、Host B）时，按连接方式选择：

### 方式一：WiFi 轮询（两台都连主板所在局域网，推荐）
- 主板直连 WiFi，作为客户端**主动拉取** A、B 各自的 `/api/status`。
- 部署：在 A、B 两台 DGX 上各部署一次本服务（重复「①/②/③」即可）。
- 绑定：在配网页「绑定主机 IP」两栏分别填 A、B 的 IP（如 `192.168.1.54` / `192.168.1.53`）。
- 特点：天然支持两台，互不依赖，最稳。

### 方式二：USB 聚合（只有 A 用 USB 连主板）
- 主板只从 USB 收数据，数据必须由 USB 主机（A）聚合后上报。
- A 需要拉取 B 的状态再一并经 USB 输出，**A 必须能通过网络访问 B**（A、B 在同一局域网）。
- 部署：A、B 都部署本服务；**A 上额外加 `--host-b 192.168.1.53`**（B 的地址），让 A 拉取 B 聚合。
- 绑定：配网页两栏留空保存，主板经 USB 自动学到 A、B 的 IP。
- 注意：此方式已隐式依赖 A↔B 的网络连通，并非"纯离线 USB"。

> 单机场景（只监控一台）：直接部署一份服务并 USB 连接，主板自动学到那一台的 IP 即可，无需 `--host-b`。

---

## ① 上报脚本（完整内容）

将以下完整脚本保存为 `/opt/fanboard/fanboard_agent.py`：

```python
# -*- coding: utf-8 -*-
"""DGX Spark 风扇控制板 · 主机聚合上报脚本【修复版】
双通道：USB + HTTP
修复点：后台缓存CPU、串口自动重连(含 ESP32-S3 CDC 卡死/死锁修复)、nvidia-smi 线程超时降级、
        vLLM计数器回退重置、运行时动态刷新IP、优雅退出、启动自动扫描并绑定FanBoard USB口
零强制第三方依赖；psutil可选。
"""
from __future__ import annotations
import argparse
import json
import os
import signal
import socket
import threading
import time
from typing import Optional

try:
    import psutil  # 可选
except ImportError:
    psutil = None

# 全局退出标记
SHUTDOWN_FLAG = threading.Event()

# --------------------------- 后台缓存对象 ---------------------------
class MetricCache:
    def __init__(self):
        self.lock = threading.Lock()
        self.cpu: Optional[float] = None
        self.mem: Optional[float] = None
        self.gpu_info: dict = {}
        self.local_ip: str = "127.0.0.1"
        self.last_ip_refresh = 0.0

    def set_cpu(self, v: Optional[float]):
        with self.lock:
            self.cpu = v

    def get_cpu(self) -> Optional[float]:
        with self.lock:
            return self.cpu

    def set_mem(self, v: Optional[float]):
        with self.lock:
            self.mem = v

    def get_mem(self) -> Optional[float]:
        with self.lock:
            return self.mem

    def set_gpu(self, d: dict):
        with self.lock:
            self.gpu_info = d

    def get_gpu(self) -> dict:
        with self.lock:
            return self.gpu_info.copy()

    def refresh_ip(self, force: bool = False):
        now = time.monotonic()
        with self.lock:
            if not force and (now - self.last_ip_refresh < 30.0):
                return
            self.local_ip = choose_local_ip()
            self.last_ip_refresh = now

    def get_ip(self) -> str:
        with self.lock:
            return self.local_ip

GLOBAL_CACHE = MetricCache()

# ---------------------------------------------------------------------------
# 网络 / IP 挑选
# ---------------------------------------------------------------------------
def _default_route_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()

_VIRTUAL_IFACE_SUBSTR = (
    "docker", "veth", "vmnet", "vboxnet", "virbr", "vbr", "tun",
    "tap", "tailscale", "wg", "utun", "bridge", "br-", "lo",
)

def _is_virtual_iface(name: str) -> bool:
    n = name.lower()
    return any(n.startswith(p) or (p in n) for p in _VIRTUAL_IFACE_SUBSTR)

def _is_private(ip: str) -> bool:
    if ip.startswith("192.168.") or ip.startswith("10."):
        return True
    for seg in range(16, 32):
        if ip.startswith(f"172.{seg}."):
            return True
    return False

def list_ipv4() -> list:
    if psutil is not None:
        try:
            ifaces = psutil.net_if_addrs()
        except Exception:
            ifaces = {}
        out = []
        for name, addrs in ifaces.items():
            for addr in addrs:
                if addr.family == socket.AF_INET and addr.address:
                    out.append((str(name), str(addr.address)))
        if out:
            return out
    return _list_ipv4_cmd()

def _list_ipv4_cmd() -> list:
    import subprocess
    try:
        out = subprocess.check_output(["ip", "-4", "addr"], text=True, stderr=subprocess.DEVNULL)
    except Exception:
        return []
    result = []
    iface = None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("inet ") and iface:
            ip = line.split()[1].rsplit("/", 1)[0]
            result.append((iface, ip))
        elif ":" in line and line.endswith(":"):
            candidate = line.rstrip(":")
            if candidate and not candidate.startswith("inet"):
                iface = candidate
    return result

def choose_local_ip() -> str:
    routed = _default_route_ip()
    physical_priv = None
    for name, ip in list_ipv4():
        if _is_virtual_iface(name):
            continue
        if _is_private(ip) and physical_priv is None:
            physical_priv = ip
        if routed == ip:
            return ip
    if physical_priv is not None:
        return physical_priv
    return routed

def choose_local_ip_or(override: Optional[str]) -> str:
    if override:
        return override
    return GLOBAL_CACHE.get_ip()

# ---------------------------------------------------------------------------
# 后台采样线程：CPU/MEM 后台定时采样，不在HTTP请求中阻塞
# ---------------------------------------------------------------------------
def _background_sample_cpu_mem():
    """后台线程循环采样CPU/MEM，写入全局缓存"""
    while not SHUTDOWN_FLAG.is_set():
        try:
            if psutil is not None:
                cpu_val = psutil.cpu_percent(interval=0.2)
                mem_val = psutil.virtual_memory().percent
                GLOBAL_CACHE.set_cpu(cpu_val)
                GLOBAL_CACHE.set_mem(mem_val)
            else:
                cpu_val = _cpu_percent_raw()
                mem_val = _mem_percent_raw()
                GLOBAL_CACHE.set_cpu(cpu_val)
                GLOBAL_CACHE.set_mem(mem_val)
        except Exception:
            pass
        SHUTDOWN_FLAG.wait(0.5)

def _cpu_percent_raw() -> Optional[float]:
    try:
        with open("/proc/stat", "r") as f:
            first = f.readline().split()
        total1 = sum(int(x) for x in first[1:])
        idle1 = int(first[4])
        time.sleep(0.2)
        with open("/proc/stat", "r") as f:
            second = f.readline().split()
        total2 = sum(int(x) for x in second[1:])
        idle2 = int(second[4])
        dt = total2 - total1
        if dt <= 0:
            return 0.0
        return round(100.0 * (1.0 - (idle2 - idle1) / dt), 1)
    except Exception:
        return None

def _mem_percent_raw() -> Optional[float]:
    try:
        total = avail = None
        with open("/proc/meminfo", "r") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    total = float(line.split()[1])
                elif line.startswith("MemAvailable:"):
                    avail = float(line.split()[1])
                if total is not None and avail is not None:
                    break
        if total is None or avail is None or total <= 0:
            return None
        return round(100.0 * (1.0 - avail / total), 1)
    except Exception:
        return None

def _nvidia_all() -> dict:
    """读取 GPU 状态。关键修复：DGX Spark 上 nvidia-smi 偶发进入
    D (uninterruptible) 状态永久 hang，subprocess 的 timeout=2 无法 kill 此类
    进程，会冻结调用线程（主循环）。改为：独立线程跑 nvidia-smi（内部 timeout=2），
    主线程 join 4s；超时则回退上次缓存（GLOBAL_CACHE），绝不冻结主循环。
    成功则更新缓存。
    """
    import subprocess
    holder = {}

    def _worker():
        try:
            out = subprocess.check_output(
                ["nvidia-smi",
                 "--query-gpu=utilization.gpu,power.draw,temperature.gpu",
                 "--format=csv,noheader,nounits"],
                text=True, timeout=2,
            ).strip()
            holder["out"] = out
        except Exception as e:
            holder["err"] = repr(e)

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    t.join(4.0)  # 硬超时，超过则放弃，用缓存
    if t.is_alive():
        # nvidia-smi 仍卡死 → 用上次缓存
        return GLOBAL_CACHE.get_gpu()
    if "err" in holder:
        return GLOBAL_CACHE.get_gpu()
    out = holder.get("out", "")
    try:
        parts = [p.strip() for p in (out.splitlines()[0].split(",") if out else [])]
        if len(parts) < 3:
            return GLOBAL_CACHE.get_gpu()
        result = {
            "gpu": round(float(parts[0].strip().strip('%')), 1),
            "power": round(float(parts[1].strip().strip('W')), 1),
            "gpu_temp": round(float(parts[2].strip()), 1),
        }
        GLOBAL_CACHE.set_gpu(result)
        return result
    except Exception:
        return GLOBAL_CACHE.get_gpu()

# vLLM token速率采集：修复计数器回退重置
_VLLM_LOCK = threading.Lock()
_VLLM_STATE = {
    "last_fetch": 0.0,
    "fail_until": 0.0,
    "prev_t": None,
    "prev_in": None,
    "prev_out": None,
    "rate_in": None,
    "rate_out": None,
    "g_running": None,
    "g_waiting": None,
    "g_kv": None,
}

def fetch_vllm_speed(url: str, interval_s: float) -> Optional[dict]:
    now = time.monotonic()
    with _VLLM_LOCK:
        st = _VLLM_STATE
        if st["fail_until"] and now < st["fail_until"]:
            return None
        if st["last_fetch"] and now - st["last_fetch"] < interval_s:
            out = {}
            if st["rate_in"] is not None:
                out["tok_in"] = st["rate_in"]
            if st["rate_out"] is not None:
                out["tok_out"] = st["rate_out"]
            if st["g_running"] is not None:
                out["vllm_running"] = st["g_running"]
            if st["g_waiting"] is not None:
                out["vllm_waiting"] = st["g_waiting"]
            if st["g_kv"] is not None:
                out["vllm_kv_pct"] = round(st["g_kv"] * 100.0, 2)
            return out or None
        try:
            import urllib.request
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status != 200:
                    raise OSError(f"metrics http status {resp.status}")
                text = resp.read().decode("utf-8", "replace")
        except Exception:
            st["fail_until"] = now + 30.0
            return None

        cur_in = cur_out = cur_run = cur_wait = cur_kv = None
        for line in text.splitlines():
            key = line.split("{", 1)[0]
            try:
                if key == "vllm:prompt_tokens_total":
                    cur_in = float(line.rsplit(" ", 1)[-1])
                elif key == "vllm:generation_tokens_total":
                    cur_out = float(line.rsplit(" ", 1)[-1])
                elif key == "vllm:num_requests_running":
                    cur_run = float(line.rsplit(" ", 1)[-1])
                elif key == "vllm:num_requests_waiting":
                    cur_wait = float(line.rsplit(" ", 1)[-1])
                elif key == "vllm:kv_cache_usage_perc":
                    cur_kv = float(line.rsplit(" ", 1)[-1])
            except ValueError:
                pass

        result = {}
        if cur_in is not None and cur_out is not None:
            # 检测计数器回退(vLLM重启)，重置基准
            if st["prev_in"] is not None and st["prev_out"] is not None:
                if cur_in < st["prev_in"] or cur_out < st["prev_out"]:
                    st["prev_in"] = None
                    st["prev_out"] = None
                    st["prev_t"] = None
            if st["prev_in"] is not None and st["prev_out"] is not None:
                dt = now - st["prev_t"]
                if dt > 0:
                    rate_in = (cur_in - st["prev_in"]) / dt
                    rate_out = (cur_out - st["prev_out"]) / dt
                    if rate_in >= 0 and rate_out >= 0:
                        st["rate_in"] = round(rate_in, 1)
                        st["rate_out"] = round(rate_out, 1)
                        result["tok_in"] = st["rate_in"]
                        result["tok_out"] = st["rate_out"]
            st["prev_in"], st["prev_out"], st["prev_t"] = cur_in, cur_out, now
        if cur_run is not None:
            st["g_running"] = cur_run
            result["vllm_running"] = cur_run
        if cur_wait is not None:
            st["g_waiting"] = cur_wait
            result["vllm_waiting"] = cur_wait
        if cur_kv is not None:
            st["g_kv"] = cur_kv
            result["vllm_kv_pct"] = round(cur_kv * 100.0, 2)
        st["last_fetch"] = now
        return result or None

def collect_local(ip_override: Optional[str] = None,
                  vllm_url: Optional[str] = None, vllm_interval: float = 10.0) -> dict:
    GLOBAL_CACHE.refresh_ip()
    ip = choose_local_ip_or(ip_override)
    cpu = GLOBAL_CACHE.get_cpu()
    mem = GLOBAL_CACHE.get_mem()
    gpu_info = _nvidia_all()
    GLOBAL_CACHE.set_gpu(gpu_info)

    status = {"host": "A", "ip": ip}
    if cpu is not None:
        status["cpu"] = cpu
    if gpu_info.get("gpu") is not None:
        status["gpu"] = gpu_info["gpu"]
    if mem is not None:
        status["mem"] = mem
    if gpu_info.get("power") is not None:
        status["power"] = gpu_info["power"]
    if gpu_info.get("gpu_temp") is not None:
        status["gpu_temp"] = gpu_info["gpu_temp"]
    if gpu_info.get("gpu") is not None:
        status["gpu_util"] = gpu_info["gpu"]
    if vllm_url:
        spd = fetch_vllm_speed(vllm_url, vllm_interval)
        if spd:
            status.update(spd)
    return status

def collect_remote(host_b: Optional[str], port: int) -> Optional[dict]:
    if not host_b:
        return None
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://{host_b}:{port}/api/status", timeout=0.8) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8") or "{}")
        data["host"] = "B"
        return data
    except Exception:
        return None

def build_message(local: dict, remote: Optional[dict]) -> str:
    hosts = [local]
    if remote is not None:
        hosts.append(remote)
    return json.dumps({"type": "hosts", "hosts": hosts})

# ---------------------------------------------------------------------------
# HTTP服务
# ---------------------------------------------------------------------------
def _serve_http(host_b: Optional[str], host_b_port: int, bind: str, port: int,
                local_ip_override: Optional[str] = None,
                vllm_url: Optional[str] = None, vllm_interval: float = 10.0):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def _json(self, obj):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/api/status":
                self._json(collect_local(ip_override=local_ip_override,
                                         vllm_url=vllm_url, vllm_interval=vllm_interval))
            elif path == "/api/aggregate":
                local = collect_local(ip_override=local_ip_override,
                                      vllm_url=vllm_url, vllm_interval=vllm_interval)
                remote = collect_remote(host_b, host_b_port)
                self._json({
                    "type": "hosts",
                    "hosts": ([local] + ([remote] if remote is not None else [])),
                })
            else:
                self.send_error(404)

    httpd = ThreadingHTTPServer((bind, port), Handler)
    try:
        while not SHUTDOWN_FLAG.is_set():
            httpd.handle_request()
    except Exception:
        pass
    httpd.server_close()

# ---------------------------------------------------------------------------
# USB串口层：启动自动扫描绑定 + 自动重连，处理非阻塞EAGAIN
# ---------------------------------------------------------------------------
def _port_usb_product(name: str):
    """沿 /sys/class/tty/<name>/device 上溯若干层，取 usb 设备 uevent 的 PRODUCT（vid/pid）。
    返回 (vid, pid) 或 None。纯标准库，不依赖 pyserial。"""
    try:
        real = os.path.realpath(f"/sys/class/tty/{name}/device")
    except Exception:
        return None
    for _ in range(6):
        uev = os.path.join(real, "uevent")
        try:
            with open(uev, "r") as f:
                for line in f:
                    if line.startswith("PRODUCT="):
                        parts = line.split("=", 1)[1].strip().lower().split("/")
                        if len(parts) >= 2:
                            return (parts[0], parts[1])
        except Exception:
            pass
        parent = os.path.dirname(real)
        if parent == real:
            break
        real = parent
    return None

def detect_fanboard_port() -> str:
    """在 /dev/ttyACM* / /dev/ttyUSB* 中找唯一的 ESP32-S3 原生 CDC（303a:1001），
    返回设备路径；未找到或无法唯一确定时返回 ""，调用方可隔几秒重扫。"""
    candidates = []
    try:
        for name in sorted(os.listdir("/dev")):
            if not (name.startswith("ttyACM") or name.startswith("ttyUSB")):
                continue
            if _port_usb_product(name) == ("303a", "1001"):
                candidates.append("/dev/" + name)
    except Exception as e:
        print(f"[FanBoardAgent] detect_fanboard_port error: {e}")
        return ""
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        print(f"[FanBoardAgent] multiple FanBoard ports found: {candidates}; use --device to pick one")
    return ""

class AutoReconnectSerial:
    def __init__(self, device: str, baudrate: int):
        self.device = device
        self.baudrate = baudrate
        self.handle = None
        self.lock = threading.Lock()

    @staticmethod
    def _neutralize_modem(fd):
        """清除 DTR/RTS 并设置 CLOCAL|CREAD，防止 ESP32-S3 原生 CDC 复位。"""
        try:
            import termios
            import fcntl
        except Exception:
            return
        try:
            attrs = termios.tcgetattr(fd)
            attrs[3] = attrs[3] | termios.CLOCAL | termios.CREAD
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
        except Exception as e:
            print(f"[FanBoardSerial] tcsetattr CLOCAL|CREAD failed: {e}")
        try:
            bits = 0
            if hasattr(termios, "TIOCM_DTR"):
                bits |= termios.TIOCM_DTR
            if hasattr(termios, "TIOCM_RTS"):
                bits |= termios.TIOCM_RTS
            if bits:
                fcntl.ioctl(fd, termios.TIOCMBIC, bits)
        except Exception as e:
            print(f"[FanBoardSerial] TIOCMBIC DTR/RTS failed: {e}")

    def _do_open_raw(self):
        """锁外阻塞操作：尝试打开端口，返回 handle 或 None。
        关键：本函数绝不持有 self.lock，避免 os.open 在 ESP32 重启窗口内
        阻塞时把锁带走，导致 write_line/close 死锁主循环。
        """
        # 关键修复：ESP32-S3 原生 USB-CDC（303a:1001）在被主机以默认
        # termios 打开端口时，DTR/RTS 会被置位并触发芯片复位 → USB 重枚举
        # → fd 失效。优先用 raw os.open + 立即 neutralize（在打开瞬间就设
        # CLOCAL|CREAD、清 DTR/RTS），避免 pyserial 构造期间默认 termios 触发
        # 复位。仅 raw 失败才回退 pyserial（exclusive=True + 立即清 DTR/RTS）。
        try:
            fd = os.open(self.device, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
            self._neutralize_modem(fd)
            return os.fdopen(fd, "wb", buffering=0)
        except Exception as e:
            print(f"[FanBoardSerial] raw os open fail {self.device}: {e}")
        try:
            import serial
            ser = serial.Serial(self.device, self.baudrate, timeout=0.2,
                                exclusive=True)
            try:
                ser.dtr = False
                ser.rts = False
            except Exception:
                pass
            return ser
        except Exception as e:
            print(f"[FanBoardSerial] pyserial open fail {self.device}: {e}")
            return None

    def open(self) -> bool:
        """在锁外执行阻塞的 _do_open_raw，仅在拿到有效 handle 后才加锁赋值。
        因此即使 _do_open_raw 阻塞，也不持有 self.lock，不会死锁主循环。
        """
        h = self._do_open_raw()
        with self.lock:
            # 先安全关闭旧 handle
            if self.handle is not None:
                try:
                    self.handle.close()
                except Exception:
                    pass
            if h is not None:
                self.handle = h
                print(f"[FanBoardSerial] opened {self.device} ({'raw' if not hasattr(h,'is_open') else 'pyserial'})")
                return True
            self.handle = None
            return False

    def open_with_timeout(self, timeout: float = 3.0) -> bool:
        """在独立线程中执行 open()，避免 os.open 在 ESP32-S3 重启窗口内
        阻塞主循环（CDC 设备节点临时不可达时 open 可能在驱动层挂起）。
        子线程内部不持有 self.lock，仅通过返回值把 handle 交回，主线程加锁赋值，
        因此绝不会死锁。超时返回 False，主循环继续，不冻结。
        """
        result = {}

        def _worker():
            try:
                result["h"] = self._do_open_raw()
            except Exception as e:
                result["err"] = repr(e)

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            # _do_open_raw 仍阻塞（ESP32 重启未恢复），标记失败
            print(f"[FanBoardSerial] open() blocked > {timeout}s (ESP32 reboot?), skip this round")
            return False
        h = result.get("h")
        err = result.get("err")
        with self.lock:
            if self.handle is not None:
                try:
                    self.handle.close()
                except Exception:
                    pass
            if h is not None:
                self.handle = h
                print(f"[FanBoardSerial] opened {self.device} (async, {'raw' if not hasattr(h,'is_open') else 'pyserial'})")
                return True
            self.handle = None
            if err:
                print(f"[FanBoardSerial] open() raised: {err}")
            return False

    def close(self):
        with self.lock:
            if self.handle is not None:
                try:
                    self.handle.close()
                except Exception:
                    pass
            self.handle = None

    def write_line(self, msg: str) -> bool:
        data = (msg + "\n").encode("utf-8")
        with self.lock:
            if self.handle is None:
                return False
            try:
                # raw fd 模式：os.fdopen 返回的 _io.FileIO，write 返回写入字节数。
                # 关键修复：O_NONBLOCK tty 输出队列满时 write 会返回短计数（部分写入），
                # 若忽略则消息尾部（含行结束符 \n）被静默丢弃 —— 主板即使已把 USB-CDC
                # RX 缓冲加大到 4096，也永远凑不成整行、A/B 无数据。必须循环写到写完，
                # 中途 EAGAIN 短暂让出。
                off = 0
                while off < len(data):
                    try:
                        n = self.handle.write(data[off:])
                    except (BlockingIOError, InterruptedError):
                        time.sleep(0.01)
                        continue
                    if n is None:
                        n = len(data) - off  # pyserial write 返回 None 视为整包
                    if n <= 0:
                        time.sleep(0.01)
                        continue
                    off += n
                return True
            except (OSError, ValueError) as e:
                # 设备消失 / fd 失效（ESP32 重启后 CDC 重枚举）→ 立即断开重连
                print(f"[FanBoardSerial] write OSError: {e}, device gone? will reconnect")
                try:
                    self.handle.close()
                except Exception:
                    pass
                self.handle = None
                return False
            except Exception as e:
                print(f"[FanBoardSerial] write error: {e}, will reconnect")
                try:
                    self.handle.close()
                except Exception:
                    pass
                self.handle = None
                return False

# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def handle_sigterm(signum, frame):
    print("[FanBoardAgent] SIGTERM received, shutting down...")
    SHUTDOWN_FLAG.set()

def _run(cfg: dict) -> int:
    signal.signal(signal.SIGTERM, handle_sigterm)
    signal.signal(signal.SIGINT, handle_sigterm)

    device = cfg.get("device") or ""
    interval_s = max(0.1, int(cfg.get("sample_interval_ms", 1000)) / 1000.0)
    host_b = cfg.get("host_b") or None
    host_b_port = int(cfg.get("host_b_port", 8080))
    with_http = bool(cfg.get("with_http", True))
    bind = cfg.get("bind", "0.0.0.0")
    http_port = int(cfg.get("http_port", 8080))
    local_ip_override = cfg.get("local_ip") or None
    vllm_url = cfg.get("vllm_metrics_url") or None
    vllm_interval = max(1.0, float(cfg.get("vllm_interval", 10.0)))

    GLOBAL_CACHE.refresh_ip(force=True)

    # 启动后台CPU/MEM采样线程
    bg_thread = threading.Thread(target=_background_sample_cpu_mem, daemon=True)
    bg_thread.start()

    if with_http:
        t_http = threading.Thread(
            target=_serve_http,
            args=(host_b, host_b_port, bind, http_port, local_ip_override,
                  vllm_url, vllm_interval),
            daemon=True,
            name="http-server",
        )
        t_http.start()
        print(f"[FanBoardAgent] HTTP started http://{bind}:{http_port}/api/status"
              f"{' HostB=' + str(host_b) + ':' + str(host_b_port) if host_b else ''}"
              f" vLLM={vllm_url if vllm_url else 'off'}")

    serial_dev = AutoReconnectSerial(device, int(cfg.get("baudrate", 115200)))
    last_serial_attempt = 0.0
    last_print = 0.0

    print(f"[FanBoardAgent] device={device} interval={interval_s}s http={with_http}")

    while not SHUTDOWN_FLAG.is_set():
        start = time.monotonic()
        try:
            if serial_dev.handle is None and (start - last_serial_attempt > 3.0):
                last_serial_attempt = start
                if not serial_dev.device:
                    # 尚未绑定端口（--device 未指定或用默认自动模式未找到）→ 每轮重新扫描
                    dev = detect_fanboard_port()
                    if dev:
                        serial_dev.device = dev
                        print(f"[FanBoardAgent] auto-detected FanBoard USB port: {dev}")
                if serial_dev.device:
                    # 带超时 open：阻塞的 os.open 在锁外执行，绝不死锁主循环
                    serial_dev.open_with_timeout(timeout=3.0)
                # 仍未找到就下一轮再试，不阻塞主循环

            local = collect_local(ip_override=local_ip_override,
                                  vllm_url=vllm_url, vllm_interval=vllm_interval)
            remote = collect_remote(host_b, host_b_port)
            msg = build_message(local, remote)
            serial_dev.write_line(msg)

            if start - last_print >= 5.0:
                print(f"[FanBoardAgent] {msg}")
                last_print = start
        except Exception as exc:
            print(f"[FanBoardAgent] loop exception: {exc}")

        elapsed = time.monotonic() - start
        sleep_time = max(0.0, interval_s - elapsed)
        SHUTDOWN_FLAG.wait(sleep_time)

    serial_dev.close()
    print("[FanBoardAgent] exited cleanly")
    return 0

# ---------------------------------------------------------------------------
# 单实例接管：重复运行 = 自动停掉旧实例再接管
# ---------------------------------------------------------------------------
PID_FILE = "/run/fanboard_agent.pid"

def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # 存在但无权限探测，一律按存活处理，避免误判后新旧实例同时接管。
        return True
    except Exception:
        return False

def _stop_old_instance(pid: int) -> None:
    """先 SIGTERM（脚本有优雅退出），超时再 SIGKILL，直到进程消失。"""
    for sig, wait_s in ((signal.SIGTERM, 5.0), (signal.SIGKILL, 2.0)):
        if not _pid_alive(pid):
            return
        try:
            os.kill(pid, sig)
        except OSError as e:
            print(f"[FanBoardAgent] stop old instance {pid} via {sig} failed: {e}")
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            if not _pid_alive(pid):
                return
            time.sleep(0.2)

def _acquire_singleton() -> None:
    old = None
    try:
        with open(PID_FILE) as f:
            old = int((f.read().strip() or "0"))
    except Exception:
        old = None
    if old and old != os.getpid():
        if _pid_alive(old):
            print(f"[FanBoardAgent] found running instance pid={old}, stopping it and taking over...")
            _stop_old_instance(old)
        else:
            print(f"[FanBoardAgent] stale pid {old}, ignoring")
    try:
        with open(PID_FILE, "w") as f:
            f.write(str(os.getpid()))
    except Exception as e:
        print(f"[FanBoardAgent] WARN cannot write pid file {PID_FILE}: {e}")

def _remove_pidfile() -> None:
    try:
        with open(PID_FILE) as f:
            cur = (f.read().strip() or "")
        if cur == str(os.getpid()):
            os.remove(PID_FILE)
    except Exception:
        pass

def main() -> int:
    # 重复运行：自动停掉上一个实例后由本实例接管（单实例保证）。
    _acquire_singleton()
    import atexit
    atexit.register(_remove_pidfile)

    ap = argparse.ArgumentParser(description="DGX Spark FanBoard Agent Repair Version USB+HTTP")
    ap.add_argument("--device", default="", help="USB serial device（留空则自动检测 FanBoard 口）")
    ap.add_argument("--baudrate", type=int, default=115200)
    ap.add_argument("--interval-ms", type=int, default=1000)
    ap.add_argument("--host-b", default="")
    ap.add_argument("--host-b-port", type=int, default=8080)
    ap.add_argument("--http", dest="http", action="store_true", default=True)
    ap.add_argument("--no-http", dest="http", action="store_false")
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--local-ip", default="")
    ap.add_argument("--vllm-metrics-url", default="http://127.0.0.1:8888/metrics")
    ap.add_argument("--vllm-interval", type=float, default=10.0)
    ap.add_argument("--no-vllm", dest="vllm", action="store_false", default=True)
    args = ap.parse_args()
    cfg = {
        "device": args.device,
        "baudrate": args.baudrate,
        "sample_interval_ms": args.interval_ms,
        "host_b": args.host_b,
        "host_b_port": args.host_b_port,
        "with_http": args.http,
        "bind": args.bind,
        "http_port": args.port,
        "local_ip": args.local_ip,
        "vllm_metrics_url": args.vllm_metrics_url if args.vllm else "",
        "vllm_interval": args.vllm_interval,
    }
    return _run(cfg)

if __name__ == "__main__":
    import sys
    sys.exit(main())
```

---

## ② systemd 单元（加固版，开机自启）

以 root 创建 `/etc/systemd/system/fanboard-agent.service`：

```ini
[Unit]
Description=FanBoard Host Status Agent (Repaired)
After=network.target
Wants=network.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 /opt/fanboard/fanboard_agent.py
Restart=always
RestartSec=3
TimeoutStopSec=15
Nice=10
IOWeight=10
# 基础沙箱加固
ProtectSystem=full
ProtectHome=read-only
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

创建并启用（需 sudo）：

```bash
sudo mkdir -p /opt/fanboard
sudo tee /etc/systemd/system/fanboard-agent.service > /dev/null <<'EOF'
[Unit]
Description=FanBoard Host Status Agent (Repaired)
After=network.target
Wants=network.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 /opt/fanboard/fanboard_agent.py
Restart=always
RestartSec=3
TimeoutStopSec=15
Nice=10
IOWeight=10
# 基础沙箱加固
ProtectSystem=full
ProtectHome=read-only
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now fanboard-agent.service
```

> 若同一主机上已存在旧的「用户级」单元（`~/.config/systemd/user/fanboard-agent.service`），请先停用以避免与系统级双实例争抢 8080 端口：
>
> ```bash
> systemctl --user disable --now fanboard-agent.service 2>/dev/null || true
> loginctl disable-linger <用户名> 2>/dev/null || true
> sudo systemctl stop fanboard-agent.service 2>/dev/null || true
> sudo systemctl disable fanboard-agent.service 2>/dev/null || true
> ```

---

## ③ 验证

```bash
systemctl is-enabled fanboard-agent.service   # 期望 enabled
systemctl is-active  fanboard-agent.service   # 期望 active
ss -ltnp | grep 8080                          # 端口监听中
curl -s -m3 http://127.0.0.1:8080/api/status  # 返回 JSON 即正常
```

返回的 JSON 含本机 IP（`ip` 字段）与 cpu/gpu/mem/power/gpu_temp 等指标，主板即可自动绑定该主机。

---

## ④ 退出仅USB模式恢复脚本

主板若开启了「仅USB温控模式」会关闭 WiFi/热点，网页入口消失。本脚本向主板 USB 串口发送 `network_recover` 命令，使其**持久重开热点配网**，随后可连热点进配网页重配 WiFi。脚本自含端口自动探测，无需知道设备路径。

将以下脚本保存为 `/opt/fanboard/fanboard_recover.py`：

```python
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""FanBoard：退出仅USB模式 —— 向主板 USB 发送 network_recover，持久重开热点配网。
用法： sudo python3 /opt/fanboard/fanboard_recover.py [--device /dev/ttyACM0]
纯标准库实现；自动扫描绑定 ESP32-S3 原生 CDC 口（303a:1001）。"""
import argparse, os, select, sys, time


def _port_usb_product(name):
    try:
        real = os.path.realpath("/sys/class/tty/%s/device" % name)
    except Exception:
        return None
    for _ in range(6):
        try:
            with open(os.path.join(real, "uevent")) as f:
                for line in f:
                    if line.startswith("PRODUCT="):
                        parts = line.split("=", 1)[1].strip().lower().split("/")
                        if len(parts) >= 2:
                            return (parts[0], parts[1])
        except Exception:
            pass
        parent = os.path.dirname(real)
        if parent == real:
            break
        real = parent
    return None


def detect_fanboard_port():
    cands = []
    try:
        for n in sorted(os.listdir("/dev")):
            if not (n.startswith("ttyACM") or n.startswith("ttyUSB")):
                continue
            if _port_usb_product(n) == ("303a", "1001"):
                cands.append("/dev/" + n)
    except Exception:
        pass
    return cands[0] if len(cands) == 1 else ""


def _neutralize(fd):
    """打开瞬间清 DTR/RTS 并设 CLOCAL|CREAD，避免触发 ESP32-S3 复位。"""
    try:
        import termios, fcntl
        attrs = termios.tcgetattr(fd)
        attrs[3] = attrs[3] | termios.CLOCAL | termios.CREAD
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        bits = 0
        if hasattr(termios, "TIOCM_DTR"):
            bits |= termios.TIOCM_DTR
        if hasattr(termios, "TIOCM_RTS"):
            bits |= termios.TIOCM_RTS
        if bits:
            fcntl.ioctl(fd, termios.TIOCMBIC, bits)
    except Exception:
        pass


def service_ctl(action):
    """停/启 fanboard-agent.service（systemd）；非 systemd 环境忽略失败。"""
    try:
        return os.system("systemctl %s fanboard-agent.service" % action) == 0
    except Exception:
        return False


def main():
    ap = argparse.ArgumentParser(description="FanBoard 退出仅USB模式恢复脚本")
    ap.add_argument("--device", default="", help="USB 串口设备；留空自动检测（默认）")
    args = ap.parse_args()

    dev = args.device.strip()
    if not dev:
        dev = detect_fanboard_port()
    if not dev:
        print("[recover] 未找到 FanBoard USB 口，请先插入后重试，或 --device 指定")
        return 2

    # 先停 agent，保证写入口严谨、并能读到 ack；结束后自动拉回。
    stopped = service_ctl("stop")
    if stopped:
        time.sleep(0.6)

    fd = None
    try:
        fd = os.open(dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    except Exception as e:
        print("[recover] open %s 失败: %s" % (dev, e))
        if stopped:
            service_ctl("start")
        return 1
    _neutralize(fd)

    try:
        os.write(fd, b'{"type":"network_recover"}\n')
        print("[recover] 已发送 network_recover ->", dev)
    except Exception as e:
        print("[recover] 写入失败: %s" % e)
        try:
            os.close(fd)
        except Exception:
            pass
        if stopped:
            service_ctl("start")
        return 1

    # 读 ack（agent 已停，端口无其他写方；3s 内收到 "type":"ack" 即成功）
    ack = b""
    end_t = time.time() + 3.0
    while time.time() < end_t:
        r, _, _ = select.select([fd], [], [], 0.2)
        if r:
            try:
                chunk = os.read(fd, 256)
            except (BlockingIOError, InterruptedError):
                continue
            if chunk:
                ack += chunk
                if b'"type":"ack"' in ack:
                    break
    try:
        os.close(fd)
    except Exception:
        pass

    ok = (b'ok":true' in ack) or (b'ok": true' in ack)
    print("[recover] ack:", ack.decode("utf-8", "replace").strip() or "(无 ack)")
    if stopped:
        print("[recover] 重新启动 fanboard-agent...")
        service_ctl("start")

    if ok:
        print("完成：主板已持久重开热点。连接 FanBoard-Setup-xxxx 热点即可重新配 WiFi。")
        return 0
    print("未确认到 ack（命令可能仍已生效）。可稍后查看主板热点是否出现。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
```

使用：

```bash
sudo python3 /opt/fanboard/fanboard_recover.py
# 指定端口（多个板子/无法自动判定时）：
sudo python3 /opt/fanboard/fanboard_recover.py --device /dev/ttyACM1
```

说明：脚本会自动停掉 agent → 发命令 → 读 ack（超时 3s）→ 重启 agent；即使确认超时，命令发出后通常仍会生效（主板已持久写入 NVS）。

---

## 注意事项

- 脚本为**纯 Python 标准库**实现（读 `/proc`、调 `nvidia-smi`），零第三方依赖；`psutil` 有则用、无则自动回退。USB 口检测同样为零依赖实现（扫描 `/sys`）。
- **USB 口自动检测绑定**：未用 `--device` 指定时，启动即扫描 `/dev/ttyACM*`、`/dev/ttyUSB*`，按 ESP32-S3 原生 CDC（303a:1001）选出唯一 FanBoard 口并自动绑定；未插入时每 3s 重扫，插入后自动连上，**普通用户部署时无需知道串口路径，插线即用**。若有多个 FanBoard 口则回退打印候选并保持重试，可用 `--device` 显式指定。
- **单实例接管（重复运行 = 重启替换）**：启动时读取 `/run/fanboard_agent.pid`，若发现旧实例存活，先 `SIGTERM`（优雅退出）、5s 未退再 `SIGKILL`，随后登记自身 pid 并继续启动；退出时自动删除自己的 pid。因此重复运行脚本不会撞 8080 端口或双写 USB，行为等价"重跑即替换"。systemd 状态下服务由 systemd 管理，此机制主要覆盖手动运行/加新 unit 等场景。
- 脚本为修复版，相较旧版改进：**后台缓存 CPU/MEM**（HTTP 请求不阻塞）、**USB 串口自动重连 + 启动自动扫描绑定**（含 ESP32-S3 CDC 卡死/死锁修复）、
  **nvidia-smi 线程超时降级（避免 DGX 上 nvidia-smi 偶发 D 状态永久 hang 冻结主循环）**、
  **vLLM 计数器回退重置**、**运行时每 30s 动态刷新 IP**、**优雅退出（SIGTERM/SIGINT）**。
- **ESP32-S3 重启窗口容错**：ESP32-S3 原生 CDC（303a:1001）在被主机连接时会自动重启一次，重启窗口内
  `/dev/ttyACM0` 暂时不可达，`open()` 会触发一次约 3s 超时空转；重启完成后自动恢复并持续写入，属预期行为，不影响长期稳定。
  已绑定端口若拔插/断电消失，脚本每 3s 重试 `open()`，设备恢复后自动重连；**未绑定时则每 3s 重扫一次，找到即绑定**。
- 常用运行参数（如需手动运行）：
  - `--host-b 192.168.1.53`：拉取 Host B 聚合。
  - `--local-ip 192.168.1.54`：强制上报指定 IP（多网卡/虚拟网卡较多时可指定正确出口 IP）。
  - `--no-vllm`：关闭 vLLM token 速率采集（默认开启，读取本机 vLLM /metrics，零 GPU 占用）。
- `ExecStart` 指向 `/opt/fanboard/fanboard_agent.py`，以 root 运行时脚本读 `/proc`、调 `nvidia-smi` 均为只读操作，无需改动脚本。
- 端口 8080 被占用时请先 `sudo systemctl stop fanboard-agent.service` 再排查（`ss -ltnp | grep 8080`）。
- **USB 绑定与 IP 学习机制**：
  - USB 上报协议本身支持 A+B 两台主机，主板按 `host` 字段（A/B）分别学习地址。
  - **纯 USB、完全不配 WiFi 时**：USB 主机（A）只能上报其本机 IP，主板**只能学到 Host A 一台**的 IP，Host B 地址留空（单机场景可接受，`hostsBound` 判定至少一台即可）。
  - **双机都要通过 USB 获取 IP 时**：需在 A 上用 `--host-b 192.168.1.53` 指定 B 的地址，让 A 聚合 B 后一并经 USB 上报，主板才能同时学到 A、B 两台 IP——注意这依赖 A 能通过网络访问 B，已隐式用到网络/HTTP。
  - 一句话：USB 只是传输通道，数据内容由脚本决定；要拿到第二台 IP，必须让 A 通过 `--host-b` 拉到 B。
