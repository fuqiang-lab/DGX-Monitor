"""设备指标采集：通过 SSH 在远程执行探测脚本并解析。

覆盖：系统信息、CPU、内存、GPU(nvidia-smi)、磁盘、网络、服务、进程。
DGX Spark 为 UMA 架构，nvidia-smi 显存字段为 N/A，GPU 内存改由
--query-compute-apps 汇总各进程占用。
"""
from __future__ import annotations

import time

from . import ssh

PROBE_TEMPLATE = r"""
echo "===SYS==="
hostname
uptime -p
cat /proc/loadavg
nproc
echo "===CPU==="
top -bn1 | grep -m1 '%Cpu'
echo "===MEM==="
LC_ALL=C free -b | head -2
echo "===GPU==="
nvidia-smi --query-gpu=index,name,temperature.gpu,utilization.gpu,power.draw --format=csv,noheader,nounits
nvidia-smi --query-compute-apps=pid,used_memory --format=csv,noheader,nounits
echo "===DISK==="
df -B1 --output=target,size,used,avail,pcent / /srv | tail -n +2
echo "===NET==="
grep -E 'enp1s0f0np0|wlP9s9' /proc/net/dev
echo "===HARDWARE==="
for z in /sys/class/thermal/thermal_zone*/*temp; do [ -r "$z" ] && echo "tzone_$([ -r ${z%/temp}/type ] && cat ${z%/temp}/type):$(cat $z)"; done
for h in /sys/class/hwmon/hwmon*; do
  n=$([ -r $h/name ] && cat $h/name)
  t=$( [ -r $h/temp1_input ] && cat $h/temp1_input)
  l=$([ -r $h/temp1_label ] && cat $h/temp1_label)
  [ -n "$t" ] && echo "hw_${n}${l:+:$l}:$t"
done
fmax=0
for f in /sys/class/hwmon/hwmon*/fan*_input; do
  [ -r "$f" ] && echo "fan_$(basename $f):$(cat $f)" && fmax=1
done
[ "$fmax" = "0" ] && echo "fan:none"
echo "===SVC==="
__SVC_CMD__
if sudo -n -l 2>&1 | grep -q 'dspark-vllm'; then echo "VLLM_SUDO=ok"; else echo "VLLM_SUDO=no"; fi
docker ps --format '{{.Names}}\t{{.Status}}\t{{.Image}}' 2>&1 | head -6 || true
echo "===PROC==="
ps -eo pid,user,%cpu,%mem,comm --sort=-%cpu --no-headers | head -8
echo "===END==="
"""


def build_probe(role: str) -> str:
    """按角色生成探测脚本：仅 head 机查询 dspark-vllm systemd 服务；
    worker 机的 dspark-vllm.service 由 head 统一管理（本机不存在），
    用 roll-managed 与 VLLM_ROLE 标记占位，避免误报 inactive。"""
    svc_cmd = "systemctl is-active dspark-vllm.service 2>&1 || true"
    if role != "head":
        svc_cmd = 'echo "roll-managed"\necho "VLLM_ROLE=worker"'
    return PROBE_TEMPLATE.replace("__SVC_CMD__", svc_cmd)


def _section(text: str, marker: str, next_marker: str | None = None) -> str:
    """提取 ===marker=== 到下一个标记之间的文本。"""
    tag = f"==={marker}==="
    start = text.find(tag)
    if start < 0:
        return ""
    start += len(tag)
    end = len(text)
    if next_marker:
        nxt = text.find(f"==={next_marker}===", start)
        if nxt >= 0:
            end = nxt
    return text[start:end].strip()


def _num(value: str) -> float | None:
    try:
        return float(value)
    except (ValueError, TypeError):
        return None


