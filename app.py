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
import os
import secrets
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
from dgx_monitor import vllm as vllm_mod

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = BASE_DIR / "config.json"

# 后台采集需访问 runtime，故定义模块级函数由 create_app 的 tick 调用
_lock = threading.Lock()


def load_config(path: str | None = None) -> dict:
    cfg_path = Path(path or os.environ.get("DGX_MONITOR_CONFIG", DEFAULT_CONFIG))
    with open(cfg_path, "r", encoding="utf-8") as f:
        return json.load(f)


def _auth_token(cfg: dict | None) -> str:
    """读取 auth.token（可选认证令牌）；未配置时返回空串（兼容模式）。"""
    return (cfg or {}).get("auth", {}).get("token", "") or ""


# 仪表盘可显示图表清单（与 static/charts.js 顺序一致）。设置页可勾选子集，
# 未配置（旧配置）时默认全部显示。
DEFAULT_CHARTS = [
    "cpu", "gpu", "mem", "disk", "gpupower",
    "net", "netall", "req", "tokrate", "temp",
]

# vLLM 卡片可显示参数清单（与 static/charts.js 的 VLLM_METRICS 顺序一致，
# id 对应 index.html 中 .metric[data-vmetric] 与 app.js 的渲染键）。
# 设置页可勾选子集，未配置（旧配置）时默认全部显示。
DEFAULT_VLLM_METRICS = [
    "running", "waiting", "prompt", "gentotal", "genrate", "genavg",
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


def _device_status(dev_cfg: dict, data: dict | None) -> dict:
    """sparkDash 风格的设备状态结构（Overview 卡片与设备详情共用）。

    只保留前端渲染需要的摘要字段，避免把整份采集结果塞进卡片；
    health 档位（ok/warn/critical/offline）由服务端一次算好，前端直接取用。
    """
    if not data or not data.get("online"):
        return {"online": False, "health": "offline", "error": (data or {}).get("error")}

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
    device_keys = ("id", "name", "role", "host", "port", "user", "alias", "mgmt_ip")
    devices = []
    for d in cfg.get("devices", []):
        dd = {k: d.get(k) for k in device_keys}
        dd["_has_password"] = bool(d.get("password"))
        dd["_has_key_file"] = bool(d.get("key_file"))
        devices.append(dd)
    vllm_keys = ("api_base", "model", "service", "head_device", "container_name",
                 "default_service", "services", "unit_pattern")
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
        "devices": devices,
        "vllm": vllm_view,
        "fanboard": {k: fanboard.get(k) for k in fanboard_keys},
    }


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
    # auth.token 不在设置页表单内：未提交新 token 时保留旧值，避免被清空
    if not _auth_token(new_cfg) and _auth_token(old_cfg):
        new_cfg["auth"] = old_cfg.get("auth", {})
    # listen 由 config.json/启动参数管理，设置页无此字段：始终保留旧值
    if old_cfg.get("listen"):
        new_cfg["listen"] = old_cfg["listen"]


def _collect_device(collector) -> dict:
    """单台设备采集（供并行 executor 调用）。collect() 内部无共享可变状态，
    异常在调用侧兜底；此处仅透传 collector 的输出。"""
    return collector.collect()


def _tick() -> None:
    """单轮采集。读取当前 runtime（PUT 配置后可能已被替换）。"""
    rt = get_runtime()
    if rt is None:
        return
    devices_cfg = rt.devices_cfg
    ssh_cfg = rt.ssh_cfg
    vllm_cfg = rt.vllm_cfg
    store = rt.store
    state = rt.state
    interval = rt.interval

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
        for dev_cfg in devices_cfg:
            did = dev_cfg["id"]
            collector = rt.collectors.get(did)
            if collector is None:
                continue
            futures.append((did, pool.submit(_collect_device, collector)))
        # 整轮预算：至少给 2 个采集周期，避免把「本来就慢但健康」的设备误判为
