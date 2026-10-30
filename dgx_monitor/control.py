"""设备电源控制 与 推理服务控制（均在后台线程执行，避免阻塞 HTTP 请求）。

引擎无关：这里不再假设跑的一定是 vLLM。服务清单由 dgx_monitor.discover 自动发现
（systemd unit + 启动链挖掘），每个 unit 自带引擎标记；本模块只负责“怎么把某个
unit 启/停/重启”，名字一律取自发现结果。

- 多服务互斥切换：停其它服务 → 容器兜底清理 → 启动目标。start 为 oneshot，
  会阻塞至双机就绪（冷启动 6-13 分钟，最长约 25 分钟），故 SSH 超时给足。
- 控制方式按 unit 自动选择（见 unit_control_plan）：
    1. systemd 直控（`sudo systemctl <action> <unit>`）——需该 unit 已配 sudo 免密；
    2. 脚本直控（`cd <script_dir> && ./svc.sh <action>`）——unit 自带用户级脚本，
       不需要 root，用于 dsv41.service 这类没进 sudoers 的服务；
    3. 都不可用 → 明确报「未授权」并给出 sudoers 配置命令，不静默失败。
- 设备电源：`sudo systemctl reboot|poweroff`，需设备端先配置
  /etc/sudoers.d/dgx-power（NOPASSWD），未配置时返回明确错误。
"""
from __future__ import annotations

import re
import time
import threading
import uuid

from . import discover
from . import engine as engine_mod
from . import ssh

# worker 机经 head 跳板：固定免密密钥与地址（与现状脚本一致）
_WORKER_JUMP = ("ssh -o BatchMode=yes -i ~/.ssh/id_ed25519_nvsync_cluster_assistant "
                "fuqiang@10.100.232.2")

# 服务表逻辑全在 discover（唯一数据源）；这里只保留实际用到的 default_service。
# 历史上还有过一个 `service_table` 兼容别名，全仓库零引用，已删除——
# 留着的唯一效果是让人误以为服务表有两份实现。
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
                # 从最早的开始淘汰，但**只淘汰已结束的**：running 任务被挤掉后，
                # 前端轮询就永远等不到最终状态（表现为「任务一直进行中」）。
                excess = len(self._tasks) - self._max
                kept = []
                for t in self._tasks:
                    if excess > 0 and t["status"] != "running":
                        excess -= 1
                        continue
                    kept.append(t)
                self._tasks = kept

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


def check_systemctl_auth(head_cfg: dict, ssh_cfg: dict, units: list[str]) -> dict:
    """一次 `sudo -n -l` 检测各 unit 是否已配 systemctl 免密。

    现实里 sudoers 往往只覆盖了老服务（如 dspark-*），新加的服务（dsv41.service）
    没进去——若不做预检，按钮点了才失败，用户只看到 "systemctl start 失败"，
    不知道是缺授权。

    返回 {unit: True/False/None}：**None 表示预检本身没拿到结果**（SSH 抖动、
    sudo -n 不可用等），此时上层按「未知」放行 systemd 直控，不能因为一次探测
    失败就把控制判死——那会让面板在 head 机偶发不可用时整个不可用。
    """
    unknown = {u: None for u in units}
    if not units:
        return unknown
    try:
        # 10s（原 25s）：预检拿不到结果只会退回 systemd 直控，不值得占着
        # SSH 通道等 25s——服务控制页与采集共用同一条链路。
        res = _ssh(head_cfg, ssh_cfg, "sudo -n -l 2>&1", timeout=10)
    except Exception:  # noqa: BLE001 - 预检失败按「未知」处理
        return unknown
    text = res.text or ""
    if not res.ok or not text.strip() or "not allowed" in text.lower():
        return unknown
    # 宽泛授权 `(ALL) NOPASSWD: ALL` 涵盖一切命令，**不能**只按 unit 名匹配
    # （否则与 power_auth_from_sudoers 口径不一致：电源按钮可用、服务控制却
    # 报未授权）。命中时所有 unit 一并放行。
    if re.search(r"NOPASSWD\s*:\s*ALL\b", text):
        return {u: True for u in units}
    out: dict = {}
    for u in units:
        # sudoers 行形如：... NOPASSWD: /usr/bin/systemctl start dsv41.service, ...
        out[u] = bool(re.search(r"(?<![A-Za-z0-9_.\-])" + re.escape(u) + r"(?![A-Za-z0-9_.\-])",
                                text))
    return out