def parse_probe(text: str) -> dict:
    """解析探测脚本输出为结构化 dict。"""
    result: dict = {
        "sys": {"hostname": "", "uptime": "", "load": "", "cores": 0},
        "cpu": {"pct": None, "idle": None},
        "mem": {"total": None, "used": None, "available": None},
        "gpu": {"name": "", "temp": None, "util": None, "power": None, "mem_used": None},
        "disk": [],
        "net": {},
        "hardware": {"temps": {}, "fan": None},
        "services": {"vllm_active": None, "sudo_ok": True, "containers": []},
        "procs": [],
    }

    # SYS
    lines = _section(text, "SYS", "CPU").splitlines()
    if lines:
        result["sys"]["hostname"] = lines[0].strip()
    if len(lines) > 1:
        result["sys"]["uptime"] = lines[1].strip()
    if len(lines) > 2:
        result["sys"]["load"] = lines[2].strip()
    if len(lines) > 3:
        result["sys"]["cores"] = int(lines[3].strip()) if lines[3].strip().isdigit() else 0

    # CPU: %Cpu(s): 12.3 us,  4.5 sy,  0.0 ni, 79.0 id, ...
    for line in _section(text, "CPU", "MEM").splitlines():
        if "%Cpu" in line:
            tokens = line.split()
            if len(tokens) >= 8:
                idle = _num(tokens[7].rstrip(","))
                if idle is not None:
                    result["cpu"]["idle"] = idle
                    result["cpu"]["pct"] = round(max(0.0, 100.0 - idle), 1)

    # MEM: Mem: total used free shared buff/cache available
    for line in _section(text, "MEM", "GPU").splitlines():
        if line.startswith("Mem:"):
            t = line.split()
            if len(t) >= 7:
                result["mem"]["total"] = int(t[1])
                result["mem"]["used"] = int(t[2])
                result["mem"]["available"] = int(t[6])

    # GPU
    gpu_lines = _section(text, "GPU", "DISK").splitlines()
    if gpu_lines:
        parts = [x.strip() for x in gpu_lines[0].split(",")]
        if len(parts) >= 5:
            result["gpu"]["name"] = parts[1]
            result["gpu"]["temp"] = _num(parts[2])
            result["gpu"]["util"] = _num(parts[3])
            result["gpu"]["power"] = _num(parts[4])
    mem_used = 0.0
    for line in gpu_lines[1:]:
        parts = line.split(",")
        if len(parts) == 2:
            try:
                mem_used += float(parts[1].strip().split()[0])
            except (ValueError, IndexError):
                pass
    if mem_used > 0:
        result["gpu"]["mem_used"] = round(mem_used)

    # DISK（同分区子挂载点去重：相同 size/used 只保留第一个）
    seen_disk: set[tuple] = set()
    for line in _section(text, "DISK", "NET").splitlines():
        t = line.split()
        if len(t) >= 5 and t[0].startswith("/"):
            key = (t[1], t[2])
            if key in seen_disk:
                continue
            seen_disk.add(key)
            result["disk"].append({
                "target": t[0], "size": int(t[1]), "used": int(t[2]),
                "avail": int(t[3]), "pct": t[4],
            })

    # NET: iface: rx_bytes ... tx_bytes ...
    for line in _section(text, "NET", "HARDWARE").splitlines():
        if ":" not in line:
            continue
        iface, rest = line.split(":", 1)
        t = rest.split()
        if len(t) >= 16:
            result["net"][iface.strip()] = {"rx": int(t[0]), "tx": int(t[8])}

    # HARDWARE: 温度（thermal_zone / hwmon）与风扇
    for line in _section(text, "HARDWARE", "SVC").splitlines():
        line = line.strip()
        if not line:
            continue
        if ":" not in line:
            continue
        key, val = line.rsplit(":", 1)   # 数值在最后一个冒号后（hwmon 可能带 label）
        if not val:
            continue
        if key == "fan":
            result["hardware"]["fan"] = "none" if val == "none" else _num(val)
        elif key.startswith("tzone_"):
            # 主板/CPU ACPI 热区（值÷1000=C）；type 为空（噪声传感器）忽略
            ztype = key[6:]
            if not ztype:
                continue
            v = _num(val)
            if v is not None:
                result["hardware"]["temps"].setdefault(ztype, []).append(v / 1000)
        elif key.startswith("hw_"):
            # hwmon 温度（name[:label] : 值÷1000=C），label 冒号后省略
            raw_name = key[3:]
            name = raw_name.split(":")[0]
            v = _num(val)
            if v is not None:
                result["hardware"]["temps"].setdefault(name, []).append(v / 1000)

    # SVC
    for line in _section(text, "SVC", "PROC").splitlines():
        line = line.strip()
        if not line:
            continue
        if line in ("active", "inactive", "failed", "activating", "deactivating", "unknown"):
            result["services"]["vllm_active"] = line
        elif line == "roll-managed":
            # worker 机由 head 统一管理 dspark-vllm，本机无该 service，避免误报
            result["services"]["vllm_active"] = None
            result["services"]["vllm_managed_by"] = "head"
        elif line.startswith("VLLM_ROLE="):
            result["services"]["worker"] = line == "VLLM_ROLE=worker"
        elif line.startswith("VLLM_SUDO="):
            result["services"]["sudo_ok"] = line == "VLLM_SUDO=ok"
        elif "\t" in line:
            parts = line.split("\t")
            if len(parts) >= 2:
                result["services"]["containers"].append({
                    "name": parts[0], "status": parts[1],
                    "image": parts[2] if len(parts) > 2 else "",
                })

    # PROC
    result["procs"] = _parse_proc_lines(_section(text, "PROC", "END"))

    return result