# 超时（真机实测 head 机单轮 3~4s，与默认 5s 间隔同量级）。上限 30s，
# 保证即使 interval 很大时也不会一轮卡死太久。用统一 deadline 而非各自
# 计时，避免 N 台串行等待把总时长放大成 N×budget。
        budget = min(30.0, max(10.0, float(interval) * 2))
        deadline = time.time() + budget
        for did, fut in futures:
            remain = deadline - time.time()
            try:
                data = fut.result(timeout=max(0.01, remain))
            except FuturesTimeout:
                data = {"online": False,
                        "error": f"采集超时（>{budget:.0f}s 未返回）"}
            except Exception as exc:  # noqa: BLE001 - 单台采集异常兜底
                data = {"online": False, "error": f"采集异常: {exc}"}
            results.append((did, data))
    except Exception:  # noqa: BLE001 - 并行框架异常不退出
        pass
    finally:
        # 不 wait：卡住的 worker 留给它自己超时，不能阻塞下一轮 tick。
        # cancel_futures 取消尚未开始的任务，避免排队任务越积越多。
        pool.shutdown(wait=False, cancel_futures=True)

    dev_by_id = {d.get("id"): d for d in devices_cfg}
    for did, data in results:
        online = bool(data.get("online"))
        with _lock:
            state["devices"][did]["online"] = online
            state["devices"][did]["data"] = data
            if did not in state["devices"]:
                state["devices"][did] = {
                    "id": did, "name": did,
                    "role": "", "online": online,
                    "power_auth": False, "data": data, "error": None}
            state["devices"][did]["error"] = data.get("error") if not online else None
            # sparkDash 风格状态摘要（Overview 卡片与详情页共用）
            state["devices"][did]["status"] = _device_status(
                dev_by_id.get(did, {}), data if online else None)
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
        except Exception:  # noqa: BLE001 - 持久化失败不中断采集循环
            pass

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
            prev = state.get("vllm") or {}
        if prev.get("reachable") is not None:
            vstatus = dict(prev)
            vstatus["error"] = "状态采集超时（沿用上次结果）"
    except Exception as exc:  # noqa: BLE001
        vstatus = {"reachable": False, "error": f"vLLM 状态采集异常: {exc}"}
    if vstatus is None:
        vstatus = {"reachable": False, "error": "状态采集超时"}
    with _lock:
        state["vllm"] = vstatus
        # token 统计：自最近一次重置以来的平均生成速率（tok/s）与累计生成量
        m = vstatus.get("metrics", {})
        gen_total = m.get("generation_tokens_total")
        now_t = time.time()
        ts = state.setdefault("token_stats", {})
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
        # 瞬时生成速率（tok/s）：相邻两次采样的计数差 / 时间差；vLLM 重启致
        # 计数回退时跳过本样本（保持速率为 None），不污染曲线
        prev_gen = ts.get("prev_gen")
        prev_ts = ts.get("prev_ts")
        gen_rate = None
        if gen_total is not None and prev_gen is not None and prev_ts is not None:
            dg = gen_total - prev_gen
            ddt = now_t - prev_ts
            if dg >= 0 and ddt > 0:
                gen_rate = round(dg / ddt, 2)
        ts["prev_gen"] = gen_total
        ts["prev_ts"] = now_t
        # prefill 输入速率（tok/s）：相邻两次采样 prompt_tokens_total 增量 / 时间差
        # 语义：含前缀缓存命中在内的总输入 token 流速（真正 GPU prefill 口径见 local_compute）
        prev_prompt = ts.get("prev_prompt")
        prefill_rate = None
        prompt_total = m.get("prompt_tokens_total")
        if prompt_total is not None and prev_prompt is not None and prev_ts is not None:
            dp = prompt_total - prev_prompt
            dpt = now_t - prev_ts
            if dp >= 0 and dpt > 0:
                prefill_rate = round(dp / dpt, 2)
        ts["prev_prompt"] = prompt_total
        vstatus["prefill_rate"] = prefill_rate
        vstatus["gen_total"] = gen_dn
        vstatus["gen_avg_tps"] = gen_avg
        vstatus["gen_rate"] = gen_rate
    head_id = vllm_cfg.get("head_device")
    if head_id and vstatus.get("reachable"):
        m = vstatus.get("metrics", {})
        # 内存与持久化共用同一份 (指标名, 取值) 清单，避免两处各写一遍而漂移
        vrows = [
            ("vllm_running", m.get("running")),
            ("vllm_waiting", m.get("waiting")),
            ("gen_rate", gen_rate),
            ("prefill_rate", prefill_rate),
            ("vllm_kv_cache", m.get("kv_cache_pct")),
            ("vllm_prefix_hit", m.get("prefix_hit_rate")),
            ("vllm_ttft", m.get("ttft_avg")),
        ]
        for name, value in vrows:
            store.append(head_id, name, value)
        try:
            rt.persist.append_many([(head_id, name, value)
                                    for name, value in vrows])
        except Exception:  # noqa: BLE001 - 持久化失败不影响内存图表
            pass

    # 低频刷新电源权限（每 30s；首次立即检测）
    now_t = time.time()
    if now_t - rt.last_power_check >= 30:
        rt.last_power_check = now_t
        for dev_cfg in devices_cfg:
            try:
                ok = check_power_auth(dev_cfg, ssh_cfg)
            except Exception:  # noqa: BLE001
                ok = False
            with _lock:
                if dev_cfg["id"] in state["devices"]:
                    state["devices"][dev_cfg["id"]]["power_auth"] = ok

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
    except Exception:  # noqa: BLE001 - 上报故障不阻塞采集
        pass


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
            pass
        remain = interval - (time.time() - tick_start)
        if remain > 0:
            time.sleep(remain)