def unit_control_plan(unit_rec: dict, authorized) -> dict:
    """决定某个 unit 的实际控制方式与可用性（前端据此禁用按钮/给提示）。

    authorized 取值：True / False / None（None=预检没拿到结果，按可用来处理）。

    返回 {mode, authorized, cmd_template, note}：
      - mode=systemd → `sudo systemctl {action} <unit>`（authorized 为 True 或 None）
      - mode=script  → `cd <script_dir> && ./svc.sh {action}`（systemctl 确认未授权
        时的回退，不需要 root）
      - authorized=False → 不可用，note 给出 sudoers 配置命令
    """
    unit = unit_rec.get("unit") or ""
    if authorized is not False:
        note = "" if authorized else "sudo 免密状态未知，按 systemd 直控执行"
        return {"mode": "systemd", "authorized": True,
                "cmd_template": f"sudo systemctl {{action}} {unit}", "note": note}
    script_dir = unit_rec.get("script_dir") or ""
    script = unit_rec.get("script") or ""
    if script_dir and script:
        return {"mode": "script", "authorized": True,
                "cmd_template": f"cd {script_dir} && ./{script} {{action}}",
                "note": f"systemd 未授权 sudo 免密，改用服务自带脚本 {script} 控制"}
    return {"mode": "systemd", "authorized": False, "cmd_template": "",
            "note": (f"{unit} 未配置 sudo 免密，且未发现服务自带控制脚本。"
                     f"在 head 机执行：echo \"$USER ALL=(ALL) NOPASSWD: "
                     f"/usr/bin/systemctl start {unit}, /usr/bin/systemctl stop {unit}, "
                     f"/usr/bin/systemctl restart {unit}\" | sudo tee "
                     f"/etc/sudoers.d/dgx-{unit.replace('.service', '')}")}


def _control_cmd(unit_rec: dict, action: str, auth_map: dict) -> tuple[str, dict]:
    """生成某个 unit 的实际控制命令，返回 (cmd, plan)。cmd 为空表示不可用。"""
    unit = unit_rec.get("unit") or ""
    auth = (auth_map or {}).get(unit, None)
    plan = unit_control_plan(unit_rec, auth)
    if not plan["authorized"]:
        return "", plan
    return plan["cmd_template"].format(action=action), plan


def _annotate_control(head_cfg: dict, ssh_cfg: dict, catalog: dict) -> dict:
    """给发现目录中的每个 unit 补上控制方式/授权标记（供前端显示与预检）。"""
    units = catalog.get("units") or []
    if not units or not head_cfg:
        return catalog
    auth_map = check_systemctl_auth(head_cfg, ssh_cfg,
                                    [u.get("unit") for u in units])
    for u in units:
        # 预检没结果时 auth_map 取值为 None → 计划里按「授权未知」放行 systemd
        u["control"] = unit_control_plan(u, auth_map.get(u.get("unit")))
    return catalog


def power_auth_from_sudoers(text: str) -> bool:
    """从 `sudo -n -l` 输出判断能否免密 reboot/poweroff（纯函数，便于单测）。

    必须认两种写法，只认第一种会把「本来就全免密」的机器误判成未授权
    （实测 fq-dgx-03 是 `(ALL) NOPASSWD: ALL`，能正常重启，面板却报未授权）：
      1. 宽泛授权：`(ALL) NOPASSWD: ALL` / `(ALL : ALL) NOPASSWD: ALL`
         ——不点名任何命令，但 reboot/poweroff 当然也在其中；
      2. 精确授权：`NOPASSWD: /usr/bin/systemctl reboot, ... poweroff`
         ——本项目 scripts/setup-dgx-power.sh 安装的形态。
    注意 `(ALL : ALL) ALL`（无 NOPASSWD）不算：那仍需密码。
    """
    txt = text or ""
    if not txt.strip():
        return False
    # 情况 1：整个命令空间免密
    if re.search(r"NOPASSWD\s*:\s*ALL\b", txt):
        return True
    # 情况 2：点名 systemctl 的 reboot/poweroff（要求同一 NOPASSWD 行内出现）
    for line in txt.splitlines():
        if "NOPASSWD" not in line:
            continue
        if re.search(r"systemctl\s+(reboot|poweroff)\b", line):
            return True
    return False


