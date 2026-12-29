"""DGX Spark 双机监控仪表盘 — Flask 入口。

启动:
    python app.py                 # 使用 config.json（默认仅本机 127.0.0.1:5000）
    python app.py --host 0.0.0.0  # 允许局域网访问（可选，覆盖 config）
    python app.py --port 5001

配置页面可在运行时编辑设备/SSH/vLLM 配置，保存后热应用（无需重启）。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import secrets
import shlex
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory

from dgx_monitor.collector import fetch_all_processes
from dgx_monitor.control import (
    check_power_auth, device_power,
    vllm_control, vllm_status, vllm_switch,
)
from dgx_monitor.runtime import Runtime, get_runtime, set_runtime
from dgx_monitor.store import KNOWN_METRICS
from dgx_monitor import alerts as alerts_mod
from dgx_monitor import vllm as vllm_mod

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = BASE_DIR / "config.json"

# 统一日志通道：以前全仓没有 logging，采集/控制故障只有 `except: pass`，
# 只能靠面板表现猜原因。现在关键失败至少留一条 warn/exception。
log = logging.getLogger("dgx_monitor")

# 采集循环每 5s 一轮，同一条警告（如 database is locked）不能每轮刷一遍，
# 否则日志会被淹没、也拖慢写盘。同类告警 5 分钟内只记一次。
_log_times: dict[str, float] = {}


def _warn_throttled(key: str, msg: str, exc: BaseException | None = None) -> None:
    now = time.time()
    if now - _log_times.get(key, 0.0) < 300:
        return
    _log_times[key] = now
    if exc is not None:
        log.warning("%s: %s", msg, exc)
    else:
        log.warning(msg)

# 后台采集需访问 runtime，故定义模块级函数由 create_app 的 tick 调用
_lock = threading.Lock()

#: 进程页「每台设备同时在飞」的查询集合（见 api_processes）。
#: 进程页每 5s 轮询一次，若不设防，快速切换/多标签会让同一台设备叠加多条
#: ssh，把远端 sshd 会话数和本机子进程数一起推高。
_procs_inflight: set[str] = set()

#: 电源授权探测的后台线程状态（running=是否有一次探测仍在飞，started=起跑时刻）。
#: `_tick` 只负责「到点触发」，绝不同步等结果——见 _refresh_power_auth 的注释。
_power_probe = {"running": False, "started": 0.0}
_power_probe_lock = threading.Lock()
#: 后台探测卡死多久后允许重新起跑（秒）。防止某次 ssh 永不返回把开关永久锁死。
_POWER_PROBE_STALE = 120.0
#: 连续多少轮采集失败才把设备判成「真的离线」（单轮超时只显示重试中）。
OFFLINE_AFTER_FAILURES = 2

#: 进程页单次 SSH 的超时（秒）。刻意远小于 ssh.command_timeout（默认 90s）：
#: 进程列表只是辅助视图，不该占着 SSH 通道把采集循环饿死。
_PROCS_TIMEOUT = 8


def load_config(path: str | None = None) -> dict:
    cfg_path = Path(path or os.environ.get("DGX_MONITOR_CONFIG", DEFAULT_CONFIG))
    with open(cfg_path, "r", encoding="utf-8") as f:
        return json.load(f)


def resolve_config_path(path: str | None = None) -> Path:
    """解析配置文件路径（与 load_config 完全一致），供启动与保存共用。

    以前保存时用的是 `rt.cfg_path`，而 `create_app(None)` 拿到的是 None，
    于是 `DGX_MONITOR_CONFIG` 指定了别的文件也会**写回项目根 config.json**，
    表现为「保存成功但重启后不生效」。这里统一解析一次。
    """
    if path:
        return Path(path).expanduser()
    return Path(os.environ.get("DGX_MONITOR_CONFIG", DEFAULT_CONFIG)).expanduser()


def _write_text_atomic(path: Path, text: str) -> None:
    """原子写文本：同目录临时文件 + os.replace。

    直接 open(..., "w") 会先截断目标文件，中途异常/断电就留下半截 JSON，
    下次启动 load_config 直接抛异常且没有备份可回滚。os.replace 在同一文件
    系统内是原子操作，要么旧内容、要么新内容。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_config_atomic(path: Path, cfg: dict) -> None:
    """原子写配置（JSON 序列化后交给 _write_text_atomic）。"""
    _write_text_atomic(path, json.dumps(cfg, ensure_ascii=False, indent=2))



def _auth_token(cfg: dict | None) -> str:
    """读取 auth.token（可选认证令牌）；未配置时返回空串（兼容模式）。

    auth 不是对象时（手改配置写错类型）按「未配置」处理，绝不能在这里抛
    AttributeError——它挂在每个 /api/* 的 before_request 上。
    """
    auth = (cfg or {}).get("auth")
    if not isinstance(auth, dict):
        return ""
    return auth.get("token", "") or ""


# 仪表盘可显示图表清单（与 static/charts.js 顺序一致）。设置页可勾选子集，
# 未配置（旧配置）时默认全部显示。
# 注意：这里只列**真有消费点**的 id（app.js 的 chartEnabled(...)）。历史上
# netall/req/tokrate 只剩设置页复选框、没有对应 sparkline，勾了也没效果，
# 已移除；vLLM 请求数/Token 速率改由 dashboard.vllm_metrics 控制。
DEFAULT_CHARTS = [
    "cpu", "gpu", "mem", "disk", "gpupower", "net", "temp",
]

# vLLM 卡片可显示参数清单（与 static/charts.js 的 VLLM_METRICS 顺序一致，
# id 对应 index.html 中 .metric[data-vmetric] 与 app.js 的渲染键）。
# 设置页可勾选子集，未配置（旧配置）时默认全部显示。
DEFAULT_VLLM_METRICS = [
    "running", "waiting", "prompt", "gentotal", "genrate", "genthr", "genavg",
    "prefill", "kvcache", "gpucache", "prefixh",
    "ttft", "tpot", "e2e", "queue", "infer",
    "avgprompt", "avggen", "swapped", "preempt", "success",
]


def _disk_metric(target) -> str | None:
    """磁盘挂载点 → 持久化指标名：'/' → disk_pct_root，'/srv' → disk_pct_srv，
    '/mnt/data' → disk_pct_mnt_data（/ 替换为 _，便于 URL 路由与查询）。"""
    t = str(target or "").strip()
    if not t.startswith("/"):
        return None
    suffix = t.strip("/").replace("/", "_")
    return f"disk_pct_{suffix or 'root'}"


def _pct_value(raw) -> float | None:
    """把使用率归一化为浮点数：`42%` / `42` / `42.0` → 42.0；异常 → None。"""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    try:
        return float(str(raw).strip().rstrip("%"))
    except (TypeError, ValueError):
        return None


def _disk_row(disk: dict) -> tuple[str, float] | None:
    """单个挂载点 → (指标名, 使用率)；不可用时返回 None。

    sparkDash 口径下挂载点字段名是 storage[].label、占比是 percentage（数字）。
    """
    metric = _disk_metric(disk.get("label") or disk.get("target"))
    if not metric:
        return None
    pct = _pct_value(disk.get("percentage", disk.get("pct")))
    if pct is None:
        return None
    return metric, pct


def _disk_rows(device_id: str, disk: dict) -> list[tuple[str, str, float]]:
    """单个挂载点 → 持久化批次行（供 append_many 用）。"""
    row = _disk_row(disk)
    return [(device_id, row[0], row[1])] if row else []


def _append_disk(dst, device_id: str, disk: dict) -> None:
    """把单个挂载点的使用率写入内存存储（单条 append 语义）。"""
    row = _disk_row(disk)
    if row:
        dst.append(device_id, row[0], row[1])


def _device_metrics(data: dict) -> dict[str, float | None]:
    """把一次采集结果摊平成 {指标名: 数值}，供内存环缓冲与 SQLite 共用。

    字段来源见 collector.parse_probe（sparkDash 口径）；值为 None 的项由
    store.append 自行跳过，不会写进曲线。
    """
    cpu = data.get("cpu") or {}
    gpu = data.get("gpu") or {}
    ram = data.get("ram") or {}
    umem = data.get("unifiedMemory") or {}
    hw = data.get("hardware") or {}
    gpower = gpu.get("power") or {}
    vram = gpu.get("vram") or {}
    throttle = gpu.get("throttle") or {}

    fan = hw.get("fan")
    if not isinstance(fan, (int, float)):
        fan = None

    storage = data.get("storage") or []
    read_bps = sum(int(s.get("readSpeed") or 0) for s in storage)
    write_bps = sum(int(s.get("writeSpeed") or 0) for s in storage)

    metrics: dict[str, float | None] = {
        "cpu_pct": cpu.get("usage"),
        "cpu_temp": cpu.get("temperature"),
        "cpu_power": cpu.get("draw"),
        "gpu_util": gpu.get("usage"),
        "gpu_temp": gpu.get("temperature"),
        "gpu_power": gpower.get("draw"),
        "gpu_power_limit": gpower.get("limit"),
        "gpu_power_system": gpower.get("systemDraw"),
        "gpu_vram_pct": vram.get("percentage"),
        "gpu_vram_used": vram.get("used"),
        "gpu_vram_total": vram.get("total"),
        "gpu_sm_clock_pct": throttle.get("smClockPct"),
        "mem_pct": ram.get("percentage"),
        "mem_used": ram.get("used"),
        "mem_total": ram.get("total"),
        "umem_pct": umem.get("percentage"),
        "umem_gpu": umem.get("gpuUsed"),
        "umem_cpu": umem.get("cpuUsed"),
        "umem_used": umem.get("used"),
        "umem_available": umem.get("available"),
        "disk_read_bps": read_bps if storage else None,
        "disk_write_bps": write_bps if storage else None,
        "fan_rpm": fan,
        "nv_err": gpu.get("nvErrNoMemory"),
    }

    # 网络：每块物理网卡一组（动态前缀 net_*，历史查询白名单另行放行）
    for iface in (data.get("network") or {}).get("interfaces") or []:
        name = iface.get("name")
        if not name:
            continue
        metrics[f"net_rx_{name}"] = iface.get("rxSpeed")
        metrics[f"net_tx_{name}"] = iface.get("txSpeed")
    return metrics


