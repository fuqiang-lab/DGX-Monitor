"""设备指标采集：通过 SSH 在远程执行探测脚本并解析。

采集口径与解析规则移植自 sparkDash（SystemCollector.js），按域分为：
GPU / CPU / RAM / Storage / Network / UnifiedMemory / NV_ERR，
每域一条 SSH 命令，用 `===XXX===` 分节（网络内部再以 `::::` 分段）。

DGX Spark（GB10）为 UMA 架构：GPU 与 CPU 共享同一个 HBM 池，因此
nvidia-smi 的 memory.used/total 常为 [N/A]，显存口径统一走三级回落，
并额外产出 unifiedMemory（统一内存池）面板数据。

保留 dgx-monitor 原有能力：主机名 / uptime / 负载 / 风扇转速 /
systemd 服务 / Docker 容器 / Top 进程 —— 这些 sparkDash 不采集，
但服务控制与运维需要。
"""
from __future__ import annotations

import re
import time

from . import ssh

# ─── 还原 sparkDash 常量的等价物 ──────────────────────────────────────────
# sparkDash 里 CPU TDP 按是否 ARM（GB10）分档；x86 主机回退值相同。
CPU_TDP_ARM = 65
CPU_TDP_FALLBACK = 185
# GB10 共享 HBM 容量（GB），两级 VRAM 回落都用尽时的兜底值。
MEMORY_HBM_SIZE_GB = 128
# 整机功耗里给 CX7 网卡 / 外设留的固定余量（sparkDash 同值）。
PERIPHERAL_WATTS = 20

# 认定 hwmon 里哪些驱动是「CPU/封装」温度传感器。
# GB10 上还有 nvme / mlx5 等热区，用白名单把它们排除掉。
# 这份名单会被注入到探测脚本的 shell case 分支里（见 build_probe），
# 是唯一数据源——改这里即可，别再去改脚本里那份手写分支。
HWMON_TEMP_ALLOWLIST = ("coretemp", "k10temp", "zenpower", "acpitz")
#: 注入 shell `case` 用的 "a|b|c" 形式
_HWMON_CASE = "|".join(HWMON_TEMP_ALLOWLIST)

PSEUDO_FS_TYPES = {
    "tmpfs", "devtmpfs", "proc", "sysfs", "efivarfs", "squashfs",
    "overlay", "devpts", "cgroup", "cgroup2", "autofs", "binfmt_misc",
    "debugfs", "tracefs", "securityfs", "pstore", "mqueue", "hugetlbfs",
    "configfs", "fusectl", "bpf", "ramfs", "nsfs",
}

# 网络，明确虚拟前缀才丢弃（保留物理 IB / 以太网 ib0, ibp*, enP*, enp*）
_VIRTUAL_IFACE_PREFIXES = (
    "lo", "docker", "br-", "veth", "virbr", "zt", "tun", "wg", "tailscale",
)

#: journalctl 一次性统计三类内核异常，供报警使用：
#:   nverr = NV_ERR_NO_MEMORY（GPU 显存分配失败）
#:   oom   = oom-kill / Out of memory（内核 OOM killer 杀进程）
#:   xid   = NVRM: Xid / Hardware Error / mce:（GPU/硬件故障）
#: 合并成**一次** journalctl 扫描：--grep 由 journald 过滤，比跑三遍快得多。
#: awk 始终输出 0 值，grep 无匹配退出码为 1 的问题也就不存在了；末尾仍加
#: `|| true`，避免 journalctl 无权限时把整次采集判失败。
KLOG_CMD = (
    "journalctl -k --no-pager -q "
    "--grep='NV_ERR_NO_MEMORY|oom-kill|Out of memory|NVRM: Xid|Hardware Error|mce:' "
    "2>/dev/null | awk '/NV_ERR_NO_MEMORY/{n++} "
    "/oom-kill|Out of memory/{o++} "
    "/NVRM: Xid|Hardware Error|mce:/{x++} "
    "END{print \"nverr=\" n+0 \" oom=\" o+0 \" xid=\" x+0}' || true"
)

#: 兼容旧名：PROBE_TEMPLATE 的占位符仍是 __NVERR_CMD__（tests/test_smoke.py
#: 会检查占位符残留），避免为了改名再动一遍脚本契约。
NVERR_CMD = KLOG_CMD

