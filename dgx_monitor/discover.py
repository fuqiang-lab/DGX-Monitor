"""推理服务与可用模型自动发现（head 机 systemd + 启动链文本挖掘，只读）。

引擎无关：这里发现的 unit 可能是 vLLM 服务，也可能是 SGLang 服务
（本项目 DSV4.1 跑的是 SGLang，unit 名 `dsv41.service`）。每个 unit 会记录
它实际使用的引擎（见 dgx_monitor.engine），面板据此显示正确名称。

为什么需要它
------------
旧设计靠 config.json 手填 vllm.model / services 表来告诉面板“跑的是什么模型、
有哪些服务可切换”。模型或服务一换，面板就失真。本模块改为：

1. 候选服务集 = head 机 `systemctl list-unit-files '<pattern>'`，pattern 支持
   **逗号分隔的多个通配**（默认 `dspark-*,dsv41*`）。锚定 systemd 而非枚举
   目录/文件，避免把未挂 systemd 的 launcher 脚本也当候选。
2. 每个 unit 的展示元数据（label/模型 id/容器名/上下文长度/引擎）：
   - unit 片段（Description / WorkingDirectory / ExecStart / Documentation）；
   - 沿启动链读取脚本与环境文件文本，用正则挖掘标记
     （--served-model-name / SERVED_MODEL_NAME / NAME= / --max-model-len…），
     并从文本里嗅探引擎（镜像名含 sglang/vllm），尽力而为，挖不到留空
     （运行后由 /v1/models 与 /metrics 实时补全）；
   - config 里可选的 vllm.services 表按 unit 名覆盖展示字段（label/description）。
3. 运行中服务的“模型档案”以实时 /v1/models 为准（id/检查点路径/上下文长度），
   不再信任配置。

对外主入口：build_catalog()。离线测试 monkeypatch _ssh 与 _http_get_json。
"""
from __future__ import annotations

import json
import re
import shlex
import time
from urllib.parse import urlsplit

import requests

from . import engine as engine_mod
from . import ssh

# systemd unit 名称过滤通配（可配置：vllm.unit_pattern），支持逗号分隔多个。
# 必须覆盖 dsv41* —— 实际跑 DSV4.1 的 unit 叫 dsv41.service，不叫 dspark-*；
# 也必须覆盖 spark-engine* —— 自研 spark-engine 的 unit 叫 spark-engine.service。
DEFAULT_UNIT_PATTERN = "dspark-*,dsv41*,spark-engine*"

# ---- 启动链文本挖掘标记 ----
# 模型 id：优先 --served-model-name（vllm serve 参数），其次 env 写法。
# 文本可能含注释提及（如 "# served-model-name = xxx"），注释行无 "--" 前缀，
# 故以 findall 取最后一条真实参数行；同一文件内真实行总在注释后。
_RE_SERVED = re.compile(r"--served-model-name\s+([A-Za-z0-9_.\-/]+)")
_RE_SERVED_ENV = re.compile(r"SERVED_MODEL_NAME\s*=\s*[\"']?([A-Za-z0-9_.\-/]+)[\"']?")
# 兜底：无 served-name 时取 --model 路径末段（尽力提示，不保证等于 API id）
_RE_MODEL_ARG = re.compile(r"--model\s+[\"']?([A-Za-z0-9_./\-]+)[\"']?")
# 容器名：launcher 脚本常见 NAME="vllm_xxx" 写法（配合 docker run --name "$NAME"）
# 必须同时覆盖 SGLang：本项目实际跑 `lmsysorg/sglang` 镜像，容器名多为
# `sglang-*` / `dsv41*`。只认 vllm/dspark 会让「切换服务」找不到目标容器。
_RE_CONTAINER = re.compile(
    r"(?:^|\s)NAME\s*=\s*[\"']?"
    r"((?:vllm|dspark|sglang|dsv41)[A-Za-z0-9_.\-]*)[\"']?")
# 上下文长度：--max-model-len N / MAX_MODEL_LEN=N
_RE_MAXLEN = re.compile(r"--max-model-len\s+(\d+)|MAX_MODEL_LEN\s*=\s*[\"']?(\d+)[\"']?")

