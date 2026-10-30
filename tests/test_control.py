"""vLLM 互斥切换：自动发现目录驱动的切换命令序列（全离线，mock SSH）。"""
import time

import pytest

from dgx_monitor.control import (
    TaskManager, container_cleanup_command, default_service, vllm_control,
    vllm_status, vllm_switch,
)

from fake_remote import DEVICES, FakeRemote, SSH_CFG, install, make_cfg


@pytest.fixture
def remote(monkeypatch):
    return install(monkeypatch, FakeRemote(active={"dspark-0731-stage.service": "active"}))


def head(cfg):
    return next(d for d in DEVICES if d["id"] == "spark01")


def prom(task: TaskManager):
    """轮询等待任务结束（后台线程），返回任务最终状态。"""
    task_id = next(iter(t["id"] for t in reversed(task.list())))
    for _ in range(200):
        t = next((x for x in task.list() if x["id"] == task_id))
        if t["status"] != "running":
            return t
        time.sleep(0.005)
    raise AssertionError("任务未在预期时间内结束")


# ---------- 状态目录（vllm_status = build_catalog） ----------

def test_vllm_status_detects_active_and_models(remote):
    out = vllm_status(make_cfg(), DEVICES, SSH_CFG)
    assert out["detected"] is True
    assert out["active_unit"] == "dspark-0731-stage.service"
    assert len(out["units"]) == 3
    assert len(out["models"]) == 2
    active_model = next(m for m in out["models"] if m["active"] == "active")
    assert active_model["model"] == "deepseek-v4-flash-0731"


# ---------- 辅助 unit（看护类）不会被切换流程停掉 ----------

WATCHDOG_UNIT = """\
[Unit]
Description=DeepSeek-V4.1-Flash 3x DGX Spark health watchdog (whole-cluster restart)

[Service]
Type=simple
ExecStart=/usr/local/bin/dsv41-watchdog.sh
Restart=always
"""


def _watchdog_remote(monkeypatch, **kw):
    r = FakeRemote(active={"dspark-0731-stage.service": "active"}, **kw)
    r.extra_units["dsv41-watchdog.service"] = WATCHDOG_UNIT
    return install(monkeypatch, r)


def test_switch_does_not_stop_watchdog_unit(monkeypatch):
    """切换模型绝不能顺手停掉看门狗（unit_pattern 会顺带命中 dsv41*）。

    旧行为：`others = 全部 unit - 目标`，看门狗被当作「其它服务」stop，
    一次模型切换就把整机看护停掉；它若停不掉还会让整个切换判失败。
    """
    remote = _watchdog_remote(monkeypatch)
    tasks = TaskManager()
    tid, err = vllm_switch(make_cfg(), DEVICES, SSH_CFG,
                           "deepseek-v4-flash-vision-exp", tasks)
    assert err is None, err
    assert prom(tasks)["status"] == "done"
    stops = [c for h, c, t in remote.calls if c.startswith("sudo systemctl stop")]
    assert not any("dsv41-watchdog" in c for c in stops), stops
    assert set(stops) == {"sudo systemctl stop dspark-0731-stage.service",
                          "sudo systemctl stop dspark-vllm.service"}


def test_switch_rejects_auxiliary_unit_as_target(monkeypatch):
    """把看门狗当切换目标 → 明确拒绝（否则会停掉真正的推理服务去「启动看门狗」）。"""
    init_remote = _watchdog_remote(monkeypatch)
    tasks = TaskManager()
    tid, err = vllm_switch(make_cfg(), DEVICES, SSH_CFG,
                           "dsv41-watchdog.service", tasks)
    assert tid is None
    assert err and "不承载模型" in err
    stops = [c for h, c, t in init_remote.calls if c.startswith("sudo systemctl stop")]
    assert stops == [], "被拒绝的切换不得执行任何 stop"


# ---------- 切换命令序列（互斥） ----------

