"""discover：unit 发现 / 启动链模型挖掘 / 按模型去重目录（全离线，mock SSH）。"""
import json

from dgx_monitor import discover
from dgx_monitor.ssh import SSHResult

from fake_remote import (
    DEVICES, FakeRemote, SSH_CFG, install, make_cfg,
)


def head(cfg):
    return next(d for d in DEVICES if d["id"] == "spark01")


# ---------- 基础解析 ----------

def test_parse_unit_files_skips_header_and_trailer():
    rows = discover.parse_unit_files(
        "UNIT FILE                 STATE    PRESET\n"
        "dspark-a.service enabled  enabled\ndspark-b.service disabled enabled\n\n"
        "2 unit files listed.\n")
    assert rows == ["dspark-a.service", "dspark-b.service"]


def test_parse_unit_cat_keeps_key_fields():
    cat = fake_remote_unit("dspark-vision.service")
    info = discover.parse_unit_cat(cat)
    assert info["desc"].startswith("DeepSeek-V4-Flash-Vision-Exp")
    assert info["working_dir"] == "/srv/dspark/ds4-vision-recipe"
    assert info["exec_script"] == "/usr/local/bin/dspark-vision-start.sh"
    assert info["exec_args"] == []
    assert info["doc_sh"] == ""


def test_parse_unit_cat_env_args_with_working_dir():
    cat = fake_remote_unit("dspark-vllm.service")
    info = discover.parse_unit_cat(cat)
    assert info["working_dir"] == "/srv/dspark/dspark-vllm-gx10"
    assert info["exec_args"] == ["config/head.env", "config/worker.env"]
    assert info["doc_sh"] == ""


def test_extract_launch_meta_served_name_and_container():
    text = (
        "#!/bin/bash\n# served-model-name = deepseek-v4-flash-0731 (comment)\n"
        "NAME=\"vllm_ds4_0731\"\n"
        "vllm serve /m --served-model-name deepseek-v4-flash-0731 \\\n"
        "--max-model-len 1048576\n"
    )
    meta = discover.extract_launch_meta(text)
    assert meta["model"] == "deepseek-v4-flash-0731"
    assert meta["container"] == "vllm_ds4_0731"
    assert meta["max_model_len"] == "1048576"


def test_extract_launch_meta_env_variant():
    meta = discover.extract_launch_meta("SERVED_MODEL_NAME=deepseek-v4-flash-0731\nMAX_MODEL_LEN=350000\n")
    assert meta["model"] == "deepseek-v4-flash-0731"
    assert meta["max_model_len"] == "350000"
    assert meta["container"] == ""


def test_extract_launch_meta_container_covers_sglang():
    """容器名不能只认 vllm/dspark：本项目实际跑 SGLang（lmsysorg/sglang 镜像）。

    漏认会让「切换服务」找不到目标容器、面板显示空容器名。
    """
    for text, want in [
        ('NAME="sglang_dsv41"\n', "sglang_dsv41"),
        ('NAME=sglang-dsv41\n', "sglang-dsv41"),
        ('NAME="dsv41-sglang"\n', "dsv41-sglang"),
        ('NAME="vllm_ds4_0731"\n', "vllm_ds4_0731"),
    ]:
        assert discover.extract_launch_meta(text)["container"] == want


# ---------- SSH 兜底的本地地址 ----------

def test_local_http_base_keeps_configured_port():
    """改端口后 SSH 兜底必须跟着变（旧实现写死 127.0.0.1:8888）。"""
    assert discover.local_http_base("http://192.168.0.86:8000") == "http://127.0.0.1:8000"
    assert discover.local_http_base("http://192.168.0.86:8888") == "http://127.0.0.1:8888"
    # 无 scheme / 无端口 / 空值都要稳
    assert discover.local_http_base("192.168.0.86:9000") == "http://127.0.0.1:9000"
    assert discover.local_http_base("") == "http://127.0.0.1:8888"
    assert discover.local_http_base("http://host") == "http://127.0.0.1:80"
    assert discover.local_http_base("https://host:443") == "http://127.0.0.1:443"
    # 非法端口不应抛异常
    assert discover.local_http_base("http://host:notaport") == "http://127.0.0.1:8888"