# 启动链引用路径：绝对 .sh，以及 "$VAR/.../x.sh"（VAR 由同文本内 VAR="/abs" 赋值解析）
_RE_ABS_SH = re.compile(r"(?<![A-Za-z0-9_\"'\-])/(?:[A-Za-z0-9_.\-]+/)*[A-Za-z0-9_.\-]+\.sh")
_RE_VAR_REF = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?(/[^\s\"']+\.sh)")
_RE_VAR_DEF = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*[\"']?(/[^\"'\s]+|\./[^\"'\s]+)[\"']?")

# 运行中的真实模型档案字段白名单（/v1/models data 项）
_MODEL_KEYS = ("id", "root", "max_model_len", "owned_by", "created")

# ---- 辅助 unit 判定（不承载模型，绝不能出现在「切换模型」列表里）----
# unit_pattern 是纯名字通配（默认 dspark-*,dsv41*），顺带命中的看护/监控类
# unit（如 dsv41-watchdog.service「health watchdog」）以前会被当成「一个模型」
# 列进切换卡，并在切换时被当作「其它服务」逐个 stop —— 等于把看门狗停掉。
# 判定口径：**名字或描述命中下列关键字** 且 启动链里挖不到 model/container。
# 挖得到模型的 unit 一律照常展示（宁可多显示，不能把真服务藏掉）。
_AUX_UNIT_RE = re.compile(
    r"(?i)(?:watch[-_]?dog|monitor(?!ing)|health|guard|keep[-_]?alive|"
    r"exporter|agent|prometheus|node[-_]?exporter|daemon[-_]?ctl)")


def parse_unit_files(text: str) -> list[str]:
    """解析 `systemctl list-unit-files` 输出，返回匹配的 unit 文件名单（带 .service）。"""
    out: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("UNIT", "unit files", "listed", "=")) or "unit files listed" in line:
            continue
        parts = line.split()
        if len(parts) >= 1 and parts[0].endswith(".service"):
            out.append(parts[0])
    return out


def parse_unit_cat(text: str) -> dict:
    """解析 `systemctl cat <unit>` 片段，返回描述/工作目录/ExecStart/文档等线索。

    ExecStart 形如 `ExecStart=/path/script.sh arg1 arg2`，可能带引号。
    返回 {desc, working_dir, exec_script, exec_args, doc_sh, fragment}。
    """
    info: dict = {"desc": "", "working_dir": "", "exec_script": "", "exec_args": [],
                  "doc_sh": "", "fragment": "", "exec_line": ""}
    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("# /"):
            info["fragment"] = line[2:].strip()
            continue
        if line.startswith("["):
            section = line.strip("[]").lower()
            continue
        if section == "unit":
            if line.startswith("Description="):
                info["desc"] = line.split("=", 1)[1].strip()
            elif line.startswith("Documentation="):
                for tok in line.split("=", 1)[1].split():
                    if tok.startswith("file://") and tok.endswith(".sh"):
                        info["doc_sh"] = tok[len("file://"):]
        elif section == "service":
            if line.startswith("WorkingDirectory="):
                info["working_dir"] = line.split("=", 1)[1].strip().strip('"')
            elif line.startswith("ExecStart=") and not line.startswith("ExecStartPre="):
                info["exec_line"] = line.split("=", 1)[1].strip()
                try:
                    argv = shlex.split(info["exec_line"])
                except ValueError:
                    argv = info["exec_line"].split()
                if argv:
                    info["exec_script"] = argv[0]
                    info["exec_args"] = argv[1:]
    return info


def _compact_label(desc: str) -> str:
    """把 unit Description 压缩为列表用短标签，失败原样返回。"""
    if not desc:
        return ""
    label = re.sub(r"(?i)\s*dual-node\s+vllm.*$", "", desc)
    label = re.sub(r"(?i)\s+service\s*$", "", label)
    return label.strip() or desc.strip()


def extract_launch_meta(text: str) -> dict:
    """从启动链拼接文本中挖掘 {model, container, max_model_len}（尽力而为）。"""
    model = ""
    m = _RE_SERVED.findall(text)
    if m:
        model = m[-1]
    else:
        m = _RE_SERVED_ENV.findall(text)
        if m:
            model = m[-1]
        else:
            m = _RE_MODEL_ARG.findall(text)
            if m:
                model = m[-1]
    container = ""
    m = _RE_CONTAINER.findall(text)
    if m:
        container = m[0]
    maxlen = ""
    for a, b in _RE_MAXLEN.findall(text):
        maxlen = a or b
    return {"model": model, "container": container, "max_model_len": maxlen}


