"""SSH 连接复用的单元测试（离线，不发起真实连接）。

覆盖三件事：
1. 参数化路径选择：有 host+凭据走 paramiko（复用常驻连接），否则走系统 ssh。
2. ControlMaster 开关：Windows 必须关闭（OpenSSH 不支持 ControlPath），
   类 Unix 必须打开且路径可创建——这条直接决定采集周期能否压下来。
3. 常驻连接的复用与失效重建、以及 close_all 的清理语义。

这些用例锁死的是「不要退回每次都重连」这一性能前提：真机实测单次握手
约 1.1~2.3s，退回重连会让 5s 的采集周期被握手吃满。
"""
from __future__ import annotations

import os
import threading

import pytest

from dgx_monitor import ssh


@pytest.fixture(autouse=True)
def _clean_pool():
    """每个用例前后都清空连接池，避免用例间相互污染。"""
    ssh.close_all()
    yield
    ssh.close_all()


# ─── ControlMaster 开关 ──────────────────────────────────────────────────

@pytest.fixture
def posix_paths(monkeypatch, tmp_path):
    """把 _control_path 的平台判定与临时目录替换成可控值。

    注意不能直接 patch `ssh.os.name`：`ssh.os` 就是全局 os 模块，改 `name`
    会同时把 `os.path` 切成 posixpath，导致 Windows 上的 tmp_path 被判成
    不存在的目录，测试结果失真。这里改为打桩一个专用的平台标记。
    """
    real_isdir = os.path.isdir  # 必须先抓住原函数，否则打桩后自调用会无限递归
    monkeypatch.setattr(ssh, "_is_windows", lambda: False)
    monkeypatch.setattr(ssh.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(ssh.os.path, "isdir",
                        lambda p: True if p == "/tmp" else real_isdir(p))
    return tmp_path


def test_control_path_disabled_on_windows(monkeypatch):
    """Windows OpenSSH 不支持 ControlPath（传了会 'getsockname failed'），
    必须返回 None，否则所有 SSH 调用直接失败。"""
    monkeypatch.setattr(ssh, "_is_windows", lambda: True)
    assert ssh._control_path("fq-dgx-01.local") is None


def test_control_path_enabled_on_posix(posix_paths):
    """类 Unix（容器内即生产环境）必须给出可用的短 socket 路径。"""
    path = ssh._control_path("fq-dgx-01.local")
    assert path is not None
    # 目录必须被主动创建：ssh 不会自建，缺目录会静默退回每次握手
    assert os.path.isdir(os.path.dirname(path))
    assert len(path) < ssh.MAX_CONTROL_PATH


def test_control_path_falls_back_to_short_tmp(posix_paths):
    """TMPDIR 过深时必须回退到短路径（或放弃复用），不能返回超长路径。"""
    deep = os.path.join(str(posix_paths), "a" * 60, "b" * 60, "c" * 60)
    ssh.tempfile.gettempdir = lambda: deep
    path = ssh._control_path("fq-dgx-01.local")
    assert path is None or len(path) < ssh.MAX_CONTROL_PATH


def test_control_path_is_stable_and_unique(monkeypatch, tmp_path):
    """同一 host 必须得到同一路径（否则复用不了），不同 host 必须不同。"""
    monkeypatch.setattr(ssh.os, "name", "posix")
    monkeypatch.setattr(ssh.tempfile, "gettempdir", lambda: str(tmp_path))
    a1 = ssh._control_path("fq-dgx-01.local")
    a2 = ssh._control_path("fq-dgx-01.local")
    b = ssh._control_path("fq-dgx-02.local")
    assert a1 == a2
    assert a1 != b


def test_exec_system_passes_controlmaster_options(monkeypatch, posix_paths):
    """Unix 上真正下发的 ssh 命令必须带复用参数，且该目录已存在。"""
    seen: dict = {}

    class _P:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return _P()

    monkeypatch.setattr(ssh.subprocess, "run", fake_run)
    res = ssh._exec_system("fq-dgx-01.local", "echo ok", 30, 8, True)
    assert res.ok
    joined = " ".join(seen["cmd"])
    assert "ControlMaster=auto" in joined
    assert "ControlPath=" in joined
    assert "ControlPersist=300" in joined
    assert "-o ConnectTimeout=8" in joined


def test_exec_system_omits_controlmaster_on_windows(monkeypatch):
    """Windows 下不能出现任何 Control* 参数。"""
    monkeypatch.setattr(ssh, "_is_windows", lambda: True)
    seen: dict = {}

    class _P:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return _P()

    monkeypatch.setattr(ssh.subprocess, "run", fake_run)
    ssh._exec_system("fq-dgx-01.local", "echo ok", 30, 8, True)
    joined = " ".join(seen["cmd"])
    assert "ControlMaster" not in joined
    assert "ControlPath" not in joined


# ─── 常驻连接的复用 / 重建 ───────────────────────────────────────────────

class _FakeTransport:
    def __init__(self, active=True):
        self._active = active

    def is_active(self):
        return self._active


class _FakeClient:
    """最小 paramiko.SSHClient 替身：记录 connect/close 次数。"""

    def __init__(self, transport=None):
        self.closed = False
        self._transport = transport if transport is not None else _FakeTransport()
        self.set_missing_host_key_policy = lambda p: None

    def connect(self, *a, **kw):
        _COUNTS["connect"] += 1

    def get_transport(self):
        return self._transport

    def exec_command(self, command, timeout=None):
        import io
        out = io.BytesIO(b"hello")
        err = io.BytesIO(b"")

        class _Ch:
            def recv_exit_status(self):
                return 0

        out.channel = _Ch()
        return None, out, err

    def close(self):
        self.closed = True
        _COUNTS["close"] += 1


_COUNTS = {"connect": 0, "close": 0}


def _device():
    return {"id": "d1", "host": "10.0.0.1", "user": "u", "password": "p",
            "alias": "d1.local"}


def test_paramiko_reuses_one_connection_across_calls(monkeypatch):
    """核心断言：连续调用只握手一次——这正是省下 1.1~2.3s/轮 的来源。"""
    _COUNTS.update(connect=0, close=0)

    class _C(_FakeClient):
        def __init__(self):
            super().__init__()

        def connect(self, *a, **kw):
            _COUNTS["connect"] += 1
            self.set_missing_host_key_policy = lambda p: None

    monkeypatch.setattr(ssh.paramiko, "SSHClient", _C)
    dev = _device()
    for _ in range(5):
        r = ssh._exec_paramiko(dev, "echo hi", 30, 8)
        assert r.ok and r.stdout == "hello"
    assert _COUNTS["connect"] == 1, "5 次调用应只握手 1 次"
    assert ssh.pool_size() == 1


def test_dead_connection_is_rebuilt(monkeypatch):
    """连接被判失效时应重建，而不是继续用坏连接。"""
    _COUNTS.update(connect=0, close=0)

    class _C(_FakeClient):
        def __init__(self):
            super().__init__(transport=_FakeTransport(active=False))

    monkeypatch.setattr(ssh.paramiko, "SSHClient", _C)
    dev = _device()
    ssh._exec_paramiko(dev, "echo hi", 30, 8)
    ssh._exec_paramiko(dev, "echo hi", 30, 8)
    assert _COUNTS["connect"] == 2, "失效连接必须重建"


def test_execution_failure_drops_and_retries_once(monkeypatch):
    """执行中连接断开（对端超时关闭）应丢弃并重试一次，最终成功。"""
    _COUNTS.update(connect=0, close=0)
    state = {"fail_first": True}

    class _C(_FakeClient):
        def __init__(self):
            super().__init__()

        def exec_command(self, command, timeout=None):
            if state["fail_first"]:
                state["fail_first"] = False
                raise RuntimeError("Socket is closed")
            return super().exec_command(command, timeout)

    monkeypatch.setattr(ssh.paramiko, "SSHClient", _C)
    r = ssh._exec_paramiko(_device(), "echo hi", 30, 8)
    assert r.ok and r.stdout == "hello"
    assert _COUNTS["connect"] == 2, "首次失败后应重连一次"


def test_execution_failure_twice_returns_error_not_raise(monkeypatch):
    """连续两次失败必须返回错误结果（调用方靠 ok/returncode 判定），不抛异常。"""

    class _C(_FakeClient):
        def __init__(self):
            super().__init__()

        def exec_command(self, command, timeout=None):
            raise RuntimeError("boom")

    monkeypatch.setattr(ssh.paramiko, "SSHClient", _C)
    r = ssh._exec_paramiko(_device(), "echo hi", 30, 8)
    assert not r.ok
    assert r.returncode == -6
    assert "boom" in r.stderr


def test_auth_failure_is_not_retried(monkeypatch):
    """认证失败重试必然同样失败，只应报错一次。"""
    import paramiko
    count = {"n": 0}

    class _C(_FakeClient):
        def __init__(self):
            super().__init__()

        def connect(self, *a, **kw):
            count["n"] += 1
            raise paramiko.AuthenticationException("bad password")

    monkeypatch.setattr(ssh.paramiko, "SSHClient", _C)
    r = ssh._exec_paramiko(_device(), "echo hi", 30, 8)
    assert not r.ok and r.returncode == -5
    assert count["n"] == 1, "认证失败不应重试"


def test_close_all_empties_pool(monkeypatch):
    monkeypatch.setattr(ssh.paramiko, "SSHClient", _FakeClient)
    ssh._exec_paramiko(_device(), "echo hi", 30, 8)
    assert ssh.pool_size() == 1
    ssh.close_all()
    assert ssh.pool_size() == 0


def test_pool_is_thread_safe(monkeypatch):
    """多线程并发采集各设备时，池操作不能抛异常或漏连接。"""
    monkeypatch.setattr(ssh.paramiko, "SSHClient", _FakeClient)
    errors: list = []

    def worker(n):
        try:
            ssh._exec_paramiko(
                {"id": f"d{n}", "host": f"10.0.0.{n}", "user": "u",
                 "password": "p", "alias": f"d{n}.local"},
                "echo hi", 30, 8)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(1, 9)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert ssh.pool_size() == 8


# ─── 路径选择 ────────────────────────────────────────────────────────────

def test_run_routes_by_credentials(monkeypatch):
    """有 host+凭据 -> paramiko；只有 host 无凭据 -> 系统 ssh 别名。"""
    calls: list = []
    monkeypatch.setattr(ssh, "_exec_paramiko",
                        lambda *a, **k: calls.append("paramiko") or ssh.SSHResult(0, "", ""))
    monkeypatch.setattr(ssh, "_exec_system",
                        lambda *a, **k: calls.append("system") or ssh.SSHResult(0, "", ""))

    ssh.run({"id": "a", "host": "1.2.3.4", "alias": "a.local"}, "cmd")
    assert calls[-1] == "system", "无凭据应走系统 ssh（NVIDIA Sync 免密别名）"

    ssh.run({"id": "b", "host": "1.2.3.4", "alias": "b.local", "password": "x"}, "cmd")
    assert calls[-1] == "paramiko", "有密码应走 paramiko"