"""设备电源控制 与 vLLM 服务控制（均在后台线程执行，避免阻塞 HTTP 请求）。

- vLLM 多服务互斥切换：head 机 `sudo systemctl <start|stop|restart> <svc>.service`
  （sudoers 已免密，需带 .service 后缀；start 为 oneshot，会阻塞至双机就绪，
   冷启动约 6-13 分钟，最长约 25 分钟）。服务清单与每个服务承载的模型由
   dgx_monitor.discover 自动发现（systemd unit + 启动链挖掘），config 只作可选覆盖。
   同一时刻只能运行一个服务：切换前必须先停其它 + 容器兜底清理。
- vLLM 状态查询：head 机 `systemctl is-active/is-enabled`（免密可用）+ 实时 /v1/models。
- 设备电源：`sudo systemctl reboot|poweroff`，需设备端先配置
  /etc/sudoers.d/dgx-power（NOPASSWD），未配置时返回明确错误。
"""
from __future__ import annotations

import time
import threading
import uuid

from . import discover
from . import ssh

# worker 机经 head 跳板：固定免密密钥与地址（与现状脚本一致）
_WORKER_JUMP = ("ssh -o BatchMode=yes -i ~/.ssh/id_ed25519_nvsync_cluster_assistant "
                "fuqiang@10.100.232.2")

# 兼容旧导入路径：service_table/default_service 已移入 discover（语义不变）
service_table = discover.service_table
default_service = discover.default_service


class TaskManager:
    """后台任务管理：启动线程执行，记录状态供前端轮询。"""

    def __init__(self, max_tasks: int = 50):
        self._tasks: list[dict] = []
        self._lock = threading.Lock()
        self._max = max_tasks

    def start(self, kind: str, label: str, fn) -> str:
        task = {
            "id": uuid.uuid4().hex[:8],
            "kind": kind,
            "label": label,
            "status": "running",
            "message": "进行中...",
            "started": time.time(),
            "finished": None,
        }
        with self._lock:
            self._tasks.append(task)
            if len(self._tasks) > self._max:
                self._tasks = self._tasks[-self._max:]

        def _run():
            try:
                msg = fn()
                self._update(task["id"], "done", msg or "完成")
            except Exception as exc:  # noqa: BLE001 - 任务异常统一转为失败状态
                self._update(task["id"], "failed", f"失败: {exc}")

        threading.Thread(target=_run, daemon=True).start()
        return task["id"]

    def _update(self, tid: str, status: str, message: str) -> None:
        with self._lock:
            for t in self._tasks:
                if t["id"] == tid:
                    t["status"] = status
                    t["message"] = message
                    t["finished"] = time.time()
                    return

    def list(self) -> list[dict]:
        with self._lock:
            return [dict(t) for t in reversed(self._tasks)]


def check_power_auth(host_cfg: dict, ssh_cfg: dict) -> bool:
    """检测设备是否已配置电源免密 sudo（/etc/sudoers.d/dgx-power）。host_cfg 为设备配置 dict。"""
    res = ssh.run(
        host_cfg,
        "sudo -n -l 2>&1 | grep -E 'systemctl (reboot|poweroff)' || true",
        timeout=20, connect_timeout=int(ssh_cfg.get("connect_timeout", 8)),
        batch_mode=bool(ssh_cfg.get("batch_mode", True)),
    )
    return bool(res.text.strip())


def _find_head(cfg: dict, devices: list[dict]) -> dict | None:
    """在设备清单中定位配置的 head 设备。"""
    head_id = (cfg.get("vllm") or {}).get("head_device")
    for d in devices:
        if d.get("id") == head_id:
            return d
    # head_device 未配时回退第一个 role=head 的设备，保证可用
    for d in devices:
        if d.get("role") == "head":
            return d
    return None


def _ssh(head_cfg: dict, ssh_cfg: dict, cmd: str, timeout: int) -> ssh.SSHResult:
    """统一构造一次 head 机 SSH 调用（带项目既有连接/批量参数）。"""
    return ssh.run(
        head_cfg, cmd, timeout=timeout,
        connect_timeout=int(ssh_cfg.get("connect_timeout", 8)),
        batch_mode=bool(ssh_cfg.get("batch_mode", True)),
    )


def container_cleanup_command(services: list[dict], cfg: dict) -> str:
    """构造「容器兜底清理」的 head 机命令：head 本地 + 经跳板清理 worker。

    取服务表内全部 container_name（并补上旧单服务键容器名）做并集过滤，
    确保任意残留容器都被清理，满足多服务互斥要求。无容器名时返回 no-op。
    """
    names: list[str] = []
    for s in services:
        n = (s or {}).get("container_name")
        if n and n not in names:
            names.append(n)
    legacy = (cfg.get("vllm") or {}).get("container_name")
    if legacy and legacy not in names:
        names.append(legacy)
    if not names:
        return "true"
    filters = " ".join(f"--filter name={n}" for n in names)
    head = f"docker ps -aq {filters} | xargs -r docker rm -f 2>/dev/null || true"
    worker = f"{_WORKER_JUMP} 'docker ps -aq {filters} | xargs -r docker rm -f 2>/dev/null' 2>/dev/null || true"
    return f"{head}; {worker}"


