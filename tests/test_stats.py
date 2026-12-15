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


def test_vllm_metrics_persist_under_resolved_head(monkeypatch, flask_app):
    """head_device 过期时，vLLM 指标必须落在 role=head 的设备上。

    历史实现直接用裸 `vllm.head_device`：面板数据正常（fetch_status 内部有回退），
    但历史库会多出一个不存在的设备 id，形成查不到的「幽灵设备」。
    """
    rt = app_mod.get_runtime()
    rt.cfg["vllm"]["head_device"] = "spark-old"   # 设备改名后没同步
    clock = {"t": 1000.0}
    _install_mocks(monkeypatch, clock)

    app_mod._tick()
    assert rt.store.series("spark01", "vllm_running")
    assert rt.persist.series("spark01", "vllm_running")
    assert rt.store.series("spark-old", "vllm_running") == []
    assert rt.persist.series("spark-old", "vllm_running") == []


def _patch_vllm_pool_timeout(monkeypatch):
    """让 _tick 的 vLLM 状态采集永远超预算（走「沿用上次结果」分支）。

    真实超时要等 max(3, interval) 秒（fixture 里是 60s），测试等不起；
    只替换 vllm 专用线程池（thread_name_prefix="vllm"），让 result()
    立即抛 FuturesTimeout。设备采集池（"collect"）原样透传，不受影响。
    """
    real_pool = app_mod.ThreadPoolExecutor

    class _FakeFuture:
        def result(self, timeout=None):
            raise app_mod.FuturesTimeout()

    class _MaybeFakePool:
        def __init__(self, *a, **k):
            self._real = None if k.get("thread_name_prefix") == "vllm" \
                else real_pool(*a, **k)

        def submit(self, fn, *a, **k):
            if self._real is None:
                return _FakeFuture()
            return self._real.submit(fn, *a, **k)

        def shutdown(self, *a, **k):
            if self._real is not None:
                self._real.shutdown(*a, **k)

    monkeypatch.setattr(app_mod, "ThreadPoolExecutor", _MaybeFakePool)
    return real_pool


def test_token_stats_timeout_reuse_keeps_rate(monkeypatch, flask_app):
    """采集超时沿用上次结果时，不得用冻结计数器差分出 0 tok/s。

    回归（历史 bug）：超时分支浅拷贝上次结果，metrics 是同一份冻结 dict，
    照常差分恒为 0——面板长期显示「0 tok/s」、平均速率随分母增长单调缩水，
    且 reachable 仍为 True、错误提示不展示，用户无从分辨是冻结还是真没流量。
    """
    rt = app_mod.get_runtime()
    clock = {"t": 1000.0}
    _install_mocks(monkeypatch, clock)

    app_mod._tick()                      # 建基线
    clock["t"] = 1010.0
    app_mod._tick()                      # 线性 10 tok/s
    assert rt.state["vllm"]["gen_rate"] == 10.0
    assert rt.state["vllm"]["gen_avg_tps"] == 10.0

    # 下一轮状态采集超预算 → 沿用上次结果（metrics 冻结在 600）
    real_pool = _patch_vllm_pool_timeout(monkeypatch)
    clock["t"] = 1020.0
    app_mod._tick()
    v = rt.state["vllm"]
    assert v["stale"] is True
    assert v["error"] == "状态采集超时（沿用上次结果）"
    # 速率沿用上一轮值：不被冻结计数差分成 0，平均不随 dt 增长缩水
    assert v["gen_rate"] == 10.0
    assert v["gen_avg_tps"] == 10.0
    assert v["gen_total"] == 100.0
    assert v["metrics"]["generation_tokens_total"] == 600.0   # 冻结快照本身
    # 基线不动：恢复后差分窗口覆盖整个超时期间
    assert rt.state["token_stats"]["prev_gen"] == 600.0
    assert rt.state["token_stats"]["prev_ts"] == 1010.0
    # 冻结轮不把假速率写进历史：内存/SQLite 的最后一点仍是 1010 那轮的 10.0
    assert rt.store.series("spark01", "gen_rate")[-1][1] == 10.0
    assert rt.persist.series("spark01", "gen_rate")[-1][1] == 10.0

    # 恢复采集：t=1030 计数 800，差分 (800-600)/(1030-1010) = 10 tok/s
    monkeypatch.setattr(app_mod, "ThreadPoolExecutor", real_pool)
    clock["t"] = 1030.0
    app_mod._tick()
    v = rt.state["vllm"]
    assert not v.get("stale")
    assert v["gen_rate"] == 10.0
    assert abs(v["gen_avg_tps"] - 10.0) < 1e-6
    assert rt.store.series("spark01", "gen_rate")[-1][1] == 10.0