def _device_status(dev_cfg: dict, data: dict | None, error: str | None = None,
                   error_kind: str = "", fail_count: int = 0) -> dict:
    """sparkDash 风格的设备状态结构（Overview 卡片与设备详情共用）。

    只保留前端渲染需要的摘要字段，避免把整份采集结果塞进卡片；
    health 档位（ok/warn/critical/offline）由服务端一次算好，前端直接取用。
    """
    if not data or not data.get("online"):
        offline = {"online": False, "health": "offline",
                   "error": error if error is not None else (data or {}).get("error")}
        # 把「为什么不可用」分类透出：单轮超时（timeout）只是本轮没在预算内
        # 返回，连续 2 轮才按真的离线处理。前端据此显示「重试中」而不是红色
        # 「无法连接」——历史问题就是把两者混为一谈。
        if error_kind:
            offline["errorKind"] = error_kind
        offline["failCount"] = int(fail_count or 0)
        offline["state"] = ("timeout"
                            if error_kind == "timeout" and fail_count < OFFLINE_AFTER_FAILURES
                            else "offline")
        return offline

    gpu = data.get("gpu") or {}
    cpu = data.get("cpu") or {}
    ram = data.get("ram") or {}
    umem = data.get("unifiedMemory") or {}
    throttle = gpu.get("throttle") or {}
    storage = data.get("storage") or []
    net = data.get("network") or {}
    vram = gpu.get("vram") or {}

    disk_pct = max([int(s.get("percentage") or 0) for s in storage], default=0)
    nv_err = int(gpu.get("nvErrNoMemory") or 0)
    nv_delta = int(gpu.get("nvErrNoMemoryDelta") or 0)
    ram_pct = int(ram.get("percentage") or 0)
    umem_pct = int(umem.get("percentage") or 0)

    # 档位判定。⚠️ 阈值必须贴合 DGX Spark 的真实运行形态：
    # 统一内存 = host RAM 就是显存，权重常驻后 ram/umem 稳定在 95~96% 是
    # **设计常态**（MEM_FRACTION_STATIC ≥ 0.944），不是异常。按通用 Linux 的
    # "内存 ≥90% 告警"来判会让三台在服务正常时也全红，完全失去告警意义。
    # 因此：内存类只在逼近极限（≥99%）才 critical，≥97% 才 warn。
    if (throttle.get("active") or disk_pct >= 95
            or ram_pct >= 99 or umem_pct >= 99):
        health = "critical"
    elif (float(cpu.get("temperature") or 0) >= 85 or float(gpu.get("temperature") or 0) >= 85
          or ram_pct >= 97 or umem_pct >= 97
          or disk_pct >= 90 or nv_err > 0):
        health = "warn"
    else:
        health = "ok"

    return {
        "online": True,
        "health": health,
        "hostname": (data.get("sys") or {}).get("hostname") or dev_cfg.get("name", ""),
        "role": dev_cfg.get("role", ""),
        "uptime": (data.get("sys") or {}).get("uptime", ""),
        "load": (data.get("sys") or {}).get("load", ""),
        "cores": (data.get("sys") or {}).get("cores", 0),
        "gpu": {
            "name": gpu.get("name", ""),
            "usage": gpu.get("usage", 0),
            "temperature": gpu.get("temperature", 0),
            "vramPct": vram.get("percentage", 0),
            "vramUsed": vram.get("used", 0),
            "vramTotal": vram.get("total", 0),
            "power": (gpu.get("power") or {}).get("draw", 0),
            "systemPower": (gpu.get("power") or {}).get("systemDraw", 0),
            "processCount": len(gpu.get("processes") or []),
        },
        "cpu": {"usage": cpu.get("usage", 0), "temperature": cpu.get("temperature", 0),
                "draw": cpu.get("draw", 0), "tdp": cpu.get("tdp", 0)},
        "ram": {"used": ram.get("used", 0), "total": ram.get("total", 0),
                "percentage": ram.get("percentage", 0)},
        "unifiedMemory": {
            "total": umem.get("total", 0), "gpuUsed": umem.get("gpuUsed", 0),
            "cpuUsed": umem.get("cpuUsed", 0), "used": umem.get("used", 0),
            "available": umem.get("available", 0), "percentage": umem.get("percentage", 0),
            "oomRisk": umem.get("oomRisk", "low"),
            "oomKills": int(umem.get("oomKills") or 0),
            "oomKillDelta": int(umem.get("oomKillsDelta") or 0),
        },
        "storage": [{"label": s.get("label", ""), "percentage": s.get("percentage", 0),
                     "used": s.get("used", 0), "total": s.get("total", 0)}
                    for s in storage],
        "network": {
            "primaryInterface": net.get("primaryInterface"),
            "linkSpeedMbps": net.get("linkSpeedMbps"),
            "rxSpeed": sum(int(i.get("rxSpeed") or 0) for i in net.get("interfaces") or []),
            "txSpeed": sum(int(i.get("txSpeed") or 0) for i in net.get("interfaces") or []),
        },
        "throttle": {
            "active": bool(throttle.get("active")),
            "reason": throttle.get("reason", "ok"),
            "detail": throttle.get("detail", ""),
            "smClockPct": throttle.get("smClockPct"),
        },
        "nvErrNoMemory": nv_err,
        "nvErrDelta": nv_delta,
        "hardware": {
            "xidErrors": int((data.get("hardware") or {}).get("xidErrors") or 0),
            "xidDelta": int((data.get("hardware") or {}).get("xidErrorsDelta") or 0),
        },
        "services": {
            "vllm_active": (data.get("services") or {}).get("vllm_active"),
            "managed_by": (data.get("services") or {}).get("vllm_managed_by"),
        },
    }


def _is_known_metric(metric: str) -> bool:
    """历史查询/导出白名单：已知静态指标 + 动态前缀（net_*/disk_pct_*）。"""
    return metric in KNOWN_METRICS or metric.startswith(("net_", "disk_pct_"))


def _dashboard_charts(cfg: dict) -> list[str]:
    """读取 dashboard.charts：显式数组（含空数组）原样返回；未配置时回退全量。"""
    charts = (cfg.get("dashboard") or {}).get("charts")
    if isinstance(charts, list):
        return charts
    return list(DEFAULT_CHARTS)


def _vllm_metrics(cfg: dict) -> list[str]:
    """读取 dashboard.vllm_metrics（首页 vLLM 卡片显示哪些参数），
    语义与 _dashboard_charts 一致：显式数组原样返回，未配置回退全量。"""
    items = (cfg.get("dashboard") or {}).get("vllm_metrics")
    if isinstance(items, list):
        return items
    return list(DEFAULT_VLLM_METRICS)


def _public_config(cfg: dict) -> dict:
    """配置脱敏视图（白名单）：仅返回页面所需字段，敏感字段一律不带。"""
    device_keys = ("id", "name", "role", "host", "port", "user", "alias", "mgmt_ip",
                   "kind")
    devices = []
    for d in cfg.get("devices", []):
        dd = {k: d.get(k) for k in device_keys}
        dd["_has_password"] = bool(d.get("password"))
        dd["_has_key_file"] = bool(d.get("key_file"))
        devices.append(dd)
    # 注意：vllm 只返回**非敏感**字段。engine/image/start_timeout 由后端运维
    # 手工配置（设置页无对应输入框），但必须一起返回，否则 GET→PUT 往返会丢。
    vllm_keys = ("api_base", "model", "service", "head_device", "container_name",
                 "default_service", "services", "unit_pattern",
                 "engine", "image", "start_timeout")
    vllm = cfg.get("vllm") or {}
    vllm_view = {k: vllm.get(k) for k in vllm_keys}
    # 服务表脱敏：仅返回公开展示字段（无敏感项，但统一保留 id/label 等）
    if isinstance(vllm_view.get("services"), list):
        vllm_view["services"] = [
            {k: s.get(k) for k in
             ("id", "label", "service", "container_name", "model", "description", "default")}
            for s in vllm_view["services"]
        ]
    vllm_view["_has_api_key"] = bool(vllm.get("api_key"))
    ssh_keys = ("connect_timeout", "command_timeout", "batch_mode")
    ssh = cfg.get("ssh") or {}
    fanboard_keys = ("enabled", "base_url", "fan_id", "timeout", "poll_interval_s",
                     "device_map", "thermal_defaults")
    fanboard = cfg.get("fanboard") or {}
    alerts_cfg = cfg.get("alerts")
    alerts_view = ({k: v for k, v in alerts_cfg.items()
                    if k in alerts_mod.ALERT_KEYS}
                   if isinstance(alerts_cfg, dict) else {})
    return {
        "listen": cfg.get("listen", {"host": "127.0.0.1", "port": 5000}),
        "auth": {"token_configured": bool(_auth_token(cfg))},
        "ssh": {k: ssh.get(k) for k in ssh_keys},
        "collect_interval": cfg.get("collect_interval", 5),
        "history_points": cfg.get("history_points", 600),
        "storage": cfg.get("storage", {"db_path": "data/metrics.db", "retention_days": 0}),
        # 区分「未配置」（回退全量）与「显式空数组」（用户全部取消勾选）
        "dashboard": {"charts": _dashboard_charts(cfg),
                      "vllm_metrics": _vllm_metrics(cfg)},
        # 报警阈值：只回传已知键，避免把未知字段写回配置文件
        "alerts": alerts_view,
        "devices": devices,
        "vllm": vllm_view,
        "fanboard": {k: fanboard.get(k) for k in fanboard_keys},
    }


