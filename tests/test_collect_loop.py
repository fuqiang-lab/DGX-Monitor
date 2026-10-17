"""采集循环的韧性测试：超时保护、故障隔离、批量写入（离线，无真实 SSH）。

这些用例锁死的是「单台设备/单个子系统卡住不能拖垮整轮采集」这一前提：
改造前 _tick 用的是 `with ThreadPoolExecutor(...)`（退出时 shutdown(wait=True))
且 fut.result() 没有超时，任何一台设备 SSH 挂起都会让整轮等到 command_timeout
（默认 90s）——现象就是「所有设备一起卡住、面板长时间不刷新」。
"""
from __future__ import annotations

import threading
import time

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
      "collect_interval": 2,
      "history_points": 100,
      "storage": {"db_path": "%s", "retention_days": 0},
      "devices": [
        { "id": "spark01", "alias": "DGX-Spark01", "name": "s1", "role": "head",   "mgmt_ip": "192.168.0.86" },
        { "id": "spark02", "alias": "DGX-Spark02", "name": "s2", "role": "worker", "mgmt_ip": "192.168.0.84" }
      ],
      "vllm": {
        "api_base": "http://192.168.0.86:8888",
        "api_key": "k", "model": "m", "head_device": "spark01",
        "service": "dspark-vllm.service", "container_name": "c"
      }
    }
    """ % str(ret).replace("\\", "\\\\"), encoding="utf-8")
    app = app_mod.create_app(str(cfg), start_loop=False)
    app.config["TESTING"] = True
    yield app
    app_mod.set_runtime(None)


def _ok_status(_cfg=None, *a, **k):
    return {"reachable": True, "health": 200, "version": "v", "model": "m",
            "metrics": {"generation_tokens_total": 1.0, "running": 1.0},
            "source": "lan", "error": "", "ts": time.time()}


def test_slow_device_does_not_block_others(flask_app, monkeypatch):
    """一台设备卡住时，其余设备仍必须完成采集（故障隔离）。"""
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status", _ok_status)
    rt = app_mod.get_runtime()

    order: list[str] = []

    def fake_collect(collector):
        did = collector.device_id
        if did == "spark01":
            time.sleep(30)          # 模拟卡死的设备
            order.append(did)
            return {"online": True}
        order.append(did)
        return {"online": True, "cpu": {"usage": 1.0}}

    monkeypatch.setattr(app_mod, "_collect_device", fake_collect)

    start = time.time()
    app_mod._tick()
    elapsed = time.time() - start

    # interval=2 => budget = max(10, 2*2) = 10s；绝不能等到 30s（卡住的时长）
    assert elapsed < 20, "整轮被卡住的设备拖住了（耗时 %.1fs）" % elapsed
    assert "spark02" in order, "正常设备应已完成采集"
    state = rt.state["devices"]
    # 卡住的设备本轮标为离线并带明确原因，而不是让整轮无结果
    assert state["spark01"]["online"] is False
    assert "超时" in (state["spark01"].get("error") or "")
    # 未卡住的设备必须成功
    assert state["spark02"]["online"] is True


def test_device_exception_is_isolated(flask_app, monkeypatch):
    """单台采集抛异常不能影响其他设备。"""
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status", _ok_status)
    rt = app_mod.get_runtime()

    def fake_collect(collector):
        if collector.device_id == "spark01":
            raise RuntimeError("boom")
        return {"online": True, "cpu": {"usage": 2.0}}

    monkeypatch.setattr(app_mod, "_collect_device", fake_collect)
    app_mod._tick()
    state = rt.state["devices"]
    assert state["spark01"]["online"] is False
    assert "boom" in (state["spark01"].get("error") or "")
    assert state["spark02"]["online"] is True


def test_vllm_timeout_keeps_previous_status(flask_app, monkeypatch):
    """推理服务状态采集超时时应沿用上一轮结论，不能把面板刷成离线。"""
    rt = app_mod.get_runtime()
    monkeypatch.setattr(app_mod, "_collect_device",
                        lambda c: {"online": True, "cpu": {"usage": 1.0}})

    # 首轮：正常
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status", _ok_status)
    app_mod._tick()
    assert rt.state["vllm"]["reachable"] is True

    # 次轮：fetch_status 卡住（远超 interval=2 的预算）
    def hang(*a, **k):
        time.sleep(30)
        return _ok_status()

    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status", hang)
    start = time.time()
    app_mod._tick()
    elapsed = time.time() - start
    # vLLM 的预算同样有下限 3s；绝不能等到 30s
    assert elapsed < 20, "vLLM 采集超时未生效（耗时 %.1fs）" % elapsed
    # 沿用上次结果：仍然可达，且带超时提示
    assert rt.state["vllm"]["reachable"] is True
    assert "超时" in (rt.state["vllm"].get("error") or "")


def test_vllm_timeout_without_previous_marks_unreachable(flask_app, monkeypatch):
    """首轮就超时时，没有可沿用的结论，应显式标为不可达而非留空。"""
    rt = app_mod.get_runtime()
    monkeypatch.setattr(app_mod, "_collect_device",
                        lambda c: {"online": True, "cpu": {"usage": 1.0}})
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status",
                        lambda *a, **k: (time.sleep(30), _ok_status())[1])
    app_mod._tick()
    assert rt.state["vllm"]["reachable"] is False
    assert rt.state["vllm"].get("error")


def test_tick_writes_metrics_to_both_stores(flask_app, monkeypatch):
    """一轮采集后，内存环缓冲与 SQLite 都必须拿到数据（批量写入路径）。"""
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status", _ok_status)
    rt = app_mod.get_runtime()
    monkeypatch.setattr(app_mod, "_collect_device", lambda c: {
        "online": True,
        "cpu": {"usage": 42.0, "temperature": 50.0, "draw": 5.0, "tdp": 65},
        "gpu": {"usage": 30.0, "temperature": 45.0,
                "power": {"draw": 20.0, "limit": 60.0},
                "vram": {"used": 1, "total": 2, "percentage": 50.0},
                "processes": []},
        "ram": {"used": 1, "total": 2, "percentage": 25.0},
        "unifiedMemory": {"total": 128, "gpuUsed": 1, "cpuUsed": 1, "used": 2,
                          "available": 126, "percentage": 2.0, "oomRisk": "low",
                          "bandwidth": {"current": 0.0, "peak": 400.0}},
        "storage": [{"label": "/", "percentage": 42.0, "used": 1, "total": 2}],
        "network": {"interfaces": [], "primaryInterface": None,
                    "linkSpeedMbps": None, "wolMac": ""},
        "sys": {"hostname": "h", "uptime": "u", "load": "0", "cores": 20},
        "hardware": {"temps": {}, "fan": None},
        "services": {"vllm_active": None, "sudo_ok": True, "containers": []},
        "procs": [],
    })

    app_mod._tick()

    # 内存 store
    assert rt.store.series("spark01", "cpu_pct"), "内存环缓冲未写入"
    # SQLite（批量路径）与内存口径必须一致
    assert rt.persist.series("spark01", "cpu_pct"), "SQLite 未写入"
    assert rt.persist.series("spark01", "cpu_temp")[-1][1] == 50.0
    assert rt.persist.series("spark01", "mem_pct")[-1][1] == 25.0
    # 动态磁盘指标（disk_pct_root）
    assert rt.persist.series("spark01", "disk_pct_root")[-1][1] == 42.0