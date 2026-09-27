"""sparkDash 风格设备状态结构（_device_status / _device_metrics / /api/overview）测试。

device.status 由后端在 _tick 内算好、随 /api/overview 透出，前端只做渲染，
因此这里同时覆盖「指标摊平」与「状态摘要 + 健康档位」两段逻辑。
"""
import pytest

import app as app_mod

BASE_CFG = """
{
  "listen": {"host": "127.0.0.1", "port": 5099},
  "ssh": {"connect_timeout": 3, "batch_mode": true, "command_timeout": 10},
  "collect_interval": 60,
  "history_points": 100,
  "storage": {"db_path": "%s", "retention_days": 0},
  "devices": [
    { "id": "spark01", "alias": "DGX-Spark01", "name": "fq-spark-01", "role": "head",   "mgmt_ip": "192.168.0.86" },
    { "id": "spark02", "alias": "DGX-Spark02", "name": "fq-spark-02", "role": "worker", "mgmt_ip": "192.168.0.84" }
  ],
  "vllm": {
    "api_base": "http://192.168.0.86:8888",
    "api_key": "fq-dgx",
    "model": "m",
    "service": "dspark-vllm.service",
    "head_device": "spark01",
    "container_name": "c"
  }
}
"""


def _probe(online=True, **over):
    """构造一份 sparkDash 口径的采集结果（覆盖项用于造各种档位）。"""
    data = {
        "online": online,
        "sys": {"hostname": "fq-spark-01", "uptime": "up 1 day", "load": "0.10 0.2 0.3",
                "cores": 20, "uptime_s": 96033},
        "gpu": {
            "name": "NVIDIA GB10", "temperature": 52, "usage": 30,
            "power": {"draw": 60.0, "limit": 100.0, "systemDraw": 90},
            "vram": {"used": 40960, "total": 128000, "percentage": 32, "available": 87040},
            "processes": [{"pid": 1, "name": "VLLM::Worker_TP0", "vramMB": 40960}],
            "throttle": {"active": False, "reason": "ok", "detail": "Clocks not limited",
                         "smClockPct": 75.0},
            "nvErrNoMemory": 0,
        },
        "cpu": {"usage": 12, "temperature": 61.0, "draw": 12.0, "tdp": 65},
        "ram": {"used": 46080, "total": 128000, "percentage": 36},
        "unifiedMemory": {"total": 128000, "gpuUsed": 40960, "cpuUsed": 5120,
                          "used": 46080, "available": 81920, "percentage": 36,
                          "oomRisk": "low", "bandwidth": {"current": 0.0, "peak": 400.0}},
        "storage": [{"label": "/", "used": 100, "total": 1000, "percentage": 40},
                    {"label": "/srv", "used": 50, "total": 1000, "percentage": 5}],
        "network": {"primaryInterface": "enp1s0f0np0", "linkSpeedMbps": 10000,
                    "interfaces": [{"name": "enp1s0f0np0", "rxSpeed": 1200, "txSpeed": 300,
                                    "ip": "192.168.0.86", "operstate": "up"}]},
        "hardware": {"temps": {"acpitz": [61.0]}, "fan": "none"},
        "services": {"vllm_active": "active", "sudo_ok": True, "containers": []},
        "procs": [],
    }
    data.update(over)
    return data


@pytest.fixture
def flask_app(tmp_path):
    cfg = tmp_path / "config.json"
    ret = tmp_path / "data" / "metrics.db"
    cfg.write_text(BASE_CFG % str(ret).replace("\\", "\\\\"), encoding="utf-8")
    app = app_mod.create_app(str(cfg), start_loop=False)
    app.config["TESTING"] = True
    yield app
    app_mod.set_runtime(None)


def _install(monkeypatch, clock, devs):
    """屏蔽真 SSH（设备离线分支不触发网络），并按 dev_id 注入假采集结果。"""
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status",
                        lambda *a, **k: {"reachable": False, "metrics": {}})
    monkeypatch.setattr("dgx_monitor.collector.ssh.run",
                        lambda *a, **k: type("R", (), {"ok": False, "stdout": "",
                                                       "stderr": "x", "returncode": 1})())
    monkeypatch.setattr(app_mod.time, "time", lambda: clock["t"])
    rt = app_mod.get_runtime()
    for did, data in devs.items():
        monkeypatch.setattr(rt.collectors[did], "collect", (lambda d: (lambda: d))(data))