def test_resolve_referenced_sh_with_var_prefix():
    text = ('REPO="/srv/dspark/ds4-vision-recipe"\n'
            'LAUNCHER="$REPO/launchers/ds4-vision-tp2-fq.sh"\n'
            'bash "$LAUNCHER" 0\n')
    paths = discover.resolve_referenced_sh(text)
    assert "/srv/dspark/ds4-vision-recipe/launchers/ds4-vision-tp2-fq.sh" in paths


def test_parse_api_models_whitelist_fields():
    obj = json.loads('{"data":[{"id":"m1","root":"/m","max_model_len":1024,'
                     '"owned_by":"vllm","created":1,"permission":[]}]}')
    models = discover.parse_api_models(obj)
    assert models == [{"id": "m1", "root": "/m", "max_model_len": 1024,
                       "owned_by": "vllm", "created": 1}]


# ---------- 端到端：自动发现目录 ----------

def test_catalog_discovers_units_and_mines_models(monkeypatch):
    remote = install(monkeypatch, FakeRemote(active={"dspark-0731-stage.service": "active"}))
    c = discover.build_catalog(head(make_cfg()), SSH_CFG, make_cfg())
    assert c["detected"] is True and c["error"] == ""
    assert c["active_unit"] == "dspark-0731-stage.service"
    by_unit = {u["unit"]: u for u in c["units"]}
    assert set(by_unit) == {"dspark-0731-stage.service", "dspark-vision.service",
                            "dspark-vllm.service"}

    s = by_unit["dspark-0731-stage.service"]
    assert s["active"] == "active" and s["enabled"] is True
    assert s["model"] == "deepseek-v4-flash-0731"
    assert s["container"] == "vllm_ds4_0731"
    assert s["max_model_len"] == "1048576"
    # 服务表 label 覆盖（可选）
    assert s["label"] == "0731 文本(stage-c)"

    v = by_unit["dspark-vision.service"]
    assert v["active"] == "inactive" and v["enabled"] is False
    assert v["model"] == "deepseek-v4-flash-vision-exp"
    assert v["container"] == "vllm_ds4_vision"
    assert v["max_model_len"] == "1048576"

    a = by_unit["dspark-vllm.service"]
    assert a["active"] == "inactive"
    assert a["model"] == "deepseek-v4-flash-0731"     # head.env SERVED_MODEL_NAME
    assert a["max_model_len"] == "350000"
    assert a["container"] == "dspark-vllm-gx10-vllm-dspark-1"  # start-cluster NAME=
    # 实时档案（/v1/models LAN 桩）
    assert c["api_models"][0]["id"] == "deepseek-v4-flash-0731"
    assert c["api_models"][0]["root"] == "/models/DeepSeek-V4-Flash-0731"


def test_catalog_dedupe_models_prefers_active_carrier(monkeypatch):
    install(monkeypatch, FakeRemote(active={"dspark-0731-stage.service": "active"}))
    c = discover.build_catalog(head(make_cfg()), SSH_CFG, make_cfg())
    by_model = {m["model"]: m for m in c["models"]}
    # 0731 模型被两个服务承载（0731-stage + anemll），主承载 = active 的 0731-stage
    m1 = by_model["deepseek-v4-flash-0731"]
    assert m1["carriers"] == 2
    assert m1["unit"] == "dspark-0731-stage.service"
    assert m1["active"] == "active"
    assert m1["max_model_len"] == "1048576"
    mv = by_model["deepseek-v4-flash-vision-exp"]
    assert mv["carriers"] == 1
    assert mv["unit"] == "dspark-vision.service"


def test_catalog_dedupe_prefers_enabled_when_none_active(monkeypatch):
    # 全部 inactive 时同模型组主承载 = enabled 的 0731-stage（而非 anemll）
    install(monkeypatch, FakeRemote(active={}))
    c = discover.build_catalog(head(make_cfg()), SSH_CFG, make_cfg())
    m1 = next(m for m in c["models"] if m["model"] == "deepseek-v4-flash-0731")
    assert m1["unit"] == "dspark-0731-stage.service"
    assert m1["enabled"] is True


