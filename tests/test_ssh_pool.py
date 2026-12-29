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
        # _exec_system 走 Popen + communicate：替身要提供这两样
        returncode = 0
        pid = 4242

        def communicate(self, timeout=None):
            return b"ok", b""

        def poll(self):
            return 0

    def fake_popen(cmd, **kw):
        seen["cmd"] = cmd
        return _P()

    monkeypatch.setattr(ssh.subprocess, "Popen", fake_popen)
    res = ssh._exec_system("fq-dgx-01.local", "echo ok", 30, 8, True)
    assert res.ok
    assert res.stdout == "ok"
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
        pid = 4242

        def communicate(self, timeout=None):
            return b"ok", b""

        def poll(self):
            return 0

    def fake_popen(cmd, **kw):
        seen["cmd"] = cmd
        return _P()

    monkeypatch.setattr(ssh.subprocess, "Popen", fake_popen)
    ssh._exec_system("fq-dgx-01.local", "echo ok", 30, 8, True)
    joined = " ".join(seen["cmd"])
    assert "ControlMaster" not in joined
    assert "ControlPath" not in joined


# ─── 超时必须真正回收子进程 ──────────────────────────────────────────────

def test_exec_system_timeout_kills_child(monkeypatch):
    """命令超时后必须杀掉子进程并返回 -1，不能留下孤儿。

    回归用例：_tick 用 shutdown(wait=False) 放弃等待后立刻进下一轮，
    若超时的 ssh 不被回收，就会累积成「父进程已死、ssh 仍连着」的孤儿
    （实测 12 个孤儿 + 远端 17 个已认证但命令未执行的 sshd 会话），
    最终把后续每一轮采集都拖成超时。
    """
    killed: dict = {}

    class _P:
        returncode = None
        pid = 4242

        def communicate(self, timeout=None):
            import subprocess as _sp
            raise _sp.TimeoutExpired(cmd="ssh", timeout=timeout)

        def poll(self):
            return None          # 仍在运行 → _kill_tree 必须出手

        def kill(self):
            killed["kill"] = True

    monkeypatch.setattr(ssh.subprocess, "Popen", lambda cmd, **kw: _P())
    monkeypatch.setattr(ssh, "_kill_tree", lambda p: killed.setdefault("tree", p.pid))

    res = ssh._exec_system("fq-dgx-01.local", "sleep 999", 1, 8, True)

    assert res.returncode == -1
    assert "超时" in res.stderr
    assert killed.get("tree") == 4242, "超时后必须回收子进程"


def test_exec_system_reports_missing_ssh(monkeypatch):
    """没有 ssh 命令时返回 -2 且带明确提示（不能抛异常）。"""
    def boom(cmd, **kw):
        raise FileNotFoundError()

    monkeypatch.setattr(ssh.subprocess, "Popen", boom)
    res = ssh._exec_system("fq-dgx-01.local", "echo ok", 10, 8, True)
    assert res.returncode == -2
    assert "ssh" in res.stderr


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


def test_handshakes_do_not_serialize_across_devices(monkeypatch):
    """一台设备握手慢不能堵住其它设备。

    回归：旧实现把 `_connect()` 放在全局 `_pool_lock` 里，三台设备首轮
    串行握手（~1.1s × 3）；一台网络差（8s 超时）时其余设备整轮都在等它。
    """
    gate = threading.Event()
    started = threading.Event()
    order: list[str] = []

    class _C(_FakeClient):
        def connect(self, host, *a, **kw):
            if host == "10.0.0.1":
                started.set()
                gate.wait(5)          # 模拟慢握手
                order.append("slow")
            else:
                order.append("fast")

    monkeypatch.setattr(ssh.paramiko, "SSHClient", _C)

    slow = threading.Thread(
        target=lambda: ssh._get_conn({"id": "a", "host": "10.0.0.1"}, 8),
        daemon=True)
    slow.start()
    assert started.wait(2), "慢设备未开始握手"

    # 慢设备还卡在握手里，另一台必须能立刻建连返回
    ssh._get_conn({"id": "b", "host": "10.0.0.2"}, 8)
    assert order == ["fast"], "快设备被慢设备的握手锁住了"
    gate.set()
    slow.join(5)
    assert order == ["fast", "slow"]
    assert ssh.pool_size() == 2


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
    """认证失败重试必然同样失败，只应报错一次；失败的连接必须立即关闭。"""
    import paramiko
    count = {"n": 0, "closed": 0}

    class _C(_FakeClient):
        def __init__(self):
            super().__init__()

        def connect(self, *a, **kw):
            count["n"] += 1
            raise paramiko.AuthenticationException("bad password")

        def close(self):
            count["closed"] += 1

    monkeypatch.setattr(ssh.paramiko, "SSHClient", _C)
    r = ssh._exec_paramiko(_device(), "echo hi", 30, 8)
    assert not r.ok and r.returncode == -5
    assert count["n"] == 1, "认证失败不应重试"
    assert count["closed"] == 1, "认证失败的连接必须关闭，否则每次重试都泄漏一条 TCP 连接"
    assert ssh.pool_size() == 0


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