def test_token_stats_unreachable_gap_then_recover_covers_window(
        monkeypatch, flask_app):
    """瞬时不可达（metrics 缺失）不清空差分基线：恢复后速率窗口覆盖断档期。

    回归：旧逻辑无条件写 ts["prev_gen"]=None / prev_ts=now，一轮探测失败
    就把基线清掉，恢复后第一轮速率只能显示 "-"（丢一个样本）。
    """
    rt = app_mod.get_runtime()
    clock = {"t": 1000.0}
    _install_mocks(monkeypatch, clock)

    app_mod._tick()
    clock["t"] = 1010.0
    app_mod._tick()
    assert rt.state["vllm"]["gen_rate"] == 10.0

    # 一轮完全不可达：速率显示 "-"（不是 0），但差分基线保留
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status", lambda *a, **k: {
        "reachable": False, "health": None, "version": None, "model": "",
        "metrics": {}, "source": "", "error": "down", "ts": clock["t"]})
    clock["t"] = 1020.0
    app_mod._tick()
    v = rt.state["vllm"]
    assert v["gen_rate"] is None
    assert not v.get("stale")
    assert rt.state["token_stats"]["prev_gen"] == 600.0
    assert rt.state["token_stats"]["prev_ts"] == 1010.0

    # 恢复：t=1030 计数 800 → 差分覆盖 1010→1030 整个断档期，10 tok/s
    _install_mocks(monkeypatch, clock)
    clock["t"] = 1030.0
    app_mod._tick()
    assert rt.state["vllm"]["gen_rate"] == 10.0


def test_frontend_consumes_stale_and_engine_throughput():
    """前端静态契约：冻结提示必须可见、引擎自报速率可交叉验证。

    - stale：超时沿用轮的速率是冻结值，不提示会被当成实测（假 0/假平线）；
    - gen_throughput：与差分口径的「生成速率」并列展示，用于区分
      「口径不同」与「采集冻结」两种数值不匹配。
    """
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    js = (root / "static" / "app.js").read_text(encoding="utf-8")
    assert "v.stale" in js, "前端没有消费 vllm.stale 标记"
    assert "数据已冻结" in js, "前端没有展示「数据已冻结」提示"
    assert "vllm-genthr" in js and "gen_throughput" in js, \
        "前端没有渲染引擎自报速率（gen_throughput）"
    html = (root / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="vllm-genthr"' in html, "index.html 缺少引擎自报速率参数框"
    charts = (root / "static" / "charts.js").read_text(encoding="utf-8")
    assert '"genthr"' in charts, "charts.js 的 VLLM_METRICS 缺少 genthr"

# ---------- 计数器批量 flush：假 0 与历史值回退 ----------
# 真机口径（SGLang deepseek-v4.1-flash）：num_running_reqs=1、gen_throughput
# 42~76 tok/s 持续解码，但 sglang:generation_tokens_total 每 8~10s 才跳约 400。
# 固定除 collect_interval 的差分因此大部分窗口是 0 —— 8 分钟 93 个样本里 76 个
# 为 0 tok/s。下面这组测试锁死「窗口拉宽 + 历史值回退」两个改动。

def _install_coarse_mocks(monkeypatch, clock, counter):
    """counter: {"gen": 当前生成计数, "prompt": 当前输入计数, "running": 0/1}"""
    monkeypatch.setattr("dgx_monitor.collector.ssh.run",
                        lambda *a, **k: type("R", (), {"ok": False, "stdout": "",
                                                       "stderr": "x", "returncode": 1})())
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status", lambda *a, **k: {
        "reachable": True, "health": 200, "version": "v1", "model": "m",
        "source": "lan", "error": "", "ts": clock["t"],
        "metrics": {"generation_tokens_total": counter["gen"],
                    "prompt_tokens_total": counter["prompt"],
                    "running": float(counter.get("running", 1)),
                    "waiting": 0.0},
    })
    monkeypatch.setattr(app_mod.time, "time", lambda: clock["t"])


