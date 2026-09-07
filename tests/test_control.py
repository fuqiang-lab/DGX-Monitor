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