def _deep_merge(base: dict, patch: dict) -> dict:
    """把 patch 递归合并到 base 上，返回新 dict（不修改入参）。

    合并规则：
    - 两边都是 dict → 逐键递归（缺失的键保留 base 的值）
    - 其它（list / 标量 / 类型不一致）→ 整体替换

    为什么需要它：设置页只提交它渲染过的字段，而 PUT 的语义是「替换整份配置」。
    没有合并时，凡设置页没渲染的键（vllm.engine/image/start_timeout、
    fanboard 整段、devices[].kind ...）都会被**静默删除**。改为「提交什么改什么，
    没提交的保持原值」后，新增配置键不会再因为前端忘了加输入框而丢数据。
    代价：无法通过 PUT 删除某个键（清空某个字段请提交空字符串 / 空数组）。
    """
    out = dict(base)
    for k, v in patch.items():
        old = out.get(k)
        if isinstance(v, dict) and isinstance(old, dict):
            out[k] = _deep_merge(old, v)
        else:
            out[k] = v
    return out


def _merge_devices(old_cfg: dict, new_cfg: dict) -> None:
    """按 id 合并设备数组：保留未提交的设备级键（kind/key_file 等）。

    devices 是 list，_deep_merge 会整体替换，所以这里单独处理：用户删掉的设备
    应当真的消失（以提交的列表为准），但**仍在列表里的设备**要继承旧字典里
    未被提交的键。
    """
    old_by_id = {d.get("id"): d for d in old_cfg.get("devices", []) or []}
    merged = []
    for d in new_cfg.get("devices", []) or []:
        old = old_by_id.get(d.get("id"))
        merged.append(_deep_merge(old, d) if isinstance(old, dict) else d)
    new_cfg["devices"] = merged


def _strip_derived(cfg: dict) -> None:
    """剥除 GET 视图回传的派生字段（_has_* / token_configured），避免落盘。"""
    for d in cfg.get("devices", []):
        for k in [k for k in d if k.startswith("_")]:
            del d[k]
    vllm = cfg.get("vllm")
    if isinstance(vllm, dict):
        for k in [k for k in vllm if k.startswith("_")]:
            del vllm[k]
        if isinstance(vllm.get("services"), list):
            for s in vllm["services"]:
                if isinstance(s, dict):
                    for k in [k for k in s if k.startswith("_")]:
                        del s[k]
    auth = cfg.get("auth")
    if isinstance(auth, dict) and "token_configured" in auth:
        del auth["token_configured"]


def _keep_secrets(old_cfg: dict, new_cfg: dict) -> None:
    """前端留空的敏感字段回填为旧值（密码/key_file/api_key/auth.token），就地修改 new_cfg。"""
    old_by_id = {d.get("id"): d for d in old_cfg.get("devices", [])}
    for d in new_cfg.get("devices", []):
        old = old_by_id.get(d.get("id"))
        if not old:
            continue
        if not d.get("password") and old.get("password"):
            d["password"] = old["password"]
        if not d.get("key_file") and old.get("key_file"):
            d["key_file"] = old["key_file"]
    nv = new_cfg.get("vllm")
    ov = old_cfg.get("vllm")
    if isinstance(nv, dict) and isinstance(ov, dict):
        if not nv.get("api_key") and ov.get("api_key"):
            nv["api_key"] = ov["api_key"]
        # 服务表为「可选覆盖层」（label/描述/容器名），设置页不再编辑：
        # 保存设置时若未提交 services 则沿用旧值，避免误删
        if "services" not in nv and isinstance(ov.get("services"), list):
            nv["services"] = ov["services"]
    # auth.token 不在设置页表单内：未提交新 token 时保留旧值，避免被清空。
    # 提交了**非对象**的 auth 时不在这里修（那会被静默改成旧值），留给
    # _validate_cfg 报 400——非法输入应该被拒绝，而不是被悄悄吞掉。
    auth_new = new_cfg.get("auth")
    if auth_new is None or isinstance(auth_new, dict):
        if not _auth_token(new_cfg) and _auth_token(old_cfg):
            new_cfg["auth"] = old_cfg.get("auth", {})
    # listen 由 config.json/启动参数管理，设置页无此字段：始终保留旧值
    if old_cfg.get("listen"):
        new_cfg["listen"] = old_cfg["listen"]


def _collect_device(collector, timeout: int | None = None) -> dict:
    """单台设备采集（供并行 executor 调用）。

    `collect()` 内部只读写自己的差分状态（每台设备一个实例、每轮一个线程），
    异常在调用侧兜底；此处仅透传 collector 的输出。
    """
    return collector.collect(timeout=timeout)


def _refresh_power_auth(devices_cfg: list[dict], ssh_cfg: dict, rt=None) -> None:
    """在后台刷新各设备的「电源免密授权」标记（不阻塞采集）。

    为什么必须挪到后台：`check_power_auth` 是每台一条 SSH（`sudo -n -l`），
    放在 `_tick` 里就是**串行**执行，一旦链路抖动，3 台 × 20s 超时会把整轮
    采集卡住 60~70 秒（历史库实测 61.7 / 70.1s 的空档，同期页面完全不动）。
    而它只决定电源按钮要不要置灰，完全不需要跟采集同步。

    `rt` 是发起这次探测的 Runtime：进程被换成新 Runtime（测试里的
    `set_runtime`、异常重建）后直接放弃，绝不把结果写到别人的 state 上。
    """
    try:
        for dev_cfg in devices_cfg:
            try:
                ok = check_power_auth(dev_cfg, ssh_cfg)
            except Exception:  # noqa: BLE001 - 单台探测失败按未授权处理
                ok = False
            cur = get_runtime()
            if rt is not None and cur is not rt:
                return
            if cur is None:
                return
            with _lock:
                entry = cur.state["devices"].get(dev_cfg.get("id"))
                if entry is not None:
                    entry["power_auth"] = ok
    finally:
        with _power_probe_lock:
            _power_probe["running"] = False


def _submit_collect(collector, deadline: float) -> dict:
    """把本轮剩余时间折算成命令超时后采集单台设备。

    为什么需要它：_tick 只用 fut.result(timeout=...) 放弃**等待**，底层的
    ssh 进程并不会因此停下——它仍按自己的 command_timeout（默认 90s）继续跑。
    一旦某台设备的 ssh 卡住，卡着的 worker 线程 + 子进程就会在下一轮继续
    叠加，最终拖垮所有设备（实测线程 11→28、远端堆积 17 个已认证但命令
    未执行的 sshd 会话）。传入剩余时间后，超时即触发 ssh._exec_system 的
    回收路径，卡住的进程在本轮内就被清掉。
    """
    remain = deadline - time.time()
    if remain <= 0:
        return {"online": False, "error": "采集超时（>本轮预算，已取消）",
                "error_kind": "timeout"}
    # 留 1.5s 余量：让命令先自己超时、走 ssh 的回收路径并返回，
    # 而不是与 fut.result 的 deadline 撞在同一刻（那样 worker 仍会
    # 带着未回收的子进程继续跑）。下限 3s 避免极端情况下立即超时。
    # 用参数传入而不是临时改 collector.timeout：上一轮卡住的 worker 可能
    # 还在跑，共享字段被两个线程同时改写会互相覆盖。
    return _collect_device(collector, timeout=max(3, int(remain - 1.5)))


#: 计数器差分窗口最多拉宽的倍数（相对 collect_interval）与下限（秒）。
#: 见 _instant_rate 的说明：SGLang 的 token 计数器按 ~10s 批量 flush，
#: 5s 采样窗口经常抓空；窗口拉宽是唯一能拿到真实数值的办法，但要设上限，
#: 否则「空闲很久后的一波突发」会被摊到整段空档上，显示成远小于真实的速率。
_RATE_WINDOW_CAP_FACTOR = 6
_RATE_WINDOW_CAP_MIN = 60.0


def _engine_busy(metrics: dict) -> bool:
    """引擎当前是否在真正干活（有请求在跑或在排队）。

    只用于决定差分窗口要不要拉宽：忙的时候计数器没动是「还没 flush」，
    空闲时没动就是真的没产出。取不到 running/waiting 时按空闲处理，
    宁可把窗口缩回去，也不要拿一段空档去摊突发流量。
    """
    for key in ("running", "waiting"):
        if metrics.get(key):
            return True
    return False


def _instant_rate(ts: dict, key: str, total: float | None, now_t: float,
                  interval: float, busy: bool) -> float | None:
    """相邻两次采样的计数器差分求速率（tok/s），并把基线写回 ts。

    **为什么不能只除 collect_interval**：SGLang 的
    `sglang:generation_tokens_total` 是各请求的汇总计数器，引擎按约 10s 的
    节奏批量 flush 一次（实测 deepseek-v4.1-flash：`num_running_reqs=1`、
    `gen_throughput` 42~76 tok/s 持续解码，计数器却每 8~10s 才跳约 400）。
    5s 采样窗口因此大部分落在两次 flush 之间，增量恒为 0 —— 实测 8 分钟
    93 个样本里 76 个是 0 tok/s，看着像「没有请求」，实际一直在解码。

    处理方式：
    - 计数器没动且引擎在忙 → **不动基线**，等下一次 flush，用拉宽后的窗口
      （增量 ÷ 真实时间差）算速率，得到的就是这段窗口的真实平均值；
    - 计数器没动且引擎空闲 → 基线时间戳推到当前，避免空闲几分钟后的一波
      突发被摊到整段空档上；
    - 窗口超过 interval×6（下限 60s）仍没动 → 重新建基线，防止引擎自报忙
      但计数器长期冻结时把速率越算越小。

    key 取 "gen" / "prompt"，对应 ts 里的基线键 prev_<key> 与时间戳
    prev_<key>_ts（两个计数器各自 flush，不能共用一个时间基线）。
    """
    base_key, ts_key = f"prev_{key}", f"prev_{key}_ts"
    if total is None:
        # 本轮没拿到计数（探测失败/指标缺失）：基线不动，恢复后窗口覆盖断档
        return None
    base, base_ts = ts.get(base_key), ts.get(ts_key)
    if base is None or base_ts is None:
        ts[base_key], ts[ts_key] = total, now_t
        return None
    delta = total - base
    if delta < 0:
        # 引擎重启致计数归零：重建基线，本轮无速率（不污染曲线）
        ts[base_key], ts[ts_key] = total, now_t
        return None
    if delta == 0:
        cap = max(float(interval) * _RATE_WINDOW_CAP_FACTOR, _RATE_WINDOW_CAP_MIN)
        if not busy or (now_t - base_ts) > cap:
            ts[ts_key] = now_t
        return 0.0
    dt = now_t - base_ts
    ts[base_key], ts[ts_key] = total, now_t
    return round(delta / dt, 2) if dt > 0 else None


