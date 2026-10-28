"""设备状态报警：把一次采集结果判定成「需要人工关注」的告警条目。

设计约定（与 AGENTS.md 的「服务端定档」一致）：
- **判定只在后端做**，前端只负责把 active / resolved 渲染成横幅，不再解析
  指标阈值。否则同一套阈值会在 app.js、settings.js 里各写一遍并漂移。
- 告警条目必须是**稳定 key**（`设备:类别:子项`），由 AlertTracker 维护
  firstSeen / count / resolved，避免每轮采集都变成一条新告警刷屏。
- 阈值默认值刻意贴合 DGX Spark 的真实运行形态：统一内存 = 显存，权重常驻后
  稳定 95~96% 是设计常态，所以内存告警要到 97% 才提示（详见
  app._device_status 的注释），不能照搬通用 Linux 的 90%。

告警类别（kind）：
    throttle  GPU 降频（温度 / 硬件保护 / 功耗墙）
    temp      GPU / CPU 温度过高
    oom       OOM（GPU NV_ERR_NO_MEMORY 或内核 OOM killer）
    memory    统一内存 / RAM 逼近耗尽
    disk      磁盘空间不足
    network   默认路由 / 主网卡链路 / IP 地址异常
    hardware  GPU Xid 等硬件错误
    offline   设备不可达（认证失败 / 连续采集失败）
"""
from __future__ import annotations

import threading

#: 可在 config.json 的 alerts 段覆盖的阈值键（也是 GET /api/config 的返回白名单）。
#: 未配置时一律走 DEFAULT_ALERTS，保证老配置升级后行为可预期。
ALERT_KEYS = (
    "enabled",
    "gpu_temp_warn", "gpu_temp_critical",
    "cpu_temp_warn", "cpu_temp_critical",
    "mem_warn", "mem_critical",
    "disk_warn", "disk_critical",
    "resolved_keep_s",
)

DEFAULT_ALERTS = {
    "enabled": True,
    "gpu_temp_warn": 85,
    "gpu_temp_critical": 90,
    "cpu_temp_warn": 85,
    "cpu_temp_critical": 90,
    "mem_warn": 97,
    "mem_critical": 99,
    "disk_warn": 90,
    "disk_critical": 95,
    #: 已恢复的告警在横幅里保留多久（秒）。太短看不到「已恢复」，太长会一直占屏。
    "resolved_keep_s": 180,
}

SEVERITY_ORDER = {"critical": 0, "warn": 1, "info": 2}

#: 离线告警文案按 error_kind 分流（与前端 OFFLINE_PREFIX 的口径保持一致）。
_OFFLINE_TITLES = {
    "auth": "设备 SSH 认证失败",
    "connect": "设备网络不可达",
    "config": "设备 SSH 配置错误",
    "env": "设备 SSH 环境异常",
    "internal": "设备采集异常",
    "timeout": "设备连续采集超时",
}


def merged_cfg(cfg: dict | None) -> dict:
    """合并用户配置与默认值；非法值回退默认，避免手改配置把采集循环搞崩。"""
    out = dict(DEFAULT_ALERTS)
    if not isinstance(cfg, dict):
        return out
    for key, val in cfg.items():
        if key not in ALERT_KEYS:
            continue
        if key == "enabled":
            out[key] = bool(val)
        elif isinstance(val, (int, float)) and not isinstance(val, bool):
            out[key] = float(val) if key != "resolved_keep_s" else max(10.0, float(val))
    return out


def _num(raw, default: float = 0.0) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _alert(kind: str, sub: str, severity: str, title: str, detail: str,
           metric: str | None = None, value=None) -> dict:
    return {
        "kind": kind,
        "sub": sub,
        "severity": severity,
        "title": title,
        "detail": detail,
        "metric": metric,
        "value": value,
    }


