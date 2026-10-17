"""SSH 执行封装。

支持两种认证：
1. paramiko（Python 库，跨平台）：按设备配置的 host/user/password 或密钥执行，
   用于"用户名+密码"的通用配置场景。
2. 系统 ssh 命令回退：当设备未配置密码/密钥（仍用 alias），走 NVIDIA Sync 的
   密钥免密别名（兼容现状）。

SSHResult 统一返回结构，采集/控制层无感知。

**连接复用（性能关键）**：paramiko 路径复用每设备的常驻连接，不再每次执行都
握手。实测单次握手约 1.1~2.3s，而探测脚本里的具体命令（echo/df/ps/nvidia-smi）
本身几乎不耗时——每 5s 一轮、每轮每台重连一次，等于把绝大部分采集周期耗在
密钥交换上（真机实测一轮 4.19/1.06/3.79s，逼近 5s 间隔）。复用后单轮降到
亚秒级。参见 sparkDash 的持久 SSH 通道（server/collectors/ssh.js）。
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field

import paramiko


@dataclass
class SSHResult:
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    @property
    def output(self) -> str:
        return (self.stdout or "") + (self.stderr or "")

    @property
    def text(self) -> str:
        return (self.stdout or "").strip()


# ─── 常驻连接池 ──────────────────────────────────────────────────────────
# 键为设备身份（host/port/user/凭据），值为一条保持打开的 paramiko 连接。
# 一条设备一个连接：采集循环里每台设备只由自己的工作线程访问，不存在同键
# 并发；但为稳妥仍按「每键一把锁」串行化，避免控制类命令与采集撞同一条通道。
#
# 连接可能被对端因空闲超时/网络抖动断开，故失效时自动重连并重试一次
# （见 _run_paramiko）。所有失败都退化成携带错误信息的 SSHResult，
# 调用方（collector/control）无需感知连接生命周期。

_pool: dict[tuple, "_Conn"] = {}
_pool_lock = threading.Lock()
#: 连接空闲多久后主动弃用重建（秒）。0 表示不因空闲而重建。
IDLE_RECONNECT_SEC = 300
#: ControlPath（AF_UNIX socket）路径长度上限。OpenSSH 的 sockaddr_un 为
#: 108 字节（含类型/NUL），留出余量取 100；超限的路径 ssh 无法创建。
MAX_CONTROL_PATH = 100


class _Conn:
    """一条常驻 SSH 连接及其访问锁。"""

    __slots__ = ("client", "lock", "used_at")

    def __init__(self, client: paramiko.SSHClient):
        self.client = client
        self.lock = threading.Lock()
        self.used_at = time.time()

    def alive(self) -> bool:
        """连接是否仍然可用（传输层已建立且未失效）。"""
        try:
            t = self.client.get_transport()
            return t is not None and t.is_active()
        except Exception:  # noqa: BLE001 - 任何异常都视为不可用
            return False


def _identity(cfg: dict) -> tuple:
    """连接池键：连接参数相同的设备共用一条连接。

    凭据参与键（避免换了密码仍复用旧连接），但不参与日志输出。
    """
    host = cfg.get("host") or cfg.get("alias") or ""
    return (
        host,
        int(cfg.get("port") or 22),
        cfg.get("user") or "root",
        cfg.get("password") or "",
        cfg.get("key_file") or "",
    )


def _connect(cfg: dict, connect_timeout: int) -> paramiko.SSHClient:
    """新建一条 paramiko 连接（调用方保证不并发）。"""
    host = cfg.get("host") or cfg.get("alias")
    user = cfg.get("user") or "root"
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    kwargs: dict = {"timeout": connect_timeout, "banner_timeout": connect_timeout}
    if cfg.get("password"):
        kwargs["password"] = cfg["password"]
    else:
        key_file = cfg.get("key_file")
        if key_file and os.path.exists(os.path.expanduser(key_file)):
            kwargs["key_filename"] = os.path.expanduser(key_file)
        # 无 key_file 时让 paramiko 自动尝试 ~/.ssh 默认密钥
    client.connect(host, port=int(cfg.get("port") or 22),
                   username=user, look_for_keys=True, allow_agent=True, **kwargs)
    return client


def _get_conn(cfg: dict, connect_timeout: int) -> "_Conn":
    """取得该设备的常驻连接（不存在、已失效或空闲过久则重建）。"""
    key = _identity(cfg)
    with _pool_lock:
        conn = _pool.get(key)
        stale_idle = (conn is not None and IDLE_RECONNECT_SEC > 0
                      and time.time() - conn.used_at > IDLE_RECONNECT_SEC)
        if conn is not None and (stale_idle or not conn.alive()):
            _discard_locked(key, conn)
            conn = None
        if conn is None:
            conn = _Conn(_connect(cfg, connect_timeout))
            _pool[key] = conn
        conn.used_at = time.time()
        return conn


def _discard_locked(key: tuple, conn: "_Conn") -> None:
    """关闭并从池中移除连接（须已持有 _pool_lock）。"""
    if _pool.get(key) is conn:
        _pool.pop(key, None)
    try:
        conn.client.close()
    except Exception:  # noqa: BLE001 - 关闭失败无所谓，连接已不可用
        pass


def _drop(cfg: dict) -> None:
    """主动丢弃某设备的常驻连接（下次调用重新握手）。"""
    key = _identity(cfg)
    with _pool_lock:
        conn = _pool.get(key)
        if conn is not None:
            _discard_locked(key, conn)


def close_all() -> None:
    """关闭全部常驻连接（进程退出/热重载时调用，避免句柄泄漏）。"""
    with _pool_lock:
        for key, conn in list(_pool.items()):
            _discard_locked(key, conn)


def pool_size() -> int:
    """当前池中连接数（测试与诊断用）。"""
    with _pool_lock:
        return len(_pool)


def _exec_paramiko(cfg: dict, command: str, timeout: int, connect_timeout: int) -> SSHResult:
    """通过 paramiko 执行单条命令（复用常驻连接）。

    连接失效（对端断开/网络抖动）时自动重建并重试一次；重试仍失败则返回
    带错误信息的 SSHResult。认证失败不重试——重试必然同样失败。
    """
    host = cfg.get("host") or cfg.get("alias")
    if not host:
        return SSHResult(-4, "", "未配置主机地址（host）")

    last_err = ""
    for attempt in (1, 2):
        try:
            conn = _get_conn(cfg, connect_timeout)
        except paramiko.AuthenticationException as exc:
            _drop(cfg)
            return SSHResult(-5, "", f"SSH 认证失败: {exc}")
        except paramiko.SSHException as exc:
            _drop(cfg)
            last_err = f"SSH 会话异常: {exc}"
            if attempt == 2:
                return SSHResult(-6, "", last_err)
            continue
        except Exception as exc:  # noqa: BLE001 - 网络/超时等统一捕获
            _drop(cfg)
            last_err = f"SSH 连接失败: {exc}"
            if attempt == 2:
                return SSHResult(-7, "", last_err)
            continue

        # 串行化同键访问：采集与控制可能同时用到同一台设备
        with conn.lock:
            try:
                _stdin, _stdout, _stderr = conn.client.exec_command(
                    command, timeout=timeout)
                # 读取全部输出（exec_command 的 channel 已带 timeout，read() 读到 EOF）
                # 注意：read(timeout) 会把 timeout 当作"最多读多少字节"，切勿传字节数
                out = _stdout.read().decode("utf-8", errors="replace")
                err = _stderr.read().decode("utf-8", errors="replace")
                rc = _stdout.channel.recv_exit_status()
                conn.used_at = time.time()
                return SSHResult(rc, out, err)
            except paramiko.AuthenticationException as exc:
                _drop(cfg)
                return SSHResult(-5, "", f"SSH 认证失败: {exc}")
            except Exception as exc:  # noqa: BLE001
                # 复用中的连接可能已被对端关闭：丢弃后重试一次（重连）
                _drop(cfg)
                last_err = f"SSH 执行失败: {exc}"
                if attempt == 2:
                    return SSHResult(-6, "", last_err)
                continue
    return SSHResult(-6, "", last_err or "SSH 执行失败")


def _is_windows() -> bool:
    """是否运行在 Windows（用于决定能否用 ControlMaster）。

    抽成函数便于测试替换：`os.name` 是全局的，直接打桩会连 `os.path` 一起
    切换成 posixpath，测试结果不可信。
    """
    return os.name == "nt"


def _control_path(host: str) -> str | None:
    """ControlMaster 的 socket 路径；不支持时返回 None（退化为每次重连）。

    - Windows 的 OpenSSH **不支持 Unix domain socket 复用**，传 ControlPath
      会导致命令直接失败；因此 Windows 上一律返回 None（保持原行为）。
    - 容器/类 Unix 上用临时目录下的短名 socket。路径必须足够短（AF_UNIX
      限制约 104 字节），故取 host 的哈希而非原串。
    - 目录不存在时 ssh 不会自建，会静默退回每次握手，故这里主动创建。
    """
    if _is_windows():
        return None
    name = "cm-" + hashlib.sha1(host.encode("utf-8", "replace")).hexdigest()[:16]
    # 优先用 TMPDIR；AF_UNIX 路径上限约 104 字节（含结尾 NUL），TMPDIR 很深时
    # 超限 ssh 会静默退回每次握手，故退化到长度可控的 /tmp。
    candidates = [os.path.join(tempfile.gettempdir(), "dgxmon-ssh")]
    if os.path.isdir("/tmp"):
        candidates.append("/tmp/dgxmon-ssh")
    for base in candidates:
        path = os.path.join(base, name)
        if len(path) >= MAX_CONTROL_PATH:
            continue
        try:
            os.makedirs(base, mode=0o700, exist_ok=True)
        except OSError:
            continue
        return path
    return None


def _exec_system(host: str, command: str, timeout: int, connect_timeout: int,
                 batch_mode: bool) -> SSHResult:
    """通过系统 ssh 命令执行（免密别名回退）。host 即 SSH 别名或 user@host。

    使用 OpenSSH 的**连接复用**（ControlMaster/ControlPath）：首条命令建立
    主连接，后续命令走同一通道，省掉每次的密钥交换。实测单次握手约
    1.1~2.3s，而复用后同一台设备的往返降到 ~0.15s——这正是采集周期
    （默认 5s）被吃满的主因。机制与 sparkDash 的持久 SSH 通道等价
    （server/collectors/ssh.js 的 ControlMaster/ControlPersist）。
    """
    cmd = ["ssh", "-o", f"ConnectTimeout={connect_timeout}"]
    if batch_mode:
        cmd += ["-o", "BatchMode=yes"]
    ctl = _control_path(host)
    if ctl:
        # ControlPersist=300：主连接空闲 5 分钟后自动退出，避免遗留 ssh 进程。
        # 注意 ControlPath 目录必须先存在，否则 ssh 会拒绝复用（回退成每次重连）。
        cmd += ["-o", "ControlMaster=auto",
                "-o", f"ControlPath={ctl}",
                "-o", "ControlPersist=300"]
    cmd += [host, command]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace")
        return SSHResult(p.returncode, p.stdout or "", p.stderr or "")
    except subprocess.TimeoutExpired:
        return SSHResult(-1, "", f"SSH 命令超时（>{timeout}s）")
    except FileNotFoundError:
        return SSHResult(-2, "", "未找到 ssh 命令，请确认 OpenSSH 已安装并在 PATH 中")
    except OSError as exc:
        return SSHResult(-3, "", f"SSH 执行失败: {exc}")


def run(host: str, command: str, timeout: int = 60,
        connect_timeout: int = 8, batch_mode: bool = True) -> SSHResult:
    """执行远程命令。host 可为设备配置 dict 或别名。

    - 传 dict（含 host/user/password）：优先 paramiko（密码或密钥）
    - 传字符串（SSH 别名 / user@host）：走系统 ssh 密钥免密回退
    """
    if isinstance(host, dict):
        # paramiko 路径：需 host 且显式配了 password/或 key_file（否则可能是系统密钥场景）
        has_host = bool(host.get("host"))
        has_cred = bool(host.get("password") or host.get("key_file"))
        if has_host and has_cred:
            return _exec_paramiko(host, command, timeout, connect_timeout)
        # 有 host 但无明文凭据 -> 用系统 ssh 密钥（alias 或 user@host 均可）
        sys_host = host.get("alias") or (host.get("user") + "@" + host["host"]) if has_host else None
        sys_host = sys_host or host.get("alias")
        if sys_host:
            return _exec_system(sys_host, command, timeout, connect_timeout, batch_mode)
        return SSHResult(-4, "", "无效的主机配置")
    return _exec_system(host, command, timeout, connect_timeout, batch_mode)
