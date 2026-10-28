"""vLLM 自动发现目录 API 路由测试（/api/vllm/services、/api/vllm/switch，全离线）。"""
import json
import time

import pytest

import app as app_mod

from fake_remote import FakeRemote, install

CFG = {
    "listen": {"host": "127.0.0.1", "port": 5099},
    "ssh": {"connect_timeout": 3, "batch_mode": True, "command_timeout": 10},
    "collect_interval": 60,
    "history_points": 100,
    "storage": {"db_path": "data/metrics.db", "retention_days": 0},
    "devices": [
        {"id": "spark01", "alias": "DGX-Spark01", "name": "fq-spark-01",
         "role": "head", "mgmt_ip": "192.168.1.101"},
        {"id": "spark02", "alias": "DGX-Spark02", "name": "fq-spark-02",
         "role": "worker", "mgmt_ip": "192.168.1.102"},
    ],
    "vllm": {
        "api_base": "http://192.168.1.101:8888",
        "api_key": "test-key",
        "head_device": "spark01",
        # 可选覆盖层：label 等展示字段；unit 清单本身由 head 自动发现
        "services": [
            {"id": "0731-stage", "label": "0731 文本(stage-c)",
             "service": "dspark-0731-stage.service", "container_name": "vllm_ds4_0731",
             "model": "deepseek-v4-flash-0731", "default": True},
            {"id": "vision", "label": "Vision(stage-c)",
             "service": "dspark-vision.service", "container_name": "vllm_ds4_vision",
             "model": "deepseek-v4-flash-vision-exp"},
            {"id": "anemll", "label": "备份(anemll)",
             "service": "dspark-vllm.service", "container_name": "dspark-vllm-gx10-vllm-dspark-1",
             "model": "deepseek-v4-flash-0731"},
        ],
    },
}


@pytest.fixture
def flask_app(tmp_path):
    p = tmp_path / "config.json"
    p.write_text(json.dumps(CFG, ensure_ascii=False), encoding="utf-8")
    app = app_mod.create_app(str(p), start_loop=False)
    app.config["TESTING"] = True
    yield app
    app_mod.set_runtime(None)


def _install(monkeypatch, active=None):
    return install(monkeypatch, FakeRemote(active=active or
                                           {"dspark-0731-stage.service": "active"}))


def _drain_tasks(timeout=5.0):
    """轮询等待后台任务全部结束（切换在 TaskManager 后台线程执行）。"""
    rt = app_mod.get_runtime()
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not any(t["status"] == "running" for t in rt.tasks.list()):
            return
        time.sleep(0.005)
    raise AssertionError("后台任务未在预期时间内结束")


def test_services_route_returns_discovered_catalog(monkeypatch, flask_app):
    fr = _install(monkeypatch)
    r = flask_app.test_client().get("/api/vllm/services")
    assert r.status_code == 200
    data = r.get_json()
    assert data["detected"] is True
    assert data["active_unit"] == "dspark-0731-stage.service"
    # 三个 systemd unit 全部发现（不依赖 config 服务表），且挖掘出模型/容器
    units = {u["unit"]: u for u in data["units"]}
    assert set(units) == {"dspark-0731-stage.service", "dspark-vision.service",
                          "dspark-vllm.service"}
    assert units["dspark-vision.service"]["model"] == "deepseek-v4-flash-vision-exp"
    assert units["dspark-vision.service"]["active"] == "inactive"
    # 服务表 label 覆盖
    assert units["dspark-0731-stage.service"]["label"] == "0731 文本(stage-c)"
    # 按模型去重的切换列表：0731 模型合并两个承载服务
    models = {m["model"]: m for m in data["models"]}
    assert set(models) == {"deepseek-v4-flash-0731", "deepseek-v4-flash-vision-exp"}
    assert models["deepseek-v4-flash-0731"]["carriers"] == 2
    assert models["deepseek-v4-flash-0731"]["unit"] == "dspark-0731-stage.service"
    assert models["deepseek-v4-flash-0731"]["active"] == "active"
    # 实时运行档案
    assert data["api_models"][0]["id"] == "deepseek-v4-flash-0731"
    assert data["api_model"] == "deepseek-v4-flash-0731"


def test_switch_route_by_model_returns_task_id(monkeypatch, flask_app):
    fr = _install(monkeypatch)
    r = flask_app.test_client().post(
        "/api/vllm/switch", json={"model": "deepseek-v4-flash-vision-exp"})
    assert r.status_code == 200
    assert "task_id" in r.get_json()
    _drain_tasks()
    cmds = [c for _, c, _ in fr.calls]
    assert "sudo systemctl start dspark-vision.service" in cmds
    assert "sudo systemctl stop dspark-0731-stage.service" in cmds
    assert "sudo systemctl stop dspark-vllm.service" in cmds
    assert any("docker ps -aq" in c for c in cmds)