def resolve_referenced_sh(text: str) -> list[str]:
    """解析启动链文本中被引用的脚本绝对路径（含 $VAR/xxx.sh 形式，VAR 取自本文本赋值）。"""
    found: list[str] = _RE_ABS_SH.findall(text)
    var_map: dict[str, str] = {}
    for raw in text.splitlines():
        mm = _RE_VAR_DEF.match(raw.strip())
        if mm:
            var_map[mm.group(1)] = mm.group(2)
    if not var_map:
        return list(dict.fromkeys(found))
    for var, base in var_map.items():
        if not base:
            continue
        for token in _RE_VAR_REF.findall(text):
            # token[1] 形如 "/launchers/x.sh"（含前导 /），直接拼接到 base 后
            if token[0] == var and token[1].startswith("/"):
                path = base.rstrip("/") + token[1]
                if path not in found:
                    found.append(path)
    return list(dict.fromkeys(found))


def _ssh(head: dict, ssh_cfg: dict, cmd: str, timeout: int = 30):
    return ssh.run(head, cmd, timeout=timeout,
                   connect_timeout=int(ssh_cfg.get("connect_timeout", 8)),
                   batch_mode=bool(ssh_cfg.get("batch_mode", True)))


def _cat_many(head: dict, ssh_cfg: dict, paths: list[str]) -> str:
    """head 机一次 cat 多个文件（不存在的文件会报错，拼接后仍可挖掘）。"""
    if not paths:
        return ""
    safe = " ".join(shlex.quote(p) for p in paths)
    res = _ssh(head, ssh_cfg, f"cat {safe} 2>/dev/null || true", timeout=30)
    return res.stdout or res.output or ""


def _http_get_json(url: str, api_key: str, timeout: int = 6) -> list | dict | None:
    """请求 vLLM OpenAI 兼容接口并解析 JSON（/v1/models 需要 api_key）。"""
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        r = requests.get(url, timeout=timeout, headers=headers)
        if r.status_code != 200:
            return None
        return r.json()
    except (requests.RequestException, ValueError):
        return None


def parse_api_models(obj) -> list[dict]:
    """把 /v1/models 响应规范化为档案列表（白名单字段）。"""
    if not isinstance(obj, dict):
        return []
    out = []
    for item in obj.get("data") or []:
        if not isinstance(item, dict):
            continue
        out.append({k: item.get(k) for k in _MODEL_KEYS if k in item})
    return out


def fetch_api_models(base: str, api_key: str) -> list[dict]:
    """直连局域网 API 拉取模型档案；失败返回 []。"""
    if not base:
        return []
    obj = _http_get_json(f"{base.rstrip('/')}/v1/models", api_key)
    return parse_api_models(obj)


def local_http_base(api_base: str) -> str:
    """把 api_base 换成 head 机上可用的**回环**地址（SSH 兜底命令在 head 执行）。

    以前 SSH 兜底写死 `http://127.0.0.1:8888`：用户把服务改到 8000 端口后，
    直连 LAN 正常、SSH 兜底却永远失败（表现为「head 本地明明在跑，面板说不可达」）。
    这里只替换 host、保留端口：
      - 本地一律用 http（TLS 通常终结在反代上，回环到推理服务是明文）；
      - 没配 api_base / 解析失败时回退历史默认 127.0.0.1:8888。
    """
    raw = (api_base or "").strip()
    if not raw:
        return "http://127.0.0.1:8888"
    try:
        u = urlsplit(raw if "//" in raw else "http://" + raw)
        port = u.port or (443 if u.scheme == "https" else 80)
    except ValueError:
        return "http://127.0.0.1:8888"
    return f"http://127.0.0.1:{port}"


def _fetch_api_models_ssh(head: dict, ssh_cfg: dict, api_key: str,
                          api_base: str = "") -> list[dict]:
    """SSH 兜底：head 本地 curl /v1/models 取完整档案。"""
    if not head:
        return []
    key = api_key or ""
    cmd = (f"curl -s --max-time 6 {local_http_base(api_base)}/v1/models "
           f"-H 'Authorization: Bearer {key}' 2>/dev/null")
    res = _ssh(head, ssh_cfg, cmd, timeout=20)
    if not res.ok or not res.stdout:
        return []
    try:
        return parse_api_models(json.loads(res.stdout))
    except (ValueError, TypeError):
        return []