def test_instant_rate_widens_window_across_counter_flush(monkeypatch, flask_app):
    """计数器 10s 才 flush 一次时，5s 窗口不得把活跃解码算成 0。

    真实速率 40 tok/s（每 10s 涨 400）。修复前 t=1005/1015 都会显示 0 tok/s，
    用户看到的就是「一直在 0，偶尔蹦一下 40」，像采集坏了。
    """
    rt = app_mod.get_runtime()
    clock = {"t": 1000.0}
    counter = {"gen": 500.0, "prompt": 0.0, "running": 1}
    _install_coarse_mocks(monkeypatch, clock, counter)

    app_mod._tick()                       # 建基线
    assert rt.state["vllm"]["gen_rate"] is None

    clock["t"] = 1005.0                   # 未 flush：增量 0
    app_mod._tick()
    assert rt.state["vllm"]["gen_rate"] == 0.0
    assert rt.state["vllm"]["gen_rate_hold"] is None   # 还没有过非零值

    counter["gen"] = 900.0                # flush：400 tokens / 10s = 40 tok/s
    clock["t"] = 1010.0
    app_mod._tick()
    v = rt.state["vllm"]
    assert v["gen_rate"] == 40.0
    assert v["gen_rate_hold"]["value"] == 40.0
    assert v["gen_rate_hold"]["age_s"] == 0

    clock["t"] = 1015.0                   # 又没 flush：本轮 0，但历史值在
    app_mod._tick()
    v = rt.state["vllm"]
    assert v["gen_rate"] == 0.0
    assert v["gen_rate_hold"] == {"value": 40.0, "age_s": 5}

    # 基线在 1010，flush 发生在 1020：400 / 10s = 40（而不是 400/5=80）
    counter["gen"] = 1300.0
    clock["t"] = 1020.0
    app_mod._tick()
    assert rt.state["vllm"]["gen_rate"] == 40.0


def test_instant_rate_idle_pushes_baseline_so_burst_is_not_diluted(
        monkeypatch, flask_app):
    """空闲期把基线推到当前：否则空闲 90s 后的第一波突发会被摊到整段空档。

    修复前 t=1105 会算出 400/95s ≈ 4.2 tok/s（真实 80 tok/s），也就是「请求一来
    反而显示一个极小的数」。
    """
    rt = app_mod.get_runtime()
    clock = {"t": 1000.0}
    counter = {"gen": 500.0, "prompt": 0.0, "running": 1}
    _install_coarse_mocks(monkeypatch, clock, counter)

    app_mod._tick()
    counter["gen"] = 900.0
    clock["t"] = 1010.0
    app_mod._tick()
    assert rt.state["vllm"]["gen_rate"] == 40.0

    # 引擎空闲：计数不再增长，running=0
    counter["running"] = 0
    for step in (1015.0, 1020.0, 1025.0, 1030.0, 1100.0):
        clock["t"] = step
        app_mod._tick()
    assert rt.state["vllm"]["gen_rate"] == 0.0
    assert rt.state["token_stats"]["prev_gen_ts"] == 1100.0   # 基线时间被推到现在

    # 新请求进来：t=1105 涨 400 → 80 tok/s（400/5s），不被空闲期摊薄
    counter.update({"gen": 1300.0, "running": 1})
    clock["t"] = 1105.0
    app_mod._tick()
    assert rt.state["vllm"]["gen_rate"] == 80.0


def test_instant_rate_window_cap_rebaselines(monkeypatch, flask_app):
    """引擎自报忙但计数器长期冻结时，窗口拉宽要有上限，不能越算越小。"""
    rt = app_mod.get_runtime()
    clock = {"t": 1000.0}
    counter = {"gen": 500.0, "prompt": 0.0, "running": 1}
    _install_coarse_mocks(monkeypatch, clock, counter)
    app_mod._tick()

    # interval=60（fixture 配置），上限 max(60*6, 60) = 360s：超过就重建基线
    clock["t"] = 1000.0 + 400.0
    app_mod._tick()
    assert rt.state["vllm"]["gen_rate"] == 0.0
    assert rt.state["token_stats"]["prev_gen_ts"] == 1400.0

    counter["gen"] = 900.0                # 冻结很久后才 flush：只按 5s 摊
    clock["t"] = 1405.0
    app_mod._tick()
    assert rt.state["vllm"]["gen_rate"] == 80.0


def test_prefill_rate_has_hold_and_survives_stats_reset(monkeypatch, flask_app):
    """prefill 速率同样要回退历史值；重置统计不得清掉差分基线与历史值。"""
    rt = app_mod.get_runtime()
    clock = {"t": 1000.0}
    counter = {"gen": 500.0, "prompt": 0.0, "running": 1}
    _install_coarse_mocks(monkeypatch, clock, counter)

    app_mod._tick()
    counter["prompt"] = 5000.0            # 5000 tokens / 10s = 500 tok/s
    clock["t"] = 1010.0
    app_mod._tick()
    assert rt.state["vllm"]["prefill_rate"] == 500.0
    assert rt.state["vllm"]["prefill_rate_hold"]["value"] == 500.0

    client = flask_app.test_client()
    assert client.post("/api/stats/reset", json={}).status_code == 200
    ts = rt.state["token_stats"]
    assert ts["last_prompt"] == 500.0              # 历史值保留
    assert ts["prev_prompt_ts"] == 1010.0          # 差分基线保留

    clock["t"] = 1015.0                   # 重置后下一轮速率不中断
    counter["prompt"] = 5200.0            # 200 / 5s = 40
    app_mod._tick()
    assert rt.state["vllm"]["prefill_rate"] == 40.0


