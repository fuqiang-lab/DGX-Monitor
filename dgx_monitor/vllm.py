"""vLLM 状态监控：/health、/version、/v1/models、/metrics(Prometheus) 解析。

优先直连 head 机局域网 API；直连失败时通过 SSH 在 head 机本地 curl 兜底，
保证面板总能看到真实状态（SSH 管理通道比 vLLM 更可靠）。
其中「正在运行的模型档案」（模型 id / 检查点路径 root / 上下文长度 max_model_len）
来自 /v1/models 实时响应——面板展示运行模型不再依赖手填配置。
"""
from __future__ import annotations

import json
import re
import time

import requests

from . import discover
from . import ssh

# Prometheus 指标名 -> 输出键
_GAUGE_KEYS = {
    "vllm:num_requests_running": "running",
    "vllm:num_requests_waiting": "waiting",
    "vllm:num_requests_swapped": "swapped",
    "vllm:gpu_cache_usage_perc": "gpu_cache_pct",
    "vllm:kv_cache_usage_perc": "kv_cache_pct",
    "vllm:cpu_cache_usage_perc": "cpu_cache_pct",
    "vllm:num_preemptions_total": "preemptions_total",
    "vllm:prompt_tokens_total": "prompt_tokens_total",
    "vllm:generation_tokens_total": "generation_tokens_total",
    "vllm:prefix_cache_queries_total": "prefix_queries_total",
    "vllm:prefix_cache_hits_total": "prefix_hits_total",
    # 完成请求总数（counter，含正常结束与中途取消）
    "vllm:request_success_total": "success_total",
}
_HISTOGRAM_SUM = {
    "vllm:time_to_first_token_seconds_sum": "ttft_sum",
    "vllm:e2e_request_latency_seconds_sum": "e2e_sum",
    # 每输出 token 耗时（解码吞吐的反向指标，越小越好）
    "vllm:time_per_output_token_seconds_sum": "tpot_sum",
    # 请求排队 / 推理阶段耗时（不含排队）
    "vllm:request_queue_time_seconds_sum": "queue_sum",
    "vllm:request_inference_time_seconds_sum": "infer_sum",
    # 每请求输入 / 生成 token 数（平均请求体量）
    "vllm:request_prompt_tokens_sum": "req_prompt_sum",
    "vllm:request_generation_tokens_sum": "req_gen_sum",
}
_HISTOGRAM_COUNT = {
    "vllm:time_to_first_token_seconds_count": "ttft_count",
    "vllm:e2e_request_latency_seconds_count": "e2e_count",
    "vllm:time_per_output_token_seconds_count": "tpot_count",
    "vllm:request_queue_time_seconds_count": "queue_count",
    "vllm:request_inference_time_seconds_count": "infer_count",
    "vllm:request_prompt_tokens_count": "req_prompt_count",
    "vllm:request_generation_tokens_count": "req_gen_count",
}

# 直方图 (sum, count) -> 平均值键；count>0 时自动计算 sum/count
_HISTOGRAM_AVG = [
    ("ttft_sum", "ttft_count", "ttft_avg"),
    ("e2e_sum", "e2e_count", "e2e_avg"),
    ("tpot_sum", "tpot_count", "tpot_avg"),
    ("queue_sum", "queue_count", "queue_avg"),
    ("infer_sum", "infer_count", "infer_avg"),
    ("req_prompt_sum", "req_prompt_count", "req_prompt_avg"),
    ("req_gen_sum", "req_gen_count", "req_gen_avg"),
]

_LINE_RE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)\{?[^}]*\}?\s+([0-9.eE+-]+)$")