PROBE_TEMPLATE = r"""
echo "===SYS==="
hostname
uptime -p
cat /proc/loadavg
nproc
cat /proc/uptime
echo "===GPU==="
nvidia-smi --query-gpu=temperature.gpu,utilization.gpu,power.draw,power.limit,clocks.current.sm,clocks.max.sm,clocks_throttle_reasons.hw_thermal_slowdown,clocks_throttle_reasons.sw_thermal_slowdown,clocks_throttle_reasons.hw_slowdown,clocks_throttle_reasons.sw_power_cap --format=csv,noheader,nounits 2>/dev/null
echo "::::"
nvidia-smi --query-gpu=name,memory.used,memory.total --format=csv,noheader,nounits 2>/dev/null
echo "::::"
nvidia-smi --query-compute-apps=pid,process_name,used_gpu_memory --format=csv,noheader,nounits 2>/dev/null
echo "::::"
grep -E 'MemTotal|MemAvailable' /proc/meminfo 2>/dev/null
echo "===CPU==="
cat /proc/stat | head -1
echo "::::"
cat /proc/cpuinfo | grep -E 'CPU architecture|aarch64' | head -1
echo "::::"
for h in /sys/class/hwmon/*; do n=$(cat "$h/name" 2>/dev/null); case "$n" in __HWMON_CASE__) for t in "$h"/temp*_input; do cat "$t" 2>/dev/null; break; done;; esac; done
cat /sys/class/thermal/thermal_zone*/temp 2>/dev/null || true
echo "===NET==="
cat /proc/net/dev 2>/dev/null
echo "::::"
cat /proc/net/route 2>/dev/null
echo "::::"
ip -4 addr show 2>/dev/null
echo "::::"
for d in /sys/class/net/*/operstate; do echo "$(basename $(dirname $d)):$(cat $d)"; done
echo "::::"
for d in /sys/class/net/*/speed; do echo "$(basename $(dirname $d)):$(cat $d 2>/dev/null)"; done 2>/dev/null || true
echo "::::"
for d in /sys/class/net/*/address; do echo "$(basename $(dirname $d)):$(cat $d 2>/dev/null)"; done 2>/dev/null || true
echo "===DISK==="
df -l -B1 -T -x tmpfs -x devtmpfs -x squashfs -x overlay -x efivarfs -x proc -x sysfs -x devpts -x cgroup -x cgroup2 2>/dev/null
echo "::::"
for s in /sys/block/*/stat; do d=$(basename $(dirname $s)); awk '{print $1" "$3" "$7}' "$s" 2>/dev/null | sed "s/^/$d /"; done 2>/dev/null || true
echo "===NVERR==="
__NVERR_CMD__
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
if sudo -n -l 2>&1 | grep -q 'systemctl'; then echo "VLLM_SUDO=ok"; else echo "VLLM_SUDO=no"; fi
docker ps --format '{{.Names}}\t{{.Status}}\t{{.Image}}' 2>&1 | head -6 || true
echo "===PROC==="
ps -eo pid,user,%cpu,%mem,comm --sort=-%cpu --no-headers | head -8
echo "===END==="
"""


def _unit_grep_regex(vllm_cfg: dict | None) -> str:
    """把 vllm.unit_pattern（逗号分隔通配）+ vllm.service 转成 grep -E 正则。

    为什么不在探针里直接写 unit 名：本项目实际跑的是 SGLang（`dsv41.service`），
    旧探针写死 `dspark-vllm.service` 后，详情页永远显示「SGLang inactive」。
    这里统一从配置派生，换引擎/改名都不用再改代码。
    """
    from .discover import split_patterns  # 延迟导入：避免模块级互相牵扯

    alts: list[str] = []
    for pat in split_patterns((vllm_cfg or {}).get("unit_pattern")):
        # glob → 正则：先转义全部元字符，再把 \* 还原成 .*
        # （re.escape 会连 `-` 一起转义成 `\-`，在字符类外等价但可读性差，顺手还原）
        rgx = re.escape(pat).replace(r"\*", ".*").replace(r"\-", "-")
        alts.append(rgx)
    svc = ((vllm_cfg or {}).get("service") or "").strip()
    if svc:
        alts.append(re.escape(svc))
    # 去重且保持顺序
    seen: set[str] = set()
    uniq = [a for a in alts if not (a in seen or seen.add(a))]
    return "|".join(uniq) or r"dspark-.*|dsv41.*|spark-engine.*"


def build_probe(role: str, vllm_cfg: dict | None = None) -> str:
    """按角色生成探测脚本。

    仅 head 机查询推理服务 systemd unit；worker 机的服务由 head 统一管理
    （本机不存在该 unit），用 roll-managed + VLLM_ROLE 标记占位，避免误报
    inactive（与 sparkDash 的 worker 语义一致）。

    `vllm_cfg` 决定「查哪个 unit」：从 unit_pattern（默认 `dspark-*,dsv41*,spark-engine*`）
    与 vllm.service 派生，**不再写死 dspark-vllm.service**。多个 unit 中只要
    有一个 active 就算服务在跑（切换窗口内可能短暂并存）。
    """
    if role != "head":
        svc_cmd = 'echo "roll-managed"\necho "VLLM_ROLE=worker"'
    else:
        regex = _unit_grep_regex(vllm_cfg)
        svc_cmd = (
            'hit=""\n'
            "for u in $(systemctl list-units --type=service --all --no-legend "
            "2>/dev/null | awk '{print $1}' | grep -E '" + regex + "'); do\n"
            '  st=$(systemctl is-active "$u" 2>/dev/null || true)\n'
            '  printf \'VLLM_UNIT=%s:%s\\n\' "$u" "$st"\n'
            '  if [ "$st" = "active" ]; then hit="$u"; fi\n'
            "done\n"
            'if [ -n "$hit" ]; then echo "active"; else echo "inactive"; fi'
        )
    return (PROBE_TEMPLATE
            .replace("__SVC_CMD__", svc_cmd)
            .replace("__NVERR_CMD__", NVERR_CMD)
            .replace("__HWMON_CASE__", _HWMON_CASE))


# ─── 通用解析辅助 ────────────────────────────────────────────────────────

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


def _chunks(text: str, sep: str = "::::") -> list[str]:
    """把一节内的 `::::` 分段切成列表（对应 sparkDash 的 `---` split）。"""
    return [c.strip() for c in text.split(sep)]


def _num(value: str) -> float | None:
    try:
        return float(value)
    except (ValueError, TypeError):
        return None


def _int(value: str) -> int | None:
    try:
        return int(float(value))
    except (ValueError, TypeError):
        return None