# 公开别名（vllm.py 的 SSH 兜底路径复用）
fetch_api_models_ssh = _fetch_api_models_ssh


def _is_auxiliary_unit(unit: str, desc: str, model: str, container: str) -> bool:
    """该 unit 是否是「辅助服务」（监控/看护类），而非承载模型的推理服务。

    只有**同时满足**「挖不到模型与容器」与「名字/描述命中看护类关键字」才判辅助：
    真实推理服务即使暂时挖不到模型名（启动链读不到），只要 unit 名与描述干净就
    照常保留——不能因为一次挖掘失败把可用服务藏起来。
    """
    if (model or "").strip() or (container or "").strip():
        return False
    return bool(_AUX_UNIT_RE.search(f"{unit} {desc}"))


def _unit_catalog_one(head: dict, ssh_cfg: dict, unit: str,
                      override: dict | None) -> dict:
    """挖掘单个 unit 的元数据（unit 片段 + 启动链脚本/env 文本）。

    顺带产出三样给上层用的东西：
      - `engine`：从启动链文本（含 .env 里的镜像名）嗅探出的实际引擎；
      - `launch_text`：拼接后的启动链原文，供引擎判定与人工排查；
      - `script_dir` / `script`：unit 自带的用户级控制脚本位置，供 systemd
        未授权 sudo 免密时回退「脚本直控」（见 control.py）。
    """
    cat = _ssh(head, ssh_cfg, f"systemctl cat {unit} --no-pager 2>&1", timeout=30)
    info = parse_unit_cat(cat.stdout or cat.output or "")
    meta: dict = {"model": "", "container": "", "max_model_len": ""}

    # 待读取文件：ExecStart 脚本 + Documentation .sh + ExecStart 形参中的 .env
    paths: list[str] = []
    if info["exec_script"].startswith("/") and not info["exec_script"].endswith(".service"):
        paths.append(info["exec_script"])
    if info["doc_sh"]:
        paths.append(info["doc_sh"])
    wd = info["working_dir"]
    for arg in info["exec_args"]:
        if arg.endswith(".env"):
            if arg.startswith("/"):
                paths.append(arg)
            elif wd:
                paths.append(f"{wd.rstrip('/')}/{arg}")
    # 工作目录下的 .env 常常才是镜像名/引擎线索所在（如 BASE_IMAGE=lmsysorg/sglang:...）
    if wd and f"{wd.rstrip('/')}/.env" not in paths:
        paths.append(f"{wd.rstrip('/')}/.env")
    text = _cat_many(head, ssh_cfg, paths)
    meta.update(extract_launch_meta(text))
    launch_text = text or ""

    # 若首轮未挖到模型/容器，沿引用脚本再跟读一层（有界）
    if not (meta["model"] or meta["container"]) and text.strip():
        extra = [p for p in resolve_referenced_sh(text)
                 if p not in paths and p.startswith("/")]
        if extra:
            deeper = _cat_many(head, ssh_cfg, extra[:4])
            launch_text += "\n" + (deeper or "")
            meta2 = extract_launch_meta(deeper)
            if not meta["model"]:
                meta["model"] = meta2["model"]
            if not meta["container"]:
                meta["container"] = meta2["container"]
            if not meta["max_model_len"]:
                meta["max_model_len"] = meta2["max_model_len"]

    # 旧单服务兼容键覆盖：config vllm.service 指向该 unit 时套用其 model/container
    ov_model = (override or {}).get("model") or ""
    ov_container = (override or {}).get("container_name") or ""
    if ov_model:
        meta["model"] = ov_model
    if ov_container:
        meta["container"] = ov_container

    # 引擎嗅探：优先看启动链原文（含镜像名/可执行路径）与 unit 名；描述文本只在
    # 前两者都判不出时兜底——描述常写「independent from SGLang」这类否定句，
    # 不能因为出现 SGLang 字样就把自研 spark-engine 错判成 SGLang。
    engine_id = engine_mod.normalized_engine_id(launch_text + " " + unit)
    if engine_id == engine_mod.DEFAULT_ENGINE_ID:
        engine_id = engine_mod.normalized_engine_id(info["desc"] or "")
    # 用户级控制脚本：ExecStart 同目录下的 svc.sh（存在则可脚本直控，免 sudo）
    script_dir = ""
    script_name = ""
    if info["exec_script"].startswith("/"):
        script_dir = info["exec_script"].rsplit("/", 1)[0]
        probe = _ssh(head, ssh_cfg,
                     f"ls {shlex.quote(script_dir)}/svc.sh 2>/dev/null", timeout=15)
        if (probe.stdout or probe.output or "").strip().endswith("svc.sh"):
            script_name = "svc.sh"
    return {
        "unit": unit,
        "label": (override or {}).get("label") or _compact_label(info["desc"]) or unit,
        "desc": info["desc"] or unit,
        "model": meta["model"],
        "container": meta["container"],
        "max_model_len": meta["max_model_len"],
        "default": bool((override or {}).get("default")),
        "source": "discovered",
        "engine": engine_id,
        "script_dir": script_dir,
        "script": script_name,
        # auxiliary=True：监控/看护类 unit，不承载模型（见 _is_auxiliary_unit）。
        # 显式写进 config 服务表的 unit 视为用户承认它是可切换服务，不判辅助。
        "auxiliary": (False if override
                      else _is_auxiliary_unit(unit, info["desc"] or unit,
                                              meta["model"], meta["container"])),
    }