def test_frontend_renders_hold_rate():
    """前端契约：0 值必须回退到「≈历史值」，且看得出是历史值（is-hold）。"""
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    js = (root / "static" / "app.js").read_text(encoding="utf-8")
    assert "function renderRate(" in js, "缺少速率格渲染函数"
    assert "gen_rate_hold" in js and "prefill_rate_hold" in js, \
        "前端没有消费历史速率字段"
    assert "is-hold" in js, "历史值没有可区分的样式类"
    css = (root / "static" / "style.css").read_text(encoding="utf-8")
    assert ".metric span.is-hold" in css, "style.css 缺少 .is-hold 样式"
    html = (root / "static" / "index.html").read_text(encoding="utf-8")
    assert 'data-vmetric="genrate" data-tip-sglang' in html, \
        "生成速率缺少 SGLang 口径说明（计数器批量 flush）"

# ---------- 标题行的「当前加载模型」----------
# 需求：在推理服务卡片标题「SGLang 服务 ● 运行中 SGLang」右侧显示当前加载的模型。
# 模型名只由后端给（vllm.model，fetch_status 用 /v1/models 首个 id 覆盖配置旧值），
# 前端不自查；服务不可达时该值只是配置记录，必须标「未运行」以免被当成实测。
def test_index_has_svc_model_next_to_badge():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    html = (root / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="svc-model"' in html, "index.html 缺少当前加载模型展示格"
    # 必须紧跟运行状态 chip（● 运行中）与引擎 tag 之后，且在同一 panel-title 内
    title = html[html.index('id="svc-engine-title"'):html.index('id="vllm-metrics-note"')]
    assert 'id="vllm-badge"' in title and 'id="svc-model"' in title
    assert title.index('id="vllm-badge"') < title.index('id="svc-model"'), \
        "模型展示格必须在运行状态右侧"


def test_app_js_renders_svc_model_from_backend_field():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    js = (root / "static" / "app.js").read_text(encoding="utf-8")
    assert "function renderSvcModel(" in js, "缺少模型展示格渲染函数"
    body = js[js.index("function renderSvcModel("):]
    body = body[:body.index("\nfunction ")]
    assert 'v.model' in body or "(v && v.model)" in body, \
        "模型名必须取自后端的 vllm.model，前端不得自行推断"
    assert "未运行" in body, "服务不可达时必须标明配置里的模型并非正在运行"
    assert 'renderSvcModel(v)' in js, "renderVllm 没有调用模型渲染函数"
    css = (root / "static" / "style.css").read_text(encoding="utf-8")
    assert ".svc-model" in css, "style.css 缺少长模型名的截断样式"


def test_svc_model_click_copies_id():
    """标题行的模型名点击即复制：LAN 上跑的是 http://，navigator.clipboard 不可用，
    必须有 execCommand 兜底；复制失败要弹窗把模型名摆出来而不是静默无反应。"""
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    js = (root / "static" / "app.js").read_text(encoding="utf-8")
    assert "function copyText(" in js, "缺少剪贴板封装"
    assert "execCommand" in js, "http 场景下剪贴板不可用，缺少兜底复制"
    assert "navigator.clipboard" in js, "未优先使用 navigator.clipboard"
    assert "function bindSvcModelCopy(" in js, "模型格没有绑定点击复制"
    assert "bindSvcModelCopy();" in js, "init() 没有调用点击复制绑定"
    body = js[js.index("function bindSvcModelCopy("):]
    body = body[:body.index("\nfunction ")]
    assert "svcModelId" in body and "flashCopied" in body, \
        "点击后应复制后端给的模型 id 并给反馈"
    css = (root / "static" / "style.css").read_text(encoding="utf-8")
    assert ".svc-model.is-copyable" in css, "style.css 缺少可复制态样式"
    assert ".svc-model.is-copied" in css, "style.css 缺少复制成功反馈样式"


def test_header_model_info_removed():
    """页头右上角的「模型 xxx · 后端 http://…」已删除：模型名只在推理服务卡标题行
    （#svc-model）显示。旧那块在服务未运行时会长期停在「模型 未运行 ·」，尾巴还
    挂个空分隔符，属于重复且会误导的展示。"""
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    html = (root / "static" / "index.html").read_text(encoding="utf-8")
    js = (root / "static" / "app.js").read_text(encoding="utf-8")
    assert 'id="model-info"' not in html, "index.html 里又出现了页头模型展示格"
    assert "updateModelInfo" not in js, "app.js 里还留着已无人调用的 updateModelInfo"
    assert "model-info" not in js, "app.js 仍在往已删除的 model-info 写内容（会 NPE）"
    assert "activeVllmModel" not in js, "activeVllmModel 已无消费方，不应保留死变量"
    # 模型名仍要有一个显示位：卡片标题行
    assert 'id="svc-model"' in html, "删除页头显示后，卡片标题行的模型展示格不能一起丢"