def check_power_auth(host_cfg: dict, ssh_cfg: dict) -> bool:
    """检测设备能否免密执行 reboot/poweroff（见 power_auth_from_sudoers）。

    用 `sudo -n -l` 全量输出在本地判断，不再用 `grep 'systemctl ...'` 过滤：
    远端 grep 会把 `(ALL) NOPASSWD: ALL` 这类宽泛授权直接滤掉，导致误报未授权。

    超时刻意只有 5s（原为 20s）：这条命令正常 <0.5s，纯粹是「顺手探一下」
    的辅助信息。旧值 20s × 3 台串行曾把整轮采集拖到 60~70s（历史库实测
    61.7 / 70.1s 空档），而它只是决定电源按钮是否置灰。
    """
    try:
        res = ssh.run(
            host_cfg, "sudo -n -l 2>&1",
            timeout=5, connect_timeout=int(ssh_cfg.get("connect_timeout", 8)),
            batch_mode=bool(ssh_cfg.get("batch_mode", True)),
        )
    except Exception:  # noqa: BLE001 - 探测失败按未授权处理（与旧行为一致）
        return False
    return power_auth_from_sudoers(res.text or res.output or "")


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


def _is_link_drop(res: ssh.SSHResult) -> bool:
    """判断一次电源操作是否「成功但连接被切断」。

    reboot/poweroff 执行成功时设备会立刻落网，SSH 以 255 或 Connection 类报错结束。
    这属于预期结果，不能当成失败——否则每次正常重启都会被判为失败。
    """
    if res.returncode == 255:
        return True
    text = f"{res.stderr or ''}{res.stdout or ''}"
    return "Connection" in text or "Connection closed" in text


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


def _switchable_units(catalog: dict) -> list[dict]:
    """切换互斥的候选 unit：排除辅助 unit（监控/看护类，如 dsv41-watchdog）。

    `discover` 已把它们标成 `auxiliary=True`（unit_pattern 是纯名字通配，会顺带
    命中）。它们不承载模型，却会被切换流程当作「其它服务」stop —— 一次模型
    切换就把整机看门狗停掉，且停不掉时还会把整个切换判失败。这里必须排除。
    老目录（无 auxiliary 字段）不受影响，按原样返回。
    """
    return [u for u in catalog.get("units", []) if not u.get("auxiliary")]