def _config_overrides(cfg: dict) -> tuple[dict, dict]:
    """config 覆盖层：{unit名: 条目} 与 旧单服务键映射（unit 名 -> {model, container}）。

    返回 (unit_overrides, legacy)。legacy 为旧配置（vllm.service 单键）映射，
    供兼容：旧键指向的 unit 优先补上 model/container。
    """
    overrides: dict = {}
    legacy: dict = {}
    vllm = cfg.get("vllm") or {}
    for s in vllm.get("services") or []:
        if isinstance(s, dict) and s.get("service"):
            overrides[s["service"]] = s
    svc = vllm.get("service") or ""
    if svc:
        legacy[svc] = {
            "model": vllm.get("model", ""),
            "container_name": vllm.get("container_name", ""),
        }
    return overrides, legacy


def split_patterns(pattern: str) -> list[str]:
    """把 unit_pattern 拆成多个通配（逗号分隔），空值回退默认。

    实际环境里 unit 命名不统一（dspark-* 是老服务、dsv41* 是 SGLang 服务、
    spark-engine* 是自研引擎服务），单一 pattern 会漏掉真正在跑的那个。
    旧版默认值 `dspark-*,dsv41*` 已写进用户 config.json：升级后自动按新默认
    补上 spark-engine*（否则老配置永远发现不到正在运行的 spark-engine.service）；
    用户自定义的其它窄通配保持原样，不擅自扩宽。
    """
    parts = [p.strip() for p in (pattern or "").split(",")]
    parts = [p for p in parts if p]
    if not parts:
        return [p.strip() for p in DEFAULT_UNIT_PATTERN.split(",")]
    if set(parts) == {"dspark-*", "dsv41*"}:
        return [p.strip() for p in DEFAULT_UNIT_PATTERN.split(",")]
    return parts


def discover_units(head: dict, ssh_cfg: dict, pattern: str) -> list[str]:
    """head 机 `systemctl list-unit-files '<pattern>'` → unit 名单（去重、保序）。

    pattern 支持逗号分隔的多个通配，逐个查询后合并，避免漏掉命名不同的服务。
    """
    out: list[str] = []
    for pat in split_patterns(pattern):
        res = _ssh(head, ssh_cfg,
                   f"systemctl list-unit-files '{pat}' --no-pager 2>&1", timeout=30)
        if not res.ok and not res.stdout:
            continue
        for u in parse_unit_files(res.stdout or res.output or ""):
            if u not in out:
                out.append(u)
    return out


def discover_enabled(head: dict, ssh_cfg: dict, units: list[str]) -> dict:
    """systemctl list-unit-files（限定名单）→ {unit: enabled: bool}。"""
    if not units:
        return {}
    res = _ssh(head, ssh_cfg,
               f"systemctl list-unit-files {' '.join(units)} --no-pager 2>&1",
               timeout=30)
    out = {u: False for u in units}
    for ln in (res.stdout or res.output or "").splitlines():
        p = ln.split()
        if len(p) >= 2 and p[0].endswith(".service"):
            out[p[0]] = (p[1] == "enabled")
    return out