def _remember_rate(ts: dict, key: str, rate: float | None, now_t: float) -> None:
    """记下最近一次非零速率（0 与 None 不覆盖），供面板空闲时回退展示。"""
    if rate is None or rate <= 0:
        return
    ts[f"last_{key}"] = rate
    ts[f"last_{key}_ts"] = now_t


def _rate_hold(ts: dict, key: str, now_t: float) -> dict | None:
    """取「最近一次非零速率」及其年龄（秒），供 _tick 透给前端。"""
    val = ts.get(f"last_{key}")
    at = ts.get(f"last_{key}_ts")
    if val is None or at is None:
        return None
    return {"value": val, "age_s": max(0, int(now_t - at))}


def _tick() -> None:
    """单轮采集。读取当前 runtime（PUT 配置后可能已被替换）。"""
    rt = get_runtime()
    if rt is None:
        return
    devices_cfg = rt.devices_cfg
    ssh_cfg = rt.ssh_cfg
    vllm_cfg = rt.vllm_cfg
    store = rt.store
    interval = rt.interval
    generation = rt.generation

    # 设备采集并行化：SSH 探测是最耗时环节，各设备之间无共享状态，并发执行
    # 以消除「多设备串行累加」带来的长周期（实际周期 ≈ 最慢那台 + interval）。
    # 每台设备一个线程（collectors 实例内部隔离 net_rate 差值，天然线程安全）。
    # 采集完成后按设备顺序在主线程写 state / store（写操作很快且带内部锁）。
    #
    # 超时保护：每台设备的结果最多等 budget 秒。没有它时，某台设备 SSH 卡住
    # 会把整轮拖到 command_timeout（默认 90s）——表现为「所有设备一起变慢、
    # 面板长时间不更新」。超时只影响该设备（本轮记离线/超时），其余照常刷新。
    results: list[tuple[str, dict]] = []
    pool = ThreadPoolExecutor(max_workers=max(1, len(devices_cfg)),
                              thread_name_prefix="collect")
    try:
        futures: list[tuple[str, object]] = []
        # 整轮预算：至少给 2 个采集周期，避免把「本来就慢但健康」的设备误判为
        # 超时（真机实测 head 机单轮 3~4s，与默认 5s 间隔同量级）。上限 30s，
        # 保证即使 interval 很大时也不会一轮卡死太久。用统一 deadline 而非各自
        # 计时，避免 N 台串行等待把总时长放大成 N×budget。
        #
        # deadline 必须在**提交任务前**算好：每台设备的 ssh 命令超时由它推导
        # （见 _collect_with_budget），这样卡住的命令会在本轮内自我回收，
        # 而不是留到 command_timeout 才结束。
        budget = min(30.0, max(10.0, float(interval) * 2))
        deadline = time.time() + budget
        for dev_cfg in devices_cfg:
            did = dev_cfg["id"]
            collector = rt.collectors.get(did)
            if collector is None:
                continue
            futures.append((did, pool.submit(_submit_collect, collector, deadline)))
        for did, fut in futures:
            remain = deadline - time.time()
            try:
                data = fut.result(timeout=max(0.01, remain))
            except FuturesTimeout:
                data = {"online": False,
                        "error": f"采集超时（>{budget:.0f}s 未返回）",
                        "error_kind": "timeout"}
            except Exception as exc:  # noqa: BLE001 - 单台采集异常兜底
                data = {"online": False, "error": f"采集异常: {exc}",
                        "error_kind": "internal"}
            results.append((did, data))
    except Exception:  # noqa: BLE001 - 并行框架异常不退出
        log.exception("采集并行框架异常（本轮剩余设备跳过）")
    finally:
        # 不 wait：卡住的 worker 留给它自己超时，不能阻塞下一轮 tick。
        # cancel_futures 取消尚未开始的任务，避免排队任务越积越多。
        pool.shutdown(wait=False, cancel_futures=True)

    dev_by_id = {d.get("id"): d for d in devices_cfg}
    # 采集期间可能发生了热重载（PUT /api/config 走 Runtime.reload，原地换掉
    # cfg/state/collectors 并把 generation+1）。本轮结果是按**旧配置**采集的：
    # 发布到新 state 会混入已删除设备、报警也按旧设备表判定，而 store 也已
    # 换新（写到旧环形缓冲等于白写）。直接丢弃这一轮，下一轮就用新配置。
    # 注意不能只比较 `get_runtime() is rt`：热重载是原地替换，runtime 对象不变。
    if get_runtime() is not rt or rt.generation != generation:
        log.info("采集期间配置已热重载，丢弃本轮结果")
        return
    #: 本轮每台设备的告警集合，循环结束后统一交给 AlertTracker 聚合。
    per_dev_alerts: dict[str, list[dict]] = {}
    for did, data in results:
        online = bool(data.get("online"))
        kind = "" if online else str(data.get("error_kind") or "ssh")
        with _lock:
            # 紧接着 _lock 内再取一次 state：热重载会**替换** rt.state，
            # 使用 tick 开头缓存的旧 state 会把本轮结果写进即将被丢弃的对象
            # （保存配置后那一轮看不见更新）。_lock 同时保护 reload，因此在锁内
            # 取到的 state 与本锁块内的写入必然属于同一个 Runtime。
            state = rt.state
            # 先建条目再写字段：热重载（Runtime.reload 会重建 state）或设备集合
            # 变动后，这里可能还没有该设备，直接下标赋值会抛 KeyError，导致
            # 其后的所有设备结果都不再写入 state（表现为一批设备永远不刷新）。
            entry = state["devices"].setdefault(did, {
                "id": did, "name": did,
                "role": "", "online": False,
                "power_auth": None, "data": None, "error": None})
            # 连续失败计数：单轮超时不足以断定「设备挂了」（mDNS/链路抖动 8s
            # 就恢复的情况很常见），前端据此先给黄条「重试中」，连续 2 轮才判红。
            entry["fail_count"] = 0 if online else int(entry.get("fail_count") or 0) + 1
            entry["error_kind"] = None if online else kind
            entry["online"] = online
            entry["data"] = data
            entry["error"] = data.get("error") if not online else None
            # sparkDash 风格状态摘要（Overview 卡片与详情页共用）
            status = _device_status(
                dev_by_id.get(did, {}), data if online else None,
                error=entry["error"], error_kind=kind,
                fail_count=entry["fail_count"])
            entry["status"] = status
        # 报警判定：离线分支只信 status（state=timeout 不告警），在线分支用原始
        # data（需要 nvErrNoMemoryDelta / oomKillsDelta / operstate 等字段）。
        try:
            per_dev_alerts[did] = alerts_mod.evaluate(
                dev_by_id.get(did, {}), data, status, rt.cfg.get("alerts"))
        except Exception:  # noqa: BLE001 - 单台判定异常不能拖垮整轮采集
            log.exception("设备报警判定异常（%s）", did)
            per_dev_alerts[did] = []
        if not online:
            continue
        metrics = _device_metrics(data)
        # CPU 温度：sparkDash 的传感器口径取不到值（0/None）时，回退 dgx-monitor
        # 原有的 acpitz 热区最大值，避免老设备上温度曲线断档
        if not metrics.get("cpu_temp"):
            acpitz = data.get("hardware", {}).get("temps", {}).get("acpitz") or []
            if acpitz:
                metrics["cpu_temp"] = max(acpitz)
                metrics["cpu_temp_acpitz"] = max(acpitz)
        # 内存 store（实时图表）：可靠性高，写失败仅影响本设备，不中断循环
        for name, value in metrics.items():
            store.append(did, name, value)
        for disk in data.get("storage") or []:
            _append_disk(store, did, disk)
        # 持久化到 SQLite：可能因文件锁/IO 等问题失败（如跨 Docker 挂载的
        # 'database is locked'）。必须 per-device 隔离：写第一台失败不能
        # 中断整个 for 循环，否则会连累后续所有设备都不被采集（表现为其他
        # 设备永远显示离线）。SQLite 写入线程通过内部锁串行化。
        #
        # 用 append_many 单事务写入：原先每个指标一次 append 会打 ~30 次
        # commit/设备（实测 1.84ms/行），批量后 0.02ms/行（约 93 倍）。
        try:
            rows = [(did, name, value) for name, value in metrics.items()]
            for disk in data.get("storage") or []:
                rows.extend(_disk_rows(did, disk))
            rt.persist.append_many(rows)
        except Exception as exc:  # noqa: BLE001 - 持久化失败不中断采集循环
            _warn_throttled("persist:append", f"持久化写入失败（{did}）", exc)

    # 报警生命周期：所有设备处理完再同步。本轮没有结果的设备（collector 缺失 /
    # 设备被删除）也要参与同步，否则它们的旧告警会永远挂在 active 里。
    for dev_cfg in devices_cfg:
        per_dev_alerts.setdefault(dev_cfg.get("id"), [])
    aconf = alerts_mod.merged_cfg(rt.cfg.get("alerts"))
    with _lock:
        state = rt.state
        state["alerts"] = rt.alerts.sync(
            per_dev_alerts, time.time(),
            resolved_keep=aconf["resolved_keep_s"])

    # vLLM 状态。fetch_status 内部会做 HTTP（/health、/metrics、/v1/models），
    # 直连失败时还要叠加 SSH 兜底，最坏可累积到 ~25s，足以把整轮 tick 拖垮。
    # 这里给它一个独立预算：超时就沿用上一轮结论，而不是把面板刷成离线
    # （服务慢 ≠ 服务挂了，闪断会让用户误判）。
    vstatus = None
    try:
        vpool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vllm")
        try:
            vfut = vpool.submit(vllm_mod.fetch_status, vllm_cfg,
                                devices_cfg, ssh_cfg)
            vstatus = vfut.result(timeout=max(3.0, float(interval)))
        finally:
            vpool.shutdown(wait=False, cancel_futures=True)
    except FuturesTimeout:
        with _lock:
            prev = rt.state.get("vllm") or {}
        if prev.get("reachable") is not None:
            # 浅拷贝沿用上次结果（metrics 是同一份冻结快照）。stale 标记
            # 供下方 token 统计跳过差分（冻结计数差分恒为 0），也让前端能
            # 提示「数据已冻结」而不是把假 0 当成实测值。
            vstatus = dict(prev)
            vstatus["error"] = "状态采集超时（沿用上次结果）"
            vstatus["stale"] = True
    except Exception as exc:  # noqa: BLE001
        vstatus = {"reachable": False, "error": f"vLLM 状态采集异常: {exc}"}
    if vstatus is None:
        vstatus = {"reachable": False, "error": "状态采集超时"}
    with _lock:
        state = rt.state
        state["vllm"] = vstatus
        # token 统计：自最近一次重置以来的平均生成速率（tok/s）与累计生成量
        m = vstatus.get("metrics", {})
        gen_total = m.get("generation_tokens_total")
        now_t = time.time()
        ts = state.setdefault("token_stats", {})
        if vstatus.get("stale"):
            # 采集超时沿用上次结果：metrics 是同一份冻结快照，照常差分必然
            # 得到 0 tok/s，且平均速率会随分母增长单调缩水（历史 bug：面板
            # 长期「生成速率恒 0 / 数值严重偏小」却仍报在线）。超时轮跳过
            # 差分与基线更新，沿用上一轮算好的速率（dict(prev) 浅拷贝已把
            # gen_rate 等键带过来）；基线不动 → 恢复后下一轮的差分窗口
            # 自动覆盖整个超时期间，数值仍然正确。
            pass
        else:
            if gen_total is not None:
                if not ts.get("reset_ts") or ts.get("base_gen") is None:
                    # 首次采集、重置后或基线缺失：重建基线，尚无平均
                    ts["reset_ts"] = now_t
                    ts["base_gen"] = gen_total
                    gen_dn = None
                    gen_avg = None
                else:
                    dt = now_t - ts["reset_ts"]
                    gen_dn = gen_total - ts["base_gen"]
                    if gen_dn < 0:
                        # vLLM 重启致计数归零：重置基线重新统计
                        ts["reset_ts"] = now_t
                        ts["base_gen"] = gen_total
                        gen_dn = None
                        gen_avg = None
                    else:
                        gen_avg = round(gen_dn / dt, 2) if dt > 0 else None
            else:
                gen_dn = gen_avg = None
            # 瞬时速率（tok/s）：计数器差分 ÷ 真实时间差。基线更新、窗口拉宽、
            # 空闲/重启的处理全在 _instant_rate 里（SGLang 的 token 计数器按
            # ~10s 批量 flush，固定除 collect_interval 会让活跃解码也常年显示 0）。
            busy = _engine_busy(m)
            prompt_total = m.get("prompt_tokens_total")
            gen_rate = _instant_rate(ts, "gen", gen_total, now_t, interval, busy)
            prefill_rate = _instant_rate(ts, "prompt", prompt_total, now_t,
                                         interval, busy)
            # 最近一次非零速率：面板在 0 值/无样本时回退显示，避免一直挂 0 tok/s
            _remember_rate(ts, "gen", gen_rate, now_t)
            _remember_rate(ts, "prompt", prefill_rate, now_t)
            # 兼容旧键：prev_ts 是「上一轮拿到计数的时间」，用于诊断与日志
            if gen_total is not None or prompt_total is not None:
                ts["prev_ts"] = now_t
            vstatus["prefill_rate"] = prefill_rate
            vstatus["gen_total"] = gen_dn
            vstatus["gen_avg_tps"] = gen_avg
            vstatus["gen_rate"] = gen_rate
            # 历史值（最近一次非零速率 + 年龄）：本轮是 0 或拿不到样本时，
            # 前端显示它并标注「上次」，而不是把 0 tok/s 当成当前实测。
            vstatus["gen_rate_hold"] = _rate_hold(ts, "gen", now_t)
            vstatus["prefill_rate_hold"] = _rate_hold(ts, "prompt", now_t)
    head_cfg = vllm_mod.head_cfg_of(vllm_cfg, devices_cfg)
    head_id = head_cfg.get("id") if head_cfg else None
    if head_id and vstatus.get("reachable"):
        m = vstatus.get("metrics", {})
        # 内存与持久化共用同一份 (指标名, 取值) 清单，避免两处各写一遍而漂移。
        # 速率统一从 vstatus 读：超时沿用轮没有本轮差分结果，值在浅拷贝里。
        # 超时轮不落盘瞬时速率——冻结差分（恒 0）或携带旧值写进历史都是
        # 假数据，跳过本轮让 sparkline 留空档，比画一条假平线/假 0 更诚实。
        stale = bool(vstatus.get("stale"))
        vrows = [
            ("vllm_running", m.get("running")),
            ("vllm_waiting", m.get("waiting")),
            ("gen_rate", None if stale else vstatus.get("gen_rate")),
            ("prefill_rate", None if stale else vstatus.get("prefill_rate")),
            ("vllm_kv_cache", m.get("kv_cache_pct")),
            ("vllm_prefix_hit", m.get("prefix_hit_rate")),
            ("vllm_ttft", m.get("ttft_avg")),
        ]
        for name, value in vrows:
            store.append(head_id, name, value)
        try:
            rt.persist.append_many([(head_id, name, value)
                                    for name, value in vrows])
        except Exception as exc:  # noqa: BLE001 - 持久化失败不影响内存图表
            _warn_throttled("persist:vllm", "推理服务指标持久化失败", exc)

    # 低频刷新电源权限（每 30s；首次立即检测）。**必须异步**：这条探测是
    # 每台一条 SSH（`sudo -n -l`），早先在这里串行执行，一旦链路抖动就会把
    # 整轮采集卡住 3×20s（实测 61.7~70.9s 的面板冻住）。现在只触发后台线程，
    # 上一轮还没跑完就跳过，不叠加、不阻塞。
    now_t = time.time()
    if now_t - rt.last_power_check >= 30:
        with _power_probe_lock:
            busy = _power_probe["running"] and (
                now_t - _power_probe["started"] < _POWER_PROBE_STALE)
            if not busy:
                _power_probe["running"] = True
                _power_probe["started"] = now_t
                rt.last_power_check = now_t
        if not busy:
            threading.Thread(target=_refresh_power_auth,
                             args=(devices_cfg, ssh_cfg, rt),
                             name="power-auth", daemon=True).start()

    # FanBoard：按 poll_interval_s 节流「非阻塞」刷新板子实时状态缓存。
    # 板子 HTTP 响应可能慢（实测 fanboard-cdb4.local 约 3s），若同步等待会
    # 显著拉长整个采集周期。改用 poll_fetch_nonblocking() 立即返回，让拉取
    # 在 daemon 线程后台进行：功能保留、刷新不再被拖慢、失败静默降级。
    try:
        fb = rt.fanboard
        if fb.enabled and fb.base_url:
            poll = fb.poll_interval_s
            if now_t - getattr(rt, "_fanboard_last_poll", 0.0) >= poll:
                fb.poll_fetch_nonblocking()
                setattr(rt, "_fanboard_last_poll", now_t)
    except Exception as exc:  # noqa: BLE001 - 上报故障不阻塞采集
        _warn_throttled("fanboard:poll", "FanBoard 状态拉取失败", exc)