def vllm_status(cfg: dict, devices: list[dict], ssh_cfg: dict) -> dict:
    """自动发现目录（unit 清单 + 按模型去重列表 + 实时 /v1/models 档案）。

    等价 discover.build_catalog —— head 不可达时回退到 config 服务表并标注 detected=False。
    """
    head_cfg = _find_head(cfg, devices)
    if head_cfg is None:
        return {"detected": False, "error": "未在设备清单中找到 head 设备",
                "units": [], "models": [], "active_unit": "",
                "api_models": [], "api_model": "", "ts": time.time(),
                "engine": dict(engine_mod.engine_spec(engine_mod.DEFAULT_ENGINE_ID))}
    catalog = discover.build_catalog(head_cfg, ssh_cfg, cfg)
    # 补控制方式/授权标记：面板据此决定按钮可用性与提示文案
    return _annotate_control(head_cfg, ssh_cfg, catalog)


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
    if target_unit.get("auxiliary"):
        return None, (f"{target_unit['unit']} 是监控/看护类 unit，不承载模型，"
                      f"不能作为切换目标")
    units = _switchable_units(catalog)
    others = [u for u in units if u.get("unit") != target_unit["unit"]]
    # 容器兜底清理只看**可切换服务**的容器名：辅助 unit 没有容器，仍带上它的
    # （空）名字也不会误删，但排除掉更安全——避免将来辅助 unit 带容器名时被清。
    cleanup_cmd = container_cleanup_command(_catalog_units_pseudo({"units": units}), cfg)
    start_timeout = int(cfg.get("vllm", {}).get("start_timeout", 1500) or 1500)
    # 控制命令按各 unit 的授权情况分别生成（老服务走 systemd，新服务走自带脚本）
    auth_map = check_systemctl_auth(head_cfg, ssh_cfg,
                                    [u.get("unit") for u in units])
    start_cmd, start_plan = _control_cmd(target_unit, "start", auth_map)
    if not start_cmd:
        return None, start_plan["note"]

    def _run() -> str:
        logs: list[str] = []
        # 1) 停其它服务。**必须在启动目标之前确认互斥**：DGX Spark 是统一内存，
        #    两个推理服务同时常驻会直接吃双份显存 → OOM / 被 kernel 杀。所以
        #    这里不能「失败继续」——停不掉就中止，让任务变 failed 并说清原因。
        #    即使某 unit 当前看起来 inactive 也照常 stop（幂等且快）：目录里的
        #    active 状态可能来自上一次探测，不能拿它当「一定没在跑」的依据。
        for s in others:
            cmd, plan = _control_cmd(s, "stop", auth_map)
            if not cmd:
                raise RuntimeError(
                    f"无法停止 {s['unit']}：{plan['note']}；"
                    f"为避免两个服务同时占用显存，已中止切换到 "
                    f"{target_unit['unit']}")
            res = _ssh(head_cfg, ssh_cfg, cmd, timeout=180)
            if not res.ok:
                msg = (res.stderr or res.stdout).strip()
                raise RuntimeError(
                    f"停止 {s['unit']} 失败，已中止切换"
                    f"（避免两个服务同时占用显存）: {msg}")
            logs.append(f"已停止 {s['unit']}")
        # 2) 容器兜底清理（head + worker 经跳板），清掉可能不在 systemd 会话里的残留容器
        res = _ssh(head_cfg, ssh_cfg, cleanup_cmd, timeout=120)
        if res.ok:
            logs.append("容器兜底清理完成（head + worker）")
        else:
            logs.append(f"容器清理警告: {(res.stderr or res.stdout).strip()}")
        # 3) 启动目标（oneshot 阻塞等待双机就绪）
        res = _ssh(head_cfg, ssh_cfg, start_cmd, timeout=start_timeout)
        if not res.ok:
            msg = (res.stderr or res.stdout).strip()
            raise RuntimeError(f"启动 {target_unit['unit']} 失败: {msg}")
        logs.append(f"已启动 {target_unit['unit']}，双机就绪")
        return "；".join(logs)

    label = target_unit.get('label') or target_unit['unit']
    tid = tasks.start("svc:switch", f"切换服务到 {label}", _run)
    return tid, None


