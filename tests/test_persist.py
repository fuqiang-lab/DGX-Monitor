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


# ─── append_many：批量写入（性能关键路径）────────────────────────────────

def test_append_many_writes_all_rows(tmp_path):
    """一批多设备多指标必须全部落库，且返回实际写入行数。"""
    s = SQLiteStore(tmp_path / "m.db")
    rows = [(f"dev{d}", f"m{i}", float(i))
            for d in range(3) for i in range(10)]
    n = s.append_many(rows)
    assert n == 30
    assert s.count() == 30
    assert len(s.series("dev0", "m3")) == 1
    assert s.series("dev0", "m3")[0][1] == 3.0


def test_append_many_skips_none(tmp_path):
    """value 为 None 的项必须被跳过（不能写成 0）。"""
    s = SQLiteStore(tmp_path / "m.db")
    n = s.append_many([("a", "x", 1.0), ("a", "y", None), ("a", "z", 3.0)])
    assert n == 2
    assert s.count() == 2
    assert s.series("a", "y") == []


def test_append_many_empty_is_noop(tmp_path):
    s = SQLiteStore(tmp_path / "m.db")
    assert s.append_many([]) == 0
    assert s.append_many([("a", "x", None)]) == 0
    assert s.count() == 0


def test_append_many_shares_one_timestamp(tmp_path):
    """同一批共用同一时间戳：一轮采集 = 一个采样点，各指标必须对齐。"""
    s = SQLiteStore(tmp_path / "m.db")
    s.append_many([("a", "x", 1.0), ("a", "y", 2.0), ("b", "z", 3.0)])
    tss = {s.series("a", "x")[0][0], s.series("a", "y")[0][0],
           s.series("b", "z")[0][0]}
    assert len(tss) == 1, "同一批的时间戳应完全一致"


def test_append_many_is_durable_immediately(tmp_path):
    """批量写入同样要立刻持久化（重新打开文件仍在），不能攒着不提交。"""
    db = tmp_path / "m.db"
    s = SQLiteStore(db)
    s.append_many([("a", "cpu_temp", 60.0), ("a", "cpu_pct", 12.0)])
    s2 = SQLiteStore(db)
    assert len(s2.series("a", "cpu_temp")) == 1
    assert len(s2.series("a", "cpu_pct")) == 1


def test_append_many_triggers_retention_cleanup(tmp_path, monkeypatch):
    """批量写入也要触发保留期清理（否则老数据堆积）。"""
    db = tmp_path / "m.db"
    s = SQLiteStore(db, retention_days=2, cleanup_every_sec=0)

    class FakeClock:
        cur = 1_700_000_000
    monkeypatch.setattr("dgx_monitor.store.time.time", lambda: FakeClock.cur)

    FakeClock.cur = 1_700_000_000 - 3 * 86400
    s.append_many([("a", "old_metric", 1.0)])
    FakeClock.cur = 1_700_000_000
    s.append_many([("a", "new_metric", 2.0)])
    assert s.series("a", "old_metric") == []
    assert len(s.series("a", "new_metric")) == 1


def test_append_many_batches_writes_far_faster(tmp_path):
    """回归护栏：批量写入必须显著快于逐条 append。

    逐条 commit 实测 1.84ms/行 vs 批量 0.02ms/行。这里用宽松阈值（不比较
    绝对耗时，只要求"更快"）捕捉「退化回逐条 commit」这类根本性回归，
    避免在慢机器上误报。
    """
    import time as _t
    rows = [(f"d{i % 3}", f"m{i}", float(i)) for i in range(120)]

    one = SQLiteStore(tmp_path / "one.db")
    t0 = _t.perf_counter()
    for d, m, v in rows:
        one.append(d, m, v)
    per_row = _t.perf_counter() - t0

    many = SQLiteStore(tmp_path / "many.db")
    t0 = _t.perf_counter()
    many.append_many(rows)
    batched = _t.perf_counter() - t0

    assert one.count() == many.count() == 120
    assert batched < per_row, (
        "批量写入未快于逐条 append（batch=%.4fs, per-row=%.4fs）" % (batched, per_row))


# ─── 保留期清理：分块删除 + 不能误删同刻的其他设备 ──────────────────────

def test_cleanup_deletes_across_multiple_chunks(tmp_path, monkeypatch):
    """积压超过单块上限时必须分多块删完，不能只删一块就停。

    线上曾因「一条 DELETE 删几千万行、中断即全回滚」导致过期行堆积 29 天
    （2.5GB）。分块后每块独立提交，中断只回滚一块。
    """
    from dgx_monitor import store as store_mod
    # 缩小参数以便用小数据量覆盖多块路径
    monkeypatch.setattr(store_mod, "_CLEANUP_CHUNK", 10)
    monkeypatch.setattr(store_mod, "_CLEANUP_MAX_ROWS", 1000)

    db = tmp_path / "m.db"
    s = SQLiteStore(db, retention_days=1, cleanup_every_sec=0)

    class FakeClock:
        cur = 1_700_000_000
    monkeypatch.setattr("dgx_monitor.store.time.time", lambda: FakeClock.cur)

    # 100 行过期数据（10 行/块 => 至少 10 块）
    FakeClock.cur = 1_700_000_000 - 5 * 86400
    s.append_many([("a", f"old{i}", 1.0) for i in range(100)])
    assert s.count() == 100

    # 触发清理
    FakeClock.cur = 1_700_000_000
    s.append_many([("a", "fresh", 2.0)])
    assert s.count() == 1, "过期行应被全部分块删除（剩 %d）" % s.count()
    assert len(s.series("a", "fresh")) == 1


