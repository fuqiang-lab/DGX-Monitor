"""PUT /api/config 的「提交什么改什么」契约与写盘安全性（全离线）。

回归背景（都是实测踩过的坑）：
- 设置页只提交它渲染过的字段，而旧实现把请求体当成**整份配置**覆盖写盘，
  于是 fanboard 整段 / vllm.engine / image / start_timeout / devices[].kind /
  storage.db_path 会在用户点一次「保存」后**静默消失**。
- 写盘直接 open(..., "w") 截断，中途失败会留下半截 JSON。
- 用 DGX_MONITOR_CONFIG 启动时保存却写回项目根 config.json。
- 热应用换新 Runtime 会丢任务历史、泄漏 SQLite 连接。
"""
import json
import time

import pytest

import app as app_mod


def _make_cfg(tmp_path, **over):
    db = tmp_path / "data" / "my-metrics.db"
    cfg = {
        "listen": {"host": "127.0.0.1", "port": 5099},
        "auth": {"token": "secret-token"},
        "ssh": {"connect_timeout": 8, "command_timeout": 90, "batch_mode": True},
        "collect_interval": 5,
        "history_points": 600,
        "storage": {"db_path": str(db), "retention_days": 7},
        "dashboard": {"charts": ["cpu"], "vllm_metrics": ["running"]},
        "devices": [
            {"id": "spark01", "name": "fq-spark-01", "role": "head",
             "host": "192.168.0.86", "port": 22, "user": "fuqiang",
             "password": "pw1", "alias": "fq-dgx-01.local", "mgmt_ip": "192.168.0.86",
             "kind": "spark", "key_file": "/home/fuqiang/.ssh/id_ed25519"},
            {"id": "spark02", "name": "fq-spark-02", "role": "worker",
             "host": "192.168.0.84", "port": 22, "user": "fuqiang",
             "password": "pw2", "alias": "fq-dgx-02.local", "mgmt_ip": "192.168.0.84"},
        ],
        "fanboard": {
            "enabled": True,
            "base_url": "http://fanboard-cdb4.local",
            "fan_id": "fan1",
            "timeout": 8,
            "poll_interval_s": 3,
            "device_map": {"spark01": "A", "spark02": "B"},
            "thermal_defaults": {"weights": {"core": 60, "ds1": 40}},
        },
        "vllm": {
            "api_base": "http://192.168.0.86:8888",
            "api_key": "fq-dgx",
            "head_device": "spark01",
            "unit_pattern": "dspark-*,dsv41*",
            "engine": "sglang",
            "image": "lmsysorg/sglang:dev-dsv41",
            "start_timeout": 900,
            "model": "deepseek-v4-flash-0731",
            "service": "dsv41.service",
            "container_name": "sglang-dsv41",
        },
    }
    cfg.update(over)
    return cfg


@pytest.fixture
def app_and_path(tmp_path):
    cfg = _make_cfg(tmp_path)
    p = tmp_path / "config.json"
    p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    app = app_mod.create_app(str(p), start_loop=False)
    app.config["TESTING"] = True
    yield app, p, cfg
    app_mod.set_runtime(None)


def _client(app, token="secret-token"):
    """带 Bearer 的测试客户端（本组用例的配置启用了 auth.token）。"""
    c = app.test_client()
    c.environ_base["HTTP_AUTHORIZATION"] = "Bearer " + token
    return c


def _settings_page_payload(cfg, **over):
    """完全复刻 static/settings.js 的 collect()：只提交表单里编辑过的字段。"""
    payload = {
        "devices": [
            {"id": d["id"], "name": d["name"], "role": d["role"],
             "host": d.get("host", ""), "port": d.get("port", 22),
             "alias": d.get("alias", ""), "user": d.get("user", ""),
             "password": "", "mgmt_ip": d.get("mgmt_ip", "")}
            for d in cfg["devices"]
        ],
        "collect_interval": 30,
        "history_points": 200,
        "storage": {"retention_days": 3},
        "dashboard": {"charts": ["cpu", "gpu"], "vllm_metrics": ["running"]},
        "ssh": {"connect_timeout": 5, "command_timeout": 60},
        "vllm": {
            "api_base": "http://192.168.0.86:8888",
            "api_key": "",
            "head_device": "spark01",
            "unit_pattern": "",
        },
    }
    payload.update(over)
    return payload