def parse_metrics(text: str) -> dict:
    out: dict = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _LINE_RE.match(line)
        if not m:
            continue
        name, val = m.group(1), m.group(2)
        try:
            fval = float(val)
        except ValueError:
            continue
        if name in _GAUGE_KEYS:
            out[_GAUGE_KEYS[name]] = fval
        elif name in _HISTOGRAM_SUM:
            out[_HISTOGRAM_SUM[name]] = fval
        elif name in _HISTOGRAM_COUNT:
            out[_HISTOGRAM_COUNT[name]] = fval
    for sum_key, count_key, avg_key in _HISTOGRAM_AVG:
        if out.get(count_key):
            out[avg_key] = round(out[sum_key] / out[count_key], 4)
    # Prefix 缓存命中率（%）：hits / queries，来自两个单调计数器
    if out.get("prefix_queries_total"):
        out["prefix_hit_rate"] = round(
            out["prefix_hits_total"] / out["prefix_queries_total"] * 100, 1)
    return out


def _fetch_text(url: str, api_key: str | None = None, timeout: int = 5):
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        r = requests.get(url, timeout=timeout, headers=headers)
        return r.status_code, r.text
    except requests.RequestException:
        return None, ""


def _head_cfg_of(cfg: dict, devices: list[dict]) -> dict | None:
    head_id = cfg.get("head_device")
    for d in devices:
        if d["id"] == head_id:
            return d
    return None


def fetch_status(cfg: dict, devices: list[dict], ssh_cfg: dict) -> dict:
    base = cfg.get("api_base", "").rstrip("/")
    api_key = cfg.get("api_key") or ""
    out = {
        "reachable": False,
        "health": None,
        "version": None,
        "model": cfg.get("model", ""),
        # 实时模型档案：/v1/models data 白名单字段（id/root/max_model_len/owned_by/created）
        "models": [],
        "metrics": {},
        "source": "",
        "error": "",
        "ts": time.time(),
    }

    # 1) 直连局域网 API（/health 免鉴权；/v1/models 需鉴权）
    code, _ = _fetch_text(f"{base}/health")
    if code == 200:
        out["reachable"] = True
        out["health"] = 200
        out["source"] = "lan"
        _, vtext = _fetch_text(f"{base}/version")
        if vtext.strip():
            try:
                out["version"] = json.loads(vtext).get("version", vtext.strip())
            except (ValueError, AttributeError):
                out["version"] = vtext.strip()
        mcode, mtext = _fetch_text(f"{base}/metrics")
        if mcode == 200:
            out["metrics"] = parse_metrics(mtext)
        # 实时模型档案（尽力而为）：首个模型 id 作为当前运行模型，覆盖配置旧值
        models = discover.fetch_api_models(base, api_key)
        if models:
            out["models"] = models
            out["model"] = models[0].get("id", out["model"])
        return out

    # 2) SSH 兜底：在 head 机本地 curl（127.0.0.1 必达）
    head_cfg = _head_cfg_of(cfg, devices)
    if head_cfg:
        res = ssh.run(
            head_cfg,
            "curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://127.0.0.1:8888/health",
            timeout=15, connect_timeout=int(ssh_cfg.get("connect_timeout", 8)),
            batch_mode=bool(ssh_cfg.get("batch_mode", True)),
        )
        if res.ok and res.text.strip() == "200":
            out["reachable"] = True
            out["health"] = 200
            out["source"] = "ssh"
            res2 = ssh.run(
                head_cfg,
                "curl -s http://127.0.0.1:8888/metrics",
                timeout=20, connect_timeout=int(ssh_cfg.get("connect_timeout", 8)),
                batch_mode=bool(ssh_cfg.get("batch_mode", True)),
            )
            if res2.ok and res2.stdout:
                out["metrics"] = parse_metrics(res2.stdout)
            models = discover.fetch_api_models_ssh(head_cfg, ssh_cfg, api_key)
            if models:
                out["models"] = models
                out["model"] = models[0].get("id", out["model"])
            return out
        out["error"] = f"直连失败，SSH 兜底 health={res.text.strip() or '不可达'}"
    else:
        out["error"] = f"直连失败（HTTP {code}），且未配置 head 设备别名"
    return out