def _collect_loop() -> None:
    """后台采集主循环。

    采用「周期内固定 tick」：记录本轮开始时间，sleep 到距下一 tick 的固定
    间隔（扣掉本轮实际耗时）。相比「处理完才 sleep 整段」，采样点时间戳更
    均匀，且某轮超耗时不会把 sleep 整段累加拖延（超时则立即续下一轮）。
    """
    while True:
        rt = get_runtime()
        interval = rt.interval if rt else 5
        tick_start = time.time()
        try:
            _tick()
        except Exception:  # noqa: BLE001 - 采集循环永不退出
            log.exception("采集轮次异常（循环继续）")
        remain = interval - (time.time() - tick_start)
        if remain > 0:
            time.sleep(remain)


def _normalize_devices(cfg: dict) -> None:
    """补齐设备记录的派生字段（name / role / alias / port），再交给校验与写盘。

    背景：`Runtime._init_state` 与 `DeviceCollector` 历史上按下标取
    `name` / `role` / `alias`。API 客户端提交「只配 host」的设备（paramiko
    路径完全合法）能通过校验、写盘成功，随后热应用抛 KeyError → 500，
    而**磁盘上留下的正是这份坏配置**，重启时 create_app 直接崩溃。

    这里在写盘前统一补默认值；runtime/collector 侧另有 `.get` 兜底，因为
    手改 config.json 不经过本函数，启动路径同样不能被一个缺键打死。
    """
    devices = cfg.get("devices")
    if not isinstance(devices, list):
        return
    for d in devices:
        if not isinstance(d, dict):
            continue
        did = str(d.get("id") or "")
        alias = d.get("alias") if isinstance(d.get("alias"), str) else ""
        name = d.get("name") if isinstance(d.get("name"), str) else ""
        if not name.strip():
            d["name"] = alias or did
        if not isinstance(d.get("role"), str) or not d["role"].strip():
            d["role"] = "worker"
        if not isinstance(d.get("alias"), str):
            d["alias"] = ""
        if d.get("port") is None:
            d["port"] = 22