def test_settings_page_save_keeps_unrendered_keys(app_and_path):
    """设置页没有输入框的配置键，保存后必须原样保留（本次修复的核心）。"""
    app, path, cfg = app_and_path
    r = _client(app).put("/api/config", json=_settings_page_payload(cfg))
    assert r.status_code == 200, r.get_json()
    disk = json.loads(path.read_text(encoding="utf-8"))

    # fanboard 整段（设置页完全没有对应 UI）
    assert disk["fanboard"] == cfg["fanboard"]
    # vllm 里由运维手写的字段
    assert disk["vllm"]["engine"] == "sglang"
    assert disk["vllm"]["image"] == "lmsysorg/sglang:dev-dsv41"
    assert disk["vllm"]["start_timeout"] == 900
    assert disk["vllm"]["service"] == "dsv41.service"
    assert disk["vllm"]["container_name"] == "sglang-dsv41"
    assert disk["vllm"]["model"] == "deepseek-v4-flash-0731"
    # 留空 api_key 保留旧值
    assert disk["vllm"]["api_key"] == "fq-dgx"
    # 设备级未提交键
    assert disk["devices"][0]["kind"] == "spark"
    assert disk["devices"][0]["key_file"] == "/home/fuqiang/.ssh/id_ed25519"
    assert disk["devices"][0]["password"] == "pw1"
    # storage.db_path 不再被前端硬编码覆盖
    assert disk["storage"]["db_path"] == cfg["storage"]["db_path"]
    # listen / auth / ssh.batch_mode 保持原值
    assert disk["listen"] == cfg["listen"]
    assert disk["auth"] == {"token": "secret-token"}
    assert disk["ssh"]["batch_mode"] is True

    # 表单真正编辑过的字段要生效
    assert disk["collect_interval"] == 30
    assert disk["history_points"] == 200
    assert disk["storage"]["retention_days"] == 3
    assert disk["devices"][0]["user"] == "fuqiang"

    # 落盘不能带 GET 视图的派生字段
    assert "_has_password" not in disk["devices"][0]
    assert "token_configured" not in disk.get("auth", {})


def test_save_still_allows_removing_a_device(app_and_path):
    """合并语义不能把「删掉一台设备」也一起拦下来。"""
    app, path, cfg = app_and_path
    payload = _settings_page_payload(cfg)
    payload["devices"] = payload["devices"][:1]
    assert _client(app).put("/api/config", json=payload).status_code == 200
    disk = json.loads(path.read_text(encoding="utf-8"))
    assert [d["id"] for d in disk["devices"]] == ["spark01"]


def test_empty_unit_pattern_falls_back_to_default(app_and_path):
    """清空 unit_pattern 时不应被前端悄悄写死成 "dspark-*"（会漏掉 SGLang）。"""
    app, path, cfg = app_and_path
    payload = _settings_page_payload(cfg)
    payload["vllm"]["unit_pattern"] = ""
    assert _client(app).put("/api/config", json=payload).status_code == 200
    disk = json.loads(path.read_text(encoding="utf-8"))
    assert disk["vllm"]["unit_pattern"] == ""
    rt = app_mod.get_runtime()
    # 消费侧（discover）为空时回退默认通配
    from dgx_monitor.discover import split_patterns  # noqa: PLC0415
    assert "dsv41*" in split_patterns(rt.vllm_cfg.get("unit_pattern"))


def test_write_is_atomic_and_valid_json(app_and_path):
    """写盘用临时文件 + os.replace：不留残渣，且内容始终是合法 JSON。"""
    app, path, cfg = app_and_path
    client = _client(app)
    for i in range(3):
        payload = _settings_page_payload(cfg)
        payload["collect_interval"] = 10 + i
        assert client.put("/api/config", json=payload).status_code == 200
        json.loads(path.read_text(encoding="utf-8"))  # 任何时候都能解析
    leftovers = [p.name for p in path.parent.iterdir() if p.name.startswith(".config-")]
    assert leftovers == [], f"临时文件未清理: {leftovers}"


