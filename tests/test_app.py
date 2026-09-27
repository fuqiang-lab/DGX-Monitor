"""app.py 模块导入与路由注册测试（不启动后台采集线程）。"""
import pytest

import app as app_mod


@pytest.fixture
def flask_app(tmp_path):
    cfg = tmp_path / "config.json"
    ret = tmp_path / "data" / "metrics.db"
    cfg.write_text("""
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
        "model": "deepseek-v4-flash-0731",
        "service": "dspark-vllm.service",
        "head_device": "spark01",
        "container_name": "dspark-vllm-gx10-vllm-dspark-1"
      }
    }
    """ % str(ret).replace("\\", "\\\\"), encoding="utf-8")
    app = app_mod.create_app(str(cfg), start_loop=False)
    app.config["TESTING"] = True
    yield app
    app_mod.set_runtime(None)


def test_index_served(flask_app):
    r = flask_app.test_client().get("/")
    assert r.status_code == 200
    assert "DGX Spark 集群监控仪表盘" in r.get_data(as_text=True)


def test_api_config(flask_app):
    r = flask_app.test_client().get("/api/config")
    assert r.status_code == 200
    data = r.get_json()
    assert data["vllm"]["model"] == "deepseek-v4-flash-0731"
    assert data["devices"][0]["id"] == "spark01"
    assert data["collect_interval"] == 60


def test_api_overview_shape(flask_app):
    r = flask_app.test_client().get("/api/overview")
    assert r.status_code == 200
    data = r.get_json()
    assert set(data["devices"].keys()) == {"spark01", "spark02"}
    assert "vllm" in data and "tasks" in data


def test_api_control_validation(flask_app):
    client = flask_app.test_client()
    assert client.post("/api/vllm/bogus", json={}).status_code == 400
    assert client.post("/api/device/spark01/bogus", json={}).status_code == 400
    assert client.post("/api/device/nope/reboot", json={}).status_code == 409  # 未找到设备


def test_static_assets(flask_app):
    client = flask_app.test_client()
    assert client.get("/style.css").status_code == 200
    assert client.get("/app.js").status_code == 200
    # ECharts 已在 sparkDash 化时移除（改为手写 SVG sparkline），
    # 不要再断言它能被访问，否则等于给废弃依赖留一条复活路径。
    assert client.get("/vendor/echarts.min.js").status_code == 404


def test_api_processes_unknown_device(flask_app):
    # 未找到设备返回 404（不触发真 SSH）
    r = flask_app.test_client().get("/api/processes/nope")
    assert r.status_code == 404
    assert "error" in r.get_json()


def test_processes_page_served(flask_app):
    # 进程查看页静态资源可访问
    client = flask_app.test_client()
    assert client.get("/processes.html").status_code == 200
    assert client.get("/processes.js").status_code == 200


def test_config_get_returned(flask_app):
    r = flask_app.test_client().get("/api/config")
    assert r.status_code == 200
    data = r.get_json()
    assert data["devices"][0]["id"] == "spark01"
    assert "vllm" in data and "listen" in data and "ssh" in data


def test_config_save_valid(flask_app, tmp_path):
    client = flask_app.test_client()
    # 读取当前配置，合法修改后保存
    cur = client.get("/api/config").get_json()
    cur["devices"][0]["user"] = "fuqiang"
    cur["devices"][0]["password"] = "secret"
    r = client.put("/api/config", json=cur)
    assert r.status_code == 200
    assert r.get_json()["ok"] is True
    # 校验写盘 + 热应用
    rt = app_mod.get_runtime()
    assert rt.devices_cfg[0]["password"] == "secret"
    # GET 不回显明文密码（白名单视图不返回 password 键），仅带已配置标志
    got = client.get("/api/config").get_json()
    assert "password" not in got["devices"][0]
    assert got["devices"][0]["_has_password"] is True


def test_config_save_invalid(flask_app):
    client = flask_app.test_client()
    # 空设备列表 -> 400
    r = client.put("/api/config", json={"vllm": {}, "devices": []})
    assert r.status_code == 400
    # 设备重复 id -> 400
    cur = client.get("/api/config").get_json()
    cur["devices"].append(dict(cur["devices"][0]))
    r2 = client.put("/api/config", json=cur)
    assert r2.status_code == 400
    # 设备既无 host 也无 alias -> 400
    cur2 = client.get("/api/config").get_json()
    cur2["devices"][0]["host"] = ""
    cur2["devices"][0]["alias"] = ""
    r3 = client.put("/api/config", json=cur2)
    assert r3.status_code == 400


def test_api_config_dashboard_default(flask_app):
    """未配置 dashboard 时返回默认全部图表列表（向后兼容）。"""
    data = flask_app.test_client().get("/api/config").get_json()
    assert data["dashboard"]["charts"] == app_mod.DEFAULT_CHARTS


