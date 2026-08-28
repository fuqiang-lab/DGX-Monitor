"""核心解析函数的单元测试（不依赖真实 SSH/网络）。"""
from dgx_monitor.collector import parse_probe
from dgx_monitor.vllm import parse_metrics

SAMPLE_PROBE = """===SYS===
fq-spark-01
up 1 day,  7:23
0.06 0.80 0.77 1/234 1234
20
===CPU===
%Cpu(s):  3.4 us,  2.1 sy,  0.0 ni, 93.5 id,  0.9 wa,  0.1 hi,  0.0 si,  0.0 st
===MEM===
              total        used        free      shared  buff/cache   available
Mem:   130000000000 110000000000  3000000000  3600000000 17000000000  14000000000
Swap:   16000000000  2600000000 13000000000
===GPU===
0, NVIDIA GB10, 50, 12, 45.6
26707, 98419 MiB
8123, 512 MiB
===DISK===
/  3900000000000  220000000000  3600000000000  7%
/srv  3900000000000  220000000000  3600000000000  7%
===NET===
enp1s0f0np0: 60163369 694004 0 0 0 0 0 0 658750114 899419 0 0 0 0 0 0
wlP9s9: 581816916 1342008 0 0 0 0 0 0 592731199 841463 0 0 0 0 0 0
===SVC===
active
VLLM_SUDO=ok
dspark-vllm-gx10-vllm-dspark-1\tUp 31 hours\tghcr.io/anemll/dspark-vllm-gx10:0.1.1
===PROC===
26707 root 24.6 3.3 VLLM::Worker_TP0
23924 root 6.8 0.5 VLLM::EngineCore
===END===
"""

SAMPLE_METRICS = """# HELP vllm:num_requests_running ...
# TYPE vllm:num_requests_running gauge
vllm:num_requests_running{engine="0",model_name="deepseek-v4-flash-0731"} 2.0
vllm:num_requests_waiting{engine="0",model_name="deepseek-v4-flash-0731"} 1.0
vllm:num_requests_swapped{engine="0",model_name="deepseek-v4-flash-0731"} 0.0
vllm:prompt_tokens_total{engine="0",model_name="deepseek-v4-flash-0731"} 74295355.0
vllm:generation_tokens_total{engine="0",model_name="deepseek-v4-flash-0731"} 418928.0
vllm:num_preemptions_total{engine="0",model_name="deepseek-v4-flash-0731"} 0.0
vllm:time_to_first_token_seconds_sum{engine="0",model_name="deepseek-v4-flash-0731"} 125.5
vllm:time_to_first_token_seconds_count{engine="0",model_name="deepseek-v4-flash-0731"} 483.0
vllm:e2e_request_latency_seconds_sum{engine="0",model_name="deepseek-v4-flash-0731"} 9000.25
vllm:e2e_request_latency_seconds_count{engine="0",model_name="deepseek-v4-flash-0731"} 483.0
vllm:time_per_output_token_seconds_sum{engine="0",model_name="deepseek-v4-flash-0731"} 12.3
vllm:time_per_output_token_seconds_count{engine="0",model_name="deepseek-v4-flash-0731"} 483.0
vllm:request_queue_time_seconds_sum{engine="0",model_name="deepseek-v4-flash-0731"} 30.25
vllm:request_queue_time_seconds_count{engine="0",model_name="deepseek-v4-flash-0731"} 483.0
vllm:request_inference_time_seconds_sum{engine="0",model_name="deepseek-v4-flash-0731"} 8000.5
vllm:request_inference_time_seconds_count{engine="0",model_name="deepseek-v4-flash-0731"} 483.0
vllm:request_prompt_tokens_sum{engine="0",model_name="deepseek-v4-flash-0731"} 74200000.0
vllm:request_prompt_tokens_count{engine="0",model_name="deepseek-v4-flash-0731"} 483.0
vllm:request_generation_tokens_sum{engine="0",model_name="deepseek-v4-flash-0731"} 410000.0
vllm:request_generation_tokens_count{engine="0",model_name="deepseek-v4-flash-0731"} 483.0
vllm:request_success_total{engine="0",model_name="deepseek-v4-flash-0731"} 481.0
vllm:gpu_cache_usage_perc{engine="0",model_name="deepseek-v4-flash-0731"} 0.42
"""


def test_parse_probe_sys():
    r = parse_probe(SAMPLE_PROBE)
    assert r["sys"]["hostname"] == "fq-spark-01"
    assert r["sys"]["cores"] == 20
    assert r["sys"]["load"].startswith("0.06")


def test_parse_probe_cpu():
    r = parse_probe(SAMPLE_PROBE)
    assert r["cpu"]["idle"] == 93.5
    assert r["cpu"]["pct"] == 6.5


def test_parse_probe_mem():
    r = parse_probe(SAMPLE_PROBE)
    assert r["mem"]["total"] == 130_000_000_000
    assert r["mem"]["used"] == 110_000_000_000
    assert r["mem"]["available"] == 14_000_000_000


def test_parse_probe_gpu():
    r = parse_probe(SAMPLE_PROBE)
    assert r["gpu"]["name"] == "NVIDIA GB10"
    assert r["gpu"]["temp"] == 50.0
    assert r["gpu"]["util"] == 12.0
    assert r["gpu"]["power"] == 45.6
    # 98419 + 512 MiB 汇总为 MiB
    assert r["gpu"]["mem_used"] == 98931