def test_save_uses_dgx_monitor_config_env_path(tmp_path, monkeypatch):
    """DGX_MONITOR_CONFIG 指定的文件必须是保存目标（不能写回项目根 config.json）。"""
    cfg = _make_cfg(tmp_path)
    env_cfg = tmp_path / "elsewhere" / "alt.json"
    env_cfg.parent.mkdir(parents=True)
    env_cfg.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("DGX_MONITOR_CONFIG", str(env_cfg))

    app = app_mod.create_app(None, start_loop=False)  # 走环境变量
    app.config["TESTING"] = True
    try:
        payload = _settings_page_payload(cfg)
        payload["collect_interval"] = 42
        assert _client(app).put("/api/config", json=payload).status_code == 200
        assert json.loads(env_cfg.read_text(encoding="utf-8"))["collect_interval"] == 42
    finally:
        app_mod.set_runtime(None)


def test_hot_reload_keeps_tasks_and_sqlite_connection(app_and_path):
    """热应用必须复用 Runtime：任务历史不能消失，SQLite 连接不能泄漏。"""
    app, _path, cfg = app_and_path
    rt = app_mod.get_runtime()
    tid = rt.tasks.start("test", "演示任务", lambda: "ok")
    for _ in range(100):
        if rt.tasks.list()[0]["status"] != "running":
            break
        time.sleep(0.01)
    tasks_obj, persist_obj = rt.tasks, rt.persist
    gen_before = rt.generation

    assert _client(app).put("/api/config", json=_settings_page_payload(cfg)).status_code == 200
    rt2 = app_mod.get_runtime()
    assert rt2 is rt, "应复用同一 Runtime 实例"
    assert rt2.tasks is tasks_obj, "任务管理器不能被换掉（否则长任务记录消失）"
    assert rt2.persist is persist_obj, "db_path 未变时应沿用原连接"
    assert any(t["id"] == tid for t in rt2.tasks.list()), "任务历史丢失"
    assert rt2.generation == gen_before + 1
    # 采集器按新配置重建
    assert set(rt2.collectors) == {"spark01", "spark02"}


def test_reload_switches_db_path_when_changed(app_and_path, tmp_path):
    """storage.db_path 变了才换连接，并且换完不会漏写。"""
    app, _path, cfg = app_and_path
    rt = app_mod.get_runtime()
    old = rt.persist
    new_db = tmp_path / "another.db"
    payload = _settings_page_payload(cfg)
    payload["storage"] = {"db_path": str(new_db), "retention_days": 5}
    assert _client(app).put("/api/config", json=payload).status_code == 200
    rt2 = app_mod.get_runtime()
    assert rt2.persist is not old
    assert rt2.persist.db_path == str(new_db)
    assert rt2.persist.retention_days == 5


def test_validation_runs_on_merged_config(app_and_path):
    """校验针对「合并后」的配置：提交非法设备仍要 400，且不落盘。"""
    app, path, cfg = app_and_path
    before = path.read_text(encoding="utf-8")
    payload = _settings_page_payload(cfg)
    payload["devices"] = [{"id": "dup"}, {"id": "dup"}]
    assert _client(app).put("/api/config", json=payload).status_code == 400
    assert path.read_text(encoding="utf-8") == before, "校验失败不该改动磁盘"

    # 空设备列表同样要 400（合并语义不能把它变成「沿用旧列表」）
    assert _client(app).put(
        "/api/config", json={"devices": [], "vllm": {}}).status_code == 400


# ─── 设备记录缺键：不能「写盘成功但重启即崩」 ──────────────────────────

