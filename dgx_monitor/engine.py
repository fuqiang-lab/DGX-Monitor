"""推理引擎抽象：识别当前 head 机实际运行的是哪种 LLM 引擎，并给出统一展示名。

为什么需要它
------------
面板最初是为 vLLM 写的，所有文案（卡片标题「🧠 vLLM 服务」、控制面板标题、
指标 tooltip 里的 `vllm:xxx` 指标名）都把引擎写死了。但集群实际跑的可能是
SGLang（如本项目 DSV4.1 用的是 `lmsysorg/sglang:dev-dsv41`），也可能是
自研的 spark-engine（`spark-engine.service`，只暴露 vLLM 兼容的子集指标，
并带 `glm53_*` 自有指标）——引擎一换，面板显示的名字就是错的，指标也解析
不出来（各家 Prometheus 指标前缀不同）。

本模块是「当前引擎」的唯一判定入口，对外只暴露：
    ENGINE_SPECS          # 各引擎的展示名/指标前缀/schema
    detect_engine(...)    # 综合实时接口与静态启动链判定引擎
    engine_spec(engine_id)
    normalized_engine_id(text)   # 从任意文本（镜像名/命令行）里嗅探引擎

判定优先级（先实时、后静态，静态用于服务未启动时的兜底）：
    1. /metrics 指标前缀统计（sglang: vs vllm:；含 glm53_/spark-engine 自有
       标记时优先判为 spark-engine）——服务在跑时最可靠
    2. /get_server_info 200 且含 SGLang 特征字段
    3. /version 200 → vLLM（SGLang 无此端点）
    4. systemd unit 启动链 / 容器镜像名文本嗅探（服务没起来也能判定）

config.json 的 `vllm` 段与本模块的 `vllm` 引擎 id 保持同名，避免改配置结构；
配置里可用 `vllm.engine` 手工指定（"vllm" / "sglang" / "spark-engine" / "auto"，
默认 auto）。
"""
from __future__ import annotations

import json
import re

# 引擎规格表（展示名唯一来源；前端不再硬编码引擎名）
ENGINE_SPECS = {
    "vllm": {
        "id": "vllm",
        "label": "vLLM",
        "title": "vLLM 服务",
        "control_title": "vLLM 服务控制",
        "metric_prefix": "vllm:",
        "version_endpoint": "/version",
    },
    "sglang": {
        "id": "sglang",
        "label": "SGLang",
        "title": "SGLang 服务",
        "control_title": "SGLang 服务控制",
        "metric_prefix": "sglang:",
        "version_endpoint": "/get_server_info",
    },
    # 自研 spark-engine：HTTP 端只输出 vLLM 兼容的子集指标（部分版本还带
    # glm53_* 自有指标），没有 /version、/get_server_info，不能当 vLLM/SGLang。
    "spark-engine": {
        "id": "spark-engine",
        "label": "spark-engine",
        "title": "spark-engine 服务",
        "control_title": "spark-engine 服务控制",
        "metric_prefix": "vllm:",
        "version_endpoint": "",
    },
    "unknown": {
        "id": "unknown",
        "label": "推理服务",
        "title": "推理服务",
        "control_title": "推理服务控制",
        "metric_prefix": "",
        "version_endpoint": "",
    },
}

DEFAULT_ENGINE_ID = "unknown"

# 文本嗅探关键词（容器镜像名 / 启动命令行 / unit 片段都可能出现）。
# **顺序即优先级**：spark-engine 的 unit 描述里会出现「independent from SGLang」
# 这类否定句，必须先按更具体的 spark-engine / glm53 标记命中，不能看到
# "SGLang" 三个字就判成 SGLang（这正是非 SGLang 服务被错标成 SGLang 的成因）。
_TEXT_HINTS = {
    "spark-engine": ("spark-engine", "spark_engine", "sparkctl", "glm53"),
    "sglang": ("sglang", "sgl-", "lmsysorg/sglang"),
    "vllm": ("vllm", "vllm-", "vllm.entrypoints"),
}


def engine_spec(engine_id: str | None) -> dict:
    """取引擎规格，未知 id 回退 unknown（不要把 None 直接当前端用）。"""
    return ENGINE_SPECS.get((engine_id or "").strip().lower(),
                            ENGINE_SPECS[DEFAULT_ENGINE_ID])


# 否定句里的引擎名不是「正在用这个引擎」的证据（如 unit 描述
# 「spark-engine ... (independent from SGLang)」）。嗅探前先把这类片段去掉。
_NEGATED_ENGINE_RE = re.compile(
    r"(?i)(?:\b(?:independent\s+(?:from|of)|not|no|non)[\s_-]*"
    r"|(?:非|不是|独立于|不依赖|不依赖)\s*)(?:sglang|vllm)")