def test_switch_by_model_stops_others_then_starts(remote):
    """目标 = 模型 id：先停其它发现的服务 → 容器清理 → start 承载该模型的服务。"""
    tasks = TaskManager()
    tid, err = vllm_switch(make_cfg(), DEVICES, SSH_CFG,
                           "deepseek-v4-flash-vision-exp", tasks)
    assert err is None and tid is not None
    final = prom(tasks)
    assert final["status"] == "done"
    stops = [c for h, c, t in remote.calls if c.startswith("sudo systemctl stop")]
    starts = [c for h, c, t in remote.calls if c.startswith("sudo systemctl start")]
    cleanup = [c for h, c, t in remote.calls if "docker ps -aq" in c]
    assert set(stops) == {"sudo systemctl stop dspark-0731-stage.service",
                          "sudo systemctl stop dspark-vllm.service"}
    assert starts == ["sudo systemctl start dspark-vision.service"]
    assert len(cleanup) == 1                       # head+worker 合并为一条命令
    order = [c for h, c, t in remote.calls
             if c.startswith(("sudo systemctl", "docker ps"))]
    assert order.index("sudo systemctl start dspark-vision.service") > order.index(
        "sudo systemctl stop dspark-0731-stage.service")


def test_switch_by_unit_name(remote):
    tasks = TaskManager()
    tid, err = vllm_switch(make_cfg(), DEVICES, SSH_CFG,
                           "dspark-vision.service", tasks)
    assert err is None and tid is not None
    prom(tasks)
    starts = [c for h, c, t in remote.calls if c.startswith("sudo systemctl start")]
    assert starts == ["sudo systemctl start dspark-vision.service"]


def test_switch_start_timeout_gives_room(remote):
    """start 使用充分超时（≥1200s），oneshot 冷启动需要。"""
    tasks = TaskManager()
    vllm_switch(make_cfg(), DEVICES, SSH_CFG, "dspark-vision.service", tasks)
    prom(tasks)
    timeout = next(t for h, c, t in remote.calls
                   if c.startswith("sudo systemctl start"))
    assert timeout >= 1200


def test_switch_start_failure_marks_failed(monkeypatch):
    remote = install(monkeypatch, FakeRemote(active={"dspark-0731-stage.service": "active"}))
    remote.fail_start = True
    tasks = TaskManager()
    vllm_switch(make_cfg(), DEVICES, SSH_CFG, "deepseek-v4-flash-vision-exp", tasks)
    final = prom(tasks)
    assert final["status"] == "failed"


def test_switch_aborts_when_stop_fails(monkeypatch):
    """stop 失败必须中止切换，绝不能继续 start。

    DGX Spark 是统一内存：两个推理服务同时常驻会吃双份显存 → OOM。
    旧实现是「失败继续」，最终两个服务一起跑，面板只显示切换成功。
    """
    remote = install(monkeypatch, FakeRemote(active={"dspark-0731-stage.service": "active"}))
    remote.fail_stop = True
    tasks = TaskManager()
    tid, err = vllm_switch(make_cfg(), DEVICES, SSH_CFG,
                           "deepseek-v4-flash-vision-exp", tasks)
    assert err is None and tid is not None
    final = prom(tasks)
    assert final["status"] == "failed"
    cmds = [c for _, c, _ in remote.calls]
    assert not any(c.startswith("sudo systemctl start") for c in cmds), \
        "stop 失败后不得继续 start（会同时跑两个服务）"
    assert "中止切换" in final["message"]


def test_check_systemctl_auth_accepts_broad_nopasswd(monkeypatch):
    """`(ALL) NOPASSWD: ALL` 必须视为所有 unit 已授权。

    与 power_auth_from_sudoers 口径保持一致：否则电源按钮可用、服务控制却
    报未授权，用户按提示加了 sudoers 也没用（本来就已授权）。
    """
    from dgx_monitor import control as control_mod
    from dgx_monitor.ssh import SSHResult

    broad = ("用户 fuqiang 可以在 fq-dgx-01 上运行以下命令：\n"
             "    (ALL : ALL) NOPASSWD: ALL\n")
    monkeypatch.setattr(control_mod, "_ssh",
                        lambda *a, **k: SSHResult(0, broad, ""))
    got = control_mod.check_systemctl_auth({"id": "h"}, SSH_CFG,
                                           ["dsv41.service", "dspark-vllm.service"])
    assert got == {"dsv41.service": True, "dspark-vllm.service": True}

    # 只允许需要密码的 ALL 时仍然不能放行
    cod = ("用户 fuqiang 可以在 fq-dgx-01 上运行以下命令：\n"
           "    (ALL : ALL) ALL\n")
    monkeypatch.setattr(control_mod, "_ssh",
                        lambda *a, **k: SSHResult(0, cod, ""))
    got = control_mod.check_systemctl_auth({"id": "h"}, SSH_CFG, ["dsv41.service"])
    assert got == {"dsv41.service": False}


