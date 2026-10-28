"""token 统计（平均生成速率）与重置 API 测试（不依赖真实 SSH/网络）。"""
import pytest

import app as app_mod


@pytest.fixture
def flask_app(tmp_path):
    cfg = tmp_path / "config.json"
    ret = tmp_path / "data" / "metrics.db"
    cfg.write_text("""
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
        "model": "deepseek-v4-flash-0731",
        "service": "dspark-vllm.service",
        "head_device": "spark01",
        "container_name": "dspark-vllm-gx10-vllm-dspark-1"
      }
    }
    """ % str(ret).replace("\\", "\\\\"), encoding="utf-8")
    app = app_mod.create_app(str(cfg), start_loop=False)
    app.config["TESTING"] = True
    yield app
    app_mod.set_runtime(None)


def _install_mocks(monkeypatch, clock):
    """屏蔽真实 SSH/网络/vLLM 采集，使 _tick 只走 token 统计逻辑。"""
    # 设备采集直接离线（跳过设备段，避免真 SSH）
    class FakeResult:
        ok = False
        stdout = ""
        stderr = "ssh fail"
        returncode = 1
        text = ""

    monkeypatch.setattr("dgx_monitor.collector.ssh.run",
                        lambda *a, **k: FakeResult())
    # vLLM 状态采集：generation_tokens_total 随时间线性增长（10 tok/s）
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status", lambda *a, **k: {
        "reachable": True, "health": 200, "version": "v1",
        "model": "m", "source": "lan", "error": "", "ts": clock["t"],
        "metrics": {"generation_tokens_total": 500 + (clock["t"] - 1000) * 10,
                    "running": 1.0, "waiting": 0.0},
    })
    # 可控时钟
    monkeypatch.setattr(app_mod.time, "time", lambda: clock["t"])


def test_token_stats_avg_and_reset(monkeypatch, flask_app):
    rt = app_mod.get_runtime()
    clock = {"t": 1000.0}
    _install_mocks(monkeypatch, clock)

    # 首次采集：建立基线，尚无平均
    app_mod._tick()
    v = rt.state["vllm"]
    assert v["gen_total"] is None
    assert v["gen_avg_tps"] is None
    assert rt.state["token_stats"]["reset_ts"] == 1000.0
    assert rt.state["token_stats"]["base_gen"] == 500.0

    # 经过 10s，生成 100 tokens → 平均 10 tok/s
    clock["t"] = 1010.0
    app_mod._tick()
    v = rt.state["vllm"]
    assert v["gen_total"] == 100.0
    assert abs(v["gen_avg_tps"] - 10.0) < 1e-6

    # 重置统计：清空累计与平均，重建基线（前端以 JSON POST 调用）
    client = flask_app.test_client()
    r = client.post("/api/stats/reset", json={})
    assert r.status_code == 200
    assert r.get_json()["ok"] is True
    v = rt.state["vllm"]
    assert v["gen_total"] is None
    assert v["gen_avg_tps"] is None
    assert rt.state["token_stats"]["reset_ts"] == 1010.0
    assert rt.state["token_stats"]["base_gen"] == 600.0   # 重置时最新计数

    # 再经过 10s → 重新从 0 累积，平均 10 tok/s
    clock["t"] = 1020.0
    app_mod._tick()
    v = rt.state["vllm"]
    assert v["gen_total"] == 100.0
    assert abs(v["gen_avg_tps"] - 10.0) < 1e-6


def test_api_stats_reset_accepts_plain_post(flask_app):
    """前端 postAction 以 JSON body 调用，需返回 200（而非 405/415）。"""
    client = flask_app.test_client()
    r = client.post("/api/stats/reset", json={})
    assert r.status_code == 200
    assert r.get_json()["ok"] is True
    # 非 JSON content-type（如 form 编码）必须被拒绝，阻断 CSRF
    r2 = client.post("/api/stats/reset", data="x=1",
                     content_type="application/x-www-form-urlencoded")
    assert r2.status_code == 415


def test_token_stats_vllm_gone_keeps_avg_none(monkeypatch, flask_app):
    rt = app_mod.get_runtime()
    clock = {"t": 1000.0}
    _install_mocks(monkeypatch, clock)

    app_mod._tick()                      # 首次：建基线
    clock["t"] = 1010.0
    app_mod._tick()                      # 累积平均
    assert rt.state["vllm"]["gen_avg_tps"] == 10.0

    # vLLM 不可达（metrics 空/缺失）→ 平均与累计置为 None，但不破坏基线
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status", lambda *a, **k: {
        "reachable": False, "health": None, "version": None, "model": "",
        "metrics": {}, "source": "", "error": "down", "ts": clock["t"]})
    clock["t"] = 1020.0
    app_mod._tick()
    v = rt.state["vllm"]
    assert v["gen_avg_tps"] is None
    assert v["gen_total"] is None
    # 基线仍在：vLLM 恢复后继续正确累积
    assert rt.state["token_stats"]["reset_ts"] == 1000.0


