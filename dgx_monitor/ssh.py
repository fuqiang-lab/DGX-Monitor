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
import ipaddress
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


#: returncode → 错误类别。上层（collector/app/前端）据此区分「这一轮没在预算
#: 内跑完，正在重试」与「真的连不上 / 认证失败」——以前一律显示
#: 「⚠ 无法连接：SSH 命令超时」，把 mDNS 抖动和密码错误混为一谈。
ERROR_KINDS: dict[int, str] = {
    -1: "timeout",   # 命令超时（含 DNS 解析 + 握手；本轮到点被回收）
    -2: "env",       # 本机没有 ssh 命令
    -3: "exec",      # 子进程执行/管道异常
    -4: "config",    # 设备配置缺 host/alias
    -5: "auth",      # 认证失败（密码/密钥不对）
    -6: "session",   # 会话层异常（对端断开等）
    -7: "connect",   # 连不上（不可达/端口不通）
}


def error_kind(res: SSHResult) -> str:
    """把 SSHResult 归成 UI 可区分的类别；成功时返回空串。"""
    if res.ok:
        return ""
    return ERROR_KINDS.get(res.returncode, "ssh")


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
    try:
        client.connect(host, port=int(cfg.get("port") or 22),
                       username=user, look_for_keys=True, allow_agent=True, **kwargs)
    except BaseException:
        # 认证/握手失败时 paramiko 不会自动关闭 transport（SSHClient.connect
        # 只在成功路径返回），失败对象又从未进入连接池，_drop() 找不到它。
        # 不显式关闭就会留下 TCP 连接和线程：每轮采集重试都新增一条，最终
        # 触发远端 sshd MaxStartups，失败密码还会持续累加 faillock 锁定。
        try:
            client.close()
        except Exception:  # noqa: BLE001 - 清理失败不能掩盖原始异常
            pass
        raise
    return client


#: 每设备一把「建连锁」：只串行化**同一台设备**的握手。
#: 不能拿全局 _pool_lock 包住 _connect()——那会让一台设备 8s 的握手超时
#: 把其它设备全堵住（实测三台设备首轮串行握手 ~3.3s，并行只要 ~1.1s，
#: 正好吃掉大半个采集周期）。
_conn_locks: dict[tuple, threading.Lock] = {}


def _usable(conn) -> bool:
    """连接可用 = 未空闲过久且链路仍活。"""
    if conn is None:
        return False
    if IDLE_RECONNECT_SEC > 0 and time.time() - conn.used_at > IDLE_RECONNECT_SEC:
        return False
    return conn.alive()


def _key_lock(key: tuple) -> threading.Lock:
    """取得某设备的建连锁（不存在则创建）。"""
    with _pool_lock:
        lk = _conn_locks.get(key)
        if lk is None:
            lk = _conn_locks[key] = threading.Lock()
        return lk


def _get_conn(cfg: dict, connect_timeout: int) -> "_Conn":
    """取得该设备的常驻连接（不存在、已失效或空闲过久则重建）。"""
    key = _identity(cfg)
    with _pool_lock:
        conn = _pool.get(key)
        if _usable(conn):
            conn.used_at = time.time()
            return conn
        if conn is not None:
            _discard_locked(key, conn)

    # 握手在池锁之外做：同键并发只有第一个线程真的建连，其余在这里等锁后复用。
    with _key_lock(key):
        with _pool_lock:
            conn = _pool.get(key)
            if _usable(conn):
                conn.used_at = time.time()
                return conn
        conn = _Conn(_connect(cfg, connect_timeout))
        with _pool_lock:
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


#: 子进程「不弹控制台」标志。Windows 上每轮采集都会 spawn 若干 ssh，
#: 不指定会各自拉起一个 conhost.exe；非 Windows 平台该常量不存在，取 0。
_NO_WINDOW_FLAG = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

#: 单条系统 ssh 超过该耗时即记一条告警（秒）。正常情况下探测脚本 ~1s，
#: 超过 5s 已经值得追查——历史上「面板卡住」就是从这里开始的。
_SLOW_WARN_SEC = 5.0


def _decode(raw: bytes | None) -> str:
    """子进程输出按 UTF-8 解码（与原先 text=True + errors=replace 一致）。"""
    if not raw:
        return ""
    return raw.decode("utf-8", errors="replace")