def test_task_manager_never_evicts_running_tasks():
    """任务队列上限只淘汰**已结束**的任务。

    running 任务被挤掉后前端永远轮询不到最终状态（表现为「一直进行中」），
    而控制类任务（重启/切换服务）恰恰可能跑很久。
    """
    import threading

    tm = TaskManager(max_tasks=2)
    gate = threading.Event()
    long_tid = tm.start("long", "长任务", lambda: (gate.wait(5), "ok")[1])

    def wait_done(tid):
        for _ in range(400):
            t = next(x for x in tm.list() if x["id"] == tid)
            if t["status"] != "running":
                return
            time.sleep(0.005)
        raise AssertionError("任务未结束")

    for _ in range(3):
        tid = tm.start("quick", "快任务", lambda: "ok")
        wait_done(tid)

    ids = [t["id"] for t in tm.list()]
    assert long_tid in ids, "运行中的任务被队列上限挤掉了"
    assert len(ids) <= 2, "已结束任务应被淘汰到上限内"
    gate.set()


def test_switch_unknown_target_rejected_without_ssh(remote):
    tasks = TaskManager()
    tid, err = vllm_switch(make_cfg(), DEVICES, SSH_CFG, "nope", tasks)
    assert tid is None
    assert "未找到" in err
    assert not any("sudo systemctl" in c for h, c, t in remote.calls)


def test_switch_no_head_rejected(monkeypatch):
    install(monkeypatch, FakeRemote())
    tasks = TaskManager()
    tid, err = vllm_switch(make_cfg(), [], SSH_CFG, "dspark-vision.service", tasks)
    assert tid is None and "head" in err


def test_switch_head_unreachable_falls_back_to_config(monkeypatch):
    """unit 清单为空（head 探测失败/无匹配）：目录回退 config 服务表，config 服务 id 仍可切换。"""
    remote = install(monkeypatch, FakeRemote(empty_units=True))
    tasks = TaskManager()
    tid, err = vllm_switch(make_cfg(), DEVICES, SSH_CFG, "vision", tasks)
    assert err is None and tid is not None
    prom(tasks)
    starts = [c for h, c, t in remote.calls if c.startswith("sudo systemctl start")]
    assert starts == ["sudo systemctl start dspark-vision.service"]


def test_container_cleanup_covers_units_and_worker(remote):
    c = vllm_status(make_cfg(), DEVICES, SSH_CFG)
    pseudo = [{"service": u["unit"], "container_name": u["container"]}
              for u in c["units"]]
    cmd = container_cleanup_command(pseudo, make_cfg())
    assert "vllm_ds4_0731" in cmd and "vllm_ds4_vision" in cmd
    assert "dspark-vllm-gx10-vllm-dspark-1" in cmd
    assert "10.100.232.2" in cmd
    assert "BatchMode=yes" in cmd


# ---------- 启停 / 默认服务 ----------

def test_vllm_control_stop_targets_active_discovered_unit(remote):
    tasks = TaskManager()
    tid, err = vllm_control(make_cfg(), DEVICES, SSH_CFG, "stop", tasks)
    assert err is None and tid is not None
    prom(tasks)
    cmds = [c for h, c, t in remote.calls]
    assert "sudo systemctl stop dspark-0731-stage.service" in cmds


def test_vllm_control_legacy_config_without_ssh(monkeypatch):
    """unit 探测失败 + 旧单服务配置：回退 config 默认服务。"""
    remote = install(monkeypatch, FakeRemote(empty_units=True))
    cfg = {"vllm": {"head_device": "spark01",
                    "service": "dspark-vllm.service", "model": "m"}}
    tasks = TaskManager()
    tid, err = vllm_control(cfg, DEVICES, SSH_CFG, "restart", tasks)
    assert err is None and tid is not None
    prom(tasks)
    cmds = [c for h, c, t in remote.calls]
    assert "sudo systemctl restart dspark-vllm.service" in cmds