def test_switch_route_by_unit_name_compat(monkeypatch, flask_app):
    fr = _install(monkeypatch)
    r = flask_app.test_client().post(
        "/api/vllm/switch", json={"service": "dspark-vision.service"})
    assert r.status_code == 200
    _drain_tasks()
    cmds = [c for _, c, _ in fr.calls]
    assert "sudo systemctl start dspark-vision.service" in cmds


def test_switch_unknown_target_409(monkeypatch, flask_app):
    _install(monkeypatch)
    r = flask_app.test_client().post("/api/vllm/switch", json={"model": "nope"})
    assert r.status_code == 409
    assert "未找到" in r.get_json()["error"]


def test_switch_missing_field_400(monkeypatch, flask_app):
    _install(monkeypatch)
    r = flask_app.test_client().post("/api/vllm/switch", json={})
    assert r.status_code == 400


def test_switch_form_post_rejected_415(monkeypatch, flask_app):
    """CSRF 阻断：form 编码提交切换请求必须 415。"""
    _install(monkeypatch)
    r = flask_app.test_client().post(
        "/api/vllm/switch", data="model=deepseek-v4-flash-vision-exp",
        content_type="application/x-www-form-urlencoded")
    assert r.status_code == 415


def test_config_get_exposes_unit_pattern_and_services(flask_app):
    data = flask_app.test_client().get("/api/config").get_json()
    v = data["vllm"]
    assert "unit_pattern" in v
    assert isinstance(v["services"], list) and len(v["services"]) == 3
    assert "api_key" not in v
    assert all("_has_" not in k for s in v["services"] for k in s)


def test_config_save_keeps_services_override_when_absent(flask_app, tmp_path):
    """设置页保存（不提交 services）不应误删可选覆盖层。"""
    client = flask_app.test_client()
    cur = client.get("/api/config").get_json()
    cur["vllm"].pop("services", None)          # 新设置页表单不带 services
    cur["vllm"]["unit_pattern"] = "dspark-*"
    r = client.put("/api/config", json=cur)
    assert r.status_code == 200
    p = tmp_path / "config.json"
    disk = json.loads(p.read_text(encoding="utf-8"))
    assert len(disk["vllm"]["services"]) == 3   # 沿用旧值
    assert disk["vllm"]["unit_pattern"] == "dspark-*"


def test_config_save_strips_derived_fields(flask_app, tmp_path):
    client = flask_app.test_client()
    cur = client.get("/api/config").get_json()
    cur["vllm"]["services"][0]["_has_foo"] = True
    r = client.put("/api/config", json=cur)
    assert r.status_code == 200
    p = tmp_path / "config.json"
    disk = json.loads(p.read_text(encoding="utf-8"))
    svc = disk["vllm"]["services"]
    assert all("_has_foo" not in s for s in svc)


# ─── 进程页：不能把采集循环饿死 ──────────────────────────────────────────

def test_processes_route_uses_short_timeout(flask_app, monkeypatch):
    """进程页的 SSH 必须用短超时，不能沿用 command_timeout（默认 90s）。

    回归用例：进程页每 5s 轮询一次、每台设备各起一条 ssh。之前用的是
    ssh.command_timeout=90s，一旦某次卡住就占住 90 秒，期间采集循环的
    SSH 全部超时，用户看到「一点进程页，所有设备变红」。
    """
    seen: dict = {}

    def fake_fetch(cfg, ssh_cfg, timeout=None):
        seen["timeout"] = timeout
        return [{"pid": 1, "user": "root", "cpu": 1.0, "mem": 1.0, "name": "x"}]

    monkeypatch.setattr(app_mod, "fetch_all_processes", fake_fetch)
    client = flask_app.test_client()
    r = client.get("/api/processes/spark01")

    assert r.status_code == 200
    assert r.get_json()["procs"], "应返回进程列表"
    assert seen.get("timeout") == app_mod._PROCS_TIMEOUT
    assert app_mod._PROCS_TIMEOUT <= 10, "进程页超时必须远小于 command_timeout"


def test_processes_route_dedupes_inflight(flask_app, monkeypatch):
    """同一台设备已有查询在飞时，不能叠加第二条 SSH。"""
    calls: list = []

    def slow_fetch(cfg, ssh_cfg, timeout=None):
        calls.append(timeout)
        time.sleep(0.3)
        return [{"pid": 1}]

    monkeypatch.setattr(app_mod, "fetch_all_processes", slow_fetch)
    client = flask_app.test_client()

    import threading
    results: list = []

    def hit():
        results.append(client.get("/api/processes/spark01").get_json())

    t1 = threading.Thread(target=hit)
    t1.start()
    time.sleep(0.05)          # 让第一条先进入 in-flight
    second = client.get("/api/processes/spark01").get_json()
    t1.join()

    assert len(calls) == 1, f"并发时不应重复调用 SSH（实际 {len(calls)} 次）"
    assert second.get("busy") is True, "第二条应返回 busy 占位"
    assert results and results[0]["procs"], "第一条应正常返回"
    # in-flight 集合必须清空，否则该设备之后永远返回 busy
    assert "spark01" not in app_mod._procs_inflight
