"""高危修复回归测试：API 认证（auth.token）、配置掩码、旧值保留、form CSRF 阻断。"""
import json

import pytest

import app as app_mod

CFG_TEMPLATE = """
{
  "listen": {"host": "127.0.0.1", "port": 5099},
  "auth": {"token": "test-token-123"},
  "ssh": {"connect_timeout": 3, "batch_mode": true, "command_timeout": 10},
  "collect_interval": 60,
  "history_points": 100,
  "devices": [
    { "id": "spark01", "alias": "DGX-Spark01", "name": "fq-spark-01", "role": "head",
      "host": "192.168.0.86", "user": "fuqiang", "password": "S3cretPw" },
    { "id": "spark02", "alias": "DGX-Spark02", "name": "fq-spark-02", "role": "worker",
      "host": "192.168.0.84", "user": "fuqiang", "password": "" }
  ],
  "vllm": {
    "api_base": "http://192.168.0.86:8888", "api_key": "vllm-key-xyz",
    "model": "m", "service": "dspark-vllm.service",
    "head_device": "spark01", "container_name": "c"
  }
}
"""

AUTH = {"Authorization": "Bearer test-token-123"}


def _write_cfg(tmp_path, text: str):
    p = tmp_path / "config.json"
    p.write_text(text, encoding="utf-8")
    return p


@pytest.fixture
def flask_app(tmp_path):
    app = app_mod.create_app(str(_write_cfg(tmp_path, CFG_TEMPLATE)), start_loop=False)
    app.config["TESTING"] = True
    yield app
    app_mod.set_runtime(None)


@pytest.fixture
def noauth_app(tmp_path):
    text = CFG_TEMPLATE.replace('"auth": {"token": "test-token-123"},', "")
    app = app_mod.create_app(str(_write_cfg(tmp_path, text)), start_loop=False)
    app.config["TESTING"] = True
    yield app
    app_mod.set_runtime(None)


def test_auth_required_when_token_configured(flask_app):
    c = flask_app.test_client()
    assert c.get("/api/overview").status_code == 401          # 无 token
    assert c.get("/api/overview",
                 headers={"Authorization": "Bearer wrong"}).status_code == 401  # 错 token
    assert c.get("/api/overview", headers=AUTH).status_code == 200
    # 静态页面不受认证影响
    assert c.get("/").status_code == 200
    assert c.get("/settings").status_code == 200


def test_auth_bypass_when_no_token_configured(noauth_app):
    c = noauth_app.test_client()
    assert c.get("/api/overview").status_code == 200          # 兼容模式放行
    assert c.get("/api/config").status_code == 200


def test_config_get_masks_secrets(flask_app):
    c = flask_app.test_client()
    j = c.get("/api/config", headers=AUTH).get_json()
    # 白名单视图：敏感字段键完全不存在，仅带已配置标志
    assert "password" not in j["devices"][0] and "key_file" not in j["devices"][0]
    assert j["devices"][0]["_has_password"] is True
    assert j["devices"][1]["_has_password"] is False
    assert "api_key" not in j["vllm"]
    assert j["vllm"]["_has_api_key"] is True
    # 不泄露 token 明文
    blob = json.dumps(j, ensure_ascii=False)
    assert "S3cretPw" not in blob and "vllm-key-xyz" not in blob
    assert "test-token-123" not in blob
    assert j["auth"] == {"token_configured": True}


def test_config_put_keeps_blank_secrets(flask_app):
    c = flask_app.test_client()
    cur = c.get("/api/config", headers=AUTH).get_json()
    cur["devices"][0]["password"] = ""      # 留空 → 保留旧密码
    cur["vllm"]["api_key"] = ""             # 留空 → 保留旧 key
    # 前端表单不提交 auth 段，token 必须保留
    cur.pop("auth", None)
    r = c.put("/api/config", json=cur, headers=AUTH)
    assert r.status_code == 200
    rt = app_mod.get_runtime()
    assert rt.devices_cfg[0]["password"] == "S3cretPw"
    assert rt.vllm_cfg["api_key"] == "vllm-key-xyz"
    assert app_mod._auth_token(rt.cfg) == "test-token-123"


