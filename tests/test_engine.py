"""引擎适配（vLLM / SGLang）与 SGLang 指标解析。

集群实际跑的可能不是 vLLM（如本项目 DSV4.1 用的是 SGLang），面板必须
按实际引擎显示名称、并按对应前缀解析 Prometheus 指标，否则卡片全空、
标题写错引擎名。本文件锁定这两条链路。
"""
import pytest

from dgx_monitor import engine as engine_mod
from dgx_monitor import vllm as vllm_mod
from dgx_monitor.control import unit_control_plan

SGLANG_METRICS = """\
# HELP sglang:num_running_reqs Number of running requests
sglang:num_running_reqs{engine="0",model_name="deepseek-v4.1-flash"} 3
sglang:num_queue_reqs{engine="0",model_name="deepseek-v4.1-flash"} 7
sglang:token_usage{engine="0"} 0.842
sglang:cache_hit_rate{model_name="deepseek-v4.1-flash"} 0.37
sglang:gen_throughput{engine="0"} 118.5
sglang:num_prompt_tokens_total{model_name="deepseek-v4.1-flash"} 12345
sglang:num_generation_tokens_total{model_name="deepseek-v4.1-flash"} 6789
sglang:num_requests_total{model_name="deepseek-v4.1-flash"} 42
sglang:time_to_first_latency_seconds_sum{model_name="deepseek-v4.1-flash"} 8.4
sglang:time_to_first_latency_seconds_count{model_name="deepseek-v4.1-flash"} 20
sglang:time_per_output_token_seconds_secs_sum{model_name="deepseek-v4.1-flash"} 4.2
sglang:time_per_output_token_seconds_secs_count{model_name="deepseek-v4.1-flash"} 2100
"""

VLLM_METRICS = """\
vllm:num_requests_running{model_name="dsv4"} 2
vllm:num_requests_waiting{model_name="dsv4"} 5
vllm:kv_cache_usage_perc{model_name="dsv4"} 61.5
vllm:prompt_tokens_total{model_name="dsv4"} 100
vllm:generation_tokens_total{model_name="dsv4"} 200
"""


# ---------- 引擎识别 ----------

def test_engine_specs_names():
    assert engine_mod.engine_spec("sglang")["label"] == "SGLang"
    assert engine_mod.engine_spec("vllm")["title"] == "vLLM 服务"
    # 未知 id 必须退化成中性名，不能把 unknown 直接当标题显示
    assert engine_mod.engine_spec("nope")["label"] == "推理服务"


def test_engine_from_metrics_prefix():
    assert engine_mod.engine_from_metrics_text(SGLANG_METRICS) == "sglang"
    assert engine_mod.engine_from_metrics_text(VLLM_METRICS) == "vllm"
    assert engine_mod.engine_from_metrics_text("") == engine_mod.DEFAULT_ENGINE_ID


def test_engine_from_server_info_sglang_vs_vllm():
    sgl = {"model_path": "/models/DeepSeek-V4.1-Flash",
           "max_total_num_tokens": 500000, "version": "0.0.0.dev1"}
    assert engine_mod.engine_from_server_info(sgl) == "sglang"
    # vLLM 的 /get_server_info 不含 SGLang 专属字段组合，不能误判
    assert engine_mod.engine_from_server_info({"model_config": {}}) == engine_mod.DEFAULT_ENGINE_ID


def test_normalized_engine_id_from_image_text():
    assert engine_mod.normalized_engine_id("BASE_IMAGE=lmsysorg/sglang:dev-dsv41") == "sglang"
    assert engine_mod.normalized_engine_id("vllm serve /models/x") == "vllm"
    assert engine_mod.normalized_engine_id("") == engine_mod.DEFAULT_ENGINE_ID


def test_detect_engine_priority_and_override():
    cfg = {"vllm": {}}
    # 实时指标前缀优先于静态文本
    spec = engine_mod.detect_engine("", cfg, metrics_text=SGLANG_METRICS,
                                    launch_text="vllm serve ...")
    assert spec["id"] == "sglang"
    # 服务没起来时靠镜像名/启动链静态兜底
    spec = engine_mod.detect_engine("", cfg, launch_text="lmsysorg/sglang:dev-dsv41")
    assert spec["id"] == "sglang"
    # 运维手工指定优先于自动探测
    forced = {"vllm": {"engine": "vllm"}}
    assert engine_mod.detect_engine("", forced, metrics_text=SGLANG_METRICS)["id"] == "vllm"
    # 都没线索 → 中性名，evidence 说明原因
    assert engine_mod.detect_engine("", cfg)["id"] == engine_mod.DEFAULT_ENGINE_ID


# ---------- SGLang 指标解析 ----------

