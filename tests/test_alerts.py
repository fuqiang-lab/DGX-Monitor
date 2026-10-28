"""设备状态报警（dgx_monitor/alerts.py + /api/overview alerts）测试。

报警判定刻意放在后端：阈值只写一份，前端只渲染横幅。这里覆盖四类真机常见
故障（降频 / OOM / 网络 / 硬件），以及「单轮超时不告警、连续失败才告警」
这条与 _device_status 共享的口径。
"""
import pytest

import app as app_mod
from dgx_monitor import alerts as alerts_mod


BASE_CFG = """
{
  "listen": {"host": "127.0.0.1", "port": 5098},
  "ssh": {"connect_timeout": 3, "batch_mode": true, "command_timeout": 10},
  "collect_interval": 60,
  "history_points": 100,
  "storage": {"db_path": "%s", "retention_days": 0},
  "devices": [
    { "id": "d1", "alias": "DGX-Spark01", "name": "node-1", "role": "head" }
  ],
  "vllm": { "api_base": "http://127.0.0.1:8888", "head_device": "d1" }
}
"""


def _probe(**over):
    """一份健康的采集结果；over 用来逐项覆盖成故障场景。"""
    data = {
        "online": True,
        "sys": {"hostname": "node-1", "uptime": "up 1 day", "load": "0.1",
                "cores": 20, "uptime_s": 1},
        "gpu": {
            "name": "NVIDIA GB10", "temperature": 52, "usage": 30,
            "power": {"draw": 60.0, "limit": 100.0, "systemDraw": 90},
            "vram": {"used": 1000, "total": 128000, "percentage": 1},
            "processes": [],
            "throttle": {"active": False, "reason": "ok", "detail": "",
                         "smClockPct": 75.0},
            "nvErrNoMemory": 0, "nvErrNoMemoryDelta": 0,
        },
        "cpu": {"usage": 12, "temperature": 61.0, "draw": 12.0, "tdp": 65},
        "ram": {"used": 1000, "total": 128000, "percentage": 36},
        "unifiedMemory": {"total": 128000, "gpuUsed": 1000, "cpuUsed": 0,
                          "used": 1000, "available": 127000, "percentage": 36,
                          "oomRisk": "low", "oomKills": 0, "oomKillsDelta": 0},
        "storage": [{"label": "/", "used": 100, "total": 1000, "percentage": 40}],
        "network": {"primaryInterface": "enp1s0f0np0", "linkSpeedMbps": 10000,
                    "interfaces": [{"name": "enp1s0f0np0", "rxSpeed": 1,
                                    "txSpeed": 1, "ip": "192.168.0.86",
                                    "operstate": "up"}]},
        "hardware": {"temps": {}, "fan": "none",
                     "xidErrors": 0, "xidErrorsDelta": 0},
        "services": {"vllm_active": "active"},
    }
    data.update(over)
    return data


@pytest.fixture
def flask_app(tmp_path):
    cfg = tmp_path / "config.json"
    db = tmp_path / "data" / "metrics.db"
    cfg.write_text(BASE_CFG % str(db).replace("\\", "\\\\"), encoding="utf-8")
    app = app_mod.create_app(str(cfg), start_loop=False)
    app.config["TESTING"] = True
    yield app
    app_mod.set_runtime(None)


def _install(monkeypatch, clock, data):
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status",
                        lambda *a, **k: {"reachable": False, "metrics": {}})
    monkeypatch.setattr(app_mod, "check_power_auth", lambda d, s: True)
    monkeypatch.setattr(app_mod.time, "time", lambda: clock["t"])
    monkeypatch.setattr(app_mod, "_collect_device",
                        lambda collector, timeout=None: data)


# ─── 判定逻辑 ────────────────────────────────────────────────────────────

def test_throttle_thermal_is_critical_and_not_duplicated():
    data = _probe()
    data["gpu"]["temperature"] = 93
    data["gpu"]["throttle"] = {
        "active": True, "thermal": True, "reason": "thermal",
        "detail": "HW thermal slowdown", "smClockPct": 40,
    }
    out = alerts_mod.evaluate({"id": "d1", "name": "node-1"}, data,
                              {"online": True}, None)
    assert [a["kind"] for a in out] == ["throttle"]
    a = out[0]
    assert a["severity"] == "critical"
    assert "降频" in a["title"] and "93" in a["detail"]


