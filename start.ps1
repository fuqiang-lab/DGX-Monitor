<#
.SYNOPSIS
    DGX Spark 监控仪表盘 — Windows 启动器（纯 PowerShell，不依赖 Git Bash）。

.DESCRIPTION
    启动时先检测服务是否在运行，据此给出不同选项：

      - 已在运行  -> 重启 / 停止
      - 未运行    -> 前台启动 / 后台启动

    「后台启动」的进程完全脱离本窗口，关闭窗口后服务继续运行。

    与 dgx-monitor.sh 的分工：两者功能等价，任选其一即可。
    .sh 需要 Git Bash；本脚本只用 Windows 自带的 PowerShell + Python。

.PARAMETER Action
    直接执行某个动作而不进菜单：
      start-bg / start-fg / restart / stop / status / menu（默认）

.EXAMPLE
    .\start.ps1
    .\start.ps1 status
    .\start.ps1 restart
#>
[CmdletBinding()]
param(
    [ValidateSet('', 'menu', 'start-bg', 'start-fg', 'restart', 'stop', 'status')]
    [string]$Action = 'menu'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# 脚本所在目录 = 项目根（不受调用方 cwd 影响）
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $Root

$PidFile  = Join-Path $Root '.dgx-monitor.pid'
$LogFile  = Join-Path $Root '.dgx-monitor.log'
$ConfigJs = Join-Path $Root 'config.json'

# ── 读取监听配置 ───────────────────────────────────────────────────────────
function Get-ListenConfig {
    $bind = '127.0.0.1'
    $port = 5000
    if (Test-Path -LiteralPath $ConfigJs) {
        try {
            $cfg = Get-Content -LiteralPath $ConfigJs -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($cfg.listen) {
                if ($cfg.listen.host) { $bind = [string]$cfg.listen.host }
                if ($cfg.listen.port) { $port = [int]$cfg.listen.port }
            }
        } catch {
            Write-Host "   (config.json 解析失败，使用默认 127.0.0.1:5000)" -ForegroundColor DarkYellow
        }
    }
    [pscustomobject]@{ Bind = $bind; Port = $port }
}

$listen = Get-ListenConfig
$Port   = $listen.Port

# 「监听地址」≠「访问地址」：0.0.0.0 是「监听所有网卡」的绑定地址，
# 不能用来发请求（不是可路由目标）。探活一律走回环地址。
$probeHost = switch ($listen.Bind) {
    '0.0.0.0' { '127.0.0.1' }
    '::'      { '127.0.0.1' }
    '*'       { '127.0.0.1' }
    ''        { '127.0.0.1' }
    default   { $listen.Bind }
}
$Url = "http://${probeHost}:${Port}/api/overview"

# ── 基础探测 ───────────────────────────────────────────────────────────────
function Get-RecordedPid {
    if (-not (Test-Path -LiteralPath $PidFile)) { return $null }
    $raw = (Get-Content -LiteralPath $PidFile -Raw -ErrorAction SilentlyContinue)
    if (-not $raw) { return $null }
    $n = 0
    if ([int]::TryParse($raw.Trim(), [ref]$n)) { return $n }
    return $null
}

function Test-PidAlive {
    $procId = Get-RecordedPid
    if (-not $procId) { return $false }
    return [bool](Get-Process -Id $procId -ErrorAction SilentlyContinue)
}

# 占用端口的进程（返回 PSCustomObject 数组）
function Get-PortOwner {
    $owners = @()
    try {
        $conns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    } catch {
        $conns = $null
    }
    foreach ($c in @($conns)) {
        if (-not $c) { continue }
        $p = Get-Process -Id $c.OwningProcess -ErrorAction SilentlyContinue
        $owners += [pscustomobject]@{
            Pid  = $c.OwningProcess
            Name = if ($p) { $p.ProcessName } else { '?' }
        }
    }
    # 去重（同一 PID 可能在 IPv4/IPv6 各有一条）
    return @($owners | Sort-Object Pid -Unique)
}

function Test-PortBusy { return @(Get-PortOwner).Count -gt 0 }

function Test-Healthy {
    try {
        $r = Invoke-WebRequest -Uri $Url -TimeoutSec 3 -UseBasicParsing
        return $r.StatusCode -ge 200 -and $r.StatusCode -lt 300
    } catch {
        return $false
    }
}

# 「当前是否在运行」= 有 PID 记录且存活，或端口被占用。
# 只认 PID 文件会漏掉游离进程（PID 文件丢失但服务还在跑）。
function Test-Running { return (Test-PidAlive) -or (Test-PortBusy) }

function Show-PortOwner {
    $owners = Get-PortOwner
    if (-not $owners) { Write-Host "   (未能识别占用进程)" -ForegroundColor DarkGray; return }
    foreach ($o in $owners) { Write-Host ("   PID {0} ({1})" -f $o.Pid, $o.Name) -ForegroundColor DarkYellow }
}

# ── 启动 / 停止 ────────────────────────────────────────────────────────────
function Find-Python {
    foreach ($c in @('python', 'python3', 'py')) {
        $cmd = Get-Command $c -ErrorAction SilentlyContinue
        if ($cmd) { return $cmd.Source }
    }
    throw "未找到 Python。请安装 Python 并确保在 PATH 中。"
}

function Start-Background {
    if (Test-PidAlive) {
        Write-Host "!! 已有运行实例 (PID $(Get-RecordedPid))，请先 stop 或选择 restart。" -ForegroundColor Red
        return $false
    }
    if (Test-PortBusy) {
        Write-Host "!! 端口 $Port 已被占用，无法启动。占用进程：" -ForegroundColor Red
        Show-PortOwner
        Write-Host "   请先释放端口（或改 config.json 的 listen.port）。"
        return $false
    }

    $py = Find-Python
    Set-Content -LiteralPath $LogFile -Value '' -Encoding UTF8   # 清空日志，便于定位本次失败

    # 不用 Start-Job / 管道，那些会随父会话一起终止。
    # 变量名避开 $args（PowerShell 自动变量，赋值易出意外）。
    $pyArgs = @('app.py', '--host', $listen.Bind, '--port', "$Port")
    $proc = Start-Process -FilePath $py -ArgumentList $pyArgs -WorkingDirectory $Root `
                          -RedirectStandardOutput $LogFile -RedirectStandardError "$LogFile.err" `
                          -WindowStyle Hidden -PassThru
    Set-Content -LiteralPath $PidFile -Value "$($proc.Id)" -Encoding ASCII

    # 轮询确认真的能访问。只看「进程还在」不够——端口没监听也算失败，
    # 那样会误报「已启动」而用户打开页面是空的。
    for ($i = 0; $i -lt 20; $i++) {
        if (Test-Healthy) {
            Write-Host "==> 后台已启动 PID $($proc.Id)，地址 http://${probeHost}:${Port}/" -ForegroundColor Green
            Write-Host "    日志: $LogFile"
            Write-Host "    可关闭本窗口，服务会继续在后台运行（用 .\start.ps1 stop 停止）。" -ForegroundColor DarkGray
            return $true
        }
        if ($proc.HasExited) { break }
        Start-Sleep -Milliseconds 500
    }

    # 失败：清理残留并打印日志帮助定位
    Write-Host "!! 启动失败：进程未能在 $Port 端口提供服务。" -ForegroundColor Red
    if (-not $proc.HasExited) { Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue }
    Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
    foreach ($f in @($LogFile, "$LogFile.err")) {
        if ((Test-Path -LiteralPath $f) -and (Get-Item -LiteralPath $f).Length -gt 0) {
            Write-Host "---- $([IO.Path]::GetFileName($f)) 末尾 ----" -ForegroundColor DarkGray
            Get-Content -LiteralPath $f -Tail 15 | ForEach-Object { Write-Host "   $_" -ForegroundColor DarkGray }
        }
    }
    return $false
}

function Start-Foreground {
    if (Test-PidAlive) {
        Write-Host "!! 已有后台运行实例 (PID $(Get-RecordedPid))，请先 stop。前台需无运行实例。" -ForegroundColor Red
        return
    }
    if (Test-PortBusy) {
        Write-Host "!! 端口 $Port 已被占用，无法前台启动。占用进程：" -ForegroundColor Red
        Show-PortOwner
        return
    }
    $py = Find-Python
    Write-Host "==> 前台启动（Ctrl+C 停止），监听 $($listen.Bind):$Port" -ForegroundColor Green
    & $py app.py --host $listen.Bind --port "$Port"
}

function Stop-Service {
    if (Test-PidAlive) {
        $procId = Get-RecordedPid
        Write-Host "==> 停止 PID $procId"
        Stop-Process -Id $procId -ErrorAction SilentlyContinue
        # 轮询等待退出，别固定 sleep：慢机器上可能还没退就进入下一步
        for ($i = 0; $i -lt 50; $i++) {
            if (-not (Get-Process -Id $procId -ErrorAction SilentlyContinue)) { break }
            Start-Sleep -Milliseconds 100
        }
        if (Get-Process -Id $procId -ErrorAction SilentlyContinue) {
            Write-Host "==> 进程未退出，强制结束..." -ForegroundColor DarkYellow
            Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
            Start-Sleep -Milliseconds 500
        }
        Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
        Write-Host "==> 已停止（PID $procId）"
    } else {
        Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
        Write-Host "==> 无 PID 记录"
    }

    # 兜底：清理端口上残留的进程（覆盖「PID 文件丢了但服务还在跑」）
    $owners = Get-PortOwner
    foreach ($o in $owners) {
        if ($o.Pid -eq $PID) { continue }        # 绝不杀自己
        Write-Host "==> 清理端口残留进程 PID $($o.Pid) ($($o.Name))"
        Stop-Process -Id $o.Pid -Force -ErrorAction SilentlyContinue
    }

    # 等端口真正释放，否则紧接着的 restart 会撞端口占用
    for ($i = 0; $i -lt 30; $i++) {
        if (-not (Test-PortBusy)) { break }
        Start-Sleep -Milliseconds 100
    }
    if (Test-PortBusy) {
        Write-Host "!! 端口 $Port 仍被占用：" -ForegroundColor Red
        Show-PortOwner
        return $false
    }
    Write-Host "==> 停止完成（端口 $Port 已释放）" -ForegroundColor Green
    return $true
}

function Show-Status {
    if (Test-PidAlive) {
        $code = '000'
        try {
            $r = Invoke-WebRequest -Uri $Url -TimeoutSec 3 -UseBasicParsing
            $code = $r.StatusCode
        } catch { }
        $color = if ($code -eq '000') { 'Yellow' } else { 'Green' }
        Write-Host "● 运行中: PID $(Get-RecordedPid), 地址 ${probeHost}:${Port}, /api/overview => $code" -ForegroundColor $color
    } elseif (Test-PortBusy) {
        Write-Host "⚠ 端口 $Port 已被占用，但无 PID 记录（游离进程）：" -ForegroundColor Yellow
        Show-PortOwner
        if (Test-Healthy) {
            Write-Host "  该端口响应正常，看起来就是本服务在跑。用 stop 可清理。" -ForegroundColor DarkGray
        }
    } else {
        Write-Host "○ 未运行"
    }
}

function Restart-Service {
    $old = Get-RecordedPid
    Write-Host "==> 重启实例 (旧 PID $(if ($old) { $old } else { '无' }))"
    if (-not (Stop-Service)) {
        Write-Host "!! 端口未释放，重启中止。" -ForegroundColor Red
        return $false
    }
    Start-Sleep -Milliseconds 500
    return (Start-Background)
}

# ── 交互菜单 ───────────────────────────────────────────────────────────────
function Show-Menu {
    while ($true) {
        Write-Host ''
        Write-Host '========================='
        Write-Host ' DGX Spark 监控 启动器'
        Write-Host " 监听: $($listen.Bind):$Port"
        Write-Host '========================='

        if (Test-Running) {
            if (Test-PidAlive) {
                Write-Host " 当前: ● 运行中 (PID $(Get-RecordedPid))" -ForegroundColor Green
            } else {
                Write-Host ' 当前: ● 运行中 (游离进程，无 PID 记录)' -ForegroundColor Yellow
            }
            Write-Host '   1) 重启（后台）'
            Write-Host '   2) 停止'
            Write-Host '   3) 查看状态'
            Write-Host '   0) 退出'
            $choice = Read-Host ' 请选择 [1-3]'
            switch ($choice) {
                '1' { Restart-Service }
                '2' { Stop-Service }
                '3' { Show-Status }
                '0' { return }
                ''  { return }
                default { Write-Host ' (请输入有效数字)' -ForegroundColor DarkYellow }
            }
        } else {
            Write-Host ' 当前: ○ 未运行'
            Write-Host '   1) 前台启动（占用此终端）'
            Write-Host '   2) 后台启动（可关闭窗口）'
            Write-Host '   0) 退出'
            $choice = Read-Host ' 请选择 [1-2]'
            switch ($choice) {
                '1' { Start-Foreground }
                '2' { [void](Start-Background) }
                '0' { return }
                ''  { return }
                default { Write-Host ' (请输入有效数字)' -ForegroundColor DarkYellow }
            }
        }
    }
}

# ── 入口 ───────────────────────────────────────────────────────────────────
# 非交互动作失败时必须以非 0 退出码结束，否则调用方（脚本/CI）无法察觉失败。
$script:exitCode = 0
switch ($Action) {
    'start-bg' { if (-not (Start-Background)) { $script:exitCode = 1 } }
    'start-fg' { Start-Foreground }
    'restart'  { if (-not (Restart-Service)) { $script:exitCode = 1 } }
    'stop'     { if (-not (Stop-Service)) { $script:exitCode = 1 } }
    # status 退出码约定：0=在运行；3=未运行。
    # 判定必须与菜单一致（Test-Running = PID 存活 **或** 端口被占用）：
    # 只用 Test-PidAlive 会把「PID 文件丢了但服务还在跑」误判成未运行。
    'status'   {
        Show-Status
        if (Test-Running) { $script:exitCode = 0 } else { $script:exitCode = 3 }
    }
    default    { Show-Menu }
}
exit $script:exitCode