def test_parse_metrics_sglang_maps_to_shared_keys():
    m = vllm_mod.parse_metrics(SGLANG_METRICS)
    assert m["running"] == 3
    assert m["waiting"] == 7
    assert m["prompt_tokens_total"] == 12345
    assert m["generation_tokens_total"] == 6789
    assert m["success_total"] == 42
    # 0~1 比率换算成与 vLLM 一致的百分比口径
    assert m["kv_cache_pct"] == 84.2
    assert m["prefix_hit_rate"] == 37.0
    # 直方图均值：sum / count
    assert m["ttft_avg"] == round(8.4 / 20, 4)
    assert m["tpot_avg"] == round(4.2 / 2100, 4)


def test_parse_metrics_vllm_unchanged():
    """回归：vLLM 前缀必须仍然解析成同一组键（不能被 SGLang 映射挤掉）。"""
    m = vllm_mod.parse_metrics(VLLM_METRICS)
    assert m["running"] == 2
    assert m["waiting"] == 5
    assert m["kv_cache_pct"] == 61.5
    assert m["generation_tokens_total"] == 200


def test_fetch_status_reports_engine_when_unreachable(monkeypatch):
    """服务没起来也要显示正确引擎名（走镜像名静态兜底）。"""
    called = {}

    def fake_fetch(url, api_key=None, timeout=5):
        called[url.split("/")[-1]] = True
        return None, ""

    monkeypatch.setattr(vllm_mod, "_fetch_text", fake_fetch)
    monkeypatch.setattr(vllm_mod, "_head_cfg_of", lambda cfg, dev: {"id": "spark01"})
    monkeypatch.setattr(vllm_mod.ssh, "run",
                        lambda *a, **k: type("R", (), {"ok": False, "text": "",
                                                       "stdout": "", "output": ""})())
    cfg = {"api_base": "http://x:8888", "container_name": "dsv41-head",
           "head_device": "spark01"}
    out = vllm_mod.fetch_status(cfg, [{"id": "spark01", "role": "head"}], {})
    assert out["reachable"] is False
    assert out["engine"]["id"] == engine_mod.DEFAULT_ENGINE_ID

    # 换成带 sglang 镜像名的配置 → 未连通也能判定为 SGLang
    cfg2 = dict(cfg, container_name="lmsysorg/sglang:dev-dsv41")
    out2 = vllm_mod.fetch_status(cfg2, [{"id": "spark01", "role": "head"}], {})
    assert out2["engine"]["id"] == "sglang"


def test_fetch_status_flags_unavailable_metrics(monkeypatch):
    """SGLang 未开 --enable-metrics 时 /metrics 404 → 必须明说原因。

    否则卡片满屏 "-"，用户只会以为面板坏了，实际是服务端没开指标。
    """
    import json

    def fake_fetch(url, api_key=None, timeout=5):
        if url.endswith("/health"):
            return 200, "{}"
        if url.endswith("/metrics"):
            return 404, '{"detail":"Not Found"}'
        if url.endswith("/get_server_info"):
            return 200, json.dumps({"model_path": "/models/x",
                                    "max_total_num_tokens": 1000, "version": "0.1"})
        return None, ""

    monkeypatch.setattr(vllm_mod, "_fetch_text", fake_fetch)
    out = vllm_mod.fetch_status({"api_base": "http://x:8888"}, [], {})
    assert out["reachable"] is True
    assert out["engine"]["id"] == "sglang"
    assert out["metrics_available"] is False
    assert "--enable-metrics" in out["metrics_note"]


def test_head_cfg_falls_back_to_role_head():
    """head_device 改名后没同步时，靠 role=head 兜底，否则 SSH 状态查询静默失效。"""
    devices = [{"id": "spark02", "role": "worker"},
               {"id": "fq-dgx-01", "role": "head"}]
    got = vllm_mod._head_cfg_of({"head_device": "spark01"}, devices)
    assert got["id"] == "fq-dgx-01"


# ---------- 控制方式选择（systemd / 脚本直控 / 未授权） ----------

def test_control_plan_systemd_when_authorized():
    plan = unit_control_plan({"unit": "dspark-vllm.service"}, True)
    assert plan["mode"] == "systemd" and plan["authorized"] is True
    assert plan["cmd_template"].format(action="stop") == "sudo systemctl stop dspark-vllm.service"


def test_control_plan_unknown_auth_still_allows_systemd():
    """预检没结果（SSH 抖动）不能把控制判死，按 systemd 直控放行。"""
    plan = unit_control_plan({"unit": "dspark-vllm.service"}, None)
    assert plan["authorized"] is True and plan["mode"] == "systemd"
    assert "未知" in plan["note"]