def _smi_number(value: str) -> float | None:
    """解析 nvidia-smi 的数值字段：`[N/A]`、`N/A`、空串 → None。"""
    t = str(value).strip()
    if not t:
        return None
    if t.lower().lstrip("[").rstrip("]") == "n/a":
        return None
    n = _num(t)
    return n if n is not None and n == n else None  # 过滤 NaN


def _smi_bool(value: str) -> bool:
    """解析 clocks_throttle_reasons 的取值：`active` / `not active` / 0x位掩码。"""
    t = str(value).strip()
    low = t.lower()
    if low == "active":
        return True
    if low.replace(" ", "") == "notactive":
        return False
    if low.startswith("0x"):
        try:
            return int(t, 16) != 0
        except ValueError:
            return False
    return False


# ─── 各域解析（口径严格对齐 sparkDash）────────────────────────────────────

def _parse_sensor_temp(raw: str) -> float:
    """从毫摄氏度文本里取第一个落在 (0, 200000) 的值，换算成 ℃。

    输入可以是 hwmon 的白名单温度，也可以是 thermal_zone 的全量兜底值；
    hwmon 段拼在前面，所以天然实现了「hwmon 优先」。
    """
    for line in str(raw).splitlines():
        v = _num(line.strip())
        if v is not None and 0 < v < 200000:
            return round(v / 1000.0, 1)
    return 0.0


def parse_cpu_stat(line: str) -> dict | None:
    """解析 /proc/stat 首行为 {total, used}，仅取前 8 个时间字段。"""
    parts = line.split()
    if not parts or parts[0] != "cpu":
        return None
    vals = [_num(x) for x in parts[1:9]]
    if any(v is None for v in vals) or len(vals) < 8:
        return None
    user, nice, system, idle, iowait, irq, softirq, steal = vals  # type: ignore[misc]
    total = user + nice + system + idle + iowait + irq + softirq + steal
    used = total - idle - iowait
    # sparkDash 的有效性守卫：total>0 且 0<=used<=total，否则整段判失败
    if total <= 0 or used < 0 or used > total:
        return None
    return {"total": total, "used": used}


def _cpu_usage_from_stat(stat: dict | None, last: dict | None) -> int:
    """两次 /proc/stat 差分算 CPU 使用率（%）。

    差分的是计数器增量而非速率，所以采样间隔抖动不影响结果（sparkDash 同做法）。
    首次采样或计数器回绕 → 0。
    """
    if stat is None:
        return 0
    if last is None:
        return 0
    total_diff = stat["total"] - last["total"]
    used_diff = stat["used"] - last["used"]
    if total_diff <= 0:
        return 0
    return round(used_diff / total_diff * 100)


def _is_arm(cpuinfo_line: str) -> bool:
    import re

    return bool(re.search(r"CPU architecture:\s*[89]|aarch64|ARMv[89]|armv[89]",
                          cpuinfo_line or "", re.I))


def _estimate_cpu_power(usage: float | int, is_arm: bool) -> tuple[float, int]:
    """CPU 功耗线性估算模型（sparkDash 同款，非 RAPL 实测）。

    空载 = TDP 的 8%，满载线性到 TDP。返回 (draw, tdp)。
    """
    tdp = CPU_TDP_ARM if is_arm else CPU_TDP_FALLBACK
    idle_watts = tdp * 0.08
    frac = min(max(float(usage or 0) / 100.0, 0.0), 1.0)
    draw = idle_watts + (tdp - idle_watts) * frac
    return round(draw * 10) / 10, round(tdp)


def parse_meminfo(text: str) -> dict:
    """解析 MemTotal / MemAvailable（单位 kB）。"""
    import re

    out = {"total_kb": 0, "available_kb": 0}
    m = re.search(r"MemTotal:\s+(\d+)\s+kB", text or "")
    if m:
        out["total_kb"] = int(m.group(1))
    m = re.search(r"MemAvailable:\s+(\d+)\s+kB", text or "")
    if m:
        out["available_kb"] = int(m.group(1))
    return out