def _kill_tree(proc) -> None:
    """杀掉子进程及其整棵进程树。

    Windows 上只 kill 父进程会留下子进程；ssh.exe 本身通常没有子进程，
    但用整树回收更稳妥，且与 Linux 的 killpg 语义对齐。
    """
    if proc is None or proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=10)
        else:
            proc.kill()
    except Exception:  # noqa: BLE001 - 回收尽力而为，失败也要继续兜底
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


#: 诊断开关：`DGXM_SSH_TRACE=1` 时把每条系统 ssh 的起止/耗时写进日志。
#: 面板出现「多台设备一起超时」时，从外部只能看到「ssh 子进程还活着」，
#: 分不清是进程创建慢、握手慢还是登录后执行慢——这条 trace 用来定位。
_TRACE = os.environ.get("DGXM_SSH_TRACE", "").strip() not in ("", "0", "false")


def _trace(msg: str) -> None:
    try:
        print(f"[ssh-trace] {time.strftime('%H:%M:%S')} {msg}", flush=True)
    except Exception:  # noqa: BLE001 - 日志失败绝不影响主流程
        pass


def _log_slow(host: str, elapsed: float, pid: int) -> None:
    """记录一条慢命令告警（stdout，stderr 留给错误）。

    采集循环本身没有日志，排查「面板卡住」时无从下手——至少把超时与
    异常慢的调用留痕，便于事后定位是哪台设备、挂了多久。
    """
    try:
        print(f"[ssh] 慢命令 host={host} elapsed={elapsed:.1f}s pid={pid}",
              flush=True)
    except Exception:  # noqa: BLE001 - 日志失败绝不影响主流程
        pass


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


def _ip_literal(value: str) -> str | None:
    """配置里的 host 只有确实是 IP 字面量时才拿来当目的地。

    刻意不接受域名：`host` 可能是过期的名字，而别名（NVIDIA Sync 的
    `*.local`）仍能通过 mDNS 解析——那种情况下覆盖反而弄巧成拙。
    """
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        ipaddress.ip_address(raw.split("%")[0])
    except ValueError:
        return None
    return raw


def _system_ssh_argv(host: str, command: str, connect_timeout: int,
                     batch_mode: bool, control_path: str | None,
                     connect_host: str | None = None) -> list[str]:
    """构造系统 ssh 命令行（纯函数，便于测试）。

    `connect_host` 是配置里设备的管理 IP：此时仍把**别名**作为 ssh 的主机名
    参数（这样 `~/.ssh/config` 里 `Host <别名>` 那段照旧生效，IdentityFile /
    User 都不会丢），再用 `-o HostName=<ip>` 把目的地改写成 IP，
    并用 `HostKeyAlias` 让 known_hosts 仍按别名校验。

    为什么必须这么做：别名是 `fq-dgx-0X.local`，每次调用都要走一次 mDNS
    （Windows 上解析成 IPv6 link-local），而 **DNS 解析阶段不受
    ConnectTimeout 约束**。mDNS 回包一丢，ssh 在连上之前就耗掉整个命令
    预算，面板上就是「SSH 命令超时（>8s）」——真机实测同一台设备
    alias 偶尔 8s+、换成 IP 稳定 0.4s。
    """
    cmd = ["ssh", "-o", f"ConnectTimeout={connect_timeout}"]
    if batch_mode:
        cmd += ["-o", "BatchMode=yes"]
    if connect_host and connect_host != host:
        cmd += ["-o", f"HostName={connect_host}", "-o", f"HostKeyAlias={host}"]
    if control_path:
        # ControlPersist=300：主连接空闲 5 分钟后自动退出，避免遗留 ssh 进程。
        # 注意 ControlPath 目录必须先存在，否则 ssh 会拒绝复用（回退成每次重连）。
        cmd += ["-o", "ControlMaster=auto",
                "-o", f"ControlPath={control_path}",
                "-o", "ControlPersist=300"]
    cmd += [host, command]
    return cmd


