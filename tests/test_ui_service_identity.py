"""前端/路由契约：设置页标题通用、仪表盘标题显示运行服务名、缓存占用百分比口径。"""
import json
from pathlib import Path

import app as app_mod

from fake_remote import FakeRemote, install


ROOT = Path(__file__).resolve().parents[1]


def test_settings_service_title_is_generic():
    html = (ROOT / "static" / "settings.html").read_text(encoding="utf-8")
    js = (ROOT / "static" / "settings.js").read_text(encoding="utf-8")
    # 服务配置/参数显示两块卡片的标题必须是通用的「推理服务」，不能由引擎探测
    # 结果改写成「SGLang 服务」（实际跑的可能是 spark-engine 或 vLLM）
    assert "推理服务配置" in html
    assert "推理服务参数显示" in html
    assert 'class="svc-name"' not in html
    assert 'querySelectorAll(".svc-name")' not in js
    # 探测到的引擎仍然写在右侧徽标里（只作参考信息，不改标题）
    assert "svc-engine-tag-st" in html and "svc-engine-tag-st" in js


def test_dashboard_title_uses_running_service_name():
    js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    assert "function applyServiceName(" in js
    assert 'v.service_name' in js and 'v.service_unit' in js, \
        "仪表盘卡片标题必须消费后端给的运行服务名"
    assert 'data.service_name' in js, "服务目录刷新时也要更新运行服务名"
    # 目录级 engine 不得无条件覆盖实时概览的引擎结论
    assert "applyEngine(data && data.engine);" not in js
    body = js[js.index("function applyServiceName("):]
    body = body[:body.index("\nfunction ")]
    assert "svc-engine-title" in body and "svc-control-title" in body


def test_cache_percent_ratio_is_converted_for_display():
    js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    assert "function fmtCachePct(" in js
    assert 'fmtCachePct(m.kv_cache_pct)' in js
    assert 'fmtCachePct(m.gpu_cache_pct)' in js
    body = js[js.index("function fmtCachePct("):]
    body = body[:body.index("\n}")]
    assert "n * 100" in body, "0~1 比率（如 0.42）必须显示为 42 %，不能显示成 0.42 %"


def test_overview_exposes_discovered_running_service(tmp_path, monkeypatch):
    cfg = {
        "listen": {"host": "127.0.0.1", "port": 5098},
        "ssh": {"connect_timeout": 3, "batch_mode": True, "command_timeout": 10},
        "collect_interval": 60,
        "history_points": 100,
        "storage": {"db_path": str(tmp_path / "metrics.db"), "retention_days": 0},
        "devices": [{"id": "spark01", "alias": "DGX-Spark01", "name": "fq-spark-01",
                     "role": "head", "mgmt_ip": "192.168.1.101"}],
        "vllm": {"api_base": "http://192.168.1.101:8888", "api_key": "test-key",
                 "head_device": "spark01"},
    }
    p = tmp_path / "config.json"
    p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    install(monkeypatch, FakeRemote(active={"dspark-0731-stage.service": "active"}))
    app = app_mod.create_app(str(p), start_loop=False)
    app.config["TESTING"] = True
    try:
        client = app.test_client()
        svc = client.get("/api/vllm/services").get_json()
        assert svc["service_name"] == "dspark-0731-stage"
        assert svc["active_service"]["unit"] == "dspark-0731-stage.service"
        ov = client.get("/api/overview").get_json()
        assert ov["vllm"]["service_name"] == "dspark-0731-stage"
        assert ov["vllm"]["service_unit"] == "dspark-0731-stage.service"
        assert ov["service"]["name"] == "dspark-0731-stage"
    finally:
        app_mod.set_runtime(None)