def normalized_engine_id(text: str) -> str:
    """从任意自由文本（镜像名/命令行/启动链）嗅探引擎 id，嗅探不到返回 unknown。"""
    low = _NEGATED_ENGINE_RE.sub(" ", text or "").lower()
    if not low.strip():
        return DEFAULT_ENGINE_ID
    for eid, hints in _TEXT_HINTS.items():
        for h in hints:
            if h in low:
                return eid
    return DEFAULT_ENGINE_ID


def engine_from_metrics_text(text: str) -> str:
    """按 /metrics 指标前缀投票判定引擎（服务在跑时最可靠的判据）。

    spark-engine 暴露的是 vllm: 兼容子集 + glm53_* 自有指标：只要看到
    glm53_ / spark_engine 标记就判为 spark-engine，不能因为 vllm: 前缀把它
    当成 vLLM（否则卡片标题、tooltip 全按 vLLM 口径显示，而它并没有
    generation_tokens_total 等指标，参数看起来全是错的）。
    """
    if not text:
        return DEFAULT_ENGINE_ID
    sgl = vll = 0
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name = line.split("{", 1)[0].split(" ", 1)[0].strip().lower()
        if name.startswith("glm53_") or name.startswith("spark_engine"):
            return "spark-engine"
        if line.startswith("sglang:"):
            sgl += 1
        elif line.startswith("vllm:"):
            vll += 1
    if sgl > vll:
        return "sglang"
    if vll > sgl:
        return "vllm"
    return DEFAULT_ENGINE_ID


def engine_from_server_info(data) -> str:
    """解析 /get_server_info 响应判断引擎：命中 SGLang 特征字段才算 sglang。

    vLLM 新版也有 /get_server_info，但字段不同，所以必须特征字段判定，
    不能"返回 200 就当 sglang"。
    """
    if not isinstance(data, dict):
        return DEFAULT_ENGINE_ID
    blob = json.dumps(data, ensure_ascii=False).lower()
    if "spark-engine" in blob or "spark_engine" in blob or "glm53" in blob:
        return "spark-engine"
    sglang_markers = ("model_path", "tokenizer_path", "max_prefill_tokens",
                      "max_total_num_tokens", "version")
    if "sglang" in blob:
        return "sglang"
    # SGLang 的 /get_server_info 一定带 model_path；vLLM 的则带 model_config 等
    if "model_path" in data and "max_total_num_tokens" in data:
        return "sglang"
    if any(k in data for k in sglang_markers) and "model_config" not in data:
        return "sglang"
    return DEFAULT_ENGINE_ID


def detect_engine(base: str = "", cfg: dict | None = None,
                  metrics_text: str = "", server_info=None,
                  version_text: str = "", launch_text: str = "") -> dict:
    """综合多源线索判定当前引擎，返回规格 dict + 判定依据。

    返回：{id,label,title,control_title,metric_prefix,evidence}
    evidence 便于排查"为什么判定成这个引擎"。
    """
    cfg = cfg or {}
    vllm_cfg = cfg.get("vllm") or {}
    forced = (vllm_cfg.get("engine") or "auto").strip().lower()

    # 0) 配置强制指定：运维明确知道跑的是什么时优先（"auto" 走自动探测）
    if forced and forced != "auto":
        spec = dict(engine_spec(forced))
        spec["evidence"] = f"config vllm.engine={forced}"
        return spec

    # 1) 实时指标前缀（最可靠）
    eid = engine_from_metrics_text(metrics_text)
    if eid != DEFAULT_ENGINE_ID:
        spec = dict(engine_spec(eid))
        spec["evidence"] = "/metrics 指标前缀"
        return spec

    # 2) /get_server_info 特征字段
    eid = engine_from_server_info(server_info)
    if eid != DEFAULT_ENGINE_ID:
        spec = dict(engine_spec(eid))
        spec["evidence"] = "/get_server_info 特征字段"
        return spec

    # 3) /version 有响应 → vLLM（SGLang 无此端点，会 404）
    if (version_text or "").strip():
        spec = dict(engine_spec("vllm"))
        spec["evidence"] = "/version 可用"
        return spec

    # 4) 静态兜底：unit 启动链 / 容器镜像 / config 里的文本
    blob = " ".join(str(x) for x in (
        launch_text,
        vllm_cfg.get("container_name", ""),
        vllm_cfg.get("image", ""),
        vllm_cfg.get("model", ""),
    ))
    eid = normalized_engine_id(blob)
    if eid != DEFAULT_ENGINE_ID:
        spec = dict(engine_spec(eid))
        spec["evidence"] = "启动链/镜像名文本"
        return spec

    spec = dict(engine_spec(DEFAULT_ENGINE_ID))
    spec["evidence"] = "未能判定"
    return spec
