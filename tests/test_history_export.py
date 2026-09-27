"""历史页多设备/多指标 CSV 导出与指标标签覆盖测试（离线）。

背景：`/api/persist/export.csv` 的 docstring 一直声明支持 device_id / metric
传逗号分隔的多值（app.py），但历史页只能选单项，多值分支从未被前端触达、
也从未被测试覆盖——属于「写了接口没接前端」的未实现功能。这里锁死该契约，
并保证指标中文标签覆盖全部静态白名单指标（否则下拉框显示裸 metric 名）。
"""
import json
import re
from pathlib import Path

import pytest

import app as app_mod
from dgx_monitor.store import KNOWN_METRICS

CFG = """
{
  "listen": {"host": "127.0.0.1", "port": 5099},
  "ssh": {"connect_timeout": 3, "batch_mode": true, "command_timeout": 10},
  "collect_interval": 60,
  "history_points": 100,
  "storage": {"db_path": "%s", "retention_days": 0},
  "devices": [
    { "id": "spark01", "alias": "DGX-Spark01", "name": "fq-spark-01", "role": "head",   "mgmt_ip": "192.168.0.86" },
    { "id": "spark02", "alias": "DGX-Spark02", "name": "fq-spark-02", "role": "worker", "mgmt_ip": "192.168.0.84" }
  ],
  "vllm": {
    "api_base": "http://192.168.0.86:8888",
    "api_key": "fq-dgx",
    "model": "m",
    "head_device": "spark01"
  }
}
"""


@pytest.fixture
def flask_app(tmp_path):
    cfg = tmp_path / "config.json"
    ret = tmp_path / "data" / "metrics.db"
    cfg.write_text(CFG % str(ret).replace("\\", "\\\\"), encoding="utf-8")
    app = app_mod.create_app(str(cfg), start_loop=False)
    app.config["TESTING"] = True
    yield app
    app_mod.set_runtime(None)


def test_export_csv_multi_device_multi_metric(flask_app):
    """逗号分隔的多设备 + 多指标：导出应含全部组合的行。"""
    rt = app_mod.get_runtime()
    rt.persist.append("spark01", "cpu_pct", 11.0)
    rt.persist.append("spark01", "gpu_util", 22.0)
    rt.persist.append("spark02", "cpu_pct", 33.0)
    rt.persist.append("spark02", "gpu_util", 44.0)

    r = flask_app.test_client().get(
        "/api/persist/export.csv?device_id=spark01,spark02&metric=cpu_pct,gpu_util")
    assert r.status_code == 200
    assert r.mimetype == "text/csv"
    body = r.get_data(as_text=True)
    lines = [ln for ln in body.strip().splitlines() if ln]
    assert lines[0] == "ts,datetime,device_id,metric,value"
    # 4 个 (设备, 指标) 组合各 1 行
    assert len(lines) == 5
    for dev in ("spark01", "spark02"):
        for met, val in (("cpu_pct", "11.0"), ("gpu_util", "22.0")):
            if dev == "spark02":
                val = "33.0" if met == "cpu_pct" else "44.0"
            assert any(dev in ln and met in ln and ln.endswith(val) for ln in lines), \
                f"缺少 {dev}/{met} 的导出行"


def test_export_csv_rejects_unknown_metric_in_list(flask_app):
    """多值里夹带未知指标同样要 400，不能因为前面合法就整体放行。"""
    r = flask_app.test_client().get(
        "/api/persist/export.csv?device_id=spark01&metric=cpu_pct,__evil__")
    assert r.status_code == 400
    assert "不受支持" in r.get_json()["error"]


