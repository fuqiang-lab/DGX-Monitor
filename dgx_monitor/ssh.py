"""SSH 执行封装。

支持两种认证：
1. paramiko（Python 库，跨平台）：按设备配置的 host/user/password 或密钥执行，
   用于"用户名+密码"的通用配置场景。
2. 系统 ssh 命令回退：当设备未配置密码/密钥（仍用 alias），走 NVIDIA Sync 的
   密钥免密别名（兼容现状）。

SSHResult 统一返回结构，采集/控制层无感知。
"""
from __future__ import annotations

import os
import subprocess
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


def _exec_paramiko(cfg: dict, command: str, timeout: int, connect_timeout: int) -> SSHResult:
    """通过 paramiko 执行单条命令。

    cfg 需含 host、user；可选 password / key_file。优先 password，无则尝试免密密钥。
    """
    host = cfg.get("host") or cfg.get("alias")
    user = cfg.get("user") or "root"
    if not host:
        return SSHResult(-4, "", "未配置主机地址（host）")

    try:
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
        try:
            import time
            end = time.time() + timeout
            _stdin, _stdout, _stderr = client.exec_command(command, timeout=timeout)
            # 读取全部输出（exec_command 的 channel 有内置 timeout）
            out = _stdout.read(timeout).decode("utf-8", errors="replace")
            err = _stderr.read(timeout).decode("utf-8", errors="replace")
            rc = _stdout.channel.recv_exit_status()
            return SSHResult(rc, out, err)
        finally:
            client.close()
    except paramiko.AuthenticationException as exc:
        return SSHResult(-5, "", f"SSH 认证失败: {exc}")
    except paramiko.SSHException as exc:
        return SSHResult(-6, "", f"SSH 会话异常: {exc}")
    except Exception as exc:  # noqa: BLE001 - 网络/超时等统一捕获
        return SSHResult(-7, "", f"SSH 连接失败: {exc}")


def _exec_system(host: str, command: str, timeout: int, connect_timeout: int,
                 batch_mode: bool) -> SSHResult:
    """通过系统 ssh 命令执行（免密别名回退）。host 即 SSH 别名或 user@host。"""
    cmd = ["ssh", "-o", f"ConnectTimeout={connect_timeout}"]
    if batch_mode:
        cmd += ["-o", "BatchMode=yes"]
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