def test_put_config_fills_missing_device_fields(app_and_path):
    """只配 host 的设备（paramiko 直连）应补默认值，而不是 500 + 写坏磁盘。

    回归：`_validate_cfg` 只要求 host 或 alias，而 `Runtime._init_state` /
    `DeviceCollector` 历史上按下标取 name/role/alias。于是这类**合法**配置
    能通过校验、写盘成功，随后 reload 抛 KeyError → 500，磁盘上留下的正是
    那份坏配置 —— 下次启动 create_app 直接崩。
    """
    app, path, cfg = app_and_path
    payload = _settings_page_payload(cfg)
    payload["devices"] = [{"id": "solo", "host": "10.0.0.9",
                           "user": "fuqiang", "password": "pw"}]
    r = _client(app).put("/api/config", json=payload)
    assert r.status_code == 200, r.get_json()

    disk = json.loads(path.read_text(encoding="utf-8"))
    dev = disk["devices"][0]
    assert dev["name"], "name 必须被补齐（面板/启动横幅都要用）"
    assert dev["role"] == "worker", "缺省 role 应回落到 worker"
    assert dev["alias"] == "", "缺省 alias 补空串，不能留缺键"
    assert dev["port"] == 22

    # 真正的验收点：重启能起来（以前这里是 KeyError: 'name' / 'alias'）
    app_mod.set_runtime(None)
    app2 = app_mod.create_app(str(path), start_loop=False)
    assert app2 is not None
    assert app_mod.get_runtime().state["devices"]["solo"]["name"] == "solo"


def test_hot_apply_failure_rolls_back_disk(app_and_path, monkeypatch):
    """校验通过但热应用失败时，磁盘必须回滚（否则留下「重启即崩」的配置）。"""
    app, path, cfg = app_and_path
    before = path.read_text(encoding="utf-8")
    rt = app_mod.get_runtime()
    cfg_before = rt.cfg

    def boom(new_cfg):
        raise RuntimeError("模拟 reload 失败")

    monkeypatch.setattr(rt, "reload", boom)
    r = _client(app).put("/api/config", json=_settings_page_payload(cfg))
    assert r.status_code == 500
    assert "回滚" in r.get_json()["error"]
    assert path.read_text(encoding="utf-8") == before, "热应用失败必须还原磁盘"
    # 内存里的配置同样不能被这次失败的保存污染
    assert rt.cfg is cfg_before


def test_validate_rejects_non_object_auth(app_and_path):
    """auth 不是对象时要在保存时 400，而不是每个 /api/* 请求都 500。"""
    app, path, cfg = app_and_path
    before = path.read_text(encoding="utf-8")
    payload = _settings_page_payload(cfg)
    payload["auth"] = "not-an-object"
    r = _client(app).put("/api/config", json=payload)
    assert r.status_code == 400, r.get_json()
    assert "auth" in r.get_json()["error"]
    assert path.read_text(encoding="utf-8") == before


def test_validate_rejects_bad_device_field_types():
    """设备字段类型错误要在保存时挡住（Runtime/Collector 会直接用它们）。"""
    bad = [
        {"id": "a", "host": "h", "name": 5},
        {"id": "a", "host": "h", "role": 1},
        {"id": "a", "host": "h", "role": "master"},
        {"id": "a", "host": "h", "alias": 3},
        {"id": "a", "host": "h", "port": 0},
        {"id": "a", "host": "h", "port": 70000},
        {"id": "a", "host": "h", "port": "abc"},
        {"id": "a", "host": "h", "port": True},
    ]
    for dev in bad:
        cfg = {"devices": [dev], "vllm": {}}
        assert app_mod._validate_cfg(cfg) is not None, dev
    # 合法的数值字符串（手写配置常见）仍然放行
    ok = {"devices": [{"id": "a", "host": "h", "port": "2222"}], "vllm": {}}
    assert app_mod._validate_cfg(ok) is None


def test_settings_js_does_not_hardcode_config_sections():
    """设置页不得再硬编码它没有输入框的配置段（这是丢配置的源头）。

    后端已改为合并语义，但若前端又把 db_path/listen 写死进 payload，
    仍会覆盖用户的真实值。用静态断言把这条契约锁住。
    """
    from pathlib import Path  # noqa: PLC0415
    import re as _re  # noqa: PLC0415
    src = (Path(__file__).resolve().parent.parent / "static" / "settings.js") \
        .read_text(encoding="utf-8")
    # 只看代码，不看注释（注释里会引用这些反面写法作说明）
    code = _re.sub(r"/\*.*?\*/", "", src, flags=_re.S)
    code = _re.sub(r"//[^\n]*", "", code)
    assert 'db_path: "data/metrics.db"' not in code
    assert 'listen: { host: "127.0.0.1", port: 5000 }' not in code
    assert '"dspark-*"' not in code, "unit_pattern 不应再兜底成只匹配 vLLM 的窄通配"


