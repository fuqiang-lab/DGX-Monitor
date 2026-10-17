"""启动器契约测试（离线）。

为什么这些测试值得存在：启动器是用户**唯一**的入口，它的失败模式很隐蔽——
「报启动成功但实际没监听」「PID 文件丢了就以为没在跑」「端口被占还硬启」，
这些都不会让 pytest 变红，但会让面板打不开。这里把行为契约锁下来。

只做静态检查（不真的启服务）：真实启动需要 SSH/端口/长耗时，
不适合放进常规单测；实际启停行为由 .workbuddy/acceptance.py 做验收。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SH = ROOT / "dgx-monitor.sh"
PS1 = ROOT / "start.ps1"
CMD = ROOT / "dgx-monitor.cmd"


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


# ─── 两个启动器都要具备的能力 ───────────────────────────────────────────────

@pytest.mark.parametrize("path", [SH, PS1], ids=["sh", "ps1"])
def test_launcher_exists(path):
    assert path.exists(), f"{path.name} 不存在"


@pytest.mark.parametrize("path", [SH, PS1], ids=["sh", "ps1"])
def test_has_state_dependent_options(path):
    """需求核心：运行中给「停止/重启」，未运行给「前台/后台」。"""
    src = _read(path)
    for kw in ("重启", "停止", "前台", "后台"):
        assert kw in src, f"{path.name} 缺少「{kw}」选项"
    # 必须有「当前是否运行」的判定分支，而不是一套固定菜单
    assert re.search(r"运行时|已在运行|运行中", src), f"{path.name} 缺少运行状态分支"


@pytest.mark.parametrize("path", [SH, PS1], ids=["sh", "ps1"])
def test_detects_orphan_process(path):
    """PID 文件丢失但端口仍在服务时，必须识别为「在运行」。

    否则会给「启动」选项，点了撞端口——用户看到的是「启动失败」而不是
    「已经在跑」。这是实际踩过的坑。
    """
    src = _read(path)
    assert re.search(r"游离|端口.*占用|PortBusy|port_busy", src), \
        f"{path.name} 未处理游离进程"


@pytest.mark.parametrize("path", [SH, PS1], ids=["sh", "ps1"])
def test_separates_bind_and_probe_host(path):
    """监听地址 ≠ 访问地址：0.0.0.0 不能用来发请求。

    把 config 的 listen.host 直接拿去拼 URL 探活，会在 host=0.0.0.0 时
    永远探活失败（0.0.0.0 不是可路由目标）。
    """
    src = _read(path)
    assert re.search(r"0\.0\.0\.0", src), f"{path.name} 未处理 0.0.0.0 绑定地址"
    assert re.search(r"127\.0\.0\.1", src), f"{path.name} 未回退到回环地址探活"


@pytest.mark.parametrize("path", [SH, PS1], ids=["sh", "ps1"])
def test_verifies_startup_actually_worked(path):
    """启动后必须验证「真的能访问」，不能只看进程还在。"""
    src = _read(path)
    # 必须存在轮询/健康检查
    assert re.search(r"Test-Healthy|healthy|api/overview", src), \
        f"{path.name} 缺少启动后健康校验"


@pytest.mark.parametrize("path", [SH, PS1], ids=["sh", "ps1"])
def test_refuses_when_port_busy(path):
    """端口被占用时必须拒绝启动。"""
    src = _read(path)
    assert re.search(r"已被占用|被占用", src), f"{path.name} 未检查端口占用"
    assert re.search(r"listen\.port|listen\.port|port", src)


@pytest.mark.parametrize("path", [SH, PS1], ids=["sh", "ps1"])
def test_waits_for_port_release_on_stop(path):
    """stop 后要等端口真正释放，否则紧接着的 restart 会撞端口。"""
    src = _read(path)
    assert re.search(r"已释放|释放", src), f"{path.name} stop 未确认端口释放"


@pytest.mark.parametrize("path", [SH, PS1], ids=["sh", "ps1"])
def test_never_kills_itself(path):
    """兜底清端口时不能把自己的 PID 当成目标杀掉。"""
    src = _read(path)
    if path is PS1:
        assert re.search(r"\$PID\b", src), "start.ps1 未排除自身 PID"
    else:
        assert re.search(r"getpid|getppid", src), "dgx-monitor.sh 未排除自身 PID"


# ─── 各启动器独有的检查 ────────────────────────────────────────────────────

def test_sh_avoids_gbk_crash():
    """中文 Windows 控制台是 GBK，Python 直接 print 非 GBK 字符会崩。

    脚本里的 python 片段必须走 UTF-8 字节输出或 errors=replace，
    否则进程名/端口信息带一个特殊字符就会让诊断输出整个消失。
    """
    src = _read(SH)
    assert "stdout.buffer" in src or "errors=" in src, \
        "dgx-monitor.sh 的 python 片段未做编码保护"


def test_sh_has_valid_shell_syntax():
    """bash -n 静态校验。

    bash 通常不在 Windows PATH 上（Git for Windows 只把 cmd 加进去），
    所以除了 PATH 还要试标准安装位置，避免这条用例总是被跳过。
    """
    import os
    import shutil
    import subprocess

    candidates = [shutil.which("bash")]
    for env in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        base = os.environ.get(env)
        if base:
            candidates.append(os.path.join(base, "Git", "bin", "bash.exe"))
    candidates.append(r"C:\Program Files\Git\bin\bash.exe")

    bash = next((c for c in candidates if c and os.path.exists(c)), None)
    if not bash:
        pytest.skip("未找到 bash（非 Windows 且未安装），跳过语法校验")

    r = subprocess.run([bash, "-n", str(SH)], capture_output=True, text=True)
    assert r.returncode == 0, f"dgx-monitor.sh 语法错误: {r.stderr}"


def test_ps1_parses_without_error():
    """用 PowerShell 自己的解析器校验 start.ps1 语法。"""
    import shutil
    import subprocess

    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("未找到 PowerShell，跳过语法校验")
    script = (
        "$e=$null;"
        f"[System.Management.Automation.Language.Parser]::ParseFile('{PS1}',"
        "[ref]$null,[ref]$e)|Out-Null;"
        "if($e.Count){$e|ForEach-Object{$_.Message};exit 1}else{exit 0}"
    )
    r = subprocess.run([pwsh, "-NoProfile", "-Command", script],
                       capture_output=True, text=True)
    assert r.returncode == 0, f"start.ps1 语法错误: {r.stdout}{r.stderr}"


def test_ps1_does_not_assign_automatic_variables():
    """不能给 $args / $PID / $HOME 等自动变量赋值（易出意外且难查）。"""
    src = _read(PS1)
    for bad in ("$args =", "$PID =", "$HOME =", "$input =", "$error ="):
        assert bad not in src, f"start.ps1 给自动变量赋值: {bad}"


def test_ps1_exit_codes_are_meaningful():
    """非交互动作失败要返回非 0，否则脚本/CI 无法察觉失败。"""
    src = _read(PS1)
    assert "exit $script:exitCode" in src, "start.ps1 未以显式退出码结束"
    assert "exitCode = 1" in src, "start.ps1 失败路径未设置非 0 退出码"


def test_cmd_launcher_delegates_to_sh():
    """Windows 双击入口应调用 dgx-monitor.sh，且找不到 Git Bash 时给明确提示。"""
    src = _read(CMD)
    assert "dgx-monitor.sh" in src
    assert "Git Bash not found" in src or "Git Bash" in src


def test_gitignore_covers_runtime_artifacts():
    """启动器产物不能进版本库。"""
    gi = _read(ROOT / ".gitignore")
    for f in (".dgx-monitor.pid", ".dgx-monitor.log", ".dgx-monitor.log.err"):
        assert f in gi, f".gitignore 未忽略 {f}"


def test_readme_documents_launchers():
    """README 要写清三个入口的差别（否则用户不知道 .ps1 的存在）。"""
    rd = _read(ROOT / "README.md")
    for name in ("start.ps1", "dgx-monitor.cmd", "dgx-monitor.sh"):
        assert name in rd, f"README 未提到 {name}"