def test_default_service_legacy_fallback():
    d = default_service({"vllm": {"service": "dspark-vllm.service"}})
    assert d["unit"] == "dspark-vllm.service"
    assert d["default"] is True


def test_unsupported_action_rejected():
    tasks = TaskManager()
    tid, err = vllm_control(make_cfg(), DEVICES, SSH_CFG, "explode", tasks)
    assert tid is None and "不支持" in err


# ---------- 电源控制：失败必须上报为 failed（回归：静默失败） ----------

def _run_power(monkeypatch, remote, device_id="spark01", action="reboot", cfg=None):
    """执行一次设备电源操作并等待任务结束，返回最终任务记录。"""
    from dgx_monitor.control import device_power
    install(monkeypatch, remote)
    tasks = TaskManager()
    tid, err = device_power(cfg or make_cfg(), DEVICES, SSH_CFG, device_id, action, tasks)
    assert err is None and tid is not None
    for _ in range(400):
        t = next(x for x in tasks.list() if x["id"] == tid)
        if t["status"] != "running":
            return t
        time.sleep(0.005)
    raise AssertionError("电源任务未在预期时间内结束")


def test_device_power_failure_marked_failed_not_done(monkeypatch):
    """命令真的失败时，任务必须是 failed。

    历史 bug：_run() 把失败信息拼进返回字符串，而 TaskManager 只在抛异常时标 failed，
    于是 HTTP 200 + status=done，前端弹「操作成功」——设备其实没关机（静默失败）。
    """
    remote = FakeRemote()
    remote.power_stderr = "Failed to reboot system via logind: Access denied"
    remote.power_rc = 1
    t = _run_power(monkeypatch, remote)
    assert t["status"] == "failed"
    assert "Access denied" in t["message"]


def test_device_power_success_marked_done(monkeypatch):
    """命令成功时任务为 done，且消息里带「已触发」。"""
    t = _run_power(monkeypatch, FakeRemote())
    assert t["status"] == "done"
    assert "已触发" in t["message"]


def test_device_power_link_drop_counts_as_triggered(monkeypatch):
    """reboot 会切断 SSH 会话（255 / Connection 类报错），这属于成功，不能判失败。"""
    remote = FakeRemote()
    remote.power_stderr = "ssh: connect to host: Connection closed by remote host"
    remote.power_rc = 255
    t = _run_power(monkeypatch, remote)
    assert t["status"] == "done"
    assert "已触发" in t["message"]


def test_device_power_partial_failure_marked_failed(monkeypatch):
    """多设备：只要有一台失败，整体就是 failed，且消息指明是哪一台。"""
    remote = FakeRemote()
    remote.power_fail_names = {"fq-spark-02"}
    remote.power_stderr = "sudo: a password is required"
    remote.power_rc = 1
    t = _run_power(monkeypatch, remote, device_id="all", action="reboot")
    assert t["status"] == "failed"
    assert "fq-spark-02" in t["message"]


def test_device_power_unauthorized_device_rejected_before_start(monkeypatch):
    """未配置电源免密时，提交阶段就返回错误（不产生后台任务）。"""
    from dgx_monitor.control import device_power
    remote = FakeRemote()
    remote.power_auth = False
    install(monkeypatch, remote)
    tasks = TaskManager()
    tid, err = device_power(make_cfg(), DEVICES, SSH_CFG, "spark01", "reboot", tasks)
    assert tid is None
    assert "免密" in err
    assert tasks.list() == []


# ---------- 服务控制：失败同样必须上报为 failed ----------

def test_vllm_control_failure_marked_failed(monkeypatch):
    """服务启停命令失败时任务必须 failed（同样的静默失败回归）。"""
    remote = install(monkeypatch, FakeRemote(active={"dspark-0731-stage.service": "active"}))
    remote.fail_stop = True
    tasks = TaskManager()
    tid, err = vllm_control(make_cfg(), DEVICES, SSH_CFG, "stop", tasks)
    assert err is None and tid is not None
    for _ in range(400):
        t = next(x for x in tasks.list() if x["id"] == tid)
        if t["status"] != "running":
            break
        time.sleep(0.005)
    assert t["status"] == "failed"
    assert "失败" in t["message"]