def test_config_save_dashboard_charts(flask_app):
    """保存用户勾选的图表子集，GET 回读一致且热应用。"""
    client = flask_app.test_client()
    cur = client.get("/api/config").get_json()
    cur["dashboard"] = {"charts": ["cpu", "mem", "tokrate"]}
    r = client.put("/api/config", json=cur)
    assert r.status_code == 200
    assert r.get_json()["ok"] is True
    got = client.get("/api/config").get_json()
    assert got["dashboard"]["charts"] == ["cpu", "mem", "tokrate"]
    rt = app_mod.get_runtime()
    assert rt.cfg["dashboard"]["charts"] == ["cpu", "mem", "tokrate"]


def test_config_save_dashboard_empty_keeps_empty(flask_app):
    """用户全部取消勾选（空数组）应原样保存，不回退为默认全量。"""
    client = flask_app.test_client()
    cur = client.get("/api/config").get_json()
    cur["dashboard"] = {"charts": []}
    r = client.put("/api/config", json=cur)
    assert r.status_code == 200
    got = client.get("/api/config").get_json()
    assert got["dashboard"]["charts"] == []


def test_api_config_vllm_metrics_default(flask_app):
    """未配置 dashboard.vllm_metrics 时返回默认全部参数清单（向后兼容）。"""
    data = flask_app.test_client().get("/api/config").get_json()
    assert data["dashboard"]["vllm_metrics"] == app_mod.DEFAULT_VLLM_METRICS


def test_config_save_vllm_metrics_subset(flask_app):
    """保存用户勾选的 vLLM 参数子集，GET 回读一致且热应用落盘。"""
    client = flask_app.test_client()
    cur = client.get("/api/config").get_json()
    cur["dashboard"] = {"charts": ["cpu"],
                        "vllm_metrics": ["running", "genrate", "ttft"]}
    r = client.put("/api/config", json=cur)
    assert r.status_code == 200
    got = client.get("/api/config").get_json()
    assert got["dashboard"]["vllm_metrics"] == ["running", "genrate", "ttft"]
    rt = app_mod.get_runtime()
    assert rt.cfg["dashboard"]["vllm_metrics"] == ["running", "genrate", "ttft"]


def test_config_save_vllm_metrics_empty_keeps_empty(flask_app):
    """vLLM 参数全部取消勾选（空数组）应原样保存，不回退为默认全量。"""
    client = flask_app.test_client()
    cur = client.get("/api/config").get_json()
    cur["dashboard"] = {"charts": ["cpu"], "vllm_metrics": []}
    r = client.put("/api/config", json=cur)
    assert r.status_code == 200
    got = client.get("/api/config").get_json()
    assert got["dashboard"]["vllm_metrics"] == []


# ---------- 设备控制：HTTP 200 但后台失败必须可见（回归：静默失败） ----------

def _drain(tid, timeout=5.0):
    """轮询等待指定任务结束，返回任务记录。"""
    import time
    rt = app_mod.get_runtime()
    deadline = time.time() + timeout
    while time.time() < deadline:
        t = next((x for x in rt.tasks.list() if x["id"] == tid), None)
        if t and t["status"] != "running":
            return t
        time.sleep(0.01)
    raise AssertionError("任务未在预期时间内结束")


def test_device_reboot_failure_surfaces_as_failed_task(flask_app, monkeypatch):
    """设备重启命令失败时：接口仍 200（异步语义），但任务必须 failed 且带原因。

    修复前该场景被记成 done，前端弹「操作成功」，用户以为重启了其实没有。
    """
    import fake_remote
    remote = fake_remote.FakeRemote()
    remote.power_rc = 1
    remote.power_stderr = "Failed to reboot system via logind: Access denied"
    fake_remote.install(monkeypatch, remote)

    client = flask_app.test_client()
    r = client.post("/api/device/spark01/reboot", json={})
    assert r.status_code == 200
    tid = r.get_json()["task_id"]

    t = _drain(tid)
    assert t["status"] == "failed"
    assert "Access denied" in t["message"]


def test_device_reboot_success_is_done(flask_app, monkeypatch):
    """正常路径：命令成功时任务是 done，消息含「已触发」。"""
    import fake_remote
    fake_remote.install(monkeypatch, fake_remote.FakeRemote())
    client = flask_app.test_client()
    r = client.post("/api/device/spark01/reboot", json={})
    assert r.status_code == 200
    t = _drain(r.get_json()["task_id"])
    assert t["status"] == "done"
    assert "已触发" in t["message"]


def test_device_reboot_without_power_auth_returns_error(flask_app, monkeypatch):
    """未配置电源免密：直接 409 + 明确文案，不产生后台任务。"""
    import fake_remote
    remote = fake_remote.FakeRemote()
    remote.power_auth = False
    fake_remote.install(monkeypatch, remote)

    client = flask_app.test_client()
    r = client.post("/api/device/spark01/reboot", json={})
    assert r.status_code == 409
    assert "免密" in r.get_json()["error"]