# ─── 数值范围校验（collect_interval=0 会让采集循环无间隔空转） ───────────

def _minimal_cfg(**over):
    cfg = {"devices": [{"id": "a", "host": "h"}], "vllm": {}}
    cfg.update(over)
    return cfg


@pytest.mark.parametrize("bad", [0, -1, 0.5, "5", True])
def test_validate_rejects_bad_collect_interval(bad):
    assert app_mod._validate_cfg(_minimal_cfg(collect_interval=bad)) is not None


@pytest.mark.parametrize("bad", [0, 10.5, "600", False])
def test_validate_rejects_bad_history_points(bad):
    assert app_mod._validate_cfg(_minimal_cfg(history_points=bad)) is not None


@pytest.mark.parametrize("key,val", [
    ("retention_days", -1),
    ("retention_days", 1.5),
    ("db_path", ""),
    ("db_path", 5),
])
def test_validate_rejects_bad_storage(key, val):
    assert app_mod._validate_cfg(_minimal_cfg(storage={key: val})) is not None


@pytest.mark.parametrize("section,key,val", [
    ("ssh", "connect_timeout", 0),
    ("ssh", "command_timeout", -5),
    ("vllm", "start_timeout", 1),
    ("fanboard", "timeout", 0),
    ("fanboard", "poll_interval_s", 0),
])
def test_validate_rejects_bad_optional_numbers(section, key, val):
    cfg = _minimal_cfg()
    if section == "vllm":
        cfg["vllm"] = {key: val}
    else:
        cfg[section] = {key: val}
    assert app_mod._validate_cfg(cfg) is not None


def test_validate_accepts_defaults_and_normal_values():
    assert app_mod._validate_cfg(_minimal_cfg()) is None
    assert app_mod._validate_cfg(_minimal_cfg(
        collect_interval=30, history_points=1200,
        storage={"db_path": "data/m.db", "retention_days": 30},
        ssh={"connect_timeout": 8, "command_timeout": 90},
        vllm={"start_timeout": 1500},
        fanboard={"timeout": 8, "poll_interval_s": 3})) is None
    # 缺省（未出现）的键不参与校验
    assert app_mod._validate_cfg(_minimal_cfg(
        storage={"retention_days": None})) is None


# ─── 前端轮询/折叠：静态契约 ────────────────────────────────────────────

def _app_js_code():
    from pathlib import Path  # noqa: PLC0415
    import re as _re  # noqa: PLC0415
    src = (Path(__file__).resolve().parent.parent / "static" / "app.js") \
        .read_text(encoding="utf-8")
    code = _re.sub(r"/\*.*?\*/", "", src, flags=_re.S)
    return _re.sub(r"//[^\n]*", "", code)


def test_app_js_poll_interval_is_lazy():
    """轮询间隔必须在拿到 config 之后再取，不能模块顶层一次性求值。

    回归：`const POLL = Math.max(3, window.__collectInterval || 5)` 在 init()
    给 __collectInterval 赋值**之前**就执行完，于是永远按 5s 轮询，改
    collect_interval 完全不生效。
    """
    code = _app_js_code()
    assert "const POLL" not in code, "POLL 不能在顶层固化"
    assert "pollIntervalMs" in code and "__collectInterval" in code
    assert "setInterval(" not in code, "应改为自调度 setTimeout 以支持热更新"


def test_app_js_keeps_collapsible_state_across_rerender():
    """详情区每轮重建 DOM，折叠状态必须记住，否则「展开」会被打回原形。"""
    code = _app_js_code()
    assert "expandedLists" in code
    assert "collapsibleList" in code