def unit_active_states(head: dict, ssh_cfg: dict, units: list[str]) -> dict:
    """批量 systemctl is-active；与名单顺序对齐，个别失败置 'unknown'。"""
    if not units:
        return {}
    res = _ssh(head, ssh_cfg, f"systemctl is-active {' '.join(units)} 2>&1", timeout=30)
    lines = [ln.strip() for ln in (res.stdout or res.output or "").splitlines()
             if ln.strip()]
    return {u: (lines[i] if i < len(lines) else "unknown")
            for i, u in enumerate(units)}


def _primary_of_group(group: list[dict]) -> dict:
    """模型组内主承载服务：active > default 标记 > 表内第一个。

    （`enabled` 不参与：它可能只是字符串 "unknown"，`bool("unknown")` 为 True，
    会让「没探测到」反而优先于已知信息。）
    """
    for u in group:
        if u["active"] == "active":
            return u
    for u in group:
        if u.get("default"):
            return u
    return group[0]


def _enabled_flag(v):
    """unit 的 enabled 三态：True / False / "unknown"。

    head 不可达时回退视图用字符串 "unknown" 占位，而 `bool("unknown")` 是 True
    ——会把这个「未探测」显示成「已启用」。保持原字符串让调用方自行区分。
    """
    if isinstance(v, str):
        return v
    return bool(v)


def build_catalog(head: dict, ssh_cfg: dict, cfg: dict) -> dict:
    """自动发现 vLLM 服务目录（单位列表 + 按模型去重的可切换列表 + 实时档案）。

    返回结构（前端切换区/状态展示的数据源）：
    {
      "detected": bool,          # True=来自 systemd 实时发现；False=head 不可达回退配置表
      "error": "",
      "units": [{unit,label,desc,model,container,max_model_len,active,enabled,
                 default,source}, ...],          # 服务视图（unit 粒度）
      "models": [{model,label,unit,active,enabled,container,max_model_len,
                  carriers,default}, ...],       # 模型视图（按模型 id 去重，用户切换粒度）
      "active_unit": str,                        # 当前 active 的 unit（可能为空）
      "api_models": [{id,root,max_model_len,owned_by,created}, ...],  # 运行中的实时档案
      "api_model": str,                          # 兼容旧字段：首个运行模型 id
      "ts": float,
    }
    """
    vllm = cfg.get("vllm") or {}
    pattern = vllm.get("unit_pattern") or DEFAULT_UNIT_PATTERN
    overrides, legacy = _config_overrides(cfg)
    out: dict = {
        "detected": False, "error": "", "units": [], "models": [],
        "active_unit": "", "service_name": "", "active_service": {},
        "api_models": [], "api_model": "", "ts": time.time(),
        # 目录级引擎：只看**正在运行**的可切换 unit，见 _catalog_engine
        "engine": dict(engine_mod.engine_spec(engine_mod.DEFAULT_ENGINE_ID)),
        "patterns": split_patterns(pattern),
    }

    try:
        units = discover_units(head, ssh_cfg, pattern)
    except Exception as exc:  # noqa: BLE001 - SSH 层异常统一转 fallback
        units = []
        out["error"] = f"发现服务失败（SSH）: {exc}"
    if not units:
        # 无 unit 或 SSH 失败：回退到 config 服务表（标注 detected=False）
        out["error"] = out["error"] or f"head 机未发现 {pattern} 服务"
        table = _config_fallback(cfg)
        out["units"] = table
        out["models"] = _dedupe_models(table)
        _set_active_service(out, None)
        out["engine"] = _catalog_engine(table, None, cfg)
        return out

    # 探测过程整体兜底：中途 SSH 抖动时不抛 500，转 config 回退并保留错误说明
    try:
        states = unit_active_states(head, ssh_cfg, units)
        table: list[dict] = []
        for unit in units:
            rec = _unit_catalog_one(head, ssh_cfg, unit,
                                    overrides.get(unit) or legacy.get(unit))
            rec["active"] = states.get(unit, "unknown")
            rec["enabled"] = False
            table.append(rec)
        # enabled 状态：同一 list-unit-files 口径再查一次（幂等只读）
        try:
            enabled_map = discover_enabled(head, ssh_cfg, units)
            for rec in table:
                rec["enabled"] = enabled_map.get(rec["unit"], False)
        except Exception:  # noqa: BLE001 - enabled 只是展示位，失败不中断
            pass

        # 运行中的真实模型档案：active unit 有则 /v1/models（LAN 优先，SSH 兜底）。
        # 看护/监控类 auxiliary unit 即使 active 也不承载模型，不能拿来当
        # 「当前运行的推理服务」（否则 active_unit/service_name 会指向看门狗）。
        active_unit = next((u for u in table
                            if u["active"] == "active" and not u.get("auxiliary")), None)
        api_models: list[dict] = []
        if active_unit is not None:
            try:
                api_models = fetch_api_models(vllm.get("api_base", ""),
                                              vllm.get("api_key", ""))
            except Exception:  # noqa: BLE001
                api_models = []
            if not api_models:
                api_models = _fetch_api_models_ssh(head, ssh_cfg,
                                                   vllm.get("api_key", ""),
                                                   vllm.get("api_base", ""))
        out["api_models"] = api_models
        if api_models:
            out["api_model"] = api_models[0].get("id", "")
            # 权威覆盖：把 active unit 的模型名/上下文长度修正为 /v1/models 实际值
            active_unit["model"] = api_models[0].get("id", active_unit["model"])
            active_unit["max_model_len"] = str(api_models[0].get("max_model_len", "")
                                               or active_unit["max_model_len"])
        _set_active_service(out, active_unit)
        out["detected"] = True
        out["units"] = table
        out["models"] = _dedupe_models(table)
        out["engine"] = _catalog_engine(table, active_unit, cfg)
        return out
    except Exception as exc:  # noqa: BLE001 - 探测中途失败：不抛错，回退配置表
        out["error"] = f"探测中断，显示配置记录: {exc}"
        table = _config_fallback(cfg)
        out["units"] = table
        out["models"] = _dedupe_models(table)
        _set_active_service(out, None)
        out["engine"] = _catalog_engine(table, None, cfg)
        return out