def test_parse_probe_disk_net_svc_proc():
    r = parse_probe(SAMPLE_PROBE)
    assert len(r["disk"]) == 1  # / 与 /srv 同分区，去重后保留第一个
    assert r["disk"][0]["pct"] == "7%"
    assert r["net"]["enp1s0f0np0"]["rx"] == 60163369
    assert r["net"]["wlP9s9"]["tx"] == 592731199
    assert r["services"]["vllm_active"] == "active"
    assert r["services"]["sudo_ok"] is True
    assert r["services"]["containers"][0]["name"] == "dspark-vllm-gx10-vllm-dspark-1"
    assert len(r["procs"]) == 2
    assert r["procs"][0]["cmd"] == "VLLM::Worker_TP0"


def test_parse_probe_worker_roll_managed():
    # worker 机 SVC 段：roll-managed + VLLM_ROLE=worker（不查 systemd，避免误报 inactive）
    worker_svc = "===SVC===\nroll-managed\nVLLM_ROLE=worker\nVLLM_SUDO=no\n" + \
        "dspark-vllm-gx10-vllm-dspark-1\tUp 31 hours\tghcr.io/anemll/dspark-vllm-gx10:0.1.1\n"
    text = worker_svc + "===PROC===\n26707 root 24.6 3.3 VLLM::Worker_TP0\n===END===\n"
    r = parse_probe(text)
    assert r["services"]["vllm_active"] is None        # 不再误报 inactive
    assert r["services"]["vllm_managed_by"] == "head"   # 由 head 统一管理
    assert r["services"]["worker"] is True
    assert r["services"]["containers"][0]["name"] == "dspark-vllm-gx10-vllm-dspark-1"


def test_build_probe_head_vs_worker():
    from dgx_monitor.collector import build_probe
    head = build_probe("head")
    assert "systemctl is-active dspark-vllm.service" in head
    assert "roll-managed" not in head
    worker = build_probe("worker")
    assert "roll-managed" in worker
    assert "VLLM_ROLE=worker" in worker
    assert "systemctl is-active" not in worker


def test_parse_probe_sudo_requires_password():
    r = parse_probe(SAMPLE_PROBE.replace("VLLM_SUDO=ok", "VLLM_SUDO=no"))
    assert r["services"]["sudo_ok"] is False
    assert r["services"]["vllm_active"] == "active"


def test_parse_probe_disk_dedup():
    # 同分区子挂载点（相同 size/used）只保留第一个
    r = parse_probe(SAMPLE_PROBE)
    assert len(r["disk"]) == 1
    assert r["disk"][0]["target"] == "/"


def test_parse_metrics():
    m = parse_metrics(SAMPLE_METRICS)
    assert m["running"] == 2.0
    assert m["waiting"] == 1.0
    assert m["swapped"] == 0.0
    assert m["prompt_tokens_total"] == 74295355.0
    assert m["generation_tokens_total"] == 418928.0
    assert m["preemptions_total"] == 0.0
    assert abs(m["ttft_avg"] - 125.5 / 483.0) < 1e-3
    assert abs(m["e2e_avg"] - 9000.25 / 483.0) < 1e-3


def test_parse_metrics_extended():
    """新增常见指标：TPOT/排队/推理均值、平均输入/生成长度、完成请求、GPU 缓存。"""
    m = parse_metrics(SAMPLE_METRICS)
    assert abs(m["tpot_avg"] - 12.3 / 483.0) < 1e-3
    assert abs(m["queue_avg"] - 30.25 / 483.0) < 1e-3
    assert abs(m["infer_avg"] - 8000.5 / 483.0) < 1e-3
    assert abs(m["req_prompt_avg"] - 74200000.0 / 483.0) < 1e-3
    assert abs(m["req_gen_avg"] - 410000.0 / 483.0) < 1e-3
    assert m["success_total"] == 481.0
    assert m["gpu_cache_pct"] == 0.42
    # 只有 sum 没有 count 的直方图不产生均值（不抛异常）
    assert "tpot_avg" not in parse_metrics(
        "vllm:time_per_output_token_seconds_sum{a=\"b\"} 1.0\n")


def test_parse_metrics_empty():
    assert parse_metrics("") == {}
    assert parse_metrics("# only comments\n# TYPE x gauge\n") == {}


def test_parse_hardware():
    text = (
        "===HARDWARE===\n"
        "tzone_acpitz:80600\n"
        "tzone_:104800\n"  # 空 type 噪声应忽略
        "hw_acpitz:80600\n"
        "hw_nvme:Composite:59850\n"
        "hw_mlx5:asic:71000\n"
        "hw_mt7925_phy0:64000\n"
        "fan:none\n"
        "===SVC===\nactive\n===PROC===\n26707 root 1 2 VLLM::Worker_TP0\n===END===\n"
    )
    r = parse_probe(text)
    hw = r["hardware"]
    assert hw["fan"] == "none"
    # 空 type 的 104800 忽略，acpitz 只有 68.0 与 66.9... 实际 acpitz 含 80.6(zone) + 80.6(hw)
    assert 80.6 in hw["temps"]["acpitz"]
    assert 104.8 not in hw["temps"].get("acpitz", [])
    # nvme/mlx5 label 剥离后归入设备名
    assert hw["temps"]["nvme"] == [59.85]
    assert hw["temps"]["mlx5"] == [71.0]
    assert hw["temps"]["mt7925_phy0"] == [64.0]