def evaluate(dev_cfg: dict, data: dict | None, status: dict | None,
             cfg: dict | None = None) -> list[dict]:
    """单台设备 → 当前告警列表（不含时间戳，由 AlertTracker 补）。

    `data` 是 collector.collect 的原始结果（含 nvErrNoMemoryDelta 等差分字段），
    `status` 是 app._device_status 生成的状态摘要（offline 分支只信任它）。
    """
    cfg = merged_cfg(cfg)
    if not cfg["enabled"]:
        return []

    dev_id = str(dev_cfg.get("id") or "")
    dev_name = str(dev_cfg.get("name") or dev_id)

    st = status or {}
    if not st.get("online"):
        # state=timeout 表示「本轮没在预算内返回、还没到连续失败阈值」，前端已有
        # 黄条提示，这里不告警——否则一次 mDNS 抖动就会弹横幅，噪音太大。
        if st.get("state") == "offline":
            kind = st.get("errorKind") or "ssh"
            item = _alert(
                "offline", "", "critical",
                _OFFLINE_TITLES.get(kind, "设备离线"),
                st.get("error") or "连续采集失败，设备可能已关机或网络中断",
            )
            item["device"] = dev_name
            return [item]
        return []

    data = data or {}
    gpu = data.get("gpu") or {}
    cpu = data.get("cpu") or {}
    ram = data.get("ram") or {}
    umem = data.get("unifiedMemory") or {}
    hw = data.get("hardware") or {}
    net = data.get("network") or {}
    out: list[dict] = []

    # ── GPU 降频：优先看 nvidia-smi 的 throttle 原因 ───────────────────
    thr = gpu.get("throttle") or {}
    gpu_temp = _num(gpu.get("temperature"))
    if thr.get("active"):
        reason = str(thr.get("reason") or "")
        if thr.get("thermal") or reason == "thermal":
            severity, title = "critical", "GPU 温度过高触发降频"
        elif thr.get("hwSlowdown") or reason == "hw":
            severity, title = "critical", "GPU 硬件保护触发降频"
        elif thr.get("powerCap") or reason == "power":
            severity, title = "warn", "GPU 功耗墙触发降频"
        else:
            severity, title = "warn", "GPU 正在降频"
        bits = [f"{gpu_temp:.0f}°C" if gpu_temp else None,
                thr.get("detail") or reason or None,
                (f"SM 频率上限 {_num(thr.get('smClockPct')):.0f}%"
                 if thr.get("smClockPct") is not None else None)]
        out.append(_alert("throttle", "", severity, title,
                          " · ".join(b for b in bits if b),
                          metric="gpu_temp", value=gpu_temp or None))

    # ── 温度：降频（thermal）已覆盖时不再重复一条温度告警 ─────────────
    if gpu_temp and not thr.get("thermal"):
        if gpu_temp >= cfg["gpu_temp_critical"]:
            out.append(_alert("temp", "gpu", "critical", "GPU 温度过高",
                              f"{gpu_temp:.0f}°C（阈值 {cfg['gpu_temp_critical']:.0f}°C）",
                              metric="gpu_temp", value=gpu_temp))
        elif gpu_temp >= cfg["gpu_temp_warn"]:
            out.append(_alert("temp", "gpu", "warn", "GPU 温度偏高",
                              f"{gpu_temp:.0f}°C（阈值 {cfg['gpu_temp_warn']:.0f}°C）",
                              metric="gpu_temp", value=gpu_temp))
    cpu_temp = _num(cpu.get("temperature"))
    if cpu_temp:
        if cpu_temp >= cfg["cpu_temp_critical"]:
            out.append(_alert("temp", "cpu", "critical", "CPU 温度过高",
                              f"{cpu_temp:.0f}°C（阈值 {cfg['cpu_temp_critical']:.0f}°C）",
                              metric="cpu_temp", value=cpu_temp))
        elif cpu_temp >= cfg["cpu_temp_warn"]:
            out.append(_alert("temp", "cpu", "warn", "CPU 温度偏高",
                              f"{cpu_temp:.0f}°C（阈值 {cfg['cpu_temp_warn']:.0f}°C）",
                              metric="cpu_temp", value=cpu_temp))

    # ── OOM：NV_ERR_NO_MEMORY / 内核 OOM killer 都用**本轮增量**判定 ───
    # 累计计数自开机以来一直 >0，直接拿它告警会让一次历史 OOM 永远挂着横幅。
    nv_delta = int(_num(gpu.get("nvErrNoMemoryDelta")))
    if nv_delta > 0:
        out.append(_alert(
            "oom", "gpu", "critical", "GPU 显存不足（NV_ERR_NO_MEMORY）",
            f"本轮新增 {nv_delta} 次，累计 {int(_num(gpu.get('nvErrNoMemory')))} 次",
            metric="nv_err", value=nv_delta))
    oom_delta = int(_num(umem.get("oomKillsDelta")))
    if oom_delta > 0:
        out.append(_alert(
            "oom", "kernel", "critical", "系统发生 OOM 杀进程",
            f"本轮新增 {oom_delta} 次，累计 {int(_num(umem.get('oomKills')))} 次",
            metric="oom_kills", value=oom_delta))

    # ── 内存：ram / umem 取较高者，阈值与 health 档位保持一致 ─────────
    mem_pct = max(_num(ram.get("percentage")), _num(umem.get("percentage")))
    if mem_pct >= cfg["mem_critical"]:
        out.append(_alert("memory", "", "critical", "统一内存即将耗尽",
                          f"已用 {mem_pct:.0f}%（阈值 {cfg['mem_critical']:.0f}%）",
                          metric="umem_pct", value=mem_pct))
    elif mem_pct >= cfg["mem_warn"]:
        out.append(_alert("memory", "", "warn", "统一内存接近上限",
                          f"已用 {mem_pct:.0f}%（阈值 {cfg['mem_warn']:.0f}%）",
                          metric="umem_pct", value=mem_pct))

    # ── 磁盘：每个挂载点单独一条（key 带挂载点，避免互相覆盖）─────────
    for disk in data.get("storage") or []:
        label = str(disk.get("label") or disk.get("target") or "?")
        pct = _num(disk.get("percentage"))
        if pct >= cfg["disk_critical"]:
            out.append(_alert("disk", label, "critical", "磁盘空间不足",
                              f"{label} 已用 {pct:.0f}%（阈值 {cfg['disk_critical']:.0f}%）",
                              metric="disk_pct", value=pct))
        elif pct >= cfg["disk_warn"]:
            out.append(_alert("disk", label, "warn", "磁盘空间偏紧",
                              f"{label} 已用 {pct:.0f}%（阈值 {cfg['disk_warn']:.0f}%）",
                              metric="disk_pct", value=pct))

    # ── 网络：默认路由 / 主网卡链路 / IP 地址 ─────────────────────────
    ifaces = net.get("interfaces") or []
    primary = net.get("primaryInterface")
    if not ifaces:
        out.append(_alert("network", "none", "warn", "未采集到物理网卡",
                          "可能网卡掉线或采集异常，请检查 ip addr / operstate"))
    elif not primary:
        out.append(_alert("network", "route", "warn", "未发现默认网络接口",
                          "路由表没有 0.0.0.0 默认路由，可能网线断开或网络配置异常"))
    else:
        iface = next((i for i in ifaces if i.get("name") == primary), None)
        if iface is None:
            out.append(_alert("network", "primary", "warn",
                              "默认网络接口不在物理网卡列表",
                              f"{primary} 未出现在 /proc/net/dev 的物理网卡中"))
        else:
            oper = str(iface.get("operstate") or "").lower()
            if oper in ("down", "lowerlayerdown", "dormant", "notpresent"):
                out.append(_alert("network", "link", "critical",
                                  "主网络接口链路断开",
                                  f"{primary} 链路状态 {oper}",
                                  metric="net_link", value=oper))
            elif not iface.get("ip"):
                out.append(_alert("network", "ip", "warn",
                                  "主网络接口无 IPv4 地址",
                                  f"{primary} 未分配 IPv4 地址"))

    # ── 硬件：GPU Xid（显存/硬件故障的典型信号）────────────────────────
    xid_delta = int(_num(hw.get("xidErrorsDelta")))
    if xid_delta > 0:
        out.append(_alert(
            "hardware", "xid", "critical", "GPU 硬件错误（Xid）",
            f"本轮新增 {xid_delta} 条内核 Xid/硬件错误日志，"
            f"累计 {int(_num(hw.get('xidErrors')))} 条",
            metric="xid_errors", value=xid_delta))
    fan = hw.get("fan")
    if isinstance(fan, (int, float)) and fan <= 0:
        out.append(_alert("hardware", "fan", "warn", "风扇转速异常",
                          "转速为 0，请检查风扇供电/连接"))

    for item in out:
        item["device"] = dev_name
    return out