def _set_active_service(out: dict, active_unit: dict | None) -> None:
    """把当前运行的推理服务信息写进目录（active_unit / service_name / active_service）。

    service_name 取 systemd unit 名去掉 .service 后缀（如 spark-engine.service →
    spark-engine、dsv41.service → dsv41），是面板标题要显示的「正在运行的服务名」；
    label 保留发现到的完整描述/配置覆盖名，供提示信息使用。
    """
    if not active_unit:
        out["active_unit"] = ""
        out["service_name"] = ""
        out["active_service"] = {}
        return
    unit = (active_unit.get("unit") or "").strip()
    name = unit[:-len(".service")] if unit.endswith(".service") else unit
    out["active_unit"] = unit
    out["service_name"] = name
    out["active_service"] = {
        "unit": unit,
        "name": name,
        "label": active_unit.get("label") or name,
        "model": active_unit.get("model") or "",
    }


def _catalog_engine(table: list[dict], active_unit: dict | None, cfg: dict) -> dict:
    """目录级引擎：只认当前 active 的推理服务，不再拿 inactive unit 兜底。

    历史 bug：服务已经切到非 SGLang 的 spark-engine，但旧 SGLang 的 dsv41.service
    （inactive）或 dsv41-watchdog 仍在 unit 表里，旧逻辑「active 没有就取第一个
    已识别 unit」于是把整个目录标成 SGLang；前端再拿它覆盖实时引擎，卡片标题/
    指标名/tooltip 全按 SGLang 口径显示，看起来所有监测参数都错了。
    没有运行中的推理服务时返回中性 unknown，不猜测。
    """
    if active_unit:
        eid = active_unit.get("engine")
        if eid and eid != engine_mod.DEFAULT_ENGINE_ID:
            spec = dict(engine_mod.engine_spec(eid))
            spec["evidence"] = f"active unit {active_unit.get('unit', '')} 启动链"
            return spec
    # active unit 未识别或没有运行中服务：尊重 config 的强制指定/静态线索，
    # 但绝不从其它 inactive unit 的名字猜当前引擎。
    return engine_mod.detect_engine("", cfg)