def test_overview_exposes_sparkdash_status(monkeypatch, flask_app):
    """/api/overview 每台设备带 status 摘要（sparkDash 域结构 + health 档位）。"""
    clock = {"t": 1000.0}
    _install(monkeypatch, clock, {"spark01": _probe(), "spark02": _probe(online=False) or {}})
    app_mod._tick()

    data = flask_app.test_client().get("/api/overview").get_json()
    st = data["devices"]["spark01"]["status"]
    assert st["online"] is True and st["health"] == "ok"
    assert st["hostname"] == "fq-spark-01" and st["cores"] == 20
    assert st["gpu"]["usage"] == 30 and st["gpu"]["vramPct"] == 32
    assert st["cpu"]["usage"] == 12 and st["cpu"]["tdp"] == 65
    assert st["ram"]["percentage"] == 36
    assert st["unifiedMemory"]["gpuUsed"] == 40960 and st["unifiedMemory"]["oomRisk"] == "low"
    assert [s["label"] for s in st["storage"]] == ["/", "/srv"]
    assert st["network"]["primaryInterface"] == "enp1s0f0np0"
    assert st["network"]["rxSpeed"] == 1200
    assert st["throttle"]["active"] is False and st["throttle"]["reason"] == "ok"
    assert st["services"]["vllm_active"] == "active"

    off = data["devices"]["spark02"]["status"]
    assert off["online"] is False and off["health"] == "offline"


def test_status_health_bands(monkeypatch, flask_app):
    """健康档位：降频、磁盘将满、内存逼近极限 → critical；NV_ERR/高温 → warn。

    ⚠️ 内存阈值刻意定得很高（warn 97% / critical 99%）：DGX Spark 的统一内存
    就是显存，权重常驻后稳定在 95~96% 是设计常态。若按通用 Linux 的 90% 判告警，
    服务正常运行也会三台全红，告警就失去了意义。
    """
    clock = {"t": 1000.0}
    rt = app_mod.get_runtime()

    def run(probe):
        _install(monkeypatch, clock, {"spark01": probe, "spark02": _probe(online=False)})
        app_mod._tick()
        return rt.state["devices"]["spark01"]["status"]["health"]

    hot = _probe()
    hot["gpu"]["throttle"] = {"active": True, "reason": "thermal", "detail": "HW thermal slowdown"}
    assert run(hot) == "critical"

    full = _probe()
    full["storage"] = [{"label": "/", "percentage": 97, "used": 1, "total": 1}]
    assert run(full) == "critical"

    # 权重常驻的常态（95~96%）：不应告警
    loaded = _probe()
    loaded["ram"]["percentage"] = 96
    loaded["unifiedMemory"]["percentage"] = 96
    loaded["unifiedMemory"]["oomRisk"] = "high"
    assert run(loaded) == "ok"

    # 真正逼近极限
    starving = _probe()
    starving["ram"]["percentage"] = 99
    starving["unifiedMemory"]["percentage"] = 99
    assert run(starving) == "critical"

    nv = _probe()
    nv["gpu"]["nvErrNoMemory"] = 3
    assert run(nv) == "warn"

    warm = _probe()
    warm["gpu"]["temperature"] = 91
    assert run(warm) == "warn"

    assert run(_probe()) == "ok"


def test_device_metrics_cover_sparkdash_domains(monkeypatch, flask_app):
    """新指标全部落内存环缓冲与 SQLite（含动态前缀 net_* 与 disk_pct_*）。"""
    clock = {"t": 1000.0}
    _install(monkeypatch, clock, {"spark01": _probe(), "spark02": _probe(online=False)})
    app_mod._tick()
    rt = app_mod.get_runtime()

    expected = {
        "cpu_pct": 12.0, "cpu_temp": 61.0, "cpu_power": 12.0,
        "gpu_util": 30.0, "gpu_temp": 52.0, "gpu_power": 60.0,
        "gpu_power_limit": 100.0, "gpu_power_system": 90.0,
        "gpu_vram_pct": 32.0, "gpu_vram_used": 40960.0, "gpu_vram_total": 128000.0,
        "gpu_sm_clock_pct": 75.0,
        "mem_pct": 36.0, "mem_used": 46080.0, "mem_total": 128000.0,
        "umem_pct": 36.0, "umem_gpu": 40960.0, "umem_cpu": 5120.0,
        "net_rx_enp1s0f0np0": 1200.0, "net_tx_enp1s0f0np0": 300.0,
        "disk_pct_root": 40.0, "disk_pct_srv": 5.0,
        "nv_err": 0.0,
    }
    for metric, value in expected.items():
        pts = rt.store.series("spark01", metric)
        assert pts, f"内存缓冲缺少指标 {metric}"
        assert pts[-1][1] == value, f"{metric} 取值不符：{pts[-1][1]} != {value}"
        sql_pts = rt.persist.series("spark01", metric)
        assert sql_pts and sql_pts[-1][1] == value, f"{metric} 未落 SQLite"
    # 无风扇转速时不写 fan_rpm（值为 None 被 append 跳过）
    assert rt.store.series("spark01", "fan_rpm") == []
    # 离线设备不产生指标
    assert rt.store.series("spark02", "cpu_pct") == []