def parse_gpu_sections(chunks: list[str], meminfo: dict, kind: str = "spark") -> dict:
    """解析 GPU 四段：主查询 / name+memory / compute-apps / meminfo。

    VRAM 口径（sparkDash 三级回落，GB10 上最关键）：
      ① nvidia-smi memory.used —— GB10 常为 [N/A]
      ② compute-apps 各进程显存求和 —— GB10 上唯一可靠来源
      ③ total 的选择按 kind 分流（见下）
    """
    gpu_line = next((l for l in chunks[0].splitlines() if l.strip()), "") if len(chunks) > 0 else ""
    name_line = next((l for l in chunks[1].splitlines() if l.strip()), "") if len(chunks) > 1 else ""
    compute_text = chunks[2] if len(chunks) > 2 else ""
    gpu_meminfo = parse_meminfo(chunks[3] if len(chunks) > 3 else "") or meminfo

    cols = [c.strip() for c in gpu_line.split(",")] if gpu_line else []
    temperature = round(_smi_number(cols[0]) or 0) if len(cols) > 0 else 0
    usage = round(_smi_number(cols[1]) or 0) if len(cols) > 1 else 0
    power_draw = _smi_number(cols[2]) if len(cols) > 2 else None
    power_limit = _smi_number(cols[3]) if len(cols) > 3 else None
    sm_clock = _smi_number(cols[4]) if len(cols) > 4 else None
    sm_clock_max = _smi_number(cols[5]) if len(cols) > 5 else None
    hw_thermal = _smi_bool(cols[6]) if len(cols) > 6 else False
    sw_thermal = _smi_bool(cols[7]) if len(cols) > 7 else False
    hw_slowdown = _smi_bool(cols[8]) if len(cols) > 8 else False
    sw_power_cap = _smi_bool(cols[9]) if len(cols) > 9 else False

    if power_draw is None:
        power_draw = 0.0
    if power_limit is None or power_limit <= 0:
        power_limit = 120.0

    # GPU 名（第二段首列）
    name_parts = [c.strip() for c in name_line.split(",")] if name_line else []
    gpu_name = name_parts[0] if name_parts else ""

    # 进程列表 + 显存求和
    processes: list[dict] = []
    for line in compute_text.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        pid = _int(parts[0])
        if pid is None or pid <= 0:
            continue
        vram = _smi_number(parts[2]) or 0.0
        processes.append({"pid": pid, "name": parts[1] or "unknown", "vramMB": round(vram)})
    processes.sort(key=lambda p: p["vramMB"], reverse=True)
    # 求和必须在截断**之前**：Top5 只是展示用，用截断后的列表求和会让显存
    # 占用系统性偏低（进程多时少算几十 GB），进而影响统一内存百分比与告警。
    compute_sum = sum(p["vramMB"] for p in processes)
    processes = processes[:5]

    # 三级回落
    used = _smi_number(name_parts[1]) if len(name_parts) > 2 else None
    total = _smi_number(name_parts[2]) if len(name_parts) > 2 else None
    if (used is None or used == 0) and compute_sum > 0:
        used = float(compute_sum)
    if used is None:
        used = 0.0

    mem_total_mb = float(meminfo.get("total_kb", 0)) / 1024.0
    mem_avail_mb = float(meminfo.get("available_kb", 0)) / 1024.0

    if kind == "host":
        # 独显主机：优先 nvidia-smi 的显存总量
        if total is None or total <= 0:
            if mem_total_mb > 0:
                total = mem_total_mb
            else:
                total = float(MEMORY_HBM_SIZE_GB * 1024)
        available = max(0.0, float(total) - float(used))
    else:
        # GB10 共享 HBM：与 unifiedMemory 面板同分母，避免两个面板读数打架
        total = mem_total_mb if mem_total_mb > 0 else (total or 0.0)
        if total <= 0:
            total = float(MEMORY_HBM_SIZE_GB * 1024)
        available = gpu_meminfo.get("available_kb", 0) / 1024.0 or mem_avail_mb

    percentage = round(used / total * 100) if total > 0 else 0

    thermal = hw_thermal or sw_thermal
    active = bool(thermal or hw_slowdown or sw_power_cap)
    if thermal:
        reason = "thermal"
    elif sw_power_cap:
        reason = "power"
    elif hw_slowdown:
        reason = "hw"
    else:
        reason = "ok"

    if sm_clock is not None:
        sm_clock = round(sm_clock)
    if sm_clock_max is not None:
        sm_clock_max = round(sm_clock_max)
    sm_clock_pct = None
    if sm_clock is not None and sm_clock_max and sm_clock_max > 0:
        sm_clock_pct = min(100.0, round(sm_clock / sm_clock_max * 1000) / 10)

    details: list[str] = []
    if hw_thermal:
        details.append("HW thermal slowdown")
    if sw_thermal:
        details.append("SW thermal slowdown")
    if sw_power_cap:
        details.append("SW power cap")
    if hw_slowdown and not hw_thermal:
        details.append("HW slowdown")

    return {
        "name": gpu_name,
        "temperature": round(temperature),
        "usage": round(usage),
        "power": {
            "draw": round(float(power_draw), 1),
            "limit": round(float(power_limit), 1),
            "systemDraw": round(float(power_draw) + PERIPHERAL_WATTS),
        },
        "vram": {
            "used": round(float(used)),
            "total": round(float(total)),
            "percentage": round(percentage),
            "available": round(float(available)),
        },
        "processes": processes,
        # 全量进程显存之和（processes 只是 Top5 展示用）：
        # 统一内存的 GPU 侧必须用全量，否则进程多时严重偏低。
        "processVramMB": round(compute_sum),
        "throttle": {
            "thermal": bool(thermal),
            "hwSlowdown": bool(hw_slowdown),
            "powerCap": bool(sw_power_cap),
            "active": active,
            "reason": reason,
            "smClockMHz": sm_clock,
            "smClockMaxMHz": sm_clock_max,
            "smClockPct": sm_clock_pct,
            "detail": " · ".join(details) if details else "Clocks not limited",
        },
    }