def _validate_cfg(cfg: dict) -> str | None:
    """校验配置，返回 None 或错误信息。"""
    if not isinstance(cfg, dict):
        return "配置必须是 JSON 对象"
    devices = cfg.get("devices")
    if not isinstance(devices, list) or not devices:
        return "至少需要一台设备"
    seen: set[str] = set()
    for d in devices:
        did = d.get("id")
        if not did:
            return "设备缺少 id"
        if did in seen:
            return f"设备 id 重复: {did}"
        seen.add(did)
        if not (d.get("host") or d.get("alias")):
            return f"设备 {did} 需配置 host 或 alias"
    if not isinstance(cfg.get("vllm"), dict):
        return "缺少 vllm 配置"
    return None


def create_app(config_path: str | None = None, start_loop: bool = True) -> Flask:
    cfg = load_config(config_path)
    rt = Runtime(cfg)
    rt.cfg_path = config_path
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
        new_cfg = request.get_json(silent=True) or {}
        err = _validate_cfg(new_cfg)
        if err:
            return jsonify({"error": err}), 400
        rt = get_runtime()
        # 留空敏感字段回填旧值（密码/API key/auth.token/listen），避免前端覆盖丢失
        _keep_secrets(rt.cfg if rt else {}, new_cfg)
        # 剥除 GET 视图回传的派生字段（_has_* 等），避免落盘
        _strip_derived(new_cfg)
        path = rt.cfg_path if rt else None
        # 保存到配置文件
        cfg_path = Path(path) if path and path != "None" else DEFAULT_CONFIG
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(new_cfg, f, ensure_ascii=False, indent=2)
        # 热应用
        with _lock:
            set_runtime(Runtime(new_cfg))
            get_runtime().cfg_path = str(cfg_path)
        return jsonify({"ok": True, "message": "配置已保存并热应用"})

    @app.get("/api/overview")
    def api_overview():
        rt = get_runtime()
        with _lock:
            snapshot = json.loads(json.dumps(rt.state))
            task_list = rt.tasks.list()
        return jsonify({"devices": snapshot["devices"], "vllm": snapshot["vllm"],
                        "tasks": task_list, "started": snapshot["started"]})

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

    @app.get("/api/persist/clear")
    def api_persist_clear():
        """清空全部持久化历史数据（危险操作）。"""
        rt = get_runtime()
        rt.persist.clear()
        return jsonify({"ok": True, "message": "持久化历史数据已清空"})

    @app.get("/api/vllm/logs")
    def api_vllm_logs():
        rt = get_runtime()
        lines = request.args.get("lines", default=100, type=int)
        lines = max(10, min(lines, 500))
        head_cfg = None
        for d in rt.devices_cfg:
            if d["id"] == rt.vllm_cfg.get("head_device"):
                head_cfg = d
                break
        if not head_cfg:
            return jsonify({"error": "未配置 head 设备"}), 400
        from dgx_monitor import control as control_mod
        # 容器名取「当前 active 服务」的自动发现结果（切换后不会取到旧容器）
        container = control_mod.active_container_name(rt.cfg, rt.devices_cfg, rt.ssh_cfg)
        if not container:
            return jsonify({"error": "未发现正在运行的服务容器"}), 400
        cmd = f"docker logs --tail {lines} {container} 2>&1 || echo '容器不存在或未运行'"
        res = control_mod._ssh(head_cfg, rt.ssh_cfg, cmd, timeout=30)
        return jsonify({"logs": res.output, "returncode": res.returncode})

    @app.get("/api/processes/<device_id>")
    def api_processes(device_id: str):
        rt = get_runtime()
        for d in rt.devices_cfg:
            if d["id"] == device_id:
                procs = fetch_all_processes(d, rt.ssh_cfg)
                return jsonify({"device_id": device_id, "online": True, "procs": procs})
        return jsonify({"error": f"未找到设备: {device_id}"}), 404

    @app.post("/api/stats/reset")
    def api_stats_reset():
        """重置 token 统计基线：平均生成速率与累计生成量从 0 重新开始。"""
        rt = get_runtime()
        gen = (rt.state.get("vllm", {}).get("metrics", {}) or {}).get("generation_tokens_total")
        with _lock:
            prev = rt.state.get("token_stats", {})
            rt.state["token_stats"] = {
                "reset_ts": time.time(), "base_gen": gen,
                # 保留瞬时速率采样基线：重置平均统计不影响速率曲线的连续性
                "prev_gen": prev.get("prev_gen"), "prev_ts": prev.get("prev_ts"),
            }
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
        api_models:[运行中实时模型档案]}。实时 SSH 查询（只读，不影响服务）。
        head 不可达时回退 config 服务表并标注 detected=False。
        """
        rt = get_runtime()
        if rt is None:
            return jsonify({"error": "服务未就绪"}), 503
        return jsonify(vllm_status(rt.cfg, rt.devices_cfg, rt.ssh_cfg))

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

    cfg = load_config(args.config)
    host = args.host or cfg["listen"].get("host", "127.0.0.1")
    port = args.port or int(cfg["listen"].get("port", 5000))
    app = create_app(args.config)
    print(f"[dgx-monitor] 监听 {host}:{port}  （设备: "
          + ", ".join(d["name"] for d in cfg["devices"]) + "）")
    app.run(host=host, port=port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