def _validate_cfg(cfg: dict) -> str | None:
    """校验配置，返回 None 或错误信息。

    数值必须校验范围：`collect_interval` 一旦是 0/负数，采集循环会退化成
    **无间隔空转**，每轮都去打一轮 SSH，把机器和远端一起拖垮；这类配置错误
    必须在保存时就挡住，而不是等它跑起来才发现。
    """
    if not isinstance(cfg, dict):
        return "配置必须是 JSON 对象"
    devices = cfg.get("devices")
    if not isinstance(devices, list) or not devices:
        return "至少需要一台设备"
    seen: set[str] = set()
    for d in devices:
        if not isinstance(d, dict):
            return "devices 里的每一项都必须是对象"
        did = d.get("id")
        if not did:
            return "设备缺少 id"
        if did in seen:
            return f"设备 id 重复: {did}"
        seen.add(did)
        # 这些字段会被 Runtime/DeviceCollector 直接使用，类型错会让热应用或
        # 请求处理抛异常（不是「配置不生效」而是 500），必须在这儿挡住。
        for key in ("name", "role", "host", "alias", "user"):
            val = d.get(key)
            if val is not None and not isinstance(val, str):
                return f"设备 {did} 的 {key} 必须是字符串"
        if d.get("role") and d["role"] not in ("head", "worker"):
            return f"设备 {did} 的 role 只能是 head 或 worker"
        if not (d.get("host") or d.get("alias")):
            return f"设备 {did} 需配置 host 或 alias"
        port = d.get("port")
        if port is not None:
            if isinstance(port, bool):
                return f"设备 {did} 的 port 必须是 1~65535 的整数"
            try:
                port_num = int(port)
            except (TypeError, ValueError):
                return f"设备 {did} 的 port 必须是 1~65535 的整数"
            if not 1 <= port_num <= 65535:
                return f"设备 {did} 的 port 必须是 1~65535 的整数"
    if not isinstance(cfg.get("vllm"), dict):
        return "缺少 vllm 配置"
    auth = cfg.get("auth")
    if auth is not None and not isinstance(auth, dict):
        # _auth_token 会对 auth 调 .get()，非对象会在每个 /api/* 请求里抛 500
        return "auth 必须是对象（可用 auth.token）"
    vllm_cfg = cfg.get("vllm") or {}
    for key in ("api_base", "head_device", "unit_pattern", "engine", "image",
                "model", "container_name", "service", "default_service"):
        val = vllm_cfg.get(key)
        if val is not None and not isinstance(val, str):
            return f"vllm.{key} 必须是字符串"

    err = _check_num(cfg, "collect_interval", lo=1, hi=3600)
    if err:
        return err
    err = _check_num(cfg, "history_points", lo=10, hi=1_000_000, integer=True)
    if err:
        return err
    storage = cfg.get("storage")
    if isinstance(storage, dict):
        err = _check_num(storage, "retention_days", lo=0, hi=36500, integer=True)
        if err:
            return "storage.retention_days " + err
        db = storage.get("db_path")
        if db is not None and (not isinstance(db, str) or not db.strip()):
            return "storage.db_path 不能为空"
    ssh = cfg.get("ssh")
    if isinstance(ssh, dict):
        for key in ("connect_timeout", "command_timeout"):
            err = _check_num(ssh, key, lo=1, hi=3600)
            if err:
                return "ssh." + key + " " + err
    vllm = cfg.get("vllm") or {}
    err = _check_num(vllm, "start_timeout", lo=10, hi=7200)
    if err:
        return "vllm.start_timeout " + err
    fb = cfg.get("fanboard")
    if isinstance(fb, dict):
        for key in ("timeout", "poll_interval_s"):
            err = _check_num(fb, key, lo=1, hi=600)
            if err:
                return "fanboard." + key + " " + err
    alerts = cfg.get("alerts")
    if isinstance(alerts, dict):
        if "enabled" in alerts and not isinstance(alerts["enabled"], bool):
            return "alerts.enabled 必须是布尔值"
        for key in ("gpu_temp_warn", "gpu_temp_critical",
                    "cpu_temp_warn", "cpu_temp_critical"):
            err = _check_num(alerts, key, lo=0, hi=200)
            if err:
                return "alerts." + key + " " + err
        for key in ("mem_warn", "mem_critical", "disk_warn", "disk_critical"):
            err = _check_num(alerts, key, lo=0, hi=100)
            if err:
                return "alerts." + key + " " + err
        err = _check_num(alerts, "resolved_keep_s", lo=10, hi=3600)
        if err:
            return "alerts.resolved_keep_s " + err
        # warn 阈值必须低于 critical，否则 critical 永远先命中、warn 形同虚设
        for warn_key, crit_key in (("gpu_temp_warn", "gpu_temp_critical"),
                                   ("cpu_temp_warn", "cpu_temp_critical"),
                                   ("mem_warn", "mem_critical"),
                                   ("disk_warn", "disk_critical")):
            w, c = alerts.get(warn_key), alerts.get(crit_key)
            if isinstance(w, (int, float)) and isinstance(c, (int, float)) and w >= c:
                return f"alerts.{warn_key} 必须小于 alerts.{crit_key}"
    return None


def _check_num(container: dict, key: str, lo: float, hi: float,
               integer: bool = False) -> str | None:
    """校验 container[key] 的数值范围；缺失视为使用默认值（不报错）。

    返回错误后缀（调用方拼字段名），None 表示合法。
    """
    if key not in container or container[key] is None:
        return None
    val = container[key]
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return "必须是数字"
    if integer and int(val) != val:
        return "必须是整数"
    if val < lo or val > hi:
        return f"必须在 {lo:g}~{hi:g} 之间（当前 {val:g}）"
    return None