def parse_unified_memory(meminfo: dict, processes: list[dict] | None = None,
                         gpu_used_mb: float | None = None) -> dict:
    """GB10 共享内存池：GPU 侧按 compute-apps 求和，CPU 侧为系统用量减去 GPU 部分。

    `gpu_used_mb` 优先于 `processes` 求和：`processes` 通常只有展示用的 Top5，
    直接求和会漏掉其余进程（显存占用偏低几十 GB）。调用方应传全量之和。
    """
    total_kb = float(meminfo.get("total_kb", 0))
    avail_kb = float(meminfo.get("available_kb", 0))
    if gpu_used_mb is None:
        gpu_used_mb = float(sum(p.get("vramMB", 0) for p in (processes or [])))
    cpu_used_kb = max(0.0, (total_kb - avail_kb) - gpu_used_mb * 1024.0)
    total_mb = round(total_kb / 1024.0)
    cpu_used_mb = round(cpu_used_kb / 1024.0)
    used_mb = round(gpu_used_mb) + cpu_used_mb
    avail_mb = round(avail_kb / 1024.0)
    pct = round(used_mb / total_mb * 100) if total_mb > 0 else 0
    oom_risk = "high" if pct > 85 else ("medium" if pct > 60 else "low")
    return {
        "total": total_mb,
        "gpuUsed": round(gpu_used_mb),
        "cpuUsed": cpu_used_mb,
        "used": used_mb,
        "available": avail_mb,
        "percentage": pct,
        "oomRisk": oom_risk,
        # 带宽只有本地 dmon 采集得到；远程路径恒 0（sparkDash 同行为）
        "bandwidth": {"current": 0.0, "peak": 400.0},
    }


def parse_ram(meminfo: dict) -> dict:
    """RAM 三元组：used = MemTotal - MemAvailable（语义同 free 的 used）。"""
    total_kb = float(meminfo.get("total_kb", 0))
    avail_kb = float(meminfo.get("available_kb", 0))
    used_kb = max(0.0, total_kb - avail_kb)
    pct = round(used_kb / total_kb * 100) if total_kb > 0 else 0
    return {
        "used": round(used_kb / 1024.0),
        "total": round(total_kb / 1024.0),
        "percentage": pct,
    }


def _is_virtual_iface(name: str) -> bool:
    return any(name.startswith(p) for p in _VIRTUAL_IFACE_PREFIXES)


def parse_disk_parent(device: str) -> str:
    """挂载分区名 → 物理块设备名（用于读 IO 统计）。

    nvme0n1p2 → nvme0n1；nvme0n1 → nvme0n1（无分区后缀时原样返回）；
    mmcblk0p1 → mmcblk0；sdb1 → sdb
    """
    import re

    # nvme/mmcblk 的分区后缀是 pN，不能走「剥尾部数字」的通则，否则
    # nvme0n1 会被误剥成 nvme0n。先按设备族剥离 pN，再回退通则。
    if re.match(r"^(nvme\d+n\d+|mmcblk\d+)", device):
        return re.sub(r"p\d+$", "", device)
    return re.sub(r"\d+$", "", device) or device


def parse_storage(df_text: str, io_text: str = "", prev_io: dict | None = None,
                  dt_sec: float = 0.0) -> list[dict]:
    """解析 `df -l -B1 -T` 输出为挂载点列表（自动发现，排除伪文件系统）。"""
    out: list[dict] = []
    seen: set[tuple] = set()
    io_map = {}
    for line in (io_text or "").splitlines():
        parts = line.split()
        if len(parts) >= 3:
            # 每行格式：<blockdev> <伪首列> <读扇区> <写扇区>
            io_map[parts[0]] = (_int(parts[2]) or 0, _int(parts[3]) or 0)

    for line in df_text.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 7:
            continue
        fsys, fstype, size, used, avail, pct, mount = parts[:7]
        if fstype in PSEUDO_FS_TYPES:
            continue
        if mount == "/boot/efi" or "/snap" in mount:
            continue
        key = (fsys, mount)
        if key in seen:
            continue
        seen.add(key)
        device = fsys.rsplit("/", 1)[-1] or fsys
        parent = parse_disk_parent(device)
        read_speed = write_speed = 0
        if parent in io_map and prev_io and dt_sec > 0:
            prev = prev_io.get(parent)
            if prev:
                prev_read, prev_write = prev
                cur_read, cur_write = io_map[parent]
                read_speed = max(0, round((cur_read - prev_read) * 512 / dt_sec))
                write_speed = max(0, round((cur_write - prev_write) * 512 / dt_sec))
        out.append({
            "device": device,
            "label": mount,
            "fstype": fstype,
            "used": round(int(used) / 1024 / 1024),
            "total": round(int(size) / 1024 / 1024),
            "available": round(int(avail) / 1024 / 1024),
            "percentage": _int(pct.rstrip("%")) or 0,
            "readSpeed": read_speed,
            "writeSpeed": write_speed,
        })
    return out