def test_temperature_and_capacity_thresholds():
    hot = _probe()
    hot["gpu"]["temperature"] = 86
    out = alerts_mod.evaluate({}, hot, {"online": True}, None)
    assert any(a["kind"] == "temp" and a["severity"] == "warn" for a in out)

    hotter = _probe()
    hotter["gpu"]["temperature"] = 91
    out = alerts_mod.evaluate({}, hotter, {"online": True}, None)
    assert any(a["kind"] == "temp" and a["severity"] == "critical" for a in out)

    mem = _probe()
    mem["unifiedMemory"]["percentage"] = 97
    out = alerts_mod.evaluate({}, mem, {"online": True}, None)
    assert any(a["kind"] == "memory" and a["severity"] == "warn" for a in out)

    # 96% + oomRisk=high 是权重常驻的设计常态，不应告警（与 test_status 口径一致）
    normal = _probe()
    normal["unifiedMemory"]["percentage"] = 96
    normal["unifiedMemory"]["oomRisk"] = "high"
    out = alerts_mod.evaluate({}, normal, {"online": True}, None)
    assert not any(a["kind"] == "memory" for a in out)

    disk = _probe()
    disk["storage"] = [{"label": "/srv", "percentage": 96}]
    out = alerts_mod.evaluate({}, disk, {"online": True}, None)
    assert any(a["kind"] == "disk" and a["severity"] == "critical" for a in out)


def test_oom_and_hardware_use_per_tick_delta():
    """累计计数不告警，只看本轮增量——否则一次历史 OOM 会永远挂横幅。"""
    data = _probe()
    data["gpu"].update(nvErrNoMemory=12, nvErrNoMemoryDelta=0)
    data["unifiedMemory"].update(oomKills=3, oomKillsDelta=0)
    data["hardware"].update(xidErrors=5, xidErrorsDelta=0)
    out = alerts_mod.evaluate({}, data, {"online": True}, None)
    assert not any(a["kind"] in ("oom", "hardware") for a in out)

    data["gpu"]["nvErrNoMemoryDelta"] = 2
    data["unifiedMemory"]["oomKillsDelta"] = 1
    data["hardware"]["xidErrorsDelta"] = 1
    out = alerts_mod.evaluate({}, data, {"online": True}, None)
    kinds = [a["kind"] for a in out]
    assert kinds.count("oom") == 2
    assert "hardware" in kinds
    assert all(a["severity"] == "critical" for a in out)


def test_network_faults():
    down = _probe()
    down["network"]["interfaces"][0]["operstate"] = "down"
    out = alerts_mod.evaluate({}, down, {"online": True}, None)
    assert any(a["kind"] == "network" and a["severity"] == "critical" for a in out)

    no_route = _probe()
    no_route["network"]["primaryInterface"] = None
    out = alerts_mod.evaluate({}, no_route, {"online": True}, None)
    assert any(a["kind"] == "network" and a["severity"] == "warn" for a in out)

    no_ip = _probe()
    no_ip["network"]["interfaces"][0]["ip"] = ""
    out = alerts_mod.evaluate({}, no_ip, {"online": True}, None)
    assert any("IPv4" in a["title"] for a in out)


def test_offline_only_after_real_failure():
    timeout = {"online": False, "state": "timeout", "errorKind": "timeout",
               "failCount": 1, "error": "SSH 命令超时"}
    assert alerts_mod.evaluate({}, None, timeout, None) == []

    offline = {"online": False, "state": "offline", "errorKind": "connect",
               "failCount": 2, "error": "ssh: connect refused"}
    out = alerts_mod.evaluate({}, None, offline, None)
    assert len(out) == 1 and out[0]["kind"] == "offline"
    assert out[0]["severity"] == "critical"
    assert "网络不可达" in out[0]["title"]


def test_alerts_can_be_disabled():
    data = _probe()
    data["gpu"]["temperature"] = 99
    assert alerts_mod.evaluate({}, data, {"online": True},
                               {"enabled": False}) == []