def _config_fallback(cfg: dict) -> list[dict]:
    """head 不可达时的配置回退视图（service_table 语义，active/enabled 置 unknown）。"""
    vllm = cfg.get("vllm") or {}
    rows: list[dict] = []
    services = vllm.get("services")
    if isinstance(services, list) and services:
        for i, s in enumerate(services):
            if not isinstance(s, dict):
                continue
            svc = s.get("service") or ""
            rows.append({
                "unit": svc or f"svc{i}",
                "id": s.get("id") or svc or f"svc{i}",
                "label": s.get("label") or svc or f"svc{i}",
                "desc": s.get("description", "") or s.get("label", "") or svc,
                "model": s.get("model", ""),
                "container": s.get("container_name", ""),
                "max_model_len": "",
                "active": "unknown", "enabled": "unknown",
                "default": bool(s.get("default")),
                "source": "config",
                "engine": engine_mod.normalized_engine_id(
                    f"{svc} {s.get('container_name', '')} {s.get('model', '')}"),
                "script_dir": s.get("script_dir", ""),
                "script": s.get("script", ""),
            })
    else:
        svc = vllm.get("service") or "dspark-vllm.service"
        rows.append({
            "unit": svc,
            "id": vllm.get("default_service") or "default",
            "label": vllm.get("default_service") or svc.replace(".service", ""),
            "desc": "",
            "model": vllm.get("model", ""),
            "container": vllm.get("container_name", ""),
            "max_model_len": "",
            "active": "unknown", "enabled": "unknown",
            "default": True,
            "source": "config",
            "engine": engine_mod.normalized_engine_id(
                f"{svc} {vllm.get('container_name', '')} {vllm.get('model', '')}"),
            "script_dir": vllm.get("script_dir", ""),
            "script": vllm.get("script", ""),
        })
    return rows


def _dedupe_models(table: list[dict]) -> list[dict]:
    """按模型 id 去重为「可切换模型」列表：同模型多承载时取主承载服务。

    **辅助 unit（auxiliary=True）不参与**：它们是监控/看护服务，不承载模型，
    进了切换列表就会被当成「一个模型」，切换时还会被 `vllm_switch` 当作
    「其它服务」stop 掉（见 _is_auxiliary_unit）。它们在 `units` 视图里仍然
    完整保留，供诊断查看。
    """
    groups: dict[str, list[dict]] = {}
    order: list[str] = []
    for u in table:
        if u.get("auxiliary"):
            continue
        key = u.get("model") or f"__unit__:{u.get('unit')}"
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(u)
    # 空模型名的 unit 各自成组，保证不会凭空消失
    rows: list[dict] = []
    for key in order:
        group = groups[key]
        primary = _primary_of_group(group)
        rows.append({
            "model": primary.get("model") or "",
            "label": primary.get("label") or primary.get("unit") or "",
            "unit": primary.get("unit") or "",
            "active": primary.get("active", ""),
            "enabled": _enabled_flag(primary.get("enabled")),
            "container": primary.get("container") or "",
            "max_model_len": primary.get("max_model_len") or "",
            "default": bool(primary.get("default")),
            "carriers": len(group),
            "source": primary.get("source", ""),
            "engine": primary.get("engine", ""),
            "script_dir": primary.get("script_dir", ""),
            "script": primary.get("script", ""),
        })
    return rows


def resolve_switch_target(catalog: dict, target: str) -> tuple[dict | None, str]:
    """把切换请求的目标（unit 名 / 模型 id / config 服务 id）解析为目录中的 unit。

    返回 (unit_record, error)；error 非空时 unit 为 None。
    """
    target = (target or "").strip()
    if not target:
        return None, "缺少目标（service 或 model）"
    for u in catalog.get("units", []):
        if u.get("unit") == target or u.get("id") == target:
            return u, ""
    for m in catalog.get("models", []):
        if m.get("model") == target:
            for u in catalog.get("units", []):
                if u.get("unit") == m.get("unit"):
                    return u, ""
            return None, f"目标模型缺少承载服务: {target}"
    return None, f"未找到可用目标: {target}"


def service_table(cfg: dict) -> list[dict]:
    """config 服务表规范化（旧单服务回退），与旧接口兼容。"""
    return _config_fallback(cfg)


def default_service(cfg: dict) -> dict | None:
    """返回默认服务（config default 标记或表首项）；无表回退 None。"""
    table = service_table(cfg)
    for s in table:
        if s.get("default"):
            return s
    return table[0] if table else None
