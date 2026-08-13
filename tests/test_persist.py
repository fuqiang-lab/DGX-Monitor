"""持久化历史（SQLite）存储与查询/导出 API 测试。"""
import io

import pytest

import app as app_mod
from dgx_monitor.store import SQLiteStore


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
        "model": "m",
        "service": "dspark-vllm.service",
        "head_device": "spark01",
        "container_name": "c"
      }
    }
    """ % str(ret).replace("\\", "\\\\"), encoding="utf-8")
    app = app_mod.create_app(str(cfg), start_loop=False)
    app.config["TESTING"] = True
    yield app, tmp_path
    app_mod.set_runtime(None)


def test_sqlite_store_basic(tmp_path, monkeypatch):
    db = tmp_path / "m.db"
    s = SQLiteStore(db)
    # 用可控时钟区分同设备同指标的连续采样（毫秒级时间戳）
    class FakeClock:
        cur = 1_700_000_000.0
    monkeypatch.setattr("dgx_monitor.store.time.time", lambda: FakeClock.cur)
    s.append("spark01", "cpu_pct", 12.5)
    FakeClock.cur += 5.0
    s.append("spark01", "cpu_pct", 13.0)
    FakeClock.cur += 5.0
    s.append("spark01", "cpu_temp", 60.0)
    FakeClock.cur += 5.0
    s.append("spark02", "cpu_pct", 5.0)
    assert db.exists()
    pts = s.series("spark01", "cpu_pct")
    assert len(pts) == 2
    assert [p[1] for p in pts] == [12.5, 13.0]
    assert set(s.device_list()) == {"spark01", "spark02"}
    assert set(s.metric_list()) == {"cpu_pct", "cpu_temp"}
    assert s.count() == 4
    # 一旦写入即持久化：重新打开文件仍在
    s2 = SQLiteStore(db)
    assert len(s2.series("spark01", "cpu_pct")) == 2


def test_sqlite_store_time_range_and_retention(tmp_path, monkeypatch):
    db = tmp_path / "m.db"
    # cleanup_every_sec=0：每次 append 都触发清理，便于测试
    s = SQLiteStore(db, retention_days=2, cleanup_every_sec=0)
    now = 1_700_000_000

    class FakeClock:
        cur = now
    monkeypatch.setattr("dgx_monitor.store.time.time", lambda: FakeClock.cur)
    # 3 天前的旧数据，2 天内的新数据
    FakeClock.cur = now - 3 * 86400
    s.append("a", "cpu_temp", 2.0)   # 旧数据
    FakeClock.cur = now
    s.append("a", "cpu_pct", 1.0)    # 新数据，触发清理
    s.append("a", "mem_pct", 3.0)
    # 保留 2 天：cpu_temp（3 天前）应被清掉；新数据保留
    assert s.series("a", "cpu_temp") == []
    assert len(s.series("a", "cpu_pct")) == 1
    assert len(s.series("a", "mem_pct")) == 1
    # 时间范围查询（秒级参数，返回秒级时间戳）
    pts = s2 = SQLiteStore(db)
    pts = s2.series("a", "cpu_pct", start_ts=now - 100, end_ts=now + 100)
    assert len(pts) == 1
    assert abs(pts[0][0] - now) < 1


def test_append_ignores_none(tmp_path):
    s = SQLiteStore(tmp_path / "m.db")
    s.append("a", "cpu_pct", None)
    assert s.count() == 0


def test_persist_api_roundtrip(flask_app, monkeypatch):
    app, tmp = flask_app
    rt = app_mod.get_runtime()
    class FakeClock:
        cur = 1_700_000_000.0
    monkeypatch.setattr("dgx_monitor.store.time.time", lambda: FakeClock.cur)
    rt.persist.append("spark01", "cpu_temp", 60.5)
    FakeClock.cur += 5.0
    rt.persist.append("spark01", "cpu_temp", 61.0)
    FakeClock.cur += 5.0
    rt.persist.append("spark02", "cpu_pct", 8.0)

    client = app.test_client()
    meta = client.get("/api/persist/meta").get_json()
    assert meta["count"] == 3
    assert "spark01" in meta["devices"] and "spark02" in meta["devices"]
    assert "cpu_temp" in meta["metrics"] and "cpu_pct" in meta["metrics"]

    q = client.get("/api/persist/query?device_id=spark01&metric=cpu_temp").get_json()
    assert len(q["points"]) == 2

    # 不支持指标被拒绝
    bad = client.get("/api/persist/query?device_id=spark01&metric=__x__")
    assert bad.status_code == 400

    # CSV 导出
    csv_resp = client.get(
        "/api/persist/export.csv?device_id=spark01&metric=cpu_temp&metric=cpu_pct")
    assert csv_resp.status_code == 200
    text = csv_resp.get_data(as_text=True)
    assert text.splitlines()[0] == "ts,datetime,device_id,metric,value"
    assert "spark01,cpu_temp" in text

    # 清空
    c = client.get("/api/persist/clear").get_json()
    assert c["ok"] is True
    assert rt.persist.count() == 0


def test_history_page_served(flask_app):
    app, _ = flask_app
    r = app.test_client().get("/history")
    assert r.status_code == 200
    assert "历史数据查询" in r.get_data(as_text=True)


def test_config_includes_storage(flask_app):
    app, tmp = flask_app
    c = app.test_client().get("/api/config").get_json()
    assert c["storage"]["retention_days"] == 0
    # PUT 新配置时 storage.retention_days 应被保存并热应用
    cfg = c
    cfg["storage"] = {"db_path": "data/metrics.db", "retention_days": 30}
    r = app.test_client().put("/api/config", json=cfg)
    assert r.status_code == 200
    rt = app_mod.get_runtime()
    assert rt.persist.retention_days == 30
    app_mod.set_runtime(None)  # 复位，避免影响后续


def test_api_history_backfills_from_sqlite(flask_app, monkeypatch):
    """重启场景：内存 store 为空，但 SQLite 有上一进程写入的历史，
    /api/history 应回填这些点，使实时曲线不断档。"""
    app, tmp = flask_app
    rt = app_mod.get_runtime()

    class FakeClock:
        cur = 1_700_000_000.0
    monkeypatch.setattr("dgx_monitor.store.time.time", lambda: FakeClock.cur)
    monkeypatch.setattr(app_mod.time, "time", lambda: FakeClock.cur)

    # 写入"上一进程"的历史（只落盘，内存为空，模拟刚重启）
    for i in range(3):
        rt.persist.append("spark01", "cpu_temp", 40.0 + i)
        FakeClock.cur += 5.0
    assert rt.store.series("spark01", "cpu_temp") == []  # 内存确实为空

    # window 覆盖这些旧点
    r = app.test_client().get(
        "/api/history/spark01/cpu_temp?window=100000")
    assert r.status_code == 200
    pts = r.get_json()["points"]
    assert len(pts) == 3
    # 时间升序、值正确
    assert [p[1] for p in pts] == [40.0, 41.0, 42.0]
    assert pts[0][0] < pts[1][0] < pts[2][0]

    # 内存最新点也能并入（若内存有数据则补为最新）
    FakeClock.cur += 5.0
    rt.store.append("spark01", "cpu_temp", 43.0)
    r2 = app.test_client().get("/api/history/spark01/cpu_temp?window=100000")
    pts2 = r2.get_json()["points"]
    assert pts2[-1][1] == 43.0


def test_api_history_fallback_without_sqlite(flask_app):
    """SQLite 无数据时回退到内存（兼容空库/未落盘环境）。"""
    app, tmp = flask_app
    rt = app_mod.get_runtime()
    rt.store.append("spark01", "gpu_util", 77.0)
    r = app.test_client().get("/api/history/spark01/gpu_util?window=100000")
    pts = r.get_json()["points"]
    assert any(p[1] == 77.0 for p in pts)


def test_persist_query_allows_disk_prefix(flask_app):
    """动态指标前缀 disk_pct_* 通过历史查询白名单并可导出。"""
    app, tmp = flask_app
    rt = app_mod.get_runtime()
    rt.persist.append("spark01", "disk_pct_root", 42.0)
    rt.persist.append("spark01", "disk_pct_srv", 87.0)
    client = app.test_client()
    q = client.get("/api/persist/query?device_id=spark01&metric=disk_pct_root")
    assert q.status_code == 200
    assert q.get_json()["points"][-1][1] == 42.0
    csv_resp = client.get("/api/persist/export.csv?device_id=spark01&metric=disk_pct_srv")
    assert csv_resp.status_code == 200
    assert "disk_pct_srv" in csv_resp.get_data(as_text=True)
    # 未知指标仍被拒绝
    bad = client.get("/api/persist/query?device_id=spark01&metric=__x__")
    assert bad.status_code == 400
