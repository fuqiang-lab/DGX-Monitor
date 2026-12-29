"""非 SGLang 服务（自研 spark-engine）的引擎识别、指标口径与运行服务名回归。"""
import json

import pytest

from dgx_monitor import discover
from dgx_monitor import engine as engine_mod
from dgx_monitor import vllm as vllm_mod

from fake_remote import FakeRemote, SSH_CFG, install


SPARK_SPARSE_METRICS = """\
glm53_engine_stats_up{model_name="DeepSeek-V4.1-Flash-1214",engine="0"} 1
vllm:prefix_cache_hits_total{model_name="DeepSeek-V4.1-Flash-1214"} 30
vllm:prefix_cache_queries_total{model_name="DeepSeek-V4.1-Flash-1214"} 120
vllm:num_requests_running{model_name="DeepSeek-V4.1-Flash-1214",engine="0"} 2
vllm:num_requests_waiting{model_name="DeepSeek-V4.1-Flash-1214",engine="0"} 1
"""

SPARK_FULL_METRICS = """\
# HELP vllm:kv_cache_usage_perc KV-cache usage (0..1).
# TYPE vllm:kv_cache_usage_perc gauge
vllm:kv_cache_usage_perc{model_name="m",engine="0"} 0.42
vllm:num_requests_running{model_name="m",engine="0"} 2
vllm:num_requests_waiting{model_name="m",engine="0"} 1
vllm:prompt_tokens_total{model_name="m",engine="0"} 1000
vllm:generation_tokens_total{model_name="m",engine="0"} 200
vllm:prefix_cache_queries_total{model_name="m",engine="0"} 400
vllm:prefix_cache_hits_total{model_name="m",engine="0"} 100
vllm:request_success_total{model_name="m",engine="0",finished_reason="stop"} 7
vllm:request_success_total{model_name="m",engine="0",finished_reason="length"} 3
glm53_requests_total{model_name="m",engine="0"} 11
vllm:time_to_first_token_seconds_sum{model_name="m",engine="0"} 9
vllm:time_to_first_token_seconds_count{model_name="m",engine="0"} 10
vllm:inter_token_latency_seconds_sum{model_name="m",engine="0"} 4
vllm:inter_token_latency_seconds_count{model_name="m",engine="0"} 200
vllm:request_prefill_time_seconds_sum{model_name="m",engine="0"} 6
vllm:request_prefill_time_seconds_count{model_name="m",engine="0"} 10
vllm:request_decode_time_seconds_sum{model_name="m",engine="0"} 14
vllm:request_decode_time_seconds_count{model_name="m",engine="0"} 10
vllm:request_queue_time_seconds_sum{model_name="m",engine="0"} 2
vllm:request_queue_time_seconds_count{model_name="m",engine="0"} 10
vllm:request_prompt_tokens_sum{model_name="m",engine="0"} 1000
vllm:request_prompt_tokens_count{model_name="m",engine="0"} 10
vllm:request_generation_tokens_sum{model_name="m",engine="0"} 200
vllm:request_generation_tokens_count{model_name="m",engine="0"} 10
"""

SPARK_UNIT = """\
# /etc/systemd/system/spark-engine.service
[Unit]
Description=spark-engine DeepSeek-V4.1-Flash-1214 TP3 (independent from SGLang)

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/opt/spark-engine/ops/sparkctl.sh start
"""

SPARK_WATCHDOG_UNIT = """\
# /etc/systemd/system/spark-engine-watchdog.service
[Unit]
Description=spark-engine TP3 health watchdog (whole-cluster restart)

[Service]
Type=oneshot
ExecStart=/usr/local/bin/spark-engine-watchdog.sh
"""

DSV41_INACTIVE_UNIT = """\
# /etc/systemd/system/dsv41.service
[Unit]
Description=SGLang DeepSeek-V4.1-Flash service

[Service]
Type=oneshot
ExecStart=/home/fuqiang/dsv41-3xspark/svc-boot.sh
"""


def test_spark_engine_spec_and_detection():
    assert engine_mod.engine_spec("spark-engine")["label"] == "spark-engine"
    assert engine_mod.engine_from_metrics_text(SPARK_SPARSE_METRICS) == "spark-engine"
    # 否定句里的 SGLang 不能把 spark-engine 错判成 SGLang
    assert engine_mod.normalized_engine_id(
        "spark-engine ... (independent from SGLang)") == "spark-engine"
    assert engine_mod.normalized_engine_id("independent from SGLang") == \
        engine_mod.DEFAULT_ENGINE_ID
    # 普通 vLLM/SGLang 判定不受影响
    assert engine_mod.engine_from_metrics_text(
        "vllm:num_requests_running{model_name='x'} 1\n") == "vllm"
    assert engine_mod.engine_from_metrics_text(
        "sglang:num_running_reqs{engine='0'} 1\n") == "sglang"