def parse_network(chunks: list[str], prev_stats: dict, now: float) -> tuple[dict, dict]:
    """解析网络五段：net/dev、route、ip addr、operstate、speed（+ address）。

    返回 (network, 新的 raw 计数基线)。接口是自动发现的，不硬编码网卡名。
    """
    import re

    dev_out = chunks[0] if len(chunks) > 0 else ""
    route_out = chunks[1] if len(chunks) > 1 else ""
    ip_out = chunks[2] if len(chunks) > 2 else ""
    oper_out = chunks[3] if len(chunks) > 3 else ""
    speed_out = chunks[4] if len(chunks) > 4 else ""
    addr_out = chunks[5] if len(chunks) > 5 else ""

    def kv_lines(text: str) -> dict[str, str]:
        m: dict[str, str] = {}
        for line in text.splitlines():
            line = line.strip()
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            m[k.strip()] = v.strip()
        return m

    oper_map = kv_lines(oper_out)
    speed_map = kv_lines(speed_out)
    addr_map = kv_lines(addr_out)

    ip_map: dict[str, str] = {}
    for block in re.split(r"\n(?=\d+:\s+)", ip_out):
        m = re.match(r"^\d+:\s+(\S+?):", block or "")
        if not m:
            continue
        ipm = re.search(r"inet\s+([\d.]+)", block)
        if ipm:
            ip_map[m.group(1)] = ipm.group(1)

    primary = None
    for line in route_out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 11 and parts[1] == "00000000":
            try:
                flags = int(parts[3], 16)
            except ValueError:
                continue
            if flags & 1:  # UP
                primary = parts[0]
                break

    interfaces: list[dict] = []
    new_stats: dict[str, dict] = {}
    for line in dev_out.splitlines()[2:]:
        parts = re.split(r"[\s:]+", line.strip())
        if len(parts) < 17:
            continue
        name = parts[0]
        if not name or _is_virtual_iface(name):
            continue
        rx = int(parts[1]) if parts[1].isdigit() else 0
        tx = int(parts[9]) if parts[9].isdigit() else 0
        new_stats[name] = {"rx": rx, "tx": tx, "time": now}

        rx_speed = tx_speed = 0
        prev = prev_stats.get(name)
        if prev:
            dt = now - prev.get("time", now)
            if dt > 0:
                rx_speed = max(0, round((rx - prev.get("rx", rx)) / dt))
                tx_speed = max(0, round((tx - prev.get("tx", tx)) / dt))
        interfaces.append({
            "name": name,
            "rxSpeed": rx_speed,
            "txSpeed": tx_speed,
            "ip": ip_map.get(name, ""),
            "operstate": (oper_map.get(name) or "unknown").lower(),
        })

    link_speed = None
    if primary:
        s = speed_map.get(primary)
        if s:
            v = _int(s)
            if v and v > 0:
                link_speed = v

    return {
        "primaryInterface": primary,
        "linkSpeedMbps": link_speed,
        "interfaces": interfaces,
        "wolMac": addr_map.get(primary or "", ""),
    }, new_stats


def _parse_proc_lines(text: str) -> list[dict]:
    """解析 ps 输出行（pid user cpu mem cmd），忽略表头。"""
    out: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("PID", "USER")):
            continue
        t = line.split(None, 4)
        if len(t) >= 5:
            out.append({"pid": t[0], "user": t[1], "cpu": t[2], "mem": t[3], "cmd": t[4]})
    return out


