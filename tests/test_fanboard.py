"""FanBoard 上报集成测试（纯逻辑 + API端点，不依赖真实 SSH/网络）。

HTTP 方案：通过 mock `urllib.request.urlopen` 模拟板子 API，不触网。
"""
import json
import pytest

import app as app_mod
from dgx_monitor.fanboard import (
    FanboardReporter, device_ip, device_status, mem_pct,
)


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
      "fanboard": {
        "enabled": true,
        "base_url": "http://fanboard-cdb4.local",
        "fan_id": "fan1",
        "timeout": 3,
        "poll_interval_s": 3
      },
      "devices": [
        { "id": "spark01", "alias": "DGX-Spark01", "name": "fq-spark-01", "role": "head",   "host": "192.168.0.86", "mgmt_ip": "192.168.0.86" },
        { "id": "spark02", "alias": "DGX-Spark02", "name": "fq-spark-02", "role": "worker", "host": "192.168.0.84", "mgmt_ip": "192.168.0.84" }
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


def _seed_state(rt):
    """注入两台的采集数据与 vLLM 统计，模拟一轮采集结果。

    ⚠️ 字段名必须是 collector.parse_probe 的 sparkDash 口径
    （cpu.usage / gpu.usage / ram / gpu.power.draw / gpu.temperature）。
    早期这里写的是已废弃的 cpu.pct / mem / gpu.util / gpu.power / gpu.temp，
    恰好和 fanboard 里同样过期的读法「互相印证」，于是 bug 一直没被测试发现。
    """
    rt.state["devices"]["spark01"]["data"] = {
        "cpu": {"usage": 11.0},
        "ram": {"total": 1000, "used": 500},
        "gpu": {"usage": 88.0, "temperature": 62.0, "power": {"draw": 45.5}},
        "online": True,
    }
    rt.state["devices"]["spark02"]["data"] = {
        "cpu": {"usage": 7.0},
        "ram": {"total": 1000, "used": 700},
        "gpu": {"usage": 30.0, "temperature": 55.0, "power": {"draw": 20.0}},
        "online": True,
    }
    rt.state["vllm"] = {
        "reachable": True,
        "metrics": {"running": 2.0, "kv_cache_pct": 33.0},
        "gen_rate": 12.3,
        "prefill_rate": 5.6,
    }


# ---- 纯逻辑 ----
def test_device_ip_prefers_mgmt():
    assert device_ip({"mgmt_ip": "10.0.0.1", "host": "1.2.3.4"}) == "10.0.0.1"
    assert device_ip({"host": "1.2.3.4"}) == "1.2.3.4"
    assert device_ip({"mgmt_ip": "  "}) == ""


def test_mem_pct():
    # sparkDash 口径：内存域字段是 ram（不是已废弃的 mem）
    assert mem_pct({"ram": {"total": 1000, "used": 250}}) == 25.0
    assert mem_pct({"ram": {"total": 0, "used": 250}}) is None
    assert mem_pct({}) is None
    # 旧字段名必须取不到（防止再退回废弃口径）
    assert mem_pct({"mem": {"total": 1000, "used": 250}}) is None


def test_device_status_maps_fields():
    entry = device_status("A", {"mgmt_ip": "10.0.0.1"}, {
        "cpu": {"usage": 50.0},
        "ram": {"total": 1000, "used": 500},
        "gpu": {"usage": 80.0, "temperature": 60.0, "power": {"draw": 30.0}},
    })
    assert entry["host"] == "A"
    assert entry["ip"] == "10.0.0.1"
    assert entry["cpu"] == 50.0
    assert entry["mem"] == 50.0
    assert entry["gpu"] == 80.0
    assert entry["gpu_temp"] == 60.0
    assert entry["power"] == 30.0


def test_device_status_ignores_legacy_field_names():
    """回归：旧口径字段（cpu.pct/mem/gpu.util/gpu.power/gpu.temp）不再被读取。

    曾经 fanboard 读的就是这几个名字，导致上报给主板的 CPU/GPU/内存恒为空，
    板子的温控曲线其实是瞎控。这里锁死新口径。
    """
    entry = device_status("A", {"mgmt_ip": "10.0.0.1"}, {
        "cpu": {"pct": 50.0},
        "mem": {"total": 1000, "used": 500},
        "gpu": {"util": 80.0, "temp": 60.0, "power": 30.0},
    })
    assert "cpu" not in entry and "mem" not in entry
    assert "gpu" not in entry and "gpu_temp" not in entry and "power" not in entry


def test_device_status_with_vllm():
    entry = device_status("A", {"mgmt_ip": "10.0.0.1"}, {
        "cpu": {"usage": 10.0},
        "ram": {"total": 1000, "used": 100},
        "gpu": {"usage": 1.0, "temperature": 40.0, "power": {"draw": 10.0}},
    }, {"metrics": {"running": 3.0, "kv_cache_pct": 20.0},
        "gen_rate": 9.9, "prefill_rate": 4.4})
    assert entry["tok_in"] == 4.4
    assert entry["tok_out"] == 9.9
    assert entry["vllm_running"] == 3
    assert entry["vllm_kv_pct"] == 20.0


def test_build_message_two_hosts_role_map(flask_app):
    rt = app_mod.get_runtime()
    _seed_state(rt)
    msg = json.loads(rt.fanboard.build_message())
    assert msg["type"] == "hosts"
    hosts = msg["hosts"]
    by_label = {h["host"]: h for h in hosts}
    assert set(by_label) == {"A", "B"}
    assert by_label["A"]["ip"] == "192.168.0.86"   # head -> A
    assert by_label["B"]["ip"] == "192.168.0.84"   # worker -> B


def test_explicit_device_map_overrides(flask_app):
    rt = app_mod.get_runtime()
    _seed_state(rt)
    rt.cfg["fanboard"]["device_map"] = {"spark01": "B", "spark02": "A"}
    message = rt.fanboard.build_message()
    by_label = {h["host"]: h for h in json.loads(message)["hosts"]}
    assert by_label["A"]["ip"] == "192.168.0.84"
    assert by_label["B"]["ip"] == "192.168.0.86"


def test_channel_requires_base_url(flask_app):
    rt = app_mod.get_runtime()
    rt.cfg["fanboard"]["enabled"] = False
    from dgx_monitor.fanboard import FanboardError
    with pytest.raises(FanboardError):
        rt.fanboard.set_fan_mode_http("manual", 50)


def test_disabled_raises(flask_app):
    rt = app_mod.get_runtime()
    rt.cfg["fanboard"]["enabled"] = False
    from dgx_monitor.fanboard import FanboardError
    with pytest.raises(FanboardError):
        rt.fanboard.set_fan_mode_http("auto")


# ---- API 端点 ----
def test_fanboard_status_endpoint(flask_app):
    r = flask_app.test_client().get("/api/fanboard/status")
    assert r.status_code == 200
    obj = r.get_json()
    assert obj["type"] == "hosts"
    assert isinstance(obj["hosts"], list)


def test_fanboard_endpoint_matches_state(flask_app):
    rt = app_mod.get_runtime()
    _seed_state(rt)
    cli = flask_app.test_client()
    obj = cli.get("/api/fanboard/status").get_json()
    by_label = {h["host"]: h for h in obj["hosts"]}
    assert by_label["A"]["cpu"] == 11.0
    assert by_label["A"]["gpu"] == 88.0
    assert by_label["A"]["gpu_temp"] == 62.0
    assert by_label["A"]["power"] == 45.5
    assert by_label["A"]["tok_out"] == 12.3
    assert by_label["B"]["mem"] == 70.0


# ---- 风扇调速控制（HTTP 方案，mock urllib.urlopen，不触网） ----
from dgx_monitor.fanboard import FanboardError


def _mk_reporter(cfg_over=None, state=None):
    cfg = {
        "devices": [],
        "fanboard": {
            "enabled": True,
            "base_url": "http://fanboard-cdb4.local",
            "fan_id": "fan1",
            "timeout": 3,
        },
    }
    if cfg_over:
        cfg["fanboard"].update(cfg_over)
    return FanboardReporter(cfg, state or {})


class _FakeHTTPResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body.encode("utf-8") if isinstance(body, str) else body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._body


class _FakeURLopener:
    """按 (method, path) 记录请求；可配置要返回的响应与异常。"""

    def __init__(self, responses=None, errors=None):
        self.calls = []            # [(method, path, body)]
        self.responses = responses or {}   # path -> (status, body)
        self.errors = errors or {}          # path -> Exception

    def __call__(self, req, timeout=None):
        method = req.get_method()
        # urllib: method 在 Request 里；本测试用 data 判定 PUT 与否也可，这里取 get_method
        path = req.full_url
        # 分离 base_url 后的 path
        for pre in ("http://fanboard-cdb4.local",):
            if path.startswith(pre):
                path = path[len(pre):] or "/"
        body = req.data.decode("utf-8") if req.data else None
        self.calls.append((method, path, body))
        if path in self.errors:
            raise self.errors[path]
        status, resp_body = self.responses.get(path, (200, '{"ok":true}'))
        return _FakeHTTPResponse(status, resp_body)


def _inject_http(monkeypatch, opener):
    monkeypatch.setattr("urllib.request.urlopen", opener)


# ---- 参数校验（不触网，直接抛） ----
def test_set_fan_mode_validates():
    r = _mk_reporter()
    with pytest.raises(FanboardError):
        r.set_fan_mode_http("turbo")
    with pytest.raises(FanboardError):
        r.set_fan_mode_http("manual")
    with pytest.raises(FanboardError):
        r.set_fan_mode_http("manual", 150)
    with pytest.raises(FanboardError):
        r.set_fan_mode_http("manual", -5)


# ---- 手动调速：PUT thermal + POST apply ----
def test_set_fan_mode_manual_http(monkeypatch):
    op = _FakeURLopener(responses={
        "/api/config/thermal": (200, '{"ok":true,"message":"thermal draft updated"}'),
        "/api/actions/apply": (200, '{"ok":true,"message":"config applied"}'),
    })
    _inject_http(monkeypatch, op)
    r = _mk_reporter()
    res = r.set_fan_mode_http("manual", 75)
    assert res["ok"] is True and res["mode"] == "manual" and res["speed"] == 75

    put = next(c for c in op.calls if c[1] == "/api/config/thermal")
    assert put[0] == "PUT"
    thermal = json.loads(put[2])
    assert thermal["fan_mode"] == "manual"
    assert thermal["manual_duty"] == {"fan1": 75}

    apply = next(c for c in op.calls if c[1] == "/api/actions/apply")
    assert apply[0] == "POST"
    assert json.loads(apply[2]) == {"sections": ["thermal"]}


def test_set_fan_mode_auto_http(monkeypatch):
    op = _FakeURLopener()
    _inject_http(monkeypatch, op)
    r = _mk_reporter()
    res = r.set_fan_mode_http("auto")
    assert res["mode"] == "auto"
    put = next(c for c in op.calls if c[1] == "/api/config/thermal")
    thermal = json.loads(put[2])
    assert thermal["fan_mode"] == "auto"
    assert "manual_duty" not in thermal


def test_set_fan_mode_use_custom_fan_id(monkeypatch):
    op = _FakeURLopener()
    _inject_http(monkeypatch, op)
    r = _mk_reporter({"fan_id": "fan2"})
    r.set_fan_mode_http("manual", 40)
    put = next(c for c in op.calls if c[1] == "/api/config/thermal")
    assert json.loads(put[2])["manual_duty"] == {"fan2": 40}


# ---- HTTP 失败路径 ----
def test_set_fan_mode_http_non200_raises(monkeypatch):
    op = _FakeURLopener(responses={
        "/api/config/thermal": (500, '{"error":"boom"}'),
    })
    _inject_http(monkeypatch, op)
    r = _mk_reporter()
    with pytest.raises(FanboardError):
        r.set_fan_mode_http("manual", 50)


def test_set_fan_mode_http_network_err(monkeypatch):
    import urllib.error
    op = _FakeURLopener(errors={
        "/api/config/thermal": urllib.error.URLError("conn refused"),
    })
    _inject_http(monkeypatch, op)
    r = _mk_reporter()
    with pytest.raises(FanboardError):
        r.set_fan_mode_http("auto")


# ---- 实时状态读取 ----
def test_fan_state_from_realtime(monkeypatch):
    op = _FakeURLopener(responses={
        "/api/realtime": (200, json.dumps({
            "fans": [
                {"fan": 1, "mode": "manual", "duty": 70, "manual_duty": 70},
                {"fan": 2, "mode": "manual", "duty": 50, "manual_duty": 50},
            ],
        })),
    })
    _inject_http(monkeypatch, op)
    r = _mk_reporter()
    st = r.fan_state()
    assert st["mode"] == "manual"
    assert st["speed"] == 70
    assert st["server_fan_count"] == 2


def test_fan_state_tolerates_non_numeric_fan_field(monkeypatch):
    """板子返回的 fan 字段不保证是数字（"fan1"/null/字符串）→ 不能抛异常。

    旧实现 `int(f.get("fan", -1))` 遇到非数字会在 next() 里抛 ValueError，
    fan_state 直接 500，整个风扇卡片变空白（而其它风扇其实读得到）。
    """
    op = _FakeURLopener(responses={
        "/api/realtime": (200, json.dumps({
            "fans": [
                {"fan": None, "mode": "auto", "duty": 30},
                {"fan": "fan1", "mode": "auto", "duty": 31},
                {"fan": 1, "mode": "manual", "duty": 70, "manual_duty": 70},
            ],
        })),
    })
    _inject_http(monkeypatch, op)
    st = _mk_reporter().fan_state()
    assert st["mode"] == "manual"
    assert st["speed"] == 70


def test_fan_state_fallback_on_error(monkeypatch):
    import urllib.error
    op = _FakeURLopener(errors={
        "/api/realtime": urllib.error.URLError("down"),
    })
    _inject_http(monkeypatch, op)
    r = _mk_reporter()
    r.state["fanboard"] = {"mode": "manual", "speed": 60, "ts": 1.0}
    st = r.fan_state()
    # 读板子失败 → 回退内存记录
    assert st["mode"] == "manual"
    assert st["speed"] == 60


def test_fan_state_commandable(monkeypatch):
    # 必须注入假 HTTP：否则这条用例会真的去连 fanboard-cdb4.local
    _inject_http(monkeypatch, _FakeURLopener())
    assert _mk_reporter().fan_state()["commandable"] is True
    assert _mk_reporter({"enabled": False}).fan_state()["commandable"] is False


def test_fan_state_prefers_cache_and_avoids_repeated_http(monkeypatch):
    """fan_state 不能每次都同步打板子。

    前端每个轮询周期都会调 /api/fanboard/fan；旧实现每次 fetch_realtime()，
    板子慢/掉线时直接拖住服务端。采集线程已每 poll_interval_s 后台刷缓存，
    这里只允许「缓存缺失或过期」时才同步补一次。
    """
    op = _FakeURLopener(responses={
        "/api/realtime": (200, json.dumps({
            "fans": [{"fan": 1, "mode": "manual", "duty": 70, "manual_duty": 70}],
        })),
    })
    _inject_http(monkeypatch, op)
    r = _mk_reporter()
    assert r.fan_state()["mode"] == "manual"      # 首次：缓存为空 → 拉一次
    assert len(op.calls) == 1
    assert r.fan_state()["mode"] == "manual"      # 第二次：命中缓存 → 不再请求
    assert len(op.calls) == 1
    # 缓存过期后才重新拉取
    r._fan_state_at -= (r._fan_state_ttl + 1)
    r.fan_state()
    assert len(op.calls) == 2


def test_fanboard_disabled_by_default():
    """没有 fanboard 段时不得启动任何板子请求（默认必须 opt-in）。"""
    r = FanboardReporter({"devices": []}, {})
    assert r.enabled is False
    assert r.base_url == ""
    st = r.fan_state()
    assert st["commandable"] is False
    assert st["mode"] == "unknown"

    # 只开 enabled 但没填 base_url 也不算可用（避免去连不存在的默认地址）
    r2 = FanboardReporter({"fanboard": {"enabled": True}}, {})
    assert r2.base_url == ""
    assert r2.fan_state()["commandable"] is False


def test_frontend_guidance_matches_http_scheme():
    """前端「不可用」提示必须指向真实存在的配置项。

    FanBoard 早已从「USB 写手代理」改为直连板子 HTTP API（见 fanboard.py），
    但首页在 commandable=False 时仍提示去配 `fanboard.usb_host` 并部署代理——
    该配置项与代理脚本都已不存在，照提示配只会白折腾。这里锁死文案口径。
    """
    from pathlib import Path
    import re
    src = (Path(__file__).resolve().parent.parent / "static" / "app.js") \
        .read_text(encoding="utf-8")
    # 只看 refreshFanState() 里真正会显示给用户的那两条文案，
    # 不扫代码注释（注释里特意保留了这个反面例子）。
    body = src[src.index("async function refreshFanState()"):]
    body = body[:body.index("\n}")]
    # 文案可能是多行拼接（`"a" + "b"`），先摘出每个 textContent 赋值的完整语句再拼
    shown = " ".join(re.findall(r'textContent\s*=\s*((?:[^;](?!\n\s{0,6}[a-zA-Z$]))*);',
                                body))
    assert "usb_host" not in shown, f"提示仍在教用户配已废弃项: {shown}"
    assert "USB 写手代理" not in shown, f"提示仍在教用户部署已移除的代理: {shown}"
    # 提示里应给出真正要配的东西
    assert "base_url" in shown, shown
    assert "enabled" in shown, shown


# ---- 前端控制面板：模式选中态与「轮询覆盖用户输入」两道回归 ----

def _app_js() -> str:
    from pathlib import Path
    return (Path(__file__).resolve().parent.parent / "static" / "app.js") \
        .read_text(encoding="utf-8")


def _index_html() -> str:
    from pathlib import Path
    return (Path(__file__).resolve().parent.parent / "static" / "index.html") \
        .read_text(encoding="utf-8")


def test_manual_button_has_no_hardcoded_warn_color():
    """「手动」按钮不能写死 .btn.warn。

    用户报的 bug：自动温控下「🎚 手动」按钮仍是橙色高亮，看起来像当前就是手动。
    选中态必须由 refreshFanState() 按板子实际模式加 `.is-active`，
    而不是靠一个与状态无关的固定样式类。
    """
    html = _index_html()
    import re
    tag = re.search(r'<button[^>]*id="fan-mode-manual"[^>]*>', html)
    assert tag, "找不到 #fan-mode-manual 按钮"
    assert "warn" not in tag.group(0), (
        "手动按钮又写死了 warn 配色——会在自动温控下也高亮: " + tag.group(0))
    auto = re.search(r'<button[^>]*id="fan-mode-auto"[^>]*>', html)
    assert auto and "warn" not in auto.group(0)


def test_refresh_fan_state_toggles_mode_active_class():
    """两种模式必须互斥高亮，且未知模式都不高亮。"""
    src = _app_js()
    body = src[src.index("function setFanModeActive("):]
    body = body[:body.index("\n}")]
    assert 'classList.toggle("is-active", mode === "auto")' in body
    assert 'classList.toggle("is-active", mode === "manual")' in body
    # refreshFanState 必须真的调用它（两处：不可用分支清空 + 正常分支按模式）
    refresh = src[src.index("async function refreshFanState()"):]
    refresh = refresh[:refresh.index("\n}\n")]
    assert refresh.count("setFanModeActive(") >= 2


def test_polling_does_not_overwrite_user_speed_edit():
    """轮询回来的旧转速不得覆盖用户正在编辑的滑块。

    用户报的 bug：调风速要试好几次，第一次应用后又跳回 60%。原因是采集轮询
    每轮都调 refreshFanState()，而板子状态有 15s 缓存，应用后立刻回读拿到的
    还是旧 duty，前端照写回就把用户刚设的值冲掉了（60 是滑块的初始 value）。
    """
    src = _app_js()
    refresh = src[src.index("async function refreshFanState()"):]
    refresh = refresh[:refresh.index("\n}\n")]
    # 回写滑块必须受 fanDirty 保护（守卫写在 if 行，赋值在其后）
    lines = refresh.splitlines()
    idx = [i for i, ln in enumerate(lines) if '$("fan-speed").value =' in ln]
    assert idx, "找不到滑块回写语句（逻辑被搬走也要同步更新本用例）"
    for i in idx:
        ctx = " ".join(lines[max(0, i - 2):i + 1])
        assert "fanDirty" in ctx, "滑块回写没有 fanDirty 守卫: " + ctx
    # 拖动即置脏，松开才清
    assert "fanDirty = true" in src and "fanDirty = false" in src


def test_tree_state_reflects_just_sent_value():
    """下发后以「期望值」显示，板子跟上才交回真实值（避免确认框/状态被旧值刷回）。"""
    src = _app_js()
    post = src[src.index("function postFanAction("):]
    post = post[:post.index("\n}\n")]
    assert "fanExpected" in post, "下发路径必须记录期望值，否则会被 15s 缓存冲回旧值"
    # 下发失败要清掉期望值，不能一直显示一个注定实现不了的状态
    assert "fanExpected = null" in post