def test_parse_metrics_spark_engine_values():
    m = vllm_mod.parse_metrics(SPARK_FULL_METRICS)
    assert m["running"] == 2 and m["waiting"] == 1
    # 0~1 比率换算为百分比：0.42 -> 42.0（不是 0.42 %）
    assert m["kv_cache_pct"] == 42.0
    assert m["prompt_tokens_total"] == 1000
    assert m["generation_tokens_total"] == 200
    assert m["prefix_hit_rate"] == 25.0
    # 完成请求只取 vllm:request_success_total 的拆分和，不与 glm53_requests_total 双计
    assert m["success_total"] == 10
    # 新版/自研引擎的指标别名
    assert m["ttft_avg"] == 0.9
    assert m["tpot_avg"] == 0.02                 # inter_token_latency_seconds
    assert m["infer_avg"] == 2.0                 # prefill + decode 均值
    assert m["queue_avg"] == 0.2
    assert m["req_prompt_avg"] == 100
    assert m["req_gen_avg"] == 20


def test_parse_metrics_spark_sparse_only_exposes_available_fields():
    m = vllm_mod.parse_metrics(SPARK_SPARSE_METRICS)
    assert m["running"] == 2 and m["waiting"] == 1
    assert m["prefix_hit_rate"] == 25.0
    # 没有暴露的指标保持缺失（前端显示 -），不能凭空造数
    assert "prompt_tokens_total" not in m
    assert "generation_tokens_total" not in m
    assert "kv_cache_pct" not in m


def test_old_default_pattern_still_discovers_spark_engine(monkeypatch):
    """旧 config 里保存的 dspark-*,dsv41* 升级后也要能发现 spark-engine.service。"""
    assert "spark-engine*" in discover.split_patterns("dspark-*,dsv41*")
    remote = FakeRemote(active={
        "spark-engine.service": "active",
        "spark-engine-watchdog.service": "active",
    })
    remote.extra_units["spark-engine.service"] = SPARK_UNIT
    remote.extra_units["spark-engine-watchdog.service"] = SPARK_WATCHDOG_UNIT
    remote.extra_units["dsv41.service"] = DSV41_INACTIVE_UNIT
    install(monkeypatch, remote)
    cfg = {
        "devices": [{"id": "spark01", "role": "head", "alias": "DGX-Spark01"}],
        "ssh": SSH_CFG,
        "vllm": {"head_device": "spark01",
                 "api_base": "http://192.168.1.101:8899",
                 "unit_pattern": "dspark-*,dsv41*"},
    }
    out = discover.build_catalog(cfg["devices"][0], SSH_CFG, cfg)
    by_unit = {u["unit"]: u for u in out["units"]}
    assert "spark-engine.service" in by_unit
    assert by_unit["spark-engine.service"]["active"] == "active"
    assert by_unit["spark-engine.service"]["engine"] == "spark-engine"
    assert by_unit["dsv41.service"]["active"] == "inactive"
    assert by_unit["dsv41.service"]["engine"] == "sglang"
    # 运行服务是 spark-engine：目录级引擎不能被 inactive 的 SGLang 覆盖，
    # active_unit/service_name 也不能指到 watchdog
    assert out["active_unit"] == "spark-engine.service"
    assert out["service_name"] == "spark-engine"
    assert out["active_service"]["unit"] == "spark-engine.service"
    assert out["engine"]["id"] == "spark-engine"


def test_catalog_without_active_service_does_not_guess_from_inactive(monkeypatch):
    remote = FakeRemote(active={})
    remote.extra_units["dsv41.service"] = DSV41_INACTIVE_UNIT
    install(monkeypatch, remote)
    cfg = {
        "devices": [{"id": "spark01", "role": "head", "alias": "DGX-Spark01"}],
        "ssh": SSH_CFG,
        "vllm": {"head_device": "spark01",
                 "api_base": "http://192.168.1.101:8888"},
    }
    out = discover.build_catalog(cfg["devices"][0], SSH_CFG, cfg)
    assert out["active_unit"] == ""
    assert out["service_name"] == ""
    assert out["engine"]["id"] == engine_mod.DEFAULT_ENGINE_ID