def create_app(config_path: str | None = None, start_loop: bool = True) -> Flask:
    cfg = load_config(config_path)
    rt = Runtime(cfg)
    # 保存时沿用这里解析出的路径（DGX_MONITOR_CONFIG 也必须生效）
    rt.cfg_path = str(resolve_config_path(config_path))
    set_runtime(rt)
    app = Flask(__name__, static_folder="static", static_url_path="")

    @app.before_request
    def _check_api_auth():
        """配置了 auth.token 时，所有 /api/* 需带 Authorization: Bearer <token>。"""
        if not request.path.startswith("/api/"):
            return None
        rt = get_runtime()
        if rt is None:
            return jsonify({"error": "服务未就绪"}), 503  # fail-closed
        auth_cfg = rt.cfg.get("auth")
        if auth_cfg is not None and not isinstance(auth_cfg, dict):
            # 手改配置写错类型：宁可 fail-closed 也不能当成「没配 token」放行
            return jsonify({"error": "配置错误：auth 必须是对象（auth.token）"}), 503
        token = _auth_token(rt.cfg)
        if not token:
            return None  # 未配置 token：兼容模式放行
        header = request.headers.get("Authorization", "")
        if header.startswith("Bearer ") and secrets.compare_digest(header[7:], token):
            return None
        return jsonify({"error": "未认证：请输入 config.json 中 auth.token"}), 401

    @app.before_request
    def _reject_form_mutations():
        """阻断 form 编码 CSRF：所有写操作必须为 application/json。"""
        if request.method in ("POST", "PUT", "DELETE") and request.path.startswith("/api/"):
            if not request.is_json:
                return jsonify({"error": "控制请求必须以 application/json 提交"}), 415
        return None

    if start_loop and not app.config.get("_collect_started"):
        threading.Thread(target=_collect_loop, daemon=True).start()
        app.config["_collect_started"] = True

    # ---- 页面 ----
    @app.get("/")
    def index():
        return send_from_directory(app.static_folder, "index.html")

    @app.get("/settings")
    def settings():
        return send_from_directory(app.static_folder, "settings.html")

    @app.get("/history")
    def history_page():
        return send_from_directory(app.static_folder, "history.html")

    # ---- 只读 API ----
    @app.get("/api/config")
    def api_config():
        rt = get_runtime()
        cfg = rt.cfg if rt else load_config()
        return jsonify(_public_config(cfg))

    @app.put("/api/config")
    def api_config_save():
        submitted = request.get_json(silent=True) or {}
        if not isinstance(submitted, dict):
            return jsonify({"error": "配置必须是 JSON 对象"}), 400
        rt = get_runtime()
        old_cfg = rt.cfg if rt else {}
        # 「提交什么改什么」：未提交的键沿用旧配置，避免设置页漏渲染的字段被删
        new_cfg = _deep_merge(old_cfg, submitted)
        # devices 是 list（整体替换语义），但仍在列表里的设备要继承未提交的键
        _merge_devices(old_cfg, new_cfg)
        # 留空敏感字段回填旧值（密码/API key/auth.token/listen），避免前端覆盖丢失
        _keep_secrets(old_cfg, new_cfg)
        # 剥除 GET 视图回传的派生字段（_has_* 等），避免落盘
        _strip_derived(new_cfg)
        # 补齐缺省的派生字段（name/role/alias/port）：以前缺键会通过校验并写盘，
        # 随后 reload 抛 KeyError → 500，磁盘上留下「重启即崩」的配置。
        _normalize_devices(new_cfg)
        err = _validate_cfg(new_cfg)
        if err:
            return jsonify({"error": err}), 400
        # 写盘路径与启动时解析出来的必须一致（含 DGX_MONITOR_CONFIG）
        path = rt.cfg_path if rt else None
        cfg_path = Path(path) if path and str(path) not in ("None", "") else resolve_config_path()
        # 保留旧文件原文：热应用失败时要能原样回滚（校验通过 ≠ 一定能构建 Runtime）
        old_text: str | None = None
        try:
            old_text = cfg_path.read_text(encoding="utf-8")
        except OSError:
            old_text = None
        try:
            _write_config_atomic(cfg_path, new_cfg)
        except OSError as e:
            return jsonify({"error": f"配置写入失败: {e}"}), 500
        # 热应用：复用同一个 Runtime（保留任务历史 / SQLite 连接 / generation）
        try:
            with _lock:
                if rt is None:
                    set_runtime(Runtime(new_cfg))
                    get_runtime().cfg_path = str(cfg_path)
                else:
                    rt.reload(new_cfg)
                    rt.cfg_path = str(cfg_path)
        except Exception as exc:  # noqa: BLE001 - 热应用失败必须回滚磁盘
            log.exception("配置热应用失败，回滚磁盘配置")
            if old_text is not None:
                try:
                    _write_text_atomic(cfg_path, old_text)
                except OSError:
                    log.exception("配置回滚失败（磁盘可能残留新配置）")
            return jsonify({
                "error": f"配置已通过校验但热应用失败，已回滚: {exc}"}), 500
        return jsonify({"ok": True, "message": "配置已保存并热应用"})

    @app.get("/api/overview")
    def api_overview():
        rt = get_runtime()
        with _lock:
            snapshot = json.loads(json.dumps(rt.state))
            task_list = rt.tasks.list()
        service = snapshot.get("service") or {"unit": "", "name": "", "label": "", "model": ""}
        vllm_view = snapshot["vllm"]
        if isinstance(vllm_view, dict):
            # 把「正在运行的 LLM 服务名」附到 vllm 快照里：前端卡片标题直接显示
            # 服务名（如 spark-engine），引擎类型只在徽标/tooltip 里出现。
            vllm_view = dict(vllm_view)
            vllm_view["service_name"] = service.get("name", "")
            vllm_view["service_unit"] = service.get("unit", "")
            vllm_view["service_label"] = service.get("label", "")
        return jsonify({"devices": snapshot["devices"], "vllm": vllm_view,
                        "service": service,
                        "tasks": task_list, "started": snapshot["started"],
                        "alerts": snapshot.get("alerts") or {
                            "active": [], "resolved": [],
                            "counts": {"critical": 0, "warn": 0, "info": 0,
                                       "total": 0}, "updated": 0}})

    @app.get("/api/fanboard/status")
    def api_fanboard_status():
        """FanBoard 主板 WiFi HTTP 轮询端点。

        返回与独立部署脚本兼容的主板协议聚合 JSON
        （{"type":"hosts","hosts":[{host,ip,cpu,gpu,mem,power,gpu_temp,...},...]}），
        数据来自当前 Runtime 的 state（单一数据源）。主板配网页「绑定主机 IP」
        填本服务的局域网地址即可自动轮询。
        """
        rt = get_runtime()
        if rt is None:
            return jsonify({"error": "服务未就绪"}), 503
        # 直接解析 JSON 字符串，保证与 device_status 生成的载荷完全一致
        try:
            obj = json.loads(rt.fanboard.build_message())
        except Exception:  # noqa: BLE001
            return jsonify({"type": "hosts", "hosts": []})
        return jsonify(obj)

    @app.get("/api/fanboard/fan")
    def api_fanboard_fan_state():
        """读取 FanBoard 风扇当前运行状态（模式/风速/是否可下发）。"""
        rt = get_runtime()
        if rt is None:
            return jsonify({"error": "服务未就绪"}), 503
        return jsonify(rt.fanboard.fan_state())

    @app.post("/api/fanboard/fan")
    def api_fanboard_fan():
        """手动控制 FanBoard 风扇转速（真实下发，需二次确认）。

        请求体: {"mode":"manual"|"auto", "value":0-100}
          - "auto"   切回主板内置温控（自动转速）。
          - "manual" 切手动并设置固定风速 value（百分比 0-100）。
        直接调用板子自带的 HTTP API（见 dgx_monitor/fanboard.py）；在后台任务中
        执行并记录进度。
        """
        rt = get_runtime()
        if rt is None:
            return jsonify({"error": "服务未就绪"}), 503
        body = request.get_json(silent=True) or {}
        mode = (body.get("mode") or "").strip().lower()
        value = body.get("value")
        if mode not in ("auto", "manual"):
            return jsonify({"error": "mode 必须为 auto 或 manual"}), 400

        # 先解析并校验手动风速（避免把坏值传进后台任务）
        speed_int = None
        if mode == "manual":
            try:
                speed_int = int(value)
            except (TypeError, ValueError):
                speed_int = -1
            if not (0 <= speed_int <= 100):
                return jsonify({"error": "value 需在 0-100 之间的整数"}), 400

        # 采纳前做一次配置/通道校验，快速给出 4xx，避免空跑后台任务
        from dgx_monitor.fanboard import FanboardError
        if not (rt.fanboard.enabled and rt.fanboard.base_url):
            return jsonify({"error": "未配置 FanBoard 地址（fanboard.base_url）"}), 400

        label = "自动温控" if mode == "auto" else f"手动 {speed_int}%"

        def _run() -> str:
            try:
                res = rt.fanboard.set_fan_mode_http(mode, speed_int if mode == "manual" else None)
                return (f"已切换 FanBoard 风扇为{label}"
                        + (f"，风速 {res['speed']}%" if res.get("speed") is not None else ""))
            except FanboardError as e:
                raise RuntimeError(str(e))

        tid = rt.tasks.start("fanboard:fan", f"风扇{label}", _run)
        return jsonify({"task_id": tid})

    @app.get("/api/history/<device_id>/<metric>")
    def api_history(device_id: str, metric: str):
        """实时图数据源：以 SQLite 持久化历史为基础回填，内存最新点兜底合并。

        返回最近 window 秒（默认 history_points × collect_interval）内的数据，
        使每次重启后实时曲线能自动衔接 SQLite 中已存在的历史，不再断档。
        窗口长度前端无感知；数据按时间升序、去重返回 [[ts, value], ...]。
        """
        rt = get_runtime()
        window = int(request.args.get("window", 0) or 0)
        if window <= 0:
            window = rt.store._max * rt.interval
        start = int(time.time()) - window
        # SQLite 历史为主（含重启前数据），内存当前进程的实时点兜底合并。
        # 时间戳统一为秒（浮点），内存最新点覆盖同秒的 SQLite 值。
        merged: dict[float, float] = {}
        try:
            for ts, v in rt.persist.series(device_id, metric, start_ts=start):
                merged[float(ts)] = v
        except Exception:  # noqa: BLE001 - 持久化不可用时退化为纯内存
            merged = {}
        for ts, v in rt.store.series(device_id, metric):
            if ts >= start:
                merged[float(ts)] = v
        return jsonify({"points": [[ts, v] for ts, v in
                                   sorted(merged.items(), key=lambda x: x[0])]})

    @app.get("/api/history/batch")
    def api_history_batch():
        """批量实时图数据源：一次请求返回多组 (设备, 指标) 的序列。

        前端每个 sparkline 原本各打一次 /api/history/<dev>/<metric>：详情区
        展开时每轮 20 个 sparkline = 20 个 HTTP + 20 次 SQLite 查询。合并后
        只 1 个 HTTP 请求，查询在服务端一次完成。

        参数：device_id、metric 均为逗号分隔的多值，取**笛卡尔积**；window 秒。
        返回 {"series": {"<dev>/<metric>": [[ts,value], ...]}}——同一批里的
        组合共用一次窗口计算与一次连接，失败项返回空数组而不是整批失败。
        """
        rt = get_runtime()
        devices = [d for d in (request.args.get("device_id") or "").split(",") if d]
        metrics = [m for m in (request.args.get("metric") or "").split(",") if m]
        if not devices or not metrics:
            return jsonify({"error": "device_id 与 metric 至少各一项"}), 400
        for m in metrics:
            if not _is_known_metric(m):
                return jsonify({"error": f"不受支持的指标: {m}"}), 400
        # 上限保护：避免一次请求把大量组合全查出来（20 个 sparkline 是常态，
        # 给到 200 组合足够覆盖多设备展开场景）
        if len(devices) * len(metrics) > 200:
            return jsonify({"error": "组合数过多（设备×指标 上限 200）"}), 400

        window = int(request.args.get("window", 0) or 0)
        if window <= 0:
            window = rt.store._max * rt.interval
        start = int(time.time()) - window

        series: dict[str, list] = {}
        for dev in devices:
            for met in metrics:
                merged: dict[float, float] = {}
                try:
                    for ts, v in rt.persist.series(dev, met, start_ts=start):
                        merged[float(ts)] = v
                except Exception:  # noqa: BLE001 - 持久化不可用时退化为纯内存
                    merged = {}
                for ts, v in rt.store.series(dev, met):
                    if ts >= start:
                        merged[float(ts)] = v
                series[f"{dev}/{met}"] = [[ts, v] for ts, v in
                                          sorted(merged.items(), key=lambda x: x[0])]
        return jsonify({"series": series})

    # ---- 持久化历史查询 / 导出 ----
    @app.get("/api/persist/meta")
    def api_persist_meta():
        """持久化存储概览：可用设备、指标、行数、保留天数。"""
        rt = get_runtime()
        pridev = rt.persist.device_list()
        metr = sorted(rt.persist.metric_list())
        return jsonify({
            "db_path": rt.persist.db_path,
            "retention_days": rt.persist.retention_days,
            "count": rt.persist.count(),
            "devices": pridev,
            "metrics": metr,
        })

    @app.get("/api/persist/query")
    def api_persist_query():
        """按设备+指标+时间范围查询持久化数据，返回 [[ts, value], ...]。
        参数: device_id, metric(必填); start, end(Unix 秒, 可选); limit(可选, 默认20000)。"""
        rt = get_runtime()
        device_id = request.args.get("device_id", "")
        metric = request.args.get("metric", "")
        if not device_id or not metric:
            return jsonify({"error": "device_id 与 metric 必填"}), 400
        if not _is_known_metric(metric):
            return jsonify({"error": f"不受支持的指标: {metric}"}), 400
        start = request.args.get("start", type=int)
        end = request.args.get("end", type=int)
        limit = request.args.get("limit", default=20000, type=int)
        limit = max(1, min(limit, 500000))
        points = rt.persist.series(device_id, metric, start_ts=start, end_ts=end,
                                   limit=limit)
        return jsonify({"points": points})

    @app.get("/api/persist/export.csv")
    def api_persist_export():
        """导出持久化数据为 CSV（可多设备/多指标）。
        参数: device_id、metric 均可传逗号分隔的多值；start/end 可选；
        limit 为**每个 (设备, 指标) 组合**的行数上限（默认 200000）。
        返回 text/csv，列: ts, datetime, device_id, metric, value。"""
        rt = get_runtime()
        devices = [d for d in (request.args.get("device_id") or "").split(",") if d]
        metrics = [m for m in (request.args.get("metric") or "").split(",") if m]
        if not devices or not metrics:
            return jsonify({"error": "device_id 与 metric 至少各一项"}), 400
        for m in metrics:
            if not _is_known_metric(m):
                return jsonify({"error": f"不受支持的指标: {m}"}), 400
        start = request.args.get("start", type=int)
        end = request.args.get("end", type=int)
        limit = request.args.get("limit", default=200000, type=int)
        limit = max(1, min(limit, 1000000))

        import csv as _csv
        import io
        from datetime import datetime, timezone
        buf = io.StringIO()
        writer = _csv.writer(buf)
        writer.writerow(["ts", "datetime", "device_id", "metric", "value"])
        # limit 必须**按组合分别生效**。历史实现用一个全局 remaining 递减，
        # 第一个 (设备, 指标) 取满后 remaining 归零，嵌套 break 直接把后面所有
        # 组合都跳过——多选导出只出第一列数据，静默丢数据。
        for dev in devices:
            for met in metrics:
                pts = rt.persist.series(dev, met, start_ts=start, end_ts=end,
                                        limit=limit)
                for ts, v in pts:
                    iso = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
                    writer.writerow([ts, iso, dev, met, v])
        from flask import Response
        return Response(buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition":
                                 "attachment; filename=metrics.csv"})

    @app.post("/api/persist/clear")
    def api_persist_clear():
        """清空全部持久化历史数据（危险操作）。

        必须是 POST：这是破坏性且幂等的写操作，挂在 GET 上时，无 token 模式下
        任意网页一个 `<img src=".../api/persist/clear">` 就能清库（浏览器预取
        同样会触发）。POST 还要过 `_reject_form_mutations` 的 JSON 守卫。
        """
        rt = get_runtime()
        rt.persist.clear()
        return jsonify({"ok": True, "message": "持久化历史数据已清空"})

    @app.get("/api/vllm/logs")
    def api_vllm_logs():
        rt = get_runtime()
        lines = request.args.get("lines", default=100, type=int)
        lines = max(10, min(lines, 500))
        # 与 _tick 落盘、control 控制路径共用同一判定：head_device 过期时回退
        # 第一个 role=head，否则会出现「面板有数据但日志接口 400」的口径分裂。
        head_cfg = vllm_mod.head_cfg_of(rt.vllm_cfg, rt.devices_cfg)
        if not head_cfg:
            return jsonify({"error": "未配置 head 设备"}), 400
        from dgx_monitor import control as control_mod
        # 容器名取「当前 active 服务」的自动发现结果（切换后不会取到旧容器）
        container = control_mod.active_container_name(rt.cfg, rt.devices_cfg, rt.ssh_cfg)
        if not container:
            return jsonify({"error": "未发现正在运行的服务容器"}), 400
        # 容器名来自远端脚本挖掘：必须转义后再拼命令
        cmd = (f"docker logs --tail {int(lines)} {shlex.quote(str(container))} "
               f"2>&1 || echo '容器不存在或未运行'")
        res = control_mod._ssh(head_cfg, rt.ssh_cfg, cmd, timeout=30)
        return jsonify({"logs": res.output, "returncode": res.returncode})

    @app.get("/api/processes/<device_id>")
    def api_processes(device_id: str):
        """单台设备的全量进程列表（进程页每 5s 轮询一次）。

        ⚠️ 这里是面板**唯一由前端请求直接触发 SSH** 的入口，必须做三件事：
        1. **短超时**：不能沿用 ssh.command_timeout（默认 90s）。实测一次
           进程页轮询若卡住会占满 90 秒，期间采集循环的 SSH 全被拖成超时，
           整个面板显示所有设备离线——用户看到的就是「一点进程页就全红」。
        2. **同设备去重**：同一台设备同时只允许一条在飞，避免快速刷新时
           叠加出多条 ssh，把远端 sshd 的会话数推高。
        3. **不阻塞采集**：即使卡住，也只影响这一个请求。
        """
        rt = get_runtime()
        for d in rt.devices_cfg:
            if d["id"] != device_id:
                continue
            # 同设备并发去重：已有请求在飞就直接返回占位，避免叠加 SSH
            with _lock:
                if device_id in _procs_inflight:
                    return jsonify({"device_id": device_id, "online": True,
                                    "procs": [], "busy": True,
                                    "note": "上一轮进程查询尚未返回"})
                _procs_inflight.add(device_id)
            try:
                # 进程列表是"看一眼"的辅助数据，给 8s 足够；超时返回空并由
                # 前端提示，而不是让一条 ssh 占满 90s 拖垮整轮采集。
                procs = fetch_all_processes(d, rt.ssh_cfg, timeout=_PROCS_TIMEOUT)
            finally:
                with _lock:
                    _procs_inflight.discard(device_id)
            return jsonify({"device_id": device_id, "online": True, "procs": procs})
        return jsonify({"error": f"未找到设备: {device_id}"}), 404

    @app.post("/api/stats/reset")
    def api_stats_reset():
        """重置 token 统计基线：平均生成速率与累计生成量从 0 重新开始。"""
        rt = get_runtime()
        gen = (rt.state.get("vllm", {}).get("metrics", {}) or {}).get("generation_tokens_total")
        with _lock:
            prev = rt.state.get("token_stats", {})
            # 保留瞬时速率采样基线：重置平均统计不影响速率曲线的连续性。
            # 用**整体拷贝 + 覆盖**而不是白名单重建：差分基线已经细到
            # prev_<key> / prev_<key>_ts 与 last_<key>（最近一次非零速率），
            # 白名单漏掉任何一个都会让重置后速率丢一轮或历史值被清空
            # （历史上 prev_prompt 漏写就让 prefill 速率断过一个采样）。
            ts = dict(prev)
            ts["reset_ts"] = time.time()
            ts["base_gen"] = gen
            rt.state["token_stats"] = ts
            v = rt.state.setdefault("vllm", {})
            v["gen_total"] = None
            v["gen_avg_tps"] = None
        return jsonify({"ok": True, "message": "统计已重置"})

    # ---- 控制 API ----
    def _task_response(result) -> tuple:
        tid, err = result
        if err:
            return jsonify({"error": err}), 409
        return jsonify({"task_id": tid})

    @app.post("/api/vllm/<action>")
    def api_vllm_action(action: str):
        if action not in ("start", "stop", "restart"):
            return jsonify({"error": "不支持的操作"}), 400
        rt = get_runtime()
        return _task_response(vllm_control(rt.vllm_cfg, rt.devices_cfg, rt.ssh_cfg,
                                           action, rt.tasks))

    @app.get("/api/vllm/services")
    def api_vllm_services():
        """返回自动发现的 vLLM 服务目录（head 机 systemd unit + 启动链模型挖掘）。

        body: {units:[unit 粒度], models:[按模型去重的切换列表], active_unit,
        service_name:[正在运行的服务名], active_service:{unit,name,label,model},
        api_models:[运行中实时模型档案]}。实时 SSH 查询（只读，不影响服务）。
        head 不可达时回退 config 服务表并标注 detected=False。
        """
        rt = get_runtime()
        if rt is None:
            return jsonify({"error": "服务未就绪"}), 503
        result = vllm_status(rt.cfg, rt.devices_cfg, rt.ssh_cfg)
        # 记住当前运行的服务身份，供 /api/overview 把服务名透给仪表盘标题。
        svc = result.get("active_service") or {
            "unit": result.get("active_unit", "") or "",
            "name": result.get("service_name", "") or "",
            "label": "", "model": ""}
        with _lock:
            if get_runtime() is rt and isinstance(rt.state, dict):
                rt.state["service"] = dict(svc)
        return jsonify(result)

    @app.post("/api/vllm/switch")
    def api_vllm_switch():
        """触发多服务互斥切换。body: {"model": "<模型id>"}（推荐）或
        {"service": "<unit名|config服务id>"}（兼容）→ 返回 task_id。

        目标先按模型 id / unit 名解析（discover 目录），找不到时明确报错。
        """
        rt = get_runtime()
        if rt is None:
            return jsonify({"error": "服务未就绪"}), 503
        body = request.get_json(silent=True) or {}
        target = (body.get("model") or body.get("service") or "").strip()
        if not target:
            return jsonify({"error": "缺少 model/service 字段"}), 400
        return _task_response(
            vllm_switch(rt.cfg, rt.devices_cfg, rt.ssh_cfg, target, rt.tasks))

    @app.post("/api/device/<device_id>/<action>")
    def api_device_action(device_id: str, action: str):
        if action not in ("reboot", "shutdown"):
            return jsonify({"error": "不支持的操作"}), 400
        rt = get_runtime()
        return _task_response(device_power(rt.vllm_cfg, rt.devices_cfg, rt.ssh_cfg,
                                           device_id, action, rt.tasks))

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="DGX Spark 双机监控仪表盘")
    parser.add_argument("--host", default=None, help="监听地址（覆盖 config；0.0.0.0 允许局域网）")
    parser.add_argument("--port", type=int, default=None, help="监听端口（覆盖 config）")
    parser.add_argument("--config", default=None, help="配置文件路径（默认 ./config.json）")
    args = parser.parse_args()

    # 日志默认打到 stderr（启动器的 nohup/重定向已把 stderr 收进日志文件）。
    # 级别可用 DGX_MONITOR_LOG_LEVEL 覆盖（调试时设 DEBUG 看采集细节）。
    logging.basicConfig(
        level=os.environ.get("DGX_MONITOR_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    cfg = load_config(args.config)
    listen = cfg.get("listen") or {}
    host = args.host or listen.get("host", "127.0.0.1")
    try:
        port = args.port or int(listen.get("port", 5000))
    except (TypeError, ValueError):
        port = 5000
    app = create_app(args.config)
    devices = [d for d in (cfg.get("devices") or []) if isinstance(d, dict)]
    names = ", ".join(str(d.get("name") or d.get("id") or "未命名") for d in devices)
    print(f"[dgx-monitor] 监听 {host}:{port}  （设备: {names}）")
    app.run(host=host, port=port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