def _exec_system(host: str, command: str, timeout: int, connect_timeout: int,
                 batch_mode: bool, connect_host: str | None = None) -> SSHResult:
    """通过系统 ssh 命令执行（免密别名回退）。host 即 SSH 别名或 user@host。

    `connect_host` 见 `_system_ssh_argv`：有 IPv4/IPv6 字面量时改连 IP，
    绕开每次调用的 mDNS 解析。

    使用 OpenSSH 的**连接复用**（ControlMaster/ControlPath）：首条命令建立
    主连接，后续命令走同一通道，省掉每次的密钥交换。实测单次握手约
    1.1~2.3s，而复用后同一台设备的往返降到 ~0.15s——这正是采集周期
    （默认 5s）被吃满的主因。机制与 sparkDash 的持久 SSH 通道等价
    （server/collectors/ssh.js 的 ControlMaster/ControlPersist）。
    """
    cmd = _system_ssh_argv(host, command, connect_timeout, batch_mode,
                           _control_path(host), connect_host)
    if _TRACE:
        # 定位「握手卡在哪一步」只能靠 ssh 自己的调试输出（stderr）。
        cmd.insert(1, "-v")
    # 每次调用都记 pid：超时回收的日志要能对上具体是哪条命令。
    proc = None
    _started = time.time()
    try:
        # stdin **必须**显式指向 DEVNULL，不能继承父进程的 stdin。
        # 这是「面板偶发整卡红、日志里 SSH 命令超时（>8s）」的真正成因：
        # trace 的 -v 输出显示远端早已 `exit-status reply 0` + `eow`（命令跑完了），
        # 而 ssh 客户端仍不退出——它在等 stdin。继承来的 stdin 若是「永不 EOF」
        # 的管道（后台进程常见的状态），ssh 收完结果后就一直挂着，直到被超时杀掉。
        # 用 DEVNULL 后 ssh 立刻读到 EOF，命令完成即退出。
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                creationflags=_NO_WINDOW_FLAG)
    except FileNotFoundError:
        return SSHResult(-2, "", "未找到 ssh 命令，请确认 OpenSSH 已安装并在 PATH 中")
    except OSError as exc:
        return SSHResult(-3, "", f"SSH 执行失败: {exc}")

    if _TRACE:
        _trace(f"start pid={proc.pid} host={host} argv={' '.join(cmd[1:7])}")

    try:
        out, err = proc.communicate(timeout=timeout)
        return SSHResult(proc.returncode, _decode(out), _decode(err))
    except subprocess.TimeoutExpired:
        # 必须在超时时**主动回收**：原先用 subprocess.run 时它自己会 kill，
        # 但 _tick 用 shutdown(wait=False) 放弃等待、下一轮马上再起一条，
        # 一旦 ssh 偶发长时间不返回，就会累积成一批「父进程已死、ssh 仍
        # 连着」的孤儿进程（实测 12 个孤儿、远端 17 个已认证但命令未执行
        # 的 sshd 会话，拖垮后续每一轮采集）。
        _kill_tree(proc)
        try:
            out2, err2 = proc.communicate(timeout=5)
            if _TRACE:
                tail = _decode(err2).strip().splitlines()[-6:]
                _trace(f"TIMEOUT pid={proc.pid} host={host} stderr_tail={tail}")
        except Exception:  # noqa: BLE001 - 回收失败也不能再抛，否则上层会误判
            pass
        return SSHResult(-1, "", f"SSH 命令超时（>{timeout}s）")
    except Exception as exc:  # noqa: BLE001 - 管道/编码等异常统一兜底
        _kill_tree(proc)
        return SSHResult(-3, "", f"SSH 执行失败: {exc}")
    finally:
        # 超时与「异常慢」都经过这里，日志只记一次。
        elapsed = time.time() - _started
        if elapsed > _SLOW_WARN_SEC:
            _log_slow(host, elapsed, proc.pid if proc else 0)
        if _TRACE:
            _trace(f"end pid={proc.pid if proc else 0} host={host} "
                   f"elapsed={elapsed:.2f}s rc={proc.returncode if proc else '?'}")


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
        # 注意别写成 `a or b if cond else None`：那样 user 缺失时会执行
        # `None + "@"` 直接 TypeError，整台设备采集变成「无效的主机配置」。
        sys_host = None
        #: 目的地覆盖：配置里的 host 是 IP 字面量时改连它，别让每条命令都去
        #: 做一次 mDNS 解析（见 _system_ssh_argv 的长注释）。
        connect_host = None
        if has_host:
            user = host.get("user") or ""
            sys_host = host.get("alias") or (f"{user}@{host['host']}" if user
                                              else host["host"])
            # 只有「别名 ≠ 目的地」时才需要覆盖；直接用 IP 当 sys_host 时无需多传
            if host.get("alias") and sys_host != host["host"]:
                connect_host = _ip_literal(host["host"])
        else:
            sys_host = host.get("alias")
        if sys_host:
            return _exec_system(sys_host, command, timeout, connect_timeout,
                                batch_mode, connect_host=connect_host)
        return SSHResult(-4, "", "无效的主机配置")
    return _exec_system(host, command, timeout, connect_timeout, batch_mode)