def _catalog_units_pseudo(catalog: dict) -> list[dict]:
    """把发现目录的 unit 列表转成 container_cleanup_command 需要的服务形态。"""
    return [{"service": u.get("unit", ""), "container_name": u.get("container", "")}
            for u in catalog.get("units", [])]


def vllm_status(cfg: dict, devices: list[dict], ssh_cfg: dict) -> dict:
    """自动发现目录（unit 清单 + 按模型去重列表 + 实时 /v1/models 档案）。

    等价 discover.build_catalog —— head 不可达时回退到 config 服务表并标注 detected=False。
    """
    head_cfg = _find_head(cfg, devices)
    if head_cfg is None:
        return {"detected": False, "error": "未在设备清单中找到 head 设备",
                "units": [], "models": [], "active_unit": "",
                "api_models": [], "api_model": "", "ts": time.time()}
    return discover.build_catalog(head_cfg, ssh_cfg, cfg)


def _resolve_default_unit(cfg: dict, devices: list[dict], ssh_cfg: dict) -> dict | None:
    """「默认」unit：优先 active，其次 config default 标记 / enabled，最后表首。

    供启停按钮与一键关机前的 vLLM 停止使用；head 不可达时回退 config 默认服务。
    """
    try:
        head_cfg = _find_head(cfg, devices)
        if head_cfg:
            catalog = discover.build_catalog(head_cfg, ssh_cfg, cfg)
            units = catalog.get("units") or []
            for u in units:
                if u.get("active") == "active":
                    return u
            for u in units:
                if u.get("default"):
                    return u
            for u in units:
                if u.get("enabled"):
                    return u
            if units:
                return units[0]
    except Exception:  # noqa: BLE001 - 探测失败退配置回退
        pass
    return default_service(cfg)


def vllm_switch(cfg: dict, devices: list[dict], ssh_cfg: dict,
                target: str, tasks: TaskManager) -> tuple[str | None, str | None]:
    """触发「多服务互斥切换」：先停其它服务 → 容器兜底清理 → 启动目标。

    target 可为：unit 名（dspark-xxx.service）/ 模型 id / config 服务 id。
    服务清单来自 head 机自动发现（discover.build_catalog），config 服务表仅在
    head 不可达时作为回退。返回 (task_id, 错误信息)；任务在后台线程执行，
    start 为 oneshot 会阻塞至双机就绪（冷启动 6-13 分钟），故给足超时。
    """
    head_cfg = _find_head(cfg, devices)
    if head_cfg is None:
        return None, "未在设备清单中找到 head 设备"

    try:
        catalog = discover.build_catalog(head_cfg, ssh_cfg, cfg)
    except Exception as exc:  # noqa: BLE001
        return None, f"探测服务失败: {exc}"
    if not catalog.get("units"):
        return None, catalog.get("error") or "未发现可切换的 vLLM 服务"

    target_unit, err = discover.resolve_switch_target(catalog, target)
    if err:
        return None, err
    units = catalog.get("units") or []
    others = [u for u in units if u.get("unit") != target_unit["unit"]]
    cleanup_cmd = container_cleanup_command(_catalog_units_pseudo(catalog), cfg)
    start_timeout = int(cfg.get("vllm", {}).get("start_timeout", 1500) or 1500)

    def _run() -> str:
        logs: list[str] = []
        # 1) 停其它服务（stop 秒级返回，顺序逐个执行，失败继续以尽力保证互斥）
        for s in others:
            res = _ssh(head_cfg, ssh_cfg, f"sudo systemctl stop {s['unit']}", timeout=180)
            logs.append(f"已停止 {s['unit']}" if res.ok
                        else f"停止 {s['unit']} 失败（继续）: {(res.stderr or res.stdout).strip()}")
        # 2) 容器兜底清理（head + worker 经跳板），清掉可能不在 systemd 会话里的残留容器
        res = _ssh(head_cfg, ssh_cfg, cleanup_cmd, timeout=120)
        if res.ok:
            logs.append("容器兜底清理完成（head + worker）")
        else:
            logs.append(f"容器清理警告: {(res.stderr or res.stdout).strip()}")
        # 3) 启动目标（oneshot 阻塞等待双机就绪）
        res = _ssh(head_cfg, ssh_cfg, f"sudo systemctl start {target_unit['unit']}",
                   timeout=start_timeout)
        if not res.ok:
            msg = (res.stderr or res.stdout).strip()
            raise RuntimeError(f"启动 {target_unit['unit']} 失败: {msg}")
        logs.append(f"已启动 {target_unit['unit']}，双机就绪")
        return "；".join(logs)

    tid = tasks.start("vllm:switch",
                      f"切换 vLLM 到 {target_unit.get('label') or target_unit['unit']}", _run)
    return tid, None