def test_chart_ids_are_in_sync_and_all_consumed():
    """charts.js 的 id 必须与 app.py DEFAULT_CHARTS 一致，且真有消费点。

    历史上的 netall/req/tokrate 只存在于清单里、app.js 从不读取，用户在设置页
    勾选后毫无反应（「开关无效」）。这里把「清单 == 后端默认值」和「每个 id 都在
    app.js 出现」两条一起锁住。
    """
    from pathlib import Path  # noqa: PLC0415
    import re as _re  # noqa: PLC0415
    root = Path(__file__).resolve().parent.parent
    js = (root / "static" / "charts.js").read_text(encoding="utf-8")
    ids = _re.findall(r'\{\s*id:\s*"([a-z0-9_]+)"', js.split("VLLM_METRICS")[0])
    assert ids == app_mod.DEFAULT_CHARTS, f"charts.js 与 DEFAULT_CHARTS 不同步: {ids}"
    code = _app_js_code()
    for cid in ids:
        assert '"' + cid + '"' in code, f"图表 id {cid} 在 app.js 没有消费点"


def test_vllm_metric_ids_are_in_sync_and_all_consumed():
    """VLLM_METRICS 清单必须与 app.py DEFAULT_VLLM_METRICS 一致，且真有消费点。

    锁法与 charts 相同（历史上「清单里有、app.js 不读」的 id 会让设置页开关
    无效）。app.js 消费 vllm-<id>，index.html 用 data-vmetric="<id>" 控制显隐。
    """
    from pathlib import Path  # noqa: PLC0415
    import re as _re  # noqa: PLC0415
    root = Path(__file__).resolve().parent.parent
    js = (root / "static" / "charts.js").read_text(encoding="utf-8")
    ids = _re.findall(r'\{\s*id:\s*"([a-z0-9_]+)"',
                     js.split("VLLM_METRICS =")[1])
    assert ids == app_mod.DEFAULT_VLLM_METRICS, \
        f"charts.js 与 DEFAULT_VLLM_METRICS 不同步: {ids}"
    code = _app_js_code()
    html = (root / "static" / "index.html").read_text(encoding="utf-8")
    for vid in ids:
        assert '"vllm-' + vid + '"' in code, \
            f"vLLM 参数 id {vid} 在 app.js 没有消费点"
        assert f'data-vmetric="{vid}"' in html, \
            f"vLLM 参数 id {vid} 在 index.html 缺失"


# ─── 采集间隔：四舍五入 / 非法值兜底 ────────────────────────────────────

def test_runtime_interval_rounds_and_falls_back():
    """collect_interval 允许小数，取整不能静默截断，更不能让循环因脏值退出。

    - `int(2.5)` → 2（截断），用 floor(x+0.5) 才符合直觉；
    - 手改配置成 "abc" 时属性必须回退默认，否则后台采集循环会抛异常退出，
      面板永久停在旧数据（且没有任何提示）。
    """
    from dgx_monitor.runtime import Runtime  # noqa: PLC0415
    rt = object.__new__(Runtime)          # 只测属性，不建 SQLite 连接
    rt.cfg = {"collect_interval": 2.5}
    assert rt.interval == 3
    rt.cfg = {"collect_interval": 1.4}
    assert rt.interval == 1
    rt.cfg = {"collect_interval": "abc"}
    assert rt.interval == 5
    rt.cfg = {"collect_interval": 0}
    assert rt.interval == 1
    rt.cfg = {}
    assert rt.interval == 5


def test_history_js_export_uses_fetch_not_location():
    """CSV 导出必须走 apiFetch + blob。

    配置 auth.token 后，`window.location.href = url` 的浏览器导航不带
    Authorization 头，导出只会下载到一个 401 页面（还会把当前页导航走）。
    """
    from pathlib import Path  # noqa: PLC0415
    import re as _re  # noqa: PLC0415
    src = (Path(__file__).resolve().parent.parent / "static" / "history.js") \
        .read_text(encoding="utf-8")
    code = _re.sub(r"/\*.*?\*/", "", src, flags=_re.S)
    code = _re.sub(r"//[^\n]*", "", code)
    assert "location.href" not in code, "导出不能用 location.href（token 模式会 401）"
    assert "createObjectURL" in code and "apiFetch" in code