def test_run_without_user_does_not_crash(monkeypatch):
    """设备缺 user 时不能抛 TypeError。

    旧实现 `alias or (user + "@" + host)` 在 user 为 None 时会执行
    `None + "@"`，整台设备直接采集失败（错误信息只有「无效的主机配置」）。
    """
    seen: list[str] = []
    monkeypatch.setattr(ssh, "_exec_system",
                        lambda h, *a, **k: seen.append(h) or ssh.SSHResult(0, "", ""))

    ssh.run({"id": "a", "host": "1.2.3.4"}, "cmd")          # 无 user、无 alias
    assert seen[-1] == "1.2.3.4"

    ssh.run({"id": "b", "host": "1.2.3.4", "user": "fuqiang"}, "cmd")
    assert seen[-1] == "fuqiang@1.2.3.4"

    ssh.run({"id": "c", "host": "1.2.3.4", "user": "fuqiang",
             "alias": "c.local"}, "cmd")
    assert seen[-1] == "c.local", "alias 优先（NVIDIA Sync 生成的 Host 条目）"


# ─── 目的地改写：绕开每次调用的 mDNS 解析 ────────────────────────────────

def test_system_argv_rewrites_destination_to_ip():
    """有管理 IP 时必须改连 IP（别名仍作主机名参数，保住 config 里的 key/user）。

    背景：别名是 `*.local`，每条命令都要走一次 mDNS，而 DNS 解析不受
    ConnectTimeout 约束——回包一丢就吃满整个命令预算（实测 8s+
    「SSH 命令超时」），换 IP 后稳定 0.4s。
    """
    argv = ssh._system_ssh_argv("fq-dgx-01.local", "cmd", 8, True, None,
                                connect_host="192.168.0.86")
    assert "HostName=192.168.0.86" in argv
    assert "HostKeyAlias=fq-dgx-01.local" in argv
    # 主机名参数必须仍是别名：否则 ~/.ssh/config 的 Host 段失配，IdentityFile 丢失
    assert argv[-2] == "fq-dgx-01.local"
    assert argv[-1] == "cmd"


def test_system_argv_keeps_alias_without_ip():
    argv = ssh._system_ssh_argv("DGX-Spark01", "cmd", 8, True, None)
    assert not any(a.startswith("HostName=") for a in argv)
    assert argv[-2] == "DGX-Spark01"


def test_ip_literal_only_accepts_addresses():
    assert ssh._ip_literal("192.168.0.86") == "192.168.0.86"
    assert ssh._ip_literal("fe80::1") == "fe80::1"
    assert ssh._ip_literal("") is None
    # 域名不覆盖：可能是过期的名字，而别名还能通过 mDNS 解析
    assert ssh._ip_literal("fq-dgx-01.local") is None