def parse_probe(text: str, kind: str = "spark") -> dict:
    """解析探测脚本输出为结构化 dict。

    返回结构以 sparkDash 的 SparkSnapshot.metrics 为准，并保留 dgx-monitor
    原有的 sys / hardware / services / procs（服务控制需要）。

    注意：CPU 使用率需要前后两次 /proc/stat 差分，纯函数里无法完成，
    这里先把原始 stat 放进 result["_cpu_stat"]，由 DeviceCollector 计算。
    """
    result: dict = {
        "sys": {"hostname": "", "uptime": "", "load": "", "cores": 0, "uptime_s": 0},
        "gpu": None,
        "cpu": {"usage": 0, "temperature": 0.0, "draw": 0.0, "tdp": CPU_TDP_FALLBACK},
        "ram": {"used": 0, "total": 0, "percentage": 0},
        "storage": [],
        "network": {"primaryInterface": None, "linkSpeedMbps": None, "interfaces": [], "wolMac": ""},
        "unifiedMemory": {"total": 0, "gpuUsed": 0, "cpuUsed": 0, "used": 0,
                          "available": 0, "percentage": 0, "oomRisk": "low",
                          "bandwidth": {"current": 0.0, "peak": 400.0}},
        "hardware": {"temps": {}, "fan": None},
        "services": {"vllm_active": None, "sudo_ok": True, "containers": [],
                     "units": []},
        "procs": [],
    }

    # ── SYS ───────────────────────────────────────────────────────────
    lines = _section(text, "SYS", "GPU").splitlines()
    if lines:
        result["sys"]["hostname"] = lines[0].strip()
    if len(lines) > 1:
        result["sys"]["uptime"] = lines[1].strip()
    if len(lines) > 2:
        result["sys"]["load"] = lines[2].strip()
    if len(lines) > 3:
        result["sys"]["cores"] = _int(lines[3].strip()) or 0
    if len(lines) > 4:
        first = lines[4].split()
        if first:
            v = _num(first[0])
            if v is not None:
                result["sys"]["uptime_s"] = int(v)

    # ── GPU（四段）────────────────────────────────────────────────────
    gpu_chunks = _chunks(_section(text, "GPU", "CPU"))
    gpu_meminfo = parse_meminfo(gpu_chunks[3] if len(gpu_chunks) > 3 else "")
    result["gpu"] = parse_gpu_sections(gpu_chunks, gpu_meminfo, kind=kind)
    result["unifiedMemory"] = parse_unified_memory(
        gpu_meminfo,
        result["gpu"].get("processes", []),
        gpu_used_mb=result["gpu"].get("processVramMB"))

    # ── CPU（三段：stat / cpuinfo / 温度）─────────────────────────────
    cpu_chunks = _chunks(_section(text, "CPU", "NET"))
    stat = parse_cpu_stat((cpu_chunks[0].splitlines() or [""])[0])
    result["_cpu_stat"] = stat
    is_arm = _is_arm(cpu_chunks[1] if len(cpu_chunks) > 1 else "")
    temp_text = cpu_chunks[2] if len(cpu_chunks) > 2 else ""
    result["cpu"]["temperature"] = _parse_sensor_temp(temp_text)
    # usage 由 DeviceCollector 差分后回填；这里先给 0，draw 也随之更新
    result["_is_arm"] = is_arm
    draw, tdp = _estimate_cpu_power(0, is_arm)
    result["cpu"]["draw"] = draw
    result["cpu"]["tdp"] = tdp

    result["ram"] = parse_ram(gpu_meminfo)

    # ── NET（六段）────────────────────────────────────────────────────
    net_chunks = _chunks(_section(text, "NET", "DISK"))
    network, _ = parse_network(net_chunks, {}, time.time())
    result["network"] = network

    # ── DISK（df + 块设备 IO 计数）────────────────────────────────────
    disk_chunks = _chunks(_section(text, "DISK", "NVERR"))
    result["storage"] = parse_storage(disk_chunks[0] if disk_chunks else "")

    # ── 内核异常计数（NV_ERR_NO_MEMORY / OOM / Xid）────────────────────
    # 新格式是一行 `nverr=7 oom=0 xid=0`；旧版探针只有一行裸数字（仅 NV_ERR），
    # 这里做向后兼容，避免旧采集脚本/测试样本解析失败。
    nverr_text = _section(text, "NVERR", "HARDWARE").strip()
    nverr_lines = [l for l in nverr_text.splitlines() if l.strip()]
    klog: dict[str, int] = {}
    if nverr_lines:
        for token in nverr_lines[-1].split():
            if "=" not in token:
                continue
            k, _, v = token.partition("=")
            klog[k.strip()] = max(0, _int(v) or 0)
    if "nverr" in klog:
        result["_nv_err"] = klog["nverr"]
    else:
        result["_nv_err"] = max(0, _int(nverr_lines[-1]) or 0) if nverr_lines else 0
    result["gpu"]["nvErrNoMemory"] = result["_nv_err"]
    result["gpu"]["nvErrNoMemoryDelta"] = 0
    result["unifiedMemory"]["oomKills"] = klog.get("oom", 0)
    result["unifiedMemory"]["oomKillsDelta"] = 0
    result["hardware"]["xidErrors"] = klog.get("xid", 0)
    result["hardware"]["xidErrorsDelta"] = 0

    # ── HARDWARE：全量热区与风扇（dgx-monitor 原有能力，保留）─────────
    for line in _section(text, "HARDWARE", "SVC").splitlines():
        line = line.strip()
        if ":" not in line:
            continue
        key, val = line.rsplit(":", 1)
        if not val:
            continue
        if key == "fan":
            result["hardware"]["fan"] = "none" if val == "none" else _num(val)
        elif key.startswith("tzone_"):
            ztype = key[6:]
            if not ztype:
                continue
            v = _num(val)
            if v is not None:
                result["hardware"]["temps"].setdefault(ztype, []).append(v / 1000)
        elif key.startswith("hw_"):
            name = key[3:].split(":")[0]
            v = _num(val)
            if v is not None:
                result["hardware"]["temps"].setdefault(name, []).append(v / 1000)

    # ── SVC ───────────────────────────────────────────────────────────
    for line in _section(text, "SVC", "PROC").splitlines():
        line = line.strip()
        if not line:
            continue
        if line in ("active", "inactive", "failed", "activating", "deactivating", "unknown"):
            result["services"]["vllm_active"] = line
        elif line == "roll-managed":
            result["services"]["vllm_active"] = None
            result["services"]["vllm_managed_by"] = "head"
        elif line.startswith("VLLM_ROLE="):
            result["services"]["worker"] = line == "VLLM_ROLE=worker"
        elif line.startswith("VLLM_SUDO="):
            result["services"]["sudo_ok"] = line == "VLLM_SUDO=ok"
        elif line.startswith("VLLM_UNIT="):
            # 形如 `VLLM_UNIT=dsv41.service:active`；unit 名不含冒号，rsplit 稳妥
            unit, _, st = line[len("VLLM_UNIT="):].rpartition(":")
            if unit:
                result["services"]["units"].append({"unit": unit, "state": st})
        elif "\t" in line:
            parts = line.split("\t")
            if len(parts) >= 2:
                result["services"]["containers"].append({
                    "name": parts[0], "status": parts[1],
                    "image": parts[2] if len(parts) > 2 else "",
                })

    # ── PROC ──────────────────────────────────────────────────────────
    result["procs"] = _parse_proc_lines(_section(text, "PROC", "END"))

    return result


def fetch_all_processes(alias_or_cfg, ssh_cfg: dict,
                        timeout: int | None = None) -> list[dict]:
    """SSH 实时获取设备全量进程（不截断）。alias_or_cfg 为设备 dict 或别名。

    `timeout` 覆盖 ssh.command_timeout：进程页这类"看一眼"的辅助查询应给
    短超时，避免一条慢 SSH 占住通道、把周期采集一起拖成超时。
    """
    res = ssh.run(
        alias_or_cfg,
        "ps -eo pid,user,%cpu,%mem,comm --sort=-%cpu --no-headers",
        timeout=int(timeout if timeout is not None
                    else ssh_cfg.get("command_timeout", 90)),
        connect_timeout=int(ssh_cfg.get("connect_timeout", 8)),
        batch_mode=bool(ssh_cfg.get("batch_mode", True)),
    )
    if not res.ok and not res.stdout:
        return []
    return _parse_proc_lines(res.stdout)