def _parse_proc_lines(text: str) -> list[dict]:
    """解析 ps 输出行（pid user cpu mem cmd），忽略表头。"""
    out: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("PID", "USER")):
            continue
        t = line.split(None, 4)
        if len(t) >= 5:
            out.append({
                "pid": t[0], "user": t[1], "cpu": t[2], "mem": t[3], "cmd": t[4],
            })
    return out


def fetch_all_processes(alias_or_cfg, ssh_cfg: dict) -> list[dict]:
    """SSH 实时获取设备全量进程（不截断）。alias_or_cfg 为设备 dict 或别名。"""
    res = ssh.run(
        alias_or_cfg,
        "ps -eo pid,user,%cpu,%mem,comm --sort=-%cpu --no-headers",
        timeout=int(ssh_cfg.get("command_timeout", 90)),
        connect_timeout=int(ssh_cfg.get("connect_timeout", 8)),
        batch_mode=bool(ssh_cfg.get("batch_mode", True)),
    )
    if not res.ok and not res.stdout:
        return []
    return _parse_proc_lines(res.stdout)


class DeviceCollector:
    """单台设备的周期采集器（SSH 执行 + 解析 + 网络速率差值计算）。"""

    def __init__(self, device_cfg: dict, ssh_cfg: dict):
        self.device_cfg = device_cfg
        self.device_id = device_cfg["id"]
        self.alias = device_cfg["alias"]
        self.role = device_cfg.get("role", "worker")
        self.timeout = int(ssh_cfg.get("command_timeout", 90))
        self.connect_timeout = int(ssh_cfg.get("connect_timeout", 8))
        self.batch_mode = bool(ssh_cfg.get("batch_mode", True))
        self._prev_net: dict[str, dict] = {}

    def collect(self) -> dict:
        res = ssh.run(self.device_cfg, build_probe(self.role), timeout=self.timeout,
                      connect_timeout=self.connect_timeout, batch_mode=self.batch_mode)
        if not res.ok and not res.stdout:
            return {"online": False,
                    "error": (res.stderr or "").strip() or f"SSH 退出码 {res.returncode}"}
        parsed = parse_probe(res.stdout)

        # 网络速率（与上一次采样做差值）
        now = time.time()
        rates: dict[str, dict] = {}
        for iface, cur in parsed["net"].items():
            prev = self._prev_net.get(iface)
            if prev and cur["rx"] >= prev["rx"] and cur["tx"] >= prev["tx"]:
                dt = now - prev["ts"]
                if dt > 0:
                    rates[iface] = {
                        "rx_bps": round((cur["rx"] - prev["rx"]) / dt),
                        "tx_bps": round((cur["tx"] - prev["tx"]) / dt),
                    }
            self._prev_net[iface] = {"ts": now, "rx": cur["rx"], "tx": cur["tx"]}
        parsed["net_rate"] = rates
        parsed["online"] = True
        parsed["ts"] = now
        return parsed