def test_tracker_keeps_first_seen_and_resolves():
    tracker = alerts_mod.AlertTracker()
    item = {"kind": "throttle", "sub": "", "severity": "critical",
            "title": "GPU 温度过高触发降频", "detail": "93°C"}

    first = tracker.sync({"d1": [item]}, 100.0)
    assert first["active"][0]["firstSeen"] == 100.0
    assert first["active"][0]["count"] == 1
    assert first["counts"]["critical"] == 1

    second = tracker.sync({"d1": [item]}, 105.0)
    assert second["active"][0]["firstSeen"] == 100.0
    assert second["active"][0]["count"] == 2

    resolved = tracker.sync({"d1": []}, 110.0)
    assert resolved["active"] == []
    assert resolved["resolved"][0]["resolvedAt"] == 110.0
    assert resolved["resolved"][0]["resolved"] is True

    # 超过保留窗口后清掉，避免内存/API 无限增长
    gone = tracker.sync({"d1": []}, 400.0, resolved_keep=180)
    assert gone["resolved"] == []


# ─── 与 _tick / /api/overview 的集成 ────────────────────────────────────

def test_tick_publishes_alerts_and_resolves(monkeypatch, flask_app):
    clock = {"t": 1000.0}
    hot = _probe()
    hot["gpu"]["temperature"] = 93
    hot["gpu"]["throttle"] = {
        "active": True, "thermal": True, "reason": "thermal",
        "detail": "HW thermal slowdown", "smClockPct": 40,
    }
    _install(monkeypatch, clock, hot)
    app_mod._tick()

    data = flask_app.test_client().get("/api/overview").get_json()
    active = data["alerts"]["active"]
    assert active and active[0]["kind"] == "throttle"
    assert active[0]["deviceId"] == "d1" and active[0]["device"] == "node-1"
    assert data["alerts"]["counts"]["critical"] == 1

    clock["t"] += 5
    _install(monkeypatch, clock, _probe())
    app_mod._tick()

    data = flask_app.test_client().get("/api/overview").get_json()
    assert data["alerts"]["active"] == []
    assert any(a["kind"] == "throttle" and a["resolved"]
               for a in data["alerts"]["resolved"])


def test_tick_timeout_is_not_alerted_but_two_failures_is(monkeypatch, flask_app):
    clock = {"t": 1000.0}
    offline = {"online": False, "error": "SSH 命令超时",
               "error_kind": "timeout"}
    _install(monkeypatch, clock, offline)
    app_mod._tick()
    data = flask_app.test_client().get("/api/overview").get_json()
    assert data["alerts"]["active"] == []

    clock["t"] += 5
    app_mod._tick()
    data = flask_app.test_client().get("/api/overview").get_json()
    assert [a["kind"] for a in data["alerts"]["active"]] == ["offline"]


def test_config_exposes_alerts_and_rejects_bad_thresholds(flask_app):
    client = flask_app.test_client()
    cfg = client.get("/api/config").get_json()
    assert "alerts" in cfg

    bad = client.put("/api/config", json={
        "alerts": {"gpu_temp_warn": 95, "gpu_temp_critical": 90}})
    assert bad.status_code == 400
    assert "gpu_temp_warn" in bad.get_json()["error"]

    good = client.put("/api/config", json={
        "alerts": {"gpu_temp_warn": 80, "gpu_temp_critical": 88}})
    assert good.status_code == 200
    cfg = client.get("/api/config").get_json()
    assert cfg["alerts"]["gpu_temp_warn"] == 80
    assert cfg["alerts"]["gpu_temp_critical"] == 88


# ─── 前端横幅契约（纯静态检查） ─────────────────────────────────────────

def test_frontend_renders_alert_banner():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    html = (root / "static" / "index.html").read_text(encoding="utf-8")
    js = (root / "static" / "app.js").read_text(encoding="utf-8")
    css = (root / "static" / "style.css").read_text(encoding="utf-8")

    assert 'id="alert-banner"' in html
    assert "renderAlerts(data.alerts)" in js
    assert "alertIdentity" in js and "sessionStorage" in js
    assert ".alert-banner" in css and ".alert-row.is-critical" in css