def test_catalog_fallback_when_head_unreachable(monkeypatch):
    remote = FakeRemote(fail_all=True)
    install(monkeypatch, remote)
    c = discover.build_catalog(head(make_cfg()), SSH_CFG, make_cfg())
    assert c["detected"] is False
    assert c["error"]                      # 有说明文字
    units = {u["unit"] for u in c["units"]}
    assert units == {"dspark-0731-stage.service", "dspark-vision.service"}
    # 回退表沿用 config services 的模型/容器
    by_unit = {u["unit"]: u for u in c["units"]}
    assert by_unit["dspark-vision.service"]["model"] == "deepseek-v4-flash-vision-exp"


def test_dedupe_models_keeps_modeless_unit():
    """纯函数级：模型名缺失的 unit 不丢，各自独立成组。"""
    table = [
        {"unit": "dspark-a.service", "model": "m1", "active": "active", "enabled": True,
         "default": False, "label": "A", "container": "c1", "max_model_len": "", "source": "x"},
        {"unit": "dspark-b.service", "model": "m1", "active": "inactive", "enabled": False,
         "default": False, "label": "B", "container": "", "max_model_len": "", "source": "x"},
        {"unit": "dspark-c.service", "model": "", "active": "inactive", "enabled": False,
         "default": False, "label": "C", "container": "", "max_model_len": "", "source": "x"},
    ]
    rows = discover._dedupe_models(table)
    assert len(rows) == 2
    m1 = next(r for r in rows if r["model"] == "m1")
    assert m1["carriers"] == 2 and m1["unit"] == "dspark-a.service"
    c = next(r for r in rows if r["model"] == "")
    assert c["unit"] == "dspark-c.service" and c["carriers"] == 1


def test_dedupe_models_keeps_unknown_enabled():
    """回退视图的 enabled 是字符串 "unknown"，不能被 bool() 变成 True。

    `bool("unknown") is True`——旧实现会把「没探测到」显示成「已启用」，
    与实际状态恰好相反（用户会以为服务已设为开机自启）。
    """
    table = [
        {"unit": "u1.service", "model": "m1", "active": "unknown",
         "enabled": "unknown", "default": False, "label": "U1",
         "container": "", "max_model_len": "", "source": "config"},
        {"unit": "u2.service", "model": "m2", "active": "unknown",
         "enabled": False, "default": False, "label": "U2",
         "container": "", "max_model_len": "", "source": "config"},
        {"unit": "u3.service", "model": "m3", "active": "active",
         "enabled": True, "default": False, "label": "U3",
         "container": "", "max_model_len": "", "source": "config"},
    ]
    rows = {r["model"]: r for r in discover._dedupe_models(table)}
    assert rows["m1"]["enabled"] == "unknown"
    assert rows["m2"]["enabled"] is False
    assert rows["m3"]["enabled"] is True


# ---------- 辅助 unit（看护/监控类）不得进「切换模型」列表 ----------

# 真机 head 上被 `dsv41*` 通配顺带命中的看门狗服务：描述里带 "health watchdog"，
# 启动链挖不到任何模型/容器 —— 它不是一个「模型」，更不是可切换的服务。
WATCHDOG_UNIT = """\
# /etc/systemd/system/dsv41-watchdog.service
[Unit]
Description=DeepSeek-V4.1-Flash 3x DGX Spark health watchdog (whole-cluster restart)
After=network-online.target

[Service]
Type=simple
ExecStart=/usr/local/bin/dsv41-watchdog.sh
Restart=always

[Install]
WantedBy=multi-user.target
"""


def _watchdog_remote(**kw):
    remote = FakeRemote(**kw)
    remote.extra_units["dsv41-watchdog.service"] = WATCHDOG_UNIT
    return remote