class DeviceCollector:
    """单台设备的周期采集器（SSH 执行 + 解析 + 差分派生）。

    需要跨采样保持的状态：
      - `_cpu_stat`：上一次 /proc/stat，用于差分算 CPU 使用率
      - `_prev_net`：每个网卡的累计字节数，用于差分算速率
      - `_prev_io`：每个块设备的读写扇区数，用于差分算磁盘 IO
    """

    def __init__(self, device_cfg: dict, ssh_cfg: dict,
                 vllm_cfg: dict | None = None):
        self.device_cfg = device_cfg
        self.device_id = device_cfg["id"]
        # alias 仅作诊断标签（SSH 层自己从 device_cfg 取），缺省不该影响采集：
        # 只配 host 的设备（paramiko 直连）在 config 里根本没有这个键。
        self.alias = device_cfg.get("alias") or ""
        self.role = device_cfg.get("role") or "worker"
        #: spark / host —— 决定 VRAM 口径（GB10 UMA vs 独显主机）
        self.kind = device_cfg.get("kind", "spark")
        #: 服务 unit 由它派生（unit_pattern / service），不再写死 dspark-vllm
        self.vllm_cfg = vllm_cfg or {}
        self.timeout = int(ssh_cfg.get("command_timeout", 90))
        self.connect_timeout = int(ssh_cfg.get("connect_timeout", 8))
        self.batch_mode = bool(ssh_cfg.get("batch_mode", True))
        self._prev_net: dict[str, dict] = {}
        self._prev_io: dict[str, tuple[int, int]] = {}
        self._prev_io_ts: float = 0.0
        self._cpu_stat: dict | None = None
        self._prev_klog: dict[str, int] = {}
        self._raw_net = False  # 兼容旧测试/外部调用

    # ── 差分辅助 ──────────────────────────────────────────────────────
    def _net_derived(self, net_chunks: list[str], now: float) -> tuple[dict, dict]:
        network, baseline = parse_network(net_chunks, self._prev_net, now)
        self._prev_net = baseline
        return network, baseline

    def _storage_derived(self, disk_chunks: list[str], now: float) -> list[dict]:
        df_text = disk_chunks[0] if disk_chunks else ""
        io_text = disk_chunks[1] if len(disk_chunks) > 1 else ""
        dt = (now - self._prev_io_ts) if self._prev_io_ts else 0.0
        storage = parse_storage(df_text, io_text, self._prev_io, dt)

        # 更新 IO 基线
        new_io: dict[str, tuple[int, int]] = {}
        for line in (io_text or "").splitlines():
            parts = line.split()
            if len(parts) >= 3:
                new_io[parts[0]] = (_int(parts[2]) or 0, _int(parts[3]) or 0)
        if new_io:
            self._prev_io = new_io
            self._prev_io_ts = now
        return storage

    def collect(self, timeout: int | None = None) -> dict:
        """采集一轮。

        `timeout` 为本次调用的命令超时（由 _tick 按本轮剩余预算折算）。用参数
        而不是临时改 `self.timeout`：上一轮卡住的 worker 可能还在跑，共享字段
        被两个线程同时改写会互相覆盖，导致「该回收的超时没生效」。
        """
        now = time.time()
        res = ssh.run(self.device_cfg, build_probe(self.role, self.vllm_cfg),
                      timeout=self.timeout if timeout is None else int(timeout),
                      connect_timeout=self.connect_timeout, batch_mode=self.batch_mode)
        if not res.ok and not res.stdout:
            return {"online": False,
                    "error": (res.stderr or "").strip() or f"SSH 退出码 {res.returncode}",
                    # 供面板区分「本轮超时，重试中」与「真的连不上/认证失败」
                    "error_kind": ssh.error_kind(res)}

        parsed = parse_probe(res.stdout, kind=self.kind)

        # 内核异常计数（NV_ERR / OOM / Xid）是**自开机以来的累计值**。报警只关心
        # 「本轮新增」，否则一次历史 OOM 会让横幅永远挂着。首次采样只建基线，
        # 不把开机前的旧错误当成刚发生（增量 0）。
        for section_name, key in (("gpu", "nvErrNoMemory"),
                                  ("unifiedMemory", "oomKills"),
                                  ("hardware", "xidErrors")):
            section = parsed.get(section_name) or {}
            cur = max(0, _int(section.get(key)) or 0)
            prev = self._prev_klog.get(key)
            section[key + "Delta"] = 0 if prev is None else max(0, cur - prev)
            self._prev_klog[key] = cur

        # CPU 使用率差分（跨采样状态）
        stat = parsed.pop("_cpu_stat", None)
        usage = _cpu_usage_from_stat(stat, self._cpu_stat)
        if stat is not None:
            self._cpu_stat = stat
        parsed["cpu"]["usage"] = usage
        draw, tdp = _estimate_cpu_power(usage, parsed.pop("_is_arm", False))
        parsed["cpu"]["draw"] = draw
        parsed["cpu"]["tdp"] = tdp

        # 整机功耗 = GPU + CPU + 外设余量（sparkDash 远程分支漏了 CPU，这里补上）
        gpu = parsed.get("gpu") or {}
        gpu.setdefault("power", {})
        gpu["power"]["systemDraw"] = round(
            float(gpu["power"].get("draw", 0)) + float(draw) + PERIPHERAL_WATTS)

        # 网络速率差分
        net_chunks = _chunks(_section(res.stdout, "NET", "DISK"))
        network, _ = self._net_derived(net_chunks, now)
        parsed["network"] = network

        # 磁盘 IO 差分
        disk_chunks = _chunks(_section(res.stdout, "DISK", "NVERR"))
        parsed["storage"] = self._storage_derived(disk_chunks, now)

        parsed["online"] = True
        parsed["ts"] = now
        return parsed