def vllm_control(cfg: dict, devices: list[dict], ssh_cfg: dict,
                 action: str, tasks: TaskManager) -> tuple[str | None, str | None]:
    """服务启动/重启/停止（作用于「当前运行或默认」的自动发现服务，引擎无关）。

    控制命令由 unit_control_plan 决定：unit 有 sudo 免密走 systemctl，
    否则回退服务自带脚本（如 dsv41 的 svc.sh），两者都没有则返回明确错误。
    返回 (task_id, 错误信息)。start 为 oneshot 同步等待双机就绪，超时给足。
    """
    if action not in ("start", "stop", "restart"):
        return None, f"不支持的操作: {action}"
    head_cfg = _find_head(cfg, devices)
    if not head_cfg:
        return None, "未在设备清单中找到 head 设备"
    unit = _resolve_default_unit(cfg, devices, ssh_cfg)
    if not unit or not unit.get("unit"):
        return None, "未发现可用服务（head 机 systemd 未匹配到 unit）"
    service = unit["unit"]
    auth_map = check_systemctl_auth(head_cfg, ssh_cfg, [service])
    cmd, plan = _control_cmd(unit, action, auth_map)
    if not cmd:
        return None, plan["note"]
    # start 为 oneshot 同步等待双机就绪，SSH 会话会挂住较久
    timeout = 1200 if action == "start" else 180
    label = {"start": "启动", "stop": "停止", "restart": "重启"}[action]

    def _run() -> str:
        res = _ssh(head_cfg, ssh_cfg, cmd, timeout=timeout)
        if res.ok:
            return f"{cmd} 执行成功"
        # 失败必须 raise：返回字符串会被 TaskManager 记成 done，面板误报「操作成功」
        reason = (res.stderr or res.stdout or "").strip() or f"退出码 {res.returncode}"
        raise RuntimeError(f"{label}失败（{service}）: {reason}（执行命令：{cmd}）")

    tid = tasks.start(f"svc:{action}", f"{label}服务（{service}）", _run)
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

    # 权限预检：任一目标不能免密执行 reboot/poweroff 则拒绝
    for d in targets:
        if not check_power_auth(d, ssh_cfg):
            return None, (
                f"设备 {d['name']} 未配置电源免密 sudo。在监控机（本仓库根目录）执行："
                f"ssh {d.get('alias') or d.get('host') or d['name']} 'bash -s' "
                "< scripts/setup-dgx-power.sh"
                "（脚本经 SSH 管道送入，设备上无需预先存在该文件；需输一次 sudo 密码）后重试。"
            )

    head_cfg = _find_head(cfg, devices)
    # 需要先停的服务：发现目录中的 active 服务；失败回退 config 默认服务
    stop_unit = ""
    stop_rec: dict | None = None
    if head_cfg:
        try:
            catalog = discover.build_catalog(head_cfg, ssh_cfg, cfg)
            active = next((u for u in catalog.get("units") or []
                           if u.get("active") == "active"), None)
            if active:
                stop_unit = active["unit"]
                stop_rec = active
        except Exception:  # noqa: BLE001
            stop_unit = ""
    if not stop_unit:
        svc = default_service(cfg)
        stop_unit = svc["unit"] if svc else ""
        stop_rec = svc
    stop_cmd = ""
    if head_cfg and stop_rec:
        try:
            auth_map = check_systemctl_auth(head_cfg, ssh_cfg, [stop_unit])
        except Exception:  # noqa: BLE001
            auth_map = {}
        stop_cmd, _plan = _control_cmd(stop_rec, "stop", auth_map)

    def _run() -> str:
        logs: list[str] = []
        # 1) 先停推理服务（若本次操作涉及 head 机且有可停服务）
        if head_cfg and stop_cmd and any(d["id"] == head_cfg["id"] for d in targets):
            res = ssh.run(head_cfg, stop_cmd, timeout=180,
                          connect_timeout=int(ssh_cfg.get("connect_timeout", 8)),
                          batch_mode=bool(ssh_cfg.get("batch_mode", True)))
            logs.append(f"服务已停止（{stop_unit}）" if res.ok
                        else "服务停止失败（继续）")
        elif head_cfg and stop_unit and any(d["id"] == head_cfg["id"] for d in targets):
            logs.append(f"服务未授权控制，跳过停止（{stop_unit}）")
        # 2) 按顺序触发电源操作。
        # 关键：任务 fn 返回字符串即被 TaskManager 标记为 done，只有抛异常才是 failed。
        # 因此「命令执行失败」必须记下来并在最后 raise，否则面板会弹「操作成功」而
        # 设备根本没关机——这正是历史上「设备控制失效」的表现（静默失败）。
        failures: list[str] = []
        for d in targets:
            res = ssh.run(d, f"sudo systemctl {cmd_word}", timeout=60,
                          connect_timeout=int(ssh_cfg.get("connect_timeout", 8)),
                          batch_mode=bool(ssh_cfg.get("batch_mode", True)))
            # reboot/poweroff 会切断 SSH 会话，故连接类报错视作「已触发」而非失败
            if res.ok or _is_link_drop(res):
                logs.append(f"{d['name']} 已触发{label}")
            else:
                reason = (res.stderr or res.stdout or "").strip() or f"退出码 {res.returncode}"
                msg = f"{d['name']} {label}失败: {reason}"
                logs.append(msg)
                failures.append(msg)
        summary = "；".join(logs)
        if failures:
            raise RuntimeError(summary)
        return summary

    tid = tasks.start(f"power:{action}:{device_id}",
                      f"{'全部设备' if device_id == 'all' else targets[0]['name']} {label}", _run)
    return tid, None