def test_config_put_overwrites_new_password(flask_app):
    c = flask_app.test_client()
    cur = c.get("/api/config", headers=AUTH).get_json()
    cur["devices"][0]["password"] = "new-pw"
    r = c.put("/api/config", json=cur, headers=AUTH)
    assert r.status_code == 200
    assert app_mod.get_runtime().devices_cfg[0]["password"] == "new-pw"


def test_mutation_rejects_form_post(flask_app):
    """form 编码 POST（CSRF 向量）必须被 415 拒绝，即使带有效 token。"""
    c = flask_app.test_client()
    r = c.post("/api/vllm/stop", data="x=1",
               content_type="application/x-www-form-urlencoded", headers=AUTH)
    assert r.status_code == 415
    r2 = c.post("/api/device/spark01/shutdown", data="x=1",
                content_type="application/x-www-form-urlencoded", headers=AUTH)
    assert r2.status_code == 415
    r3 = c.put("/api/config", data='{"devices":[]}',
               content_type="text/plain", headers=AUTH)
    assert r3.status_code == 415
    # 合法 JSON POST 通过
    assert c.post("/api/vllm/stop", json={}, headers=AUTH).status_code == 200


def test_noauth_still_rejects_form_post(noauth_app):
    """兼容模式（无 token）下 form 编码写操作同样被 415 拒绝。"""
    c = noauth_app.test_client()
    r = c.post("/api/vllm/stop", data="x=1",
               content_type="application/x-www-form-urlencoded")
    assert r.status_code == 415
    assert c.post("/api/vllm/stop", json={}).status_code == 200


def test_path_normalization_no_bypass(flask_app):
    """路径变体无法绕过认证：before_request 认证先行（fail-closed）。"""
    c = flask_app.test_client()
    # /api 前缀变体：认证先于路由匹配，未认证一律 401
    for path in ("/api//overview", "/api/overview//"):
        assert c.get(path).status_code == 401, path
    # 非 /api 前缀（大小写）不匹配认证范围也不匹配路由：404 无数据
    assert c.get("/API/overview").status_code == 404
    # 带正确 token：仅规范路径可达；变体路径无数据返回（308/404）
    assert c.get("/api/overview", headers=AUTH).status_code == 200
    for path in ("/api//overview", "/API/overview", "/api/overview//"):
        assert c.get(path, headers=AUTH).status_code in (308, 404), path


def test_put_persists_clean_config(flask_app, tmp_path):
    """保存后磁盘配置不含派生字段（_has_* / token_configured），敏感值正确写入。"""
    c = flask_app.test_client()
    cur = c.get("/api/config", headers=AUTH).get_json()
    assert cur["devices"][0]["_has_password"] is True     # GET 视图带标志
    cur["devices"][0]["password"] = "disk-pw"
    cur["vllm"]["api_key"] = "disk-key"
    assert c.put("/api/config", json=cur, headers=AUTH).status_code == 200

    p = tmp_path / "config.json"
    disk = json.loads(p.read_text(encoding="utf-8"))
    assert "_has_password" not in disk["devices"][0]
    assert "_has_api_key" not in disk["vllm"]
    assert "token_configured" not in disk.get("auth", {})
    assert disk["devices"][0]["password"] == "disk-pw"
    assert disk["vllm"]["api_key"] == "disk-key"
    assert disk["auth"]["token"] == "test-token-123"


def test_listen_preserved_on_save(flask_app):
    """设置页表单无 listen 字段：PUT 提交前端默认值不得覆盖旧监听配置。"""
    c = flask_app.test_client()
    cur = c.get("/api/config", headers=AUTH).get_json()
    cur["listen"] = {"host": "127.0.0.1", "port": 5000}   # 模拟前端硬编码默认值
    assert c.put("/api/config", json=cur, headers=AUTH).status_code == 200
    rt = app_mod.get_runtime()
    assert rt.cfg["listen"]["port"] == 5099                # 保留原配置


def test_api_fail_closed_without_runtime(flask_app):
    """运行时未初始化（fail-closed）：/api/* 返回 503 而非放行。"""
    app_mod.set_runtime(None)
    assert flask_app.test_client().get("/api/overview").status_code == 503