def test_run_passes_ip_override_for_alias_devices(monkeypatch):
    """alias + IP 的设备走系统 ssh 时，要把 IP 作为目的地覆盖传下去。"""
    seen: dict = {}

    def fake(h, cmd, timeout, ct, batch, connect_host=None):
        seen.update(h=h, connect_host=connect_host)
        return ssh.SSHResult(0, "", "")

    monkeypatch.setattr(ssh, "_exec_system", fake)

    ssh.run({"id": "a", "host": "192.168.0.86", "alias": "a.local"}, "cmd")
    assert seen == {"h": "a.local", "connect_host": "192.168.0.86"}

    ssh.run({"id": "a", "alias": "a.local"}, "cmd")     # 没有 IP 时不做覆盖
    assert seen["connect_host"] is None


# ─── 错误分类（面板据此区分「重试中」与「真的连不上」） ──────────────────

def test_error_kind_mapping():
    assert ssh.error_kind(ssh.SSHResult(0, "ok", "")) == ""
    assert ssh.error_kind(ssh.SSHResult(-1, "", "SSH 命令超时（>8s）")) == "timeout"
    assert ssh.error_kind(ssh.SSHResult(-5, "", "SSH 认证失败")) == "auth"
    assert ssh.error_kind(ssh.SSHResult(-7, "", "SSH 连接失败")) == "connect"
    assert ssh.error_kind(ssh.SSHResult(-9, "", "未知")) == "ssh"


# ─── 子进程的 stdin 必须 DEVNULL（「命令超时」的真正成因） ─────────────────

class _FakeProc:
    """够用就行的 Popen 替身：communicate 立即返回成功。"""
    pid = 4242
    returncode = 0

    def __init__(self):
        self.timeouts = []

    def communicate(self, timeout=None):
        self.timeouts.append(timeout)
        return b"ok", b""

    def poll(self):
        return 0


def _patch_popen(monkeypatch) -> dict:
    seen: dict = {}

    def fake_popen(cmd, **kw):
        seen["cmd"] = cmd
        seen.update(kw)
        return _FakeProc()

    monkeypatch.setattr(ssh.subprocess, "Popen", fake_popen)
    return seen


def test_exec_system_passes_devnull_stdin(monkeypatch):
    """系统 ssh 的 stdin 必须显式指向 DEVNULL，绝不能继承父进程。

    这是「面板整卡变红 + 日志全是 SSH 命令超时（>8s）」的真凶（2026-10 真机，
    `DGXM_SSH_TRACE=1` 抓到的 ssh -v）：

        debug1: client_input_channel_req: channel 0 rtype exit-status reply 0
        debug1: client_input_channel_req: channel 0 rtype eow@openssh.com reply 0

    远端命令早已跑完（exit-status 0 + eow 都收到了），**ssh 客户端却不肯退出**，
    它在等 stdin。面板是后台进程，继承来的 stdin 往往是「永不 EOF」的管道，
    于是每条命令都要熬到 8s 超时被强杀——现象就是所有设备一起超时、整卡变红，
    同时留下一批「父进程已死、ssh 还连着」的孤儿和远端 stale sshd 会话。
    给 DEVNULL 后 ssh 立刻读到 EOF，命令完成即退出（实测 0.4~1.1s）。
    """
    seen = _patch_popen(monkeypatch)
    res = ssh._exec_system("some-host", "echo hi", 5, 3, True)
    assert res.returncode == 0
    assert seen["stdin"] is ssh.subprocess.DEVNULL, "stdin 被继承了（ssh 会挂在等 EOF 上）"
    assert seen["stdout"] is ssh.subprocess.PIPE
    assert seen["stderr"] is ssh.subprocess.PIPE


def test_verbose_flag_only_in_trace_mode(monkeypatch):
    """`-v` 只在 DGXM_SSH_TRACE 打开时加，正常运行不能被调试输出拖慢/污染。"""
    seen = _patch_popen(monkeypatch)

    monkeypatch.setattr(ssh, "_TRACE", False)
    ssh._exec_system("h", "cmd", 5, 3, True)
    assert "-v" not in seen["cmd"]

    monkeypatch.setattr(ssh, "_TRACE", True)
    ssh._exec_system("h", "cmd", 5, 3, True)
    assert "-v" in seen["cmd"]
    assert seen["cmd"][0] == "ssh", "-v 必须紧跟在 ssh 之后"