# ---------- 电源授权判定（回归：把 NOPASSWD: ALL 误判为未授权） ----------
# 以下文本取自真实机器的 `sudo -n -l` 输出。

# fq-dgx-03：只有宽泛的全量免密，没有点名的 systemctl reboot 行
SUDOERS_ALL_03 = """\
匹配 fq-dgx-03 上 fuqiang 的默认条目：
    env_reset, mail_badpass, secure_path=/usr/local/sbin\\:/usr/local/bin\\:/usr/sbin\\:/usr/bin\\:/sbin\\:/bin\\:/snap/bin, use_pty

用户 fuqiang 可以在 fq-dgx-03 上运行以下命令：
    (ALL : ALL) ALL
    (ALL) NOPASSWD: ALL
"""

# fq-dgx-01：setup-dgx-power.sh 安装的点名形态
SUDOERS_NAMED_01 = """\
匹配 fq-dgx-01 上 fuqiang 的默认条目：
    env_reset, mail_badpass

用户 fuqiang 可以在 fq-dgx-01 上运行以下命令：
    (ALL) NOPASSWD: /usr/bin/systemctl reboot, /usr/bin/systemctl poweroff
    (ALL) NOPASSWD: /usr/bin/systemctl start dspark-vllm.service
"""

# 需要密码的全量授权：不应判定为免密
SUDOERS_ALL_WITH_PASSWORD = """\
用户 fuqiang 可以在 host 上运行以下命令：
    (ALL : ALL) ALL
"""


def test_power_auth_accepts_nopasswd_all():
    """`(ALL) NOPASSWD: ALL` 已含 reboot/poweroff，必须判为已授权。

    历史 bug：探测用 `grep 'systemctl (reboot|poweroff)'`，宽泛授权里没有该字面量，
    于是 fq-dgx-03（实际能免密重启）被面板误报为「电源未授权」。
    """
    from dgx_monitor.control import power_auth_from_sudoers
    assert power_auth_from_sudoers(SUDOERS_ALL_03) is True


def test_power_auth_accepts_named_systemctl():
    """点名 reboot/poweroff 的精确授权仍要认（setup-dgx-power.sh 形态）。"""
    from dgx_monitor.control import power_auth_from_sudoers
    assert power_auth_from_sudoers(SUDOERS_NAMED_01) is True


def test_power_auth_rejects_password_required():
    """`(ALL : ALL) ALL` 不含 NOPASSWD —— 仍要输密码，不能判为已授权。"""
    from dgx_monitor.control import power_auth_from_sudoers
    assert power_auth_from_sudoers(SUDOERS_ALL_WITH_PASSWORD) is False


def test_power_auth_rejects_empty_and_unrelated():
    """空输出、报错文本、无关命令的免密都不算电源已授权。"""
    from dgx_monitor.control import power_auth_from_sudoers
    assert power_auth_from_sudoers("") is False
    assert power_auth_from_sudoers("sudo: a password is required") is False
    assert power_auth_from_sudoers(
        "    (ALL) NOPASSWD: /usr/bin/systemctl status foo.service") is False
    # 有 NOPASSWD 但只覆盖别的命令
    assert power_auth_from_sudoers(
        "    (ALL) NOPASSWD: /usr/bin/docker ps") is False


def test_check_power_auth_uses_unfiltered_sudoers_output(monkeypatch):
    """check_power_auth 不得再依赖远端 grep 过滤（否则会滤掉 NOPASSWD: ALL）。"""
    from dgx_monitor import control as ctl
    seen = {}

    def fake_run(host, cmd, **kw):
        seen["cmd"] = cmd
        from dgx_monitor.ssh import SSHResult
        return SSHResult(0, SUDOERS_ALL_03, "")

    monkeypatch.setattr(ctl.ssh, "run", fake_run)
    assert ctl.check_power_auth(DEVICES[0], SSH_CFG) is True
    assert "grep" not in seen["cmd"]
