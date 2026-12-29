"""推理服务状态监控：/health、/version、/v1/models、/metrics(Prometheus) 解析。

引擎无关：vLLM 与 SGLang 都提供 OpenAI 兼容接口与 Prometheus /metrics，
只是**指标前缀不同**（`vllm:` vs `sglang:`）。本模块把两套前缀映射到同一组
输出键，上层（面板、速率统计、持久化）拿到的是统一结构，再配合
dgx_monitor.engine 判定实际引擎并给出正确的展示名。

优先直连 head 机局域网 API；直连失败时通过 SSH 在 head 机本地 curl 兜底，
保证面板总能看到真实状态（SSH 管理通道比推理服务更可靠）。
其中「正在运行的模型档案」（模型 id / 检查点路径 root / 上下文长度 max_model_len）
来自 /v1/models 实时响应——面板展示运行模型不再依赖手填配置。
"""
from __future__ import annotations

import json
import re
import time

import requests

from . import discover
from . import engine as engine_mod
from . import ssh

# Prometheus 指标名 -> 输出键（vLLM 与 SGLang 两套前缀映射到同一组键）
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
    # ---- SGLang（前缀 sglang:，语义对齐到同一组输出键）----
    "sglang:num_running_reqs": "running",
    "sglang:num_waiting_reqs": "waiting",
    "sglang:num_queue_reqs": "waiting",
    "sglang:num_swapped_reqs": "swapped",
    "sglang:num_preemptions": "preemptions_total",
    "sglang:num_aborted_reqs": "aborted_total",
    "sglang:gen_throughput": "gen_throughput",
    "sglang:num_prompt_tokens_total": "prompt_tokens_total",
    "sglang:prompt_tokens_total": "prompt_tokens_total",
    "sglang:num_generation_tokens_total": "generation_tokens_total",
    "sglang:generation_tokens_total": "generation_tokens_total",
    "sglang:num_requests_total": "success_total",
    "sglang:request_success_total": "success_total",
    # SGLang 的 token_usage / cache_hit_rate 是 0~1 比率，见 parse_metrics 的换算
    "sglang:token_usage": "token_usage",
    "sglang:cache_hit_rate": "cache_hit_rate",
    # ---- spark-engine（自研引擎，HTTP 端兼容 vllm: 子集 + glm53_* 自有指标）----
    "glm53_engine_stats_up": "engine_stats_up",
    "glm53_requests_total": "glm53_requests_total",
    "glm53_kv_active_tokens": "kv_active_tokens",
    "glm53_kv_budget_tokens": "kv_budget_tokens",
}
_HISTOGRAM_SUM = {
    "vllm:time_to_first_token_seconds_sum": "ttft_sum",
    "vllm:e2e_request_latency_seconds_sum": "e2e_sum",
    # 每输出 token 耗时（解码吞吐的反向指标，越小越好）
    "vllm:time_per_output_token_seconds_sum": "tpot_sum",
    # 新版 vLLM / spark-engine 用 inter_token_latency_seconds 表示同一口径
    "vllm:inter_token_latency_seconds_sum": "tpot_sum",
    # 请求排队 / 推理阶段耗时（不含排队）
    "vllm:request_queue_time_seconds_sum": "queue_sum",
    "vllm:request_inference_time_seconds_sum": "infer_sum",
    # 新版 vLLM / spark-engine 把推理阶段拆成 prefill + decode 两个直方图
    "vllm:request_prefill_time_seconds_sum": "prefill_time_sum",
    "vllm:request_decode_time_seconds_sum": "decode_time_sum",
    # 每请求输入 / 生成 token 数（平均请求体量）
    "vllm:request_prompt_tokens_sum": "req_prompt_sum",
    "vllm:request_generation_tokens_sum": "req_gen_sum",
    # ---- SGLang ----
    "sglang:time_to_first_latency_seconds_sum": "ttft_sum",
    "sglang:e2e_request_latency_seconds_sum": "e2e_sum",
    # SGLang 的 TPOT 后缀是 seconds_secs（非 seconds），两种写法都收
    "sglang:time_per_output_token_seconds_secs_sum": "tpot_sum",
    "sglang:time_per_output_token_seconds_sum": "tpot_sum",
    "sglang:queue_time_seconds_sum": "queue_sum",
    "sglang:request_prompt_tokens_sum": "req_prompt_sum",
    "sglang:request_generation_tokens_sum": "req_gen_sum",
}
_HISTOGRAM_COUNT = {
    "vllm:time_to_first_token_seconds_count": "ttft_count",
    "vllm:e2e_request_latency_seconds_count": "e2e_count",
    "vllm:time_per_output_token_seconds_count": "tpot_count",
    "vllm:inter_token_latency_seconds_count": "tpot_count",
    "vllm:request_queue_time_seconds_count": "queue_count",
    "vllm:request_inference_time_seconds_count": "infer_count",
    "vllm:request_prefill_time_seconds_count": "prefill_time_count",
    "vllm:request_decode_time_seconds_count": "decode_time_count",
    "vllm:request_prompt_tokens_count": "req_prompt_count",
    "vllm:request_generation_tokens_count": "req_gen_count",
    # ---- SGLang ----
    "sglang:time_to_first_latency_seconds_count": "ttft_count",
    "sglang:e2e_request_latency_seconds_count": "e2e_count",
    "sglang:time_per_output_token_seconds_secs_count": "tpot_count",
    "sglang:time_per_output_token_seconds_count": "tpot_count",
    "sglang:queue_time_seconds_count": "queue_count",
    "sglang:request_prompt_tokens_count": "req_prompt_count",
    "sglang:request_generation_tokens_count": "req_gen_count",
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


#: 计数器类输出键：同一指标的多条 label 序列（如 request_success_total 的
#: finished_reason）必须**累加**才是总量，逐行覆盖会只剩最后一条。
_COUNTER_KEYS = {
    "prompt_tokens_total", "generation_tokens_total", "success_total",
    "preemptions_total", "aborted_total", "prefix_queries_total",
    "prefix_hits_total", "glm53_requests_total",
}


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
        key = _GAUGE_KEYS.get(name)
        if key is not None:
            if key in _COUNTER_KEYS:
                out[key] = out.get(key, 0.0) + fval
            else:
                # 瞬时量（running / 占用率）不能跨序列相加，保持「后者生效」
                out[key] = fval
            continue
        key = _HISTOGRAM_SUM.get(name) or _HISTOGRAM_COUNT.get(name)
        if key is not None:
            # sum/count 是观测值累加，多条 label 序列同样求和
            out[key] = out.get(key, 0.0) + fval
    for sum_key, count_key, avg_key in _HISTOGRAM_AVG:
        # count 存在而 sum 缺失（响应被截断/半截页面）时不能 KeyError：
        # 异常会冒到 fetch_status 之外，把「服务在线」误报成不可达。
        if out.get(count_key) and out.get(sum_key) is not None:
            out[avg_key] = round(out[sum_key] / out[count_key], 4)

    # 新版 vLLM / spark-engine 的「推理均值」：推理耗时拆成 prefill + decode 两个
    # 直方图（没有再发 request_inference_time_seconds）。每个完成请求在两个直方图
    # 各计一次，因此总耗时 = 两者 sum 之和、请求数取两者 count 的最大值。
    if (out.get("infer_avg") is None
            and out.get("prefill_time_sum") is not None
            and out.get("decode_time_sum") is not None):
        p_cnt = out.get("prefill_time_count") or 0
        d_cnt = out.get("decode_time_count") or 0
        total_cnt = max(p_cnt, d_cnt)
        if total_cnt:
            total = out["prefill_time_sum"] + out["decode_time_sum"]
            out["infer_sum"] = total
            out["infer_count"] = total_cnt
            out["infer_avg"] = round(total / total_cnt, 4)

    # 缓存占用口径统一成百分比：vLLM / spark-engine 的 kv_cache_usage_perc 是
    # 0~1 比率（1.0=100%），旧版/测试样本里有直接给百分数（>1）的写法。
    # 不做换算会把 0.42 显示成「0.42 %」（实际 42%）——非 SGLang 引擎下
    # 「各项监测参数显示错误」的来源之一。>1 视为已是百分数，原样保留。
    # 注：gpu_cache_pct 保持 parse_metrics 的原始值契约（逗号测试锁死 0.42），
    # 前端展示占用百分比时同样做 0~1 → % 换算（fmtCachePct）。
    val = out.get("kv_cache_pct")
    if val is not None and 0.0 <= val <= 1.0:
        out["kv_cache_pct"] = round(val * 100, 1)
    # 没有 kv_cache_usage_perc 时，可由 spark-engine 的 KV token 计数估算占用
    if (out.get("kv_cache_pct") is None
            and out.get("kv_budget_tokens")
            and out.get("kv_active_tokens") is not None):
        out["kv_cache_pct"] = round(
            out["kv_active_tokens"] / out["kv_budget_tokens"] * 100, 1)

    # Prefix 缓存命中率（%）：hits / queries，来自两个单调计数器。
    # queries=0（服务刚启动/还没有前缀查询）时命中率记 0.0%，而不是留空：
    # spark-engine 启动后就已暴露这两个计数，面板显示 - 会让人误以为没取到。
    if out.get("prefix_queries_total") is not None:
        q = out["prefix_queries_total"]
        out["prefix_hit_rate"] = round(
            out.get("prefix_hits_total", 0.0) / q * 100, 1) if q else 0.0
    elif out.get("cache_hit_rate") is not None:
        # SGLang 直接给出 0~1 的 cache_hit_rate，换算成与 vLLM 一致的百分比口径
        out["prefix_hit_rate"] = round(out["cache_hit_rate"] * 100, 1)
    # KV 缓存占用：SGLang 用 token_usage（0~1）表达，换算成与 vLLM 一致的百分比口径
    if out.get("kv_cache_pct") is None and out.get("token_usage") is not None:
        out["kv_cache_pct"] = round(out["token_usage"] * 100, 1)
    # 完成请求：spark-engine 只发 glm53_requests_total 时回退到它；
    # 两者同时存在时以 vllm:request_success_total（带 finished_reason 拆分）为准，
    # 不能相加——那是同一批完成请求的两套计数。
    if out.get("success_total") is None and out.get("glm53_requests_total") is not None:
        out["success_total"] = out["glm53_requests_total"]
    return out


def _fetch_text(url: str, api_key: str | None = None, timeout: int = 5):
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        r = requests.get(url, timeout=timeout, headers=headers)
        return r.status_code, r.text
    except requests.RequestException:
        return None, ""


#: SSH 兜底时 curl 追加在 stdout 末尾的状态码标记（正文里不会出现）
_SSH_CODE_MARKER = "__DGXM_HTTP_CODE__"


def _fetch_ssh_text(head_cfg: dict, ssh_cfg: dict, url: str,
                    timeout: int = 20) -> tuple[int | None, str]:
    """在 head 机本地 curl，返回 (HTTP 状态码, 响应体)。

    必须显式取状态码：`curl` 不带 `-f` 时 **404 的响应体也走 stdout、退出码也是 0**，
    只判断「命令成功且输出非空」会把 404 的错误体当成指标数据。本项目实际跑
    SGLang，`/metrics` 默认就是 404——那样面板会显示一堆 "-" 却不提示
    「指标未启用」，用户只能以为面板坏了。
    """
    cmd = f"curl -s -m 8 -w '{_SSH_CODE_MARKER}%{{http_code}}' {url}"
    res = ssh.run(head_cfg, cmd, timeout=timeout,
                  connect_timeout=int(ssh_cfg.get("connect_timeout", 8)),
                  batch_mode=bool(ssh_cfg.get("batch_mode", True)))
    if not res.ok:
        return None, ""
    text = res.stdout or res.output or ""
    idx = text.rfind(_SSH_CODE_MARKER)
    if idx < 0:
        return None, text
    body = text[:idx]
    try:
        return int(text[idx + len(_SSH_CODE_MARKER):].strip()), body
    except ValueError:
        return None, body


def _probe_version(base: str) -> tuple[str | None, str]:
    """尽力探测引擎版本，返回 (版本号, 探测来源)。

    拿不到就返回 (None, "")——绝不能把错误响应体（如 404 的
    `{"detail":"Not Found"}`）当版本号返回。
    vLLM 有 `/version`；SGLang 没有该端点，但提供 `/get_server_info`。
    """
    for path in ("/version", "/get_server_info"):
        code, text = _fetch_text(f"{base}{path}")
        if code != 200 or not (text or "").strip():
            continue
        try:
            data = json.loads(text)
        except ValueError:
            return text.strip()[:80], path
        if isinstance(data, dict):
            for key in ("version", "Version", "sglang_version"):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip(), path
            # /get_server_info 可能是 {"version": {...}} 之外的结构，继续尝试下一个端点
            continue
    return None, ""


def _metrics_note(code, engine_spec: dict) -> str:
    """/metrics 取不到时给用户的可行动说明（不同引擎的原因与修法不同）。"""
    who = (engine_spec or {}).get("label") or "该服务"
    if code == 404:
        if (engine_spec or {}).get("id") == "sglang":
            return (f"{who} 未暴露 /metrics（HTTP 404）：SGLang 需以 "
                    f"`--enable-metrics` 启动才有 Prometheus 指标，本卡片运行指标不可用")
        return f"{who} 未暴露 /metrics（HTTP 404），运行指标不可用"
    if code is None:
        return f"未能读取 {who} 的 /metrics，运行指标不可用"
    return f"{who} 的 /metrics 不可读（HTTP {code}），运行指标不可用"


def _probe_engine_live(base: str, metrics_text: str) -> tuple[dict, str]:
    """服务在线时的引擎判定：/metrics 前缀 → /get_server_info → /version。"""
    eid = engine_mod.engine_from_metrics_text(metrics_text)
    if eid != engine_mod.DEFAULT_ENGINE_ID:
        spec = dict(engine_mod.engine_spec(eid))
        spec["evidence"] = "/metrics 指标前缀"
        return spec, metrics_text

    code, text = _fetch_text(f"{base}/get_server_info")
    if code == 200 and (text or "").strip():
        try:
            info = json.loads(text)
        except ValueError:
            info = None
        eid = engine_mod.engine_from_server_info(info)
        if eid != engine_mod.DEFAULT_ENGINE_ID:
            spec = dict(engine_mod.engine_spec(eid))
            spec["evidence"] = "/get_server_info 特征字段"
            return spec, text

    vcode, vtext = _fetch_text(f"{base}/version")
    if vcode == 200 and (vtext or "").strip():
        spec = dict(engine_mod.engine_spec("vllm"))
        spec["evidence"] = "/version 可用（SGLang 无此端点）"
        return spec, ""
    return dict(engine_mod.engine_spec(engine_mod.DEFAULT_ENGINE_ID)), ""


def head_cfg_of(cfg: dict, devices: list[dict]) -> dict | None:
    """定位 head 设备：vllm.head_device 优先，缺失/改名时回退第一个 role=head。

    **这是全项目唯一的 head 判定入口**（vllm.fetch_status、control 控制路径、
    app 的指标落盘与日志接口都调它）。历史上有四处各写一份，其中两处直接用
    裸 `head_device`：设备 id 改名后配置没同步时，面板数据正常（有兜底），
    但 vLLM 指标会被写到一个不存在的设备 id 下、日志接口直接 400。
    """
    head_id = cfg.get("head_device")
    for d in devices:
        if d.get("id") == head_id:
            return d
    for d in devices:
        if d.get("role") == "head":
            return d
    return None


def fetch_status(cfg: dict, devices: list[dict], ssh_cfg: dict) -> dict:
    base = cfg.get("api_base", "").rstrip("/")
    api_key = cfg.get("api_key") or ""
    # engine 判定的静态兜底需要看到完整配置结构（detect_engine 读 cfg["vllm"]）
    full_cfg = {"vllm": cfg}
    out = {
        "reachable": False,
        "health": None,
        "version": None,
        "model": cfg.get("model", ""),
        # 实时模型档案：/v1/models data 白名单字段（id/root/max_model_len/owned_by/created）
        "models": [],
        "metrics": {},
        # 实际引擎（vLLM / SGLang / 未知）：前端标题与指标文案据此显示，见 engine.py
        "engine": dict(engine_mod.engine_spec(engine_mod.DEFAULT_ENGINE_ID)),
        # /metrics 是否可用：SGLang 默认不暴露 Prometheus（需 --enable-metrics），
        # 此时卡片指标必然全空——必须明确告诉用户原因，而不是留一堆 "-"。
        "metrics_available": False,
        "metrics_note": "",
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
        mcode, mtext = _fetch_text(f"{base}/metrics")
        # 引擎判定优先用实时指标前缀，其次 /get_server_info、/version
        spec, _ = _probe_engine_live(base, mtext if mcode == 200 else "")
        if spec["id"] == engine_mod.DEFAULT_ENGINE_ID:
            spec = engine_mod.detect_engine(base, full_cfg)
        out["engine"] = spec
        # note 需要知道引擎种类（SGLang 的修法是加 --enable-metrics），故放在判定之后
        if mcode == 200 and (mtext or "").strip():
            out["metrics"] = parse_metrics(mtext)
            out["metrics_available"] = True
        else:
            out["metrics_note"] = _metrics_note(mcode, spec)
        # 版本：SGLang 没有 /version（会返回 404 + {"detail":"Not Found"}），
        # 因此必须先看状态码；拿不到再兜底 /get_server_info。
        # 注意不能只判断"响应体非空"——否则会把 404 的错误体当成版本号显示出来。
        ver, _src = _probe_version(base)
        out["version"] = ver
        # 实时模型档案（尽力而为）：首个模型 id 作为当前运行模型，覆盖配置旧值
        models = discover.fetch_api_models(base, api_key)
        if models:
            out["models"] = models
            out["model"] = models[0].get("id", out["model"])
        return out

    # 2) SSH 兜底：在 head 机本地 curl（端口跟随 api_base，不再写死 8888）
    head_cfg = head_cfg_of(cfg, devices)
    local = discover.local_http_base(cfg.get("api_base", ""))
    if head_cfg:
        res = ssh.run(
            head_cfg,
            f"curl -s -o /dev/null -w '%{{http_code}}' --max-time 5 {local}/health",
            timeout=15, connect_timeout=int(ssh_cfg.get("connect_timeout", 8)),
            batch_mode=bool(ssh_cfg.get("batch_mode", True)),
        )
        if res.ok and res.text.strip() == "200":
            out["reachable"] = True
            out["health"] = 200
            out["source"] = "ssh"
            # 与直连分支对齐：只有 HTTP 200 才算「指标可用」。404 的响应体
            # （SGLang 未开 --enable-metrics）不能当数据，否则「指标未启用」的
            # 提示会静默消失，面板只剩一堆 '-'。
            mcode, mtext = _fetch_ssh_text(head_cfg, ssh_cfg, f"{local}/metrics")
            # SSH 兜底路径：用抓到的 metrics 文本判定引擎，抓不到则静态兜底
            spec = engine_mod.detect_engine(
                base, full_cfg, metrics_text=mtext if mcode == 200 else "")
            out["engine"] = spec
            if mcode == 200 and mtext.strip():
                out["metrics"] = parse_metrics(mtext)
                out["metrics_available"] = True
            else:
                out["metrics_note"] = _metrics_note(mcode, spec)
            out["version"] = _probe_ssh_version(head_cfg, ssh_cfg, local)
            models = discover.fetch_api_models_ssh(head_cfg, ssh_cfg, api_key,
                                                   cfg.get("api_base", ""))
            if models:
                out["models"] = models
                out["model"] = models[0].get("id", out["model"])
            return out
        out["error"] = f"直连失败，SSH 兜底 health={res.text.strip() or '不可达'}"
        # 服务没起来也要显示正确引擎名：走配置/镜像名的静态兜底
        out["engine"] = engine_mod.detect_engine(base, full_cfg)
    else:
        out["error"] = f"直连失败（HTTP {code}），且未配置 head 设备别名"
        out["engine"] = engine_mod.detect_engine(base, full_cfg)
    return out


def _probe_ssh_version(head_cfg: dict, ssh_cfg: dict,
                       local_base: str = "http://127.0.0.1:8888") -> str | None:
    """SSH 兜底取版本：SGLang 走 /get_server_info，vLLM 走 /version。"""
    cmd = (
        "for p in /version /get_server_info; do "
        f"out=$(curl -s -m 5 -w '\\n%{{http_code}}' {local_base}$p 2>/dev/null); "
        "code=$(printf '%s' \"$out\" | tail -n1); "
        "body=$(printf '%s' \"$out\" | sed '$d'); "
        "if [ \"$code\" = \"200\" ]; then printf '%s' \"$body\"; break; fi; "
        "done"
    )
    res = ssh.run(head_cfg, cmd, timeout=20,
                  connect_timeout=int(ssh_cfg.get("connect_timeout", 8)),
                  batch_mode=bool(ssh_cfg.get("batch_mode", True)))
    text = (res.stdout or res.output or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return text[:80]
    if isinstance(data, dict):
        for key in ("version", "Version", "sglang_version"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None