def test_auxiliary_watchdog_unit_hidden_from_switch_list(monkeypatch):
    """看门狗 unit 不能出现在按模型去重的切换列表里（用户报的那个 bug）。

    它以前以「模型未识别 · dsv41-watchdog.service」的卡片出现在切换区，
    让人以为可以「切换到该模型」。
    """
    remote = _watchdog_remote(active={"dsv41.service": "active"})
    install(monkeypatch, remote)
    c = discover.build_catalog(head(make_cfg()), SSH_CFG, make_cfg())
    # units 视图仍然完整（诊断要看得到它），但带上 auxiliary 标记
    by_unit = {u["unit"]: u for u in c["units"]}
    assert "dsv41-watchdog.service" in by_unit
    assert by_unit["dsv41-watchdog.service"]["auxiliary"] is True
    # 切换列表里绝不能有它
    units_in_models = {m["unit"] for m in c["models"]}
    assert "dsv41-watchdog.service" not in units_in_models
    # 真实推理服务不受影响
    assert "dspark-0731-stage.service" in units_in_models
    # 切换列表只由可切换 unit 组成：没有任何一个来自 auxiliary
    aux = {u["unit"] for u in c["units"] if u.get("auxiliary")}
    assert aux == {"dsv41-watchdog.service"}
    assert not (aux & units_in_models)


def test_auxiliary_detection_requires_no_model_and_keyword():
    """判定口径：挖不到模型/容器 **且** 名字或描述命中看护关键字。

    挖得到模型的 unit 一律不判辅助——宁可多显示，也不能把真服务藏掉。
    """
    assert discover._is_auxiliary_unit(
        "dsv41-watchdog.service", "health watchdog", "", "") is True
    assert discover._is_auxiliary_unit(
        "dspark-monitor.service", "node monitor", "", "") is True
    # 挖到了模型 → 不是辅助（哪怕名字像监控）
    assert discover._is_auxiliary_unit(
        "dsv41-watchdog.service", "health watchdog", "some-model", "") is False
    # 挖到了容器 → 同理
    assert discover._is_auxiliary_unit(
        "dsv41-guard.service", "guard", "", "sglang_dsv41") is False
    # 名字描述干净、只是暂时没挖到模型 → 保留（不能因为探测失败藏掉服务）
    assert discover._is_auxiliary_unit(
        "dspark-0731-stage.service", "DeepSeek 0731 service", "", "") is False


def test_auxiliary_unit_can_be_promoted_by_config_override(monkeypatch):
    """显式写进 config 服务表的 unit 视为用户承认它可切换 → 不判辅助。"""
    cfg = make_cfg(services=[{"id": "wd", "label": "看门狗(手工声明)",
                              "service": "dsv41-watchdog.service"}])
    remote = _watchdog_remote()
    install(monkeypatch, remote)
    c = discover.build_catalog(head(cfg), SSH_CFG, cfg)
    by_unit = {u["unit"]: u for u in c["units"]}
    assert by_unit["dsv41-watchdog.service"]["auxiliary"] is False


# ---------- 切换目标解析 ----------

def test_resolve_switch_target_by_model_unit_and_unknown(monkeypatch):
    install(monkeypatch, FakeRemote(active={"dspark-0731-stage.service": "active"}))
    c = discover.build_catalog(head(make_cfg()), SSH_CFG, make_cfg())
    # 模型 id → 主承载 unit
    u, err = discover.resolve_switch_target(c, "deepseek-v4-flash-vision-exp")
    assert err == "" and u["unit"] == "dspark-vision.service"
    # unit 名直接命中
    u, err = discover.resolve_switch_target(c, "dspark-vllm.service")
    assert err == "" and u["unit"] == "dspark-vllm.service"
    # 未知目标
    u, err = discover.resolve_switch_target(c, "nope")
    assert u is None and "未找到" in err


def test_resolve_switch_target_fallback_config_id(monkeypatch):
    remote = FakeRemote(fail_all=True)
    install(monkeypatch, remote)
    c = discover.build_catalog(head(make_cfg()), SSH_CFG, make_cfg())
    # head 不可达 → config 服务表回退；config 服务 id 可命中
    u, err = discover.resolve_switch_target(c, "0731-stage")
    assert err == "" and u["unit"] == "dspark-0731-stage.service"


# ---------- 工具 ----------

def fake_remote_unit(unit: str) -> str:
    """从 fake_remote 取 unit 片段（构造可独立用的样例文本）。"""
    from fake_remote import UNIT_CATS
    return UNIT_CATS[unit]