def test_cleanup_does_not_delete_same_timestamp_other_device(tmp_path, monkeypatch):
    """同一批采集的各设备共用同一 ts，清理过期数据时不能误删未过期的行。

    这是按 ts 单列删除会踩的坑：ts 不唯一，`WHERE ts IN (SELECT ts ...)`
    会把共享同一毫秒的其他 (device, metric) 一起删掉。
    """
    from dgx_monitor import store as store_mod
    monkeypatch.setattr(store_mod, "_CLEANUP_CHUNK", 5)
    monkeypatch.setattr(store_mod, "_CLEANUP_MAX_ROWS", 1000)

    db = tmp_path / "m.db"
    s = SQLiteStore(db, retention_days=1, cleanup_every_sec=0)

    class FakeClock:
        cur = 1_700_000_000
    monkeypatch.setattr("dgx_monitor.store.time.time", lambda: FakeClock.cur)

    # 新数据（保留期内）：一批 6 行，共用同一 ts
    FakeClock.cur = 1_700_000_000
    s.append_many([("dev%d" % i, "m%d" % i, float(i)) for i in range(6)])
    # 旧数据（过期）：另一批
    FakeClock.cur = 1_700_000_000 - 5 * 86400
    s.append_many([("dev%d" % i, "old%d" % i, 0.0) for i in range(6)])

    # 触发清理
    FakeClock.cur = 1_700_000_000
    s.append_many([("keep", "keep", 9.0)])

    # 6 行新数据 + 1 行 keep 必须全部保留
    assert s.count() == 7, "误删了同刻（同 ts 不同设备）的未过期数据"
    for i in range(6):
        assert len(s.series("dev%d" % i, "m%d" % i)) == 1, "误删 dev%d" % i


def test_cleanup_respects_max_rows_per_run(tmp_path, monkeypatch):
    """单轮清理必须有上限：清理跑在采集写入路径上，不能把一轮采集拖长。"""
    from dgx_monitor import store as store_mod
    monkeypatch.setattr(store_mod, "_CLEANUP_CHUNK", 10)
    monkeypatch.setattr(store_mod, "_CLEANUP_MAX_ROWS", 25)

    db = tmp_path / "m.db"
    s = SQLiteStore(db, retention_days=1, cleanup_every_sec=0)

    class FakeClock:
        cur = 1_700_000_000
    monkeypatch.setattr("dgx_monitor.store.time.time", lambda: FakeClock.cur)

    FakeClock.cur = 1_700_000_000 - 5 * 86400
    s.append_many([("a", f"old{i}", 1.0) for i in range(200)])

    FakeClock.cur = 1_700_000_000
    s.append_many([("a", "fresh", 2.0)])   # 触发一次清理
    leftover = s.count() - 1
    assert leftover > 0, "本轮应只删一部分，剩余留给下一轮"
    assert leftover >= 200 - 25 - 10, "单轮删除量超过了上限"


def test_cleanup_disabled_when_retention_zero(tmp_path, monkeypatch):
    """retention_days=0 表示永久保留，不能删任何数据。"""
    db = tmp_path / "m.db"
    s = SQLiteStore(db, retention_days=0, cleanup_every_sec=0)

    class FakeClock:
        cur = 1_700_000_000
    monkeypatch.setattr("dgx_monitor.store.time.time", lambda: FakeClock.cur)

    FakeClock.cur = 1_700_000_000 - 999 * 86400
    s.append_many([("a", "ancient", 1.0)])
    FakeClock.cur = 1_700_000_000
    s.append_many([("a", "now", 2.0)])
    assert s.count() == 2, "retention=0 时不应删除任何数据"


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

    # 清空（破坏性操作，必须是 POST）
    # 注：本应用把静态目录挂在根路径（/<path:filename>），GET 一个只注册了
    # POST 的路由会落到静态兜底并返回 404（而不是 405）。两种都表示「没清」。
    before = rt.persist.count()
    assert client.get("/api/persist/clear").status_code in (404, 405)
    assert rt.persist.count() == before, "GET 不得触达清库逻辑"
    # 缺少 JSON 体的 POST 也要被 CSRF 守卫挡掉（415）
    assert client.post("/api/persist/clear",
                       data="x", content_type="text/plain").status_code == 415
    assert rt.persist.count() == before
    c = client.post("/api/persist/clear", json={}).get_json()
    assert c["ok"] is True
    assert rt.persist.count() == 0


def test_history_page_served(flask_app):
    app, _ = flask_app
    r = app.test_client().get("/history")
    assert r.status_code == 200
    assert "历史数据查询" in r.get_data(as_text=True)


def test_series_limit_returns_most_recent_points(flask_app, monkeypatch):
    """limit 截断的必须是**最近**的 N 个点。

    回归：`ORDER BY ts ASC LIMIT n` 在数据量超过 n 时只返回最老的一段，
    长保留期的库上历史页/导出看到的是「很久以前」的数据。
    """
    app, _tmp = flask_app
    rt = app_mod.get_runtime()
    clock = {"t": 1_700_000_000.0}
    monkeypatch.setattr("dgx_monitor.store.time.time", lambda: clock["t"])
    for i in range(10):
        clock["t"] = 1_700_000_000.0 + i
        rt.persist.append("spark01", "cpu_temp", float(i))
    pts = rt.persist.series("spark01", "cpu_temp", limit=3)
    assert [v for _ts, v in pts] == [7.0, 8.0, 9.0]
    # 时间序仍然升序（前端按顺序画线）
    assert [ts for ts, _v in pts] == sorted(ts for ts, _v in pts)
    # limit 足够大时返回全部
    assert len(rt.persist.series("spark01", "cpu_temp", limit=100)) == 10
    assert len(rt.persist.series("spark01", "cpu_temp")) == 10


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