class AlertTracker:
    """跨轮次维护告警生命周期：首次出现时间、持续轮次、恢复时间。

    为什么需要它：`_tick` 每 5s 跑一次，同一条件会被反复判定为 True。若前端
    直接渲染当前条件，横幅上的「已持续」会永远显示 0 秒，且无法区分「刚刚
    出现」与「已经烧了 20 分钟」。Tracker 用稳定 key 聚合，并保留一段时间的
    resolved 条目，让用户能看到「已恢复」而不是横幅瞬间消失。
    """

    def __init__(self):
        self._active: dict[str, dict] = {}
        self._resolved: dict[str, dict] = {}
        self._lock = threading.Lock()

    def sync(self, per_device: dict[str, list[dict]], now: float,
             resolved_keep: float = 180.0) -> dict:
        """用本轮各设备的告警集合更新状态，返回可直接 JSON 序列化的快照。"""
        current: dict[str, dict] = {}
        for dev_id, items in (per_device or {}).items():
            for item in items or []:
                key = f"{dev_id}:{item.get('kind')}:{item.get('sub') or ''}"
                current[key] = dict(item, key=key, deviceId=dev_id)

        with self._lock:
            for key, item in current.items():
                old = self._active.get(key)
                item["firstSeen"] = old["firstSeen"] if old else now
                item["count"] = int(old.get("count") or 0) + 1 if old else 1
                item["lastSeen"] = now
                item["resolved"] = False
                item["resolvedAt"] = None
                self._active[key] = item
                self._resolved.pop(key, None)

            for key in list(self._active):
                if key in current:
                    continue
                item = self._active.pop(key)
                item.update(resolved=True, resolvedAt=now, lastSeen=now)
                self._resolved[key] = item

            for key in list(self._resolved):
                at = self._resolved[key].get("resolvedAt") or now
                if now - at > resolved_keep:
                    self._resolved.pop(key, None)

            active = sorted(self._active.values(),
                            key=lambda x: (SEVERITY_ORDER.get(x.get("severity"), 9),
                                           x.get("firstSeen") or 0))
            resolved = sorted(self._resolved.values(),
                              key=lambda x: x.get("resolvedAt") or 0, reverse=True)

        counts = {"critical": 0, "warn": 0, "info": 0}
        for item in active:
            sev = item.get("severity") or "warn"
            counts[sev] = counts.get(sev, 0) + 1
        counts["total"] = len(active)
        return {"active": active, "resolved": resolved,
                "counts": counts, "updated": now}