def vllm_control(cfg: dict, devices: list[dict], ssh_cfg: dict,
                 action: str, tasks: TaskManager) -> tuple[str | None, str | None]:
    """vLLM 启动/重启/停止（作用于「当前运行或默认」的自动发现服务）。

    返回 (task_id, 错误信息)。start 为 oneshot 同步等待双机就绪，超时给足。
    """
    if action not in ("start", "stop", "restart"):
        return None, f"不支持的操作: {action}"
    head_cfg = _find_head(cfg, devices)
    if not head_cfg:
        return None, "未在设备清单中找到 head 设备"
    unit = _resolve_default_unit(cfg, devices, ssh_cfg)
    if not unit or not unit.get("unit"):
        return None, "未配置 vLLM 服务"
    service = unit["unit"]
    # start 为 oneshot 同步等待双机就绪，SSH 会话会挂住较久
    timeout = 1200 if action == "start" else 180
    label = {"start": "启动", "stop": "停止", "restart": "重启"}[action]
    cmd = f"sudo systemctl {action} {service}"

    def _run() -> str:
        res = _ssh(head_cfg, ssh_cfg, cmd, timeout=timeout)
        if res.ok:
            return f"systemctl {action} {service} 执行成功"
        return f"systemctl {action} 失败: {(res.stderr or res.stdout).strip()}"

    tid = tasks.start(f"vllm:{action}", f"vLLM {label}（{service}）", _run)
    return tid, None


def active_container_name(cfg: dict, devices: list[dict], ssh_cfg: dict) -> str:
    """当前 active 服务的容器名（发现目录），无 active/探测失败时回退配置默认。

    供 /api/vllm/logs 等需要「正在运行的容器」的场景，避免切换后取到旧容器名。
    """
    try:
        head_cfg = _find_head(cfg, devices)
        if head_cfg:
            catalog = discover.build_catalog(head_cfg, ssh_cfg, cfg)
            for u in catalog.get("units") or []:
                if u.get("active") == "active" and u.get("container"):
                    return u["container"]
    except Exception:  # noqa: BLE001 - 探测失败回退配置
        pass
    svc = default_service(cfg)
    return (svc or {}).get("container", "") or (cfg.get("vllm") or {}).get("container_name", "")


def device_power(cfg: dict, devices: list[dict], ssh_cfg: dict,
                 device_id: str, action: str, tasks: TaskManager) -> tuple[str | None, str | None]:
    """触发设备重启/关机。device_id 为 'all' 时按 worker→head 顺序操作。"""
    if action not in ("reboot", "shutdown"):
        return None, f"不支持的操作: {action}"
    cmd_word = "reboot" if action == "reboot" else "poweroff"
    label = "重启" if action == "reboot" else "关机"

    targets: list[dict] = []
    if device_id == "all":
        # worker 先、head 后
        targets = [d for d in devices if d.get("role") == "worker"] + \
                  [d for d in devices if d.get("role") == "head"]
    else:
        for d in devices:
            if d["id"] == device_id:
                targets = [d]
                break
    if not targets:
        return None, f"未找到设备: {device_id}"

    # 权限预检：任一目标未配置免密则拒绝
    for d in targets:
        if not check_power_auth(d, ssh_cfg):
            return None, (
                f"设备 {d['name']} 未配置电源免密 sudo。请在两台设备上安装 "
                "scripts/setup-dgx-power.sh（需 sudo 密码执行一次）后重试。"
            )

    head_cfg = _find_head(cfg, devices)
    # 需要先停的 vLLM：发现目录中的 active 服务；失败回退 config 默认服务
    stop_unit = ""
    if head_cfg:
        try:
            catalog = discover.build_catalog(head_cfg, ssh_cfg, cfg)
            active = next((u for u in catalog.get("units") or []
                           if u.get("active") == "active"), None)
            stop_unit = active["unit"] if active else ""
        except Exception:  # noqa: BLE001
            stop_unit = ""
    if not stop_unit:
        svc = default_service(cfg)
        stop_unit = svc["unit"] if svc else ""

    def _run() -> str:
        logs: list[str] = []
        # 1) 先停 vLLM（若本次操作涉及 head 机且有可停服务）
        if head_cfg and stop_unit and any(d["id"] == head_cfg["id"] for d in targets):
            res = ssh.run(head_cfg, f"sudo systemctl stop {stop_unit}", timeout=180,
                          connect_timeout=int(ssh_cfg.get("connect_timeout", 8)),
                          batch_mode=bool(ssh_cfg.get("batch_mode", True)))
            logs.append(f"vLLM 服务已停止（{stop_unit}）" if res.ok
                        else "vLLM 停止失败（继续）")
        # 2) 按顺序触发电源操作
        for d in targets:
            res = ssh.run(d, f"sudo systemctl {cmd_word}", timeout=60,
                          connect_timeout=int(ssh_cfg.get("connect_timeout", 8)),
                          batch_mode=bool(ssh_cfg.get("batch_mode", True)))
            if res.ok or "Connection" in (res.stderr or "") or res.returncode == 255:
                logs.append(f"{d['name']} 已触发{label}")
            else:
                logs.append(f"{d['name']} {label}失败: {(res.stderr or res.stdout).strip()}")
        return "；".join(logs)

    tid = tasks.start(f"power:{action}:{device_id}",
                      f"{'全部设备' if device_id == 'all' else targets[0]['name']} {label}", _run)
    return tid, None