def test_export_csv_limit_applies_per_series(flask_app):
    """limit 必须按 (设备, 指标) 组合分别生效，不能是全局预算。

    回归：历史实现用一个全局 remaining 递减，第一个组合取满后 remaining 归零，
    嵌套 break 把后面所有组合整体跳过 —— 多选导出只出第一列数据（静默丢数据）。
    这里给每个组合都写 5 行、limit=3，四个组合必须都出现在结果里。
    """
    rt = app_mod.get_runtime()
    for dev in ("spark01", "spark02"):
        for met in ("cpu_pct", "gpu_util"):
            for i in range(5):
                rt.persist.append(dev, met, float(i))

    r = flask_app.test_client().get(
        "/api/persist/export.csv?device_id=spark01,spark02"
        "&metric=cpu_pct,gpu_util&limit=3")
    assert r.status_code == 200
    lines = [ln for ln in r.get_data(as_text=True).strip().splitlines() if ln]
    rows = lines[1:]
    got = {}
    for ln in rows:
        f = ln.split(",")
        got[(f[2], f[3])] = got.get((f[2], f[3]), 0) + 1
    # 4 个组合都要有，且各被 limit 截到 3 行
    assert set(got) == {("spark01", "cpu_pct"), ("spark01", "gpu_util"),
                        ("spark02", "cpu_pct"), ("spark02", "gpu_util")}, got
    assert all(n == 3 for n in got.values()), got


def test_export_csv_requires_both_lists(flask_app):
    c = flask_app.test_client()
    assert c.get("/api/persist/export.csv?metric=cpu_pct").status_code == 400
    assert c.get("/api/persist/export.csv?device_id=spark01").status_code == 400


# ---- 前端指标标签覆盖（防止下拉框显示裸 metric 名） ----

HISTORY_JS = Path(__file__).resolve().parent.parent / "static" / "history.js"


def _history_label_block() -> str:
    src = HISTORY_JS.read_text(encoding="utf-8")
    start = src.index("const METRIC_LABELS = {")
    end = src.index("};", start)
    return src[start:end]


def _history_labeled_keys() -> set[str]:
    """取出 METRIC_LABELS 里所有键。

    注意一张行里可能写多个键值（`cpu_pct: "…", cpu_temp: "…"`），
    必须用 findall 而不是逐行的 `^key:` 匹配。
    """
    return set(re.findall(r"([a-z0-9_]+)\s*:", _history_label_block()))


def test_history_labels_cover_all_known_static_metrics():
    """每个人都能查到的静态指标都必须有中文标签。

    曾经只定义了 6 个标签，导致 umem_available / vllm_kv_cache 等
    29 个指标在下拉框里显示成裸英文名。
    """
    missing = sorted(KNOWN_METRICS - _history_labeled_keys())
    assert not missing, f"history.js 缺少指标标签: {missing}"


def test_history_metric_label_handles_dynamic_prefixes():
    """动态指标（disk_pct_* / net_*）要由 metricLabel() 生成中文名。"""
    src = HISTORY_JS.read_text(encoding="utf-8")
    for prefix in ('"disk_pct_"', '"net_rx_"', '"net_tx_"'):
        assert prefix in src, f"metricLabel() 未处理动态前缀 {prefix}"


def test_history_engine_label_covers_all_inference_metrics():
    """带引擎前缀的指标必须全部列出，而不只是 running/waiting。

    vllm_kv_cache / vllm_prefix_hit / vllm_ttft 同属推理服务，
    SGLang 下同样要显示成「SGLang KV 缓存占用」这类标签。
    """
    src = HISTORY_JS.read_text(encoding="utf-8")
    start = src.index("const ENGINE_METRICS = [")
    end = src.index("];", start)
    listed = set(re.findall(r'"([a-z0-9_]+)"', src[start:end]))
    assert listed == {"vllm_running", "vllm_waiting", "vllm_kv_cache",
                      "vllm_prefix_hit", "vllm_ttft"}
    # 这几个键必须在标签表里存在，否则拼接出来的是 "SGLang undefined"
    assert listed <= _history_labeled_keys()


def test_history_export_supports_multi_select():
    """前端把勾选项拼成逗号分隔的多值（与后端契约一致）。"""
    src = HISTORY_JS.read_text(encoding="utf-8")
    assert "selectedOptions" in src, "未读取多选框的勾选项"
    assert 'join(",")' in src, "未把多值拼成逗号分隔传给导出接口"
    html = (HISTORY_JS.parent / "history.html").read_text(encoding="utf-8")
    assert 'id="h-device" multiple' in html
    assert 'id="h-metric" multiple' in html