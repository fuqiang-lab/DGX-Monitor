"""/api/history/batch 批量历史接口测试（离线）。

前端每个 sparkline 原本各打一次 /api/history/<dev>/<metric>，详情区展开时
每轮 20 个 sparkline = 20 个 HTTP 请求。批量接口把这一轮压成 1 个请求。
这些用例锁死接口契约：键名、笛卡尔积语义、窗口过滤、无效指标拒绝、上限保护。
"""
from __future__ import annotations

import pytest

import app as app_mod

CFG = """
{
  "listen": {"host": "127.0.0.1", "port": 5099},
  "ssh": {"connect_timeout": 3, "batch_mode": true, "command_timeout": 10},
  "collect_interval": 60,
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
"""


@pytest.fixture
def flask_app(tmp_path):
    cfg = tmp_path / "config.json"
    ret = tmp_path / "data" / "metrics.db"
    cfg.write_text(CFG % str(ret).replace("\\", "\\\\"), encoding="utf-8")
    app = app_mod.create_app(str(cfg), start_loop=False)
    app.config["TESTING"] = True
    yield app
    app_mod.set_runtime(None)


def _seed():
    """写入两组设备×指标数据（同一批共用同一时间戳，模拟一轮采集）。"""
    rt = app_mod.get_runtime()
    rt.persist.append_many([
        ("spark01", "cpu_pct", 11.0), ("spark01", "gpu_util", 22.0),
        ("spark02", "cpu_pct", 33.0), ("spark02", "gpu_util", 44.0),
    ])
    return rt


def test_batch_returns_cartesian_product(flask_app):
    """多设备×多指标 => 全部组合都在返回里，键为 "<dev>/<metric>"。"""
    _seed()
    r = flask_app.test_client().get(
        "/api/history/batch?device_id=spark01,spark02&metric=cpu_pct,gpu_util")
    assert r.status_code == 200
    series = r.get_json()["series"]
    assert set(series.keys()) == {
        "spark01/cpu_pct", "spark01/gpu_util",
        "spark02/cpu_pct", "spark02/gpu_util"}
    assert series["spark01/cpu_pct"][-1][1] == 11.0
    assert series["spark01/gpu_util"][-1][1] == 22.0
    assert series["spark02/cpu_pct"][-1][1] == 33.0
    assert series["spark02/gpu_util"][-1][1] == 44.0


def test_batch_matches_single_endpoint(flask_app):
    """批量结果必须与逐个 /api/history 的结果一致（前端可安全切换）。"""
    _seed()
    client = flask_app.test_client()
    single = client.get("/api/history/spark01/cpu_pct?window=86400").get_json()
    batch = client.get(
        "/api/history/batch?device_id=spark01&metric=cpu_pct&window=86400"
    ).get_json()
    assert batch["series"]["spark01/cpu_pct"] == single["points"]


def test_batch_missing_series_returns_empty_list(flask_app):
    """无数据的组合返回空数组，而不是缺键或 null（前端靠它画平线）。"""
    _seed()
    r = flask_app.test_client().get(
        "/api/history/batch?device_id=nosuch&metric=cpu_pct")
    series = r.get_json()["series"]
    assert series["nosuch/cpu_pct"] == []


def test_batch_window_filters_old_points(flask_app, monkeypatch):
    """window 必须生效：窗口外的点不能返回。"""
    rt = app_mod.get_runtime()

    class FakeClock:
        cur = 1_700_000_000.0
    monkeypatch.setattr("dgx_monitor.store.time.time", lambda: FakeClock.cur)

    FakeClock.cur = 1_700_000_000.0 - 10_000   # 很久以前
    rt.persist.append("spark01", "cpu_pct", 1.0)
    FakeClock.cur = 1_700_000_000.0            # 现在
    rt.persist.append("spark01", "cpu_pct", 2.0)

    monkeypatch.setattr(app_mod.time, "time", lambda: 1_700_000_000.0)
    r = flask_app.test_client().get(
        "/api/history/batch?device_id=spark01&metric=cpu_pct&window=100")
    pts = r.get_json()["series"]["spark01/cpu_pct"]
    assert len(pts) == 1
    assert pts[0][1] == 2.0


def test_batch_rejects_unknown_metric(flask_app):
    """未知指标必须 400（与 /api/persist/query 的白名单一致，防注入）。"""
    r = flask_app.test_client().get(
        "/api/history/batch?device_id=spark01&metric=__evil__")
    assert r.status_code == 400
    assert "不受支持" in r.get_json()["error"]


def test_batch_rejects_empty_params(flask_app):
    r = flask_app.test_client().get("/api/history/batch?device_id=&metric=")
    assert r.status_code == 400


def test_batch_rejects_too_many_combinations(flask_app):
    """组合数上限保护：防止一次请求把巨量组合全查出来阻塞采集。"""
    devs = ",".join("d%d" % i for i in range(20))
    mets = ",".join(["cpu_pct"] * 20)
    r = flask_app.test_client().get(
        "/api/history/batch?device_id=%s&metric=%s" % (devs, mets))
    assert r.status_code == 400
    assert "组合数过多" in r.get_json()["error"]


def test_batch_merges_memory_and_sqlite(flask_app):
    """内存环缓冲的最新点必须并入结果（与单条接口同样的合并语义）。"""
    rt = _seed()
    # 只写内存（模拟刚 append 进环缓冲、还未落盘的时刻）
    rt.store.append("spark01", "cpu_pct", 99.0)
    r = flask_app.test_client().get(
        "/api/history/batch?device_id=spark01&metric=cpu_pct&window=86400")
    pts = r.get_json()["series"]["spark01/cpu_pct"]
    assert any(p[1] == 99.0 for p in pts), "内存点未合并进批量结果"
    assert any(p[1] == 11.0 for p in pts), "SQLite 点丢失"


def test_frontend_uses_batch_endpoint():
    """前端必须真的调用批量接口（否则这次优化是空转）。"""
    import re
    from pathlib import Path
    src = Path("static/app.js").read_text(encoding="utf-8")
    assert "/api/history/batch" in src, "前端未调用批量历史接口"
    # 兜底路径仍应保留单条接口
    assert "/api/history/" in src
    # poll 必须在标签页隐藏时空转
    assert "document.hidden" in src, "poll 未做可见性保护"
    # 回到前台要立即补刷
    assert "visibilitychange" in src