def test_control_plan_script_fallback_when_not_in_sudoers():
    """dsv41.service 这类未进 sudoers 但有自带脚本的服务 → 脚本直控（免 root）。"""
    unit = {"unit": "dsv41.service", "script_dir": "/home/fuqiang/dsv41-3xspark",
            "script": "svc.sh"}
    plan = unit_control_plan(unit, False)
    assert plan["mode"] == "script" and plan["authorized"] is True
    assert plan["cmd_template"].format(action="start") == \
        "cd /home/fuqiang/dsv41-3xspark && ./svc.sh start"


def test_control_plan_unusable_without_auth_or_script():
    plan = unit_control_plan({"unit": "dsv41.service"}, False)
    assert plan["authorized"] is False and plan["cmd_template"] == ""
    assert "sudoers" in plan["note"]


# ---------- 端到端：dsv41（SGLang）这类服务的发现与控制 ----------

DSV41_UNIT = """\
# /etc/systemd/system/dsv41.service
[Unit]
Description=DeepSeek-V4.1-Flash 3x DGX Spark service

[Service]
Type=oneshot
RemainAfterExit=yes
User=fuqiang
WorkingDirectory=/home/fuqiang/dsv41-3xspark
ExecStart=/home/fuqiang/dsv41-3xspark/svc-boot.sh
ExecStop=/usr/bin/env bash -lc 'cd /home/fuqiang/dsv41-3xspark && ./svc.sh stop'

[Install]
WantedBy=multi-user.target
"""

DSV41_ENV = "BASE_IMAGE=lmsysorg/sglang:dev-dsv41\nIMAGE=dsv41-3xspark:local\nPORT=8888\n"


def _dsv41_remote(monkeypatch, sudoers: str):
    """假 head 机：只有一个 dsv41.service（SGLang），sudoers 由参数控制。"""
    from dgx_monitor.ssh import SSHResult
    calls: list[str] = []

    def run(host, cmd, timeout=60, **kw):
        calls.append(cmd)
        if cmd.startswith("systemctl list-unit-files") and "dsv41" in cmd:
            return SSHResult(0, "dsv41.service   enabled  enabled\n\n1 unit files listed.\n", "")
        if cmd.startswith("systemctl list-unit-files"):
            return SSHResult(0, "", "")
        if cmd.startswith("systemctl is-active"):
            return SSHResult(0, "active", "")
        if cmd.startswith("systemctl cat "):
            return SSHResult(0, DSV41_UNIT, "")
        if cmd.startswith("cat "):
            return SSHResult(0, DSV41_ENV, "")
        if cmd.startswith("ls ") and "svc.sh" in cmd:
            return SSHResult(0, "/home/fuqiang/dsv41-3xspark/svc.sh", "")
        if cmd.startswith("sudo -n -l"):
            return SSHResult(0, sudoers, "")
        return SSHResult(0, "", "")

    monkeypatch.setattr("dgx_monitor.ssh.run", run)
    monkeypatch.setattr("dgx_monitor.discover._http_get_json", lambda *a, **k: None)
    return calls


def test_catalog_discovers_dsv41_and_marks_sglang(monkeypatch):
    """默认 pattern 必须覆盖 dsv41*（当前真正在跑的服务），并标出 SGLang 引擎。"""
    from dgx_monitor import discover
    _dsv41_remote(monkeypatch, "(ALL) NOPASSWD: /usr/bin/systemctl start dspark-vllm.service")
    cfg = {"vllm": {"head_device": "fq-dgx-01", "api_base": "http://192.168.0.86:8888"}}
    out = discover.build_catalog({"id": "fq-dgx-01"}, {"batch_mode": True}, cfg)
    assert [u["unit"] for u in out["units"]] == ["dsv41.service"]
    assert out["engine"]["id"] == "sglang"
    assert out["units"][0]["engine"] == "sglang"
    # 自带脚本可供 systemd 未授权时回退
    assert out["units"][0]["script"] == "svc.sh"
    assert out["units"][0]["script_dir"] == "/home/fuqiang/dsv41-3xspark"


def test_vllm_control_falls_back_to_service_script(monkeypatch):
    """dsv41.service 没进 sudoers → 启停改用 ./svc.sh，而不是报失败。"""
    from dgx_monitor.control import TaskManager, vllm_control
    calls = _dsv41_remote(
        monkeypatch, "(ALL) NOPASSWD: /usr/bin/systemctl start dspark-vllm.service")
    cfg = {"vllm": {"head_device": "fq-dgx-01", "api_base": "http://192.168.0.86:8888"}}
    devices = [{"id": "fq-dgx-01", "role": "head", "alias": "fq-dgx-01.local"}]
    tid, err = vllm_control(cfg, devices, {"batch_mode": True}, "start", TaskManager())
    assert err is None and tid is not None
    assert any(c.startswith("cd /home/fuqiang/dsv41-3xspark") and "svc.sh start" in c
               for c in calls)
    # 未授权时不该再发 sudo systemctl
    assert not any("sudo systemctl start dsv41.service" == c for c in calls)