def test_tick_stores_cpu_gpu_temp_history(monkeypatch, flask_app):
    """温度曲线数据源：gpu_temp 取 gpu.temperature；cpu.temperature 缺失时
    回退 hardware.temps.acpitz 最大值（GB10 无 coretemp 的常见情况）。"""
    rt = app_mod.get_runtime()
    clock = {"t": 1000.0}

    def fake_collect(timeout=None):
        return {
            "online": True,
            "cpu": {"usage": 10.0},                       # 无传感器温度
            "gpu": {"temperature": 52.0, "usage": 5.0},
            "ram": {"percentage": 40.0, "used": 400, "total": 1000},
            "hardware": {"temps": {"acpitz": [61.0, 63.5]}},
            "network": {"interfaces": []},
        }

    monkeypatch.setattr(rt.collectors["spark01"], "collect", fake_collect)
    # spark02 无温度数据（在线但缺少温度来源）
    monkeypatch.setattr(rt.collectors["spark02"], "collect",
                        lambda timeout=None: {"online": True, "cpu": {}, "gpu": {},
                                 "ram": {}, "hardware": {"temps": {}},
                                 "network": {"interfaces": []}})
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status", lambda *a, **k: {
        "reachable": False, "metrics": {}})
    monkeypatch.setattr("dgx_monitor.collector.ssh.run",
                        lambda *a, **k: type("R", (), {"ok": False, "stdout": "",
                                                       "stderr": "x", "returncode": 1})())
    monkeypatch.setattr(app_mod.time, "time", lambda: clock["t"])

    app_mod._tick()

    cpu_pts = rt.store.series("spark01", "cpu_temp")
    gpu_pts = rt.store.series("spark01", "gpu_temp")
    assert cpu_pts and cpu_pts[-1][1] == 63.5   # acpitz 最大值
    assert gpu_pts and gpu_pts[-1][1] == 52.0
    # 无 acpitz 数据时不写入
    assert rt.store.series("spark02", "cpu_temp") == []


def test_tick_stores_disk_and_gpu_power(monkeypatch, flask_app):
    """挂载点使用率（/、/srv）与 GPU 功耗曲线数据源：同时落内存与 SQLite。"""
    rt = app_mod.get_runtime()
    clock = {"t": 1000.0}

    def fake_collect(timeout=None):
        return {
            "online": True,
            "cpu": {"usage": 10.0, "temperature": 61.0},
            "gpu": {"temperature": 52.0, "usage": 5.0, "power": {"draw": 41.5}},
            "ram": {"percentage": 40.0, "used": 400, "total": 1000},
            "hardware": {"temps": {"acpitz": [61.0]}},
            "storage": [
                {"label": "/", "used": 1, "total": 1, "percentage": 42},
                {"label": "/srv", "used": 1, "total": 1, "percentage": 87},
            ],
            "network": {"interfaces": []},
        }

    monkeypatch.setattr(rt.collectors["spark01"], "collect", fake_collect)
    monkeypatch.setattr(rt.collectors["spark02"], "collect",
                        lambda timeout=None: {"online": True, "cpu": {}, "gpu": {},
                                 "ram": {}, "hardware": {"temps": {}},
                                 "storage": [], "network": {"interfaces": []}})
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status", lambda *a, **k: {
        "reachable": False, "metrics": {}})
    monkeypatch.setattr("dgx_monitor.collector.ssh.run",
                        lambda *a, **k: type("R", (), {"ok": False, "stdout": "",
                                                       "stderr": "x", "returncode": 1})())
    monkeypatch.setattr(app_mod.time, "time", lambda: clock["t"])

    app_mod._tick()

    assert rt.store.series("spark01", "disk_pct_root")[-1][1] == 42.0
    assert rt.store.series("spark01", "disk_pct_srv")[-1][1] == 87.0
    assert rt.store.series("spark01", "gpu_power")[-1][1] == 41.5
    assert rt.persist.series("spark01", "disk_pct_root")[-1][1] == 42.0
    assert rt.persist.series("spark01", "gpu_power")[-1][1] == 41.5
    # 无磁盘数据的设备不产生指标
    assert rt.store.series("spark02", "disk_pct_root") == []


def test_tick_stores_gen_rate_inst(monkeypatch, flask_app):
    """Token 瞬时生成速率：相邻两轮采样的计数差/时间差，落内存与 SQLite。"""
    rt = app_mod.get_runtime()
    clock = {"t": 1000.0}
    _install_mocks(monkeypatch, clock)

    app_mod._tick()                      # 首轮：无前值，速率为 None
    assert rt.state["vllm"]["gen_rate"] is None

    clock["t"] = 1010.0
    app_mod._tick()                      # 经过 10s 生成 100 tokens → 10 tok/s
    assert rt.state["vllm"]["gen_rate"] == 10.0
    pts = rt.store.series("spark01", "gen_rate")
    assert pts and pts[-1][1] == 10.0
    assert rt.persist.series("spark01", "gen_rate")[-1][1] == 10.0

    # 重置统计后瞬时速率基线保留，下一轮速率不中断
    client = flask_app.test_client()
    client.post("/api/stats/reset", json={})
    clock["t"] = 1020.0
    app_mod._tick()
    assert rt.state["vllm"]["gen_rate"] == 10.0
