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
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory

from dgx_monitor.collector import fetch_all_processes
from dgx_monitor.control import check_power_auth, device_power, vllm_control
from dgx_monitor.runtime import Runtime, get_runtime, set_runtime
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


def _public_config(cfg: dict) -> dict:
    """配置脱敏视图（白名单）：仅返回页面所需字段，敏感字段一律不带。"""
    device_keys = ("id", "name", "role", "host", "port", "user", "alias", "mgmt_ip")
    devices = []
    for d in cfg.get("devices", []):
        dd = {k: d.get(k) for k in device_keys}
        dd["_has_password"] = bool(d.get("password"))
        dd["_has_key_file"] = bool(d.get("key_file"))
        devices.append(dd)
    vllm_keys = ("api_base", "model", "service", "head_device", "container_name")
    vllm = cfg.get("vllm") or {}
    vllm_view = {k: vllm.get(k) for k in vllm_keys}
    vllm_view["_has_api_key"] = bool(vllm.get("api_key"))
    ssh_keys = ("connect_timeout", "command_timeout", "batch_mode")
    ssh = cfg.get("ssh") or {}
    return {
        "listen": cfg.get("listen", {"host": "127.0.0.1", "port": 5000}),
        "auth": {"token_configured": bool(_auth_token(cfg))},
        "ssh": {k: ssh.get(k) for k in ssh_keys},
        "collect_interval": cfg.get("collect_interval", 5),
        "history_points": cfg.get("history_points", 600),
        "devices": devices,
        "vllm": vllm_view,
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
    if isinstance(nv, dict) and isinstance(ov, dict) and not nv.get("api_key") and ov.get("api_key"):
        nv["api_key"] = ov["api_key"]
    # auth.token 不在设置页表单内：未提交新 token 时保留旧值，避免被清空
    if not _auth_token(new_cfg) and _auth_token(old_cfg):
        new_cfg["auth"] = old_cfg.get("auth", {})
    # listen 由 config.json/启动参数管理，设置页无此字段：始终保留旧值
    if old_cfg.get("listen"):
        new_cfg["listen"] = old_cfg["listen"]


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

    try:
        for dev_cfg in devices_cfg:
            did = dev_cfg["id"]
            collector = rt.collectors.get(did)
            if collector is None:
                continue
            try:
                data = collector.collect()
            except Exception as exc:  # noqa: BLE001
                data = {"online": False, "error": f"采集异常: {exc}"}
            online = bool(data.get("online"))
            with _lock:
                state["devices"][did]["online"] = online
                state["devices"][did]["data"] = data
                if did not in state["devices"]:
                    state["devices"][did] = {
                        "id": did, "name": dev_cfg.get("name", did),
                        "role": dev_cfg.get("role", ""), "online": online,
                        "power_auth": False, "data": data, "error": None}
                state["devices"][did]["error"] = data.get("error") if not online else None
            if not online:
                continue
            cpu = data.get("cpu", {})
            gpu = data.get("gpu", {})
            mem = data.get("mem", {})
            store.append(did, "cpu_pct", cpu.get("pct"))
            store.append(did, "gpu_util", gpu.get("util"))
            store.append(did, "gpu_temp", gpu.get("temp"))
            if mem.get("total"):
                store.append(did, "mem_pct", round(mem["used"] / mem["total"] * 100, 1))
            for iface, rates in data.get("net_rate", {}).items():
                store.append(did, f"net_rx_{iface}", rates.get("rx_bps"))
                store.append(did, f"net_tx_{iface}", rates.get("tx_bps"))
    except Exception:  # noqa: BLE001 - 单轮采集异常不退出
        pass

    # vLLM 状态
    try:
        vstatus = vllm_mod.fetch_status(vllm_cfg, devices_cfg, ssh_cfg)
    except Exception as exc:  # noqa: BLE001
        vstatus = {"reachable": False, "error": f"vLLM 状态采集异常: {exc}"}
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
        vstatus["gen_total"] = gen_dn
        vstatus["gen_avg_tps"] = gen_avg
    head_id = vllm_cfg.get("head_device")
    if head_id and vstatus.get("reachable"):
        m = vstatus.get("metrics", {})
        store.append(head_id, "vllm_running", m.get("running"))
        store.append(head_id, "vllm_waiting", m.get("waiting"))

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


def _collect_loop() -> None:
    while True:
        rt = get_runtime()
        interval = rt.interval if rt else 5
        try:
            _tick()
        except Exception:  # noqa: BLE001 - 采集循环永不退出
            pass
        time.sleep(interval)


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

    @app.get("/api/history/<device_id>/<metric>")
    def api_history(device_id: str, metric: str):
        rt = get_runtime()
        return jsonify({"points": rt.store.series(device_id, metric)})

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
        from dgx_monitor import ssh as ssh_mod
        container = rt.vllm_cfg.get("container_name", "")
        cmd = f"docker logs --tail {lines} {container} 2>&1 || echo '容器不存在或未运行'"
        res = ssh_mod.run(head_cfg, cmd, timeout=30,
                          connect_timeout=int(rt.ssh_cfg.get("connect_timeout", 8)),
                          batch_mode=bool(rt.ssh_cfg.get("batch_mode", True)))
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
            rt.state["token_stats"] = {"reset_ts": time.time(), "base_gen": gen}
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
