"""设备电源控制 与 vLLM 服务控制（均在后台线程执行，避免阻塞 HTTP 请求）。

- vLLM 控制：head 机 `sudo systemctl <start|stop|restart> dspark-vllm.service`
  （sudoers 已免密，需带 .service 后缀；start 会阻塞至双机就绪，最长约 15 分钟）
- 设备电源：`sudo systemctl reboot|poweroff`，需设备端先配置
  /etc/sudoers.d/dgx-power（NOPASSWD），未配置时返回明确错误。
"""
from __future__ import annotations

import threading
import time
import uuid

from . import ssh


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


def vllm_control(cfg: dict, devices: list[dict], ssh_cfg: dict,
                 action: str, tasks: TaskManager) -> tuple[str | None, str | None]:
    """触发 vLLM 启动/重启/停止。返回 (task_id, 错误信息)。"""
    if action not in ("start", "stop", "restart"):
        return None, f"不支持的操作: {action}"
    head_cfg = None
    for d in devices:
        if d["id"] == cfg.get("head_device"):
            head_cfg = d
            break
    if not head_cfg:
        return None, "未在设备清单中找到 head 设备"
    service = cfg.get("service", "dspark-vllm.service")
    # start 为 oneshot 同步等待双机就绪，SSH 会话会挂住较久
    timeout = 1200 if action == "start" else 180
    label = {"start": "启动", "stop": "停止", "restart": "重启"}[action]
    cmd = f"sudo systemctl {action} {service}"

    def _run() -> str:
        res = ssh.run(
            head_cfg, cmd, timeout=timeout,
            connect_timeout=int(ssh_cfg.get("connect_timeout", 8)),
            batch_mode=bool(ssh_cfg.get("batch_mode", True)),
        )
        if res.ok:
            return f"systemctl {action} {service} 执行成功"
        return f"systemctl {action} 失败: {(res.stderr or res.stdout).strip()}"

    tid = tasks.start(f"vllm:{action}", f"vLLM {label}", _run)
    return tid, None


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

    head_cfg = None
    for d in devices:
        if d["id"] == cfg.get("head_device"):
            head_cfg = d
            break
    service = cfg.get("service", "dspark-vllm.service")

    def _run() -> str:
        logs: list[str] = []
        # 1) 先停 vLLM（若本次操作涉及 head 机）
        if head_cfg and any(d["id"] == head_cfg["id"] for d in targets):
            res = ssh.run(head_cfg, f"sudo systemctl stop {service}", timeout=180,
                          connect_timeout=int(ssh_cfg.get("connect_timeout", 8)),
                          batch_mode=bool(ssh_cfg.get("batch_mode", True)))
            logs.append(f"vLLM 服务已停止" if res.ok else f"vLLM 停止失败（继续）")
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

    tid = tasks.start(f"power:{action}:{device_id}", f"{'全部设备' if device_id == 'all' else targets[0]['name']} {label}", _run)
    return tid, None
