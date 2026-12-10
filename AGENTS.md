# AGENTS.md

Flask dashboard that monitors a DGX Spark cluster over SSH (paramiko) plus a DeepSeek vLLM service, with remote control (reboot/shutdown, vLLM start/stop) and hot-reloadable config. Frontend is vanilla JS with **hand-written SVG sparklines — no chart library, no build step** (ECharts was dropped in the sparkDash refactor; do not re-introduce it). Code comments and README are written in Chinese — keep that convention when adding comments.

## Setup / run

- `pip install -r requirements.txt` (flask, requests, paramiko)
- `config.json` is **gitignored and holds secrets** (SSH passwords, vLLM API key). It does not exist fresh-checkout; copy from `config.example.json`. Never commit `config.json`, `data/`, or `.dgx-monitor.*`.
- Run: `python app.py [--host 0.0.0.0] [--port N] [--config PATH]`. Config path also overridable via `DGX_MONITOR_CONFIG` env var.
- **启动器有三个等价入口**，改动任一个时注意保持行为一致（`tests/test_launcher.py` 会卡住常见退化）：
  `start.ps1`（纯 PowerShell，Windows 推荐）、`dgx-monitor.cmd`（双击，转调 .sh）、`dgx-monitor.sh`（Git Bash / Linux）。
  交互菜单按「当前是否在运行」给**不同**选项：运行中 → 重启/停止；未运行 → 前台/后台。
  非交互动作 `start-bg|start-fg|restart|stop|status` 两套都支持，失败必须返回非 0（status：0=在运行，3=未运行）。
  几个踩过的坑（别再犯）：
  - **「监听地址」≠「访问地址」**：`listen.host` 的 `0.0.0.0` 只能用于绑定，
    拿它拼 URL 探活会永远失败。探活一律用回环地址（脚本里是 `PROBE_HOST` / `$probeHost`）。
  - **只看 PID 文件会漏掉游离进程**：手动 kill 或异常退出后 PID 文件可能丢失而服务还在跑。
    此时若判成「未运行」就会给「启动」选项，一点就撞端口。必须同时看端口占用。
  - **启动后要验证真的能访问**，不能只看进程还在——端口没监听也算失败，
    否则会误报「已启动」而用户打开页面是空的。端口被占时要**拒绝启动**并列出占用进程。
  - **stop 要等端口真正释放**再去 restart，固定 sleep 在慢机器上不够。
    `stop` 在端口仍被占用时必须返回非 0，`restart` 据此中止——否则会「报重启完成」但实际撞端口没起来。
  - **退出码要透传**：`dgx-monitor.cmd` 结尾的 `pause`/`endlocal` 会把 errorlevel 归零，
    必须 `set "RC=%errorlevel%"` + `endlocal & exit /b %RC%`，且 `pause` 只在无参数（双击）时执行。
  - `status` 的「是否运行」判定必须与菜单一致（PID 存活 **或** 端口被占用），只看 PID 会漏掉游离进程。
  - **换行符由 `.gitattributes` 固定**：`*.sh` = LF（CRLF 的 `#!/bin/sh` 在容器里报
    `$'\r': command not found`，服务直接起不来）、`*.cmd` = CRLF（cmd.exe 不认 LF-only，
    多个标签会被拼成一行执行）。`.cmd` 里**只写 ASCII**：GBK 控制台下 UTF-8 中文注释会被截断成命令。
  - 兜底清理端口时**绝不杀自己**（`$PID` / `os.getpid()`、`os.getppid()`）。
  - 中文 Windows 控制台是 GBK：脚本里的 **Python 片段**若 `print` 非 GBK 字符
    （如 `⚠`）会抛 `UnicodeEncodeError` 让整段诊断输出消失。走 `sys.stdout.buffer`
    写 UTF-8 字节，或加 `errors="replace"`。注意 bash 自己的 `echo` 没这个问题。
- Docker: `docker compose up -d --build`. `config.json` and `data/` (SQLite) are mounted volumes, never baked into the image; `docker-entrypoint.sh` fixes SSH file perms (Windows mounts default to 777, which OpenSSH rejects) and rewrites NVIDIA Sync SSH aliases into the container.
- **Docker gotcha (cost me an hour once)**: compose must use `${USERPROFILE}/.ssh`, **not** `${HOME}/.ssh`. Docker Desktop on Windows does not set `HOME`, so `${HOME}/.ssh` resolves to a nonexistent `/.ssh` and mounts as an **empty dir** → no `known_hosts` in the container → every device fails with `Host key verification failed`. Symptom looks like an SSH/alias problem, but the real cause is the empty mount. The entrypoint also injects `Host *` + `StrictHostKeyChecking accept-new` as a fallback (mirrors paramiko's `AutoAddPolicy`), and its appended managed block is idempotent (`MARKER`) so restarts don't duplicate NVIDIA Sync aliases.
- Device `alias` in `config.json` **must match the `Host` entry in the SSH config exactly** — NVIDIA Sync generates `fq-dgx-01.local`, so `alias: "fq-dgx-01"` (no `.local`) fails. Verify with `ssh -o BatchMode=yes <alias> hostname`.
- When the dashboard is running in Docker, tests that touch SQLite can hit `database is locked` from the live container writing `data/metrics.db` — `docker compose down` before a full `pytest` run.

## Tests

```powershell
python -m pytest tests/          # 338 tests, all offline — no SSH/network needed
```

- Every fixture builds a temp `config.json` and calls `app_mod.create_app(path, start_loop=False)` so the background collect thread never starts; teardown resets the process-global runtime with `app_mod.set_runtime(None)`.
- New tests should follow the existing mock pattern: monkeypatch `app_mod.time.time` for a fake clock and `dgx_monitor.collector.ssh.run` to fake SSH results.
- `tests/test_smoke.py` covers the `collector.parse_*` parsers; `tests/test_stats.py` covers what `_tick()` writes into both stores; `tests/test_status.py` covers the `/api/overview` status summary; `tests/test_engine.py` covers vLLM/SGLang engine detection, Prometheus mapping and service-control fallbacks; `tests/test_history_export.py` covers the CSV export contract and the history-page metric labels.
- 性能相关用例（改这几处前先看）：`tests/test_ssh_pool.py`（连接复用/ControlMaster 开关/失效重建）、`tests/test_collect_loop.py`（单台卡住不拖垮整轮、vLLM 超时沿用上次结论）、`tests/test_history_batch.py`（批量历史接口契约 + 前端确实调了它）、`tests/test_persist.py` 里的 `append_many` 与分块清理用例。
- `tests/test_launcher.py`：启动器的契约（按键分支、游离进程识别、监听≠访问地址、失败返回非 0、语法），
  只做静态检查。**真实启停行为**另用 `.workbuddy/acceptance.py` 验收（会真的起停服务，
  不适合放进常规单测）。
- `tests/fake_remote.py` 的 `FakeRemote` 也响应 `sudo -n -l`（返回 `SUDOERS_TEXT`，
  可用 `sudo_authorized=False` 模拟未授权）与 `ls <dir>/svc.sh`（`svc_scripts`）。
- 跑测试前先 `docker compose down`：容器与测试会争同一个 `data/metrics.db`（sqlite locked）。
- No lint/typecheck config exists; pytest is the only verification.

## 性能：为什么这样写（改动前务必对照）

实测基线（真机，2026-10）：单轮采集 4.19 / 1.06 / 3.79 秒，而 `collect_interval`
默认 5 秒 —— 占空比 84%，一抖动就掉 tick，面板表现为「更新慢」。四道防线：

- **SSH 连接必须复用**（`dgx_monitor/ssh.py`）。实测每条命令的**固定开销 ~1.1s**
  就是握手：`echo ok` 1.13s、`nvidia-smi` 1.18s、`df` 1.21s——命令本身几乎不耗时
  （远端实测整条探测脚本的**执行**只要 0.87s）。两条路径都要保持复用：
  - paramiko 路径走 `_pool` 常驻连接（`_get_conn`），失效才重建 + 重试一次。
  - 系统 ssh 路径走 `ControlMaster=auto` + `ControlPath`（`_control_path`）。
    **Windows 必须关闭**（`_is_windows()`）——Windows OpenSSH 不支持
    ControlPath，传了会直接报 `getsockname failed: Not a socket`（已实测）。
    生产跑在 Linux 容器里，该分支生效。
  别改成「一次调用一次连接」：那会退回 4 秒级周期。
- **SQLite 必须批量写**（`SQLiteStore.append_many`）。逐条 `append()` 每次一个
  commit，实测 **1.84ms/行**；合并成单事务 **0.02ms/行（约 90 倍）**。
  一轮 3 台 × ~30 指标 ≈ 90 行，逐条写要 167ms，批量只要 1.9ms。
  **新增指标时不要再写回逐条 append 的循环**。注意 `append()` 仍是「立即落盘」
  语义（历史页查询依赖它），批量路径同样立即提交，不要攒批。
- **采集必须有超时预算**（`app._tick`）。每台设备 `fut.result(timeout=...)` 共用一个
  deadline（`budget = min(30, max(10, interval*2))`，**至少 2 个采集周期**——
  head 机单轮实测 3~4s，与默认 5s 间隔同量级，预算给太紧会把「慢但健康」的设备
  误判成超时）；vLLM 状态采集单独一个预算（`max(3, interval)`）。没有它时，一台设备
  SSH 挂起会把整轮拖到 `command_timeout`（默认 90s）——实测**35.5 秒**才返回，
  就是「所有设备一起变慢、面板长时间不更新」的成因。
  另外 `ThreadPoolExecutor` 不能写成 `with` 语句：`__exit__` 会 `shutdown(wait=True)`，
  等于白等卡住的 worker。
- **保留期清理必须分块**（`SQLiteStore._maybe_cleanup`）。删过期行要用**完整主键**
  `(ts, device_id, metric)`，**不能只按 `ts`** —— ts 是毫秒时间戳且不唯一（同一轮
  采集的所有指标共用同一 ts），只按 ts 删会误删其他设备同刻的数据，并因 rowcount
  偏小而提前退出留下残留（两个坑都实测复现过）。循环终止条件看「是否还有候选行」，
  别看 `rowcount < LIMIT`。单轮有 `_CLEANUP_MAX_ROWS` 上限，因为清理跑在采集写入
  路径上。历史教训：一条 `DELETE` 删 2900 万行在 5 天保留期下堆积了 29 天（库涨到
  2.5GB）——单事务太大，中断即全回滚，永远清不完。存量清理脚本：
  `python scripts/clean-metrics-db.py`（含 VACUUM）。
- **前端 sparkline 走批量接口**：`/api/history/batch` 一次取回所有序列。原来每个
  sparkline 各打一次 `/api/history/<dev>/<metric>`，详情区展开时每轮 20 个 HTTP；
  批量后 1 个。`refreshSparks()` 保留逐个请求的兜底路径（老后端）。
  `poll()` 在 `document.hidden` 时空转，`visibilitychange` 回前台立即补刷。
- **电源授权探测必须异步**（`app._refresh_power_auth`）。`check_power_auth` 是
  每台一条 SSH（`sudo -n -l`），以前在 `_tick` 里**串行**跑，超时还是 20s：
  链路一抖就是 3×20s，历史库实测 61.7 / 70.9s 的面板空档。现在 `_tick` 只按
  30s 周期**触发后台线程**（上一轮没跑完就跳过，`_POWER_PROBE_STALE=120` 兜底
  永不返回的探测），本轮采集照常发布。因此 `power_auth` 初值是 **`None`（未探测）**
  而不是 `False`——前端只有 `=== false` 才显示「电源未授权」，否则启动瞬间会误报。
  `check_power_auth` 超时 5s、`check_systemctl_auth` 10s（原 20s / 25s），理由同上。

## 采集超时 ≠ 设备离线（改动前务必对照）

面板上那句「⚠ 无法连接：SSH 命令超时（>8s）」曾经同时代表几件完全不同的事，
用户第一反应是「网络坏了」，而实际下一轮往往就恢复了。四层处理：

0. **子进程 stdin 必须 `DEVNULL`**（`ssh._exec_system` 的 `Popen`）——**这是真凶**。
   2026-10 真机用 `DGXM_SSH_TRACE=1` 抓到 `ssh -v` 的尾巴：

   ```
   debug1: client_input_channel_req: channel 0 rtype exit-status reply 0
   debug1: client_input_channel_req: channel 0 rtype eow@openssh.com reply 0
   ```

   远端命令**早已跑完**（exit-status 0 + eow 都收到了），ssh 客户端却不肯退出：
   它在等 stdin。面板是后台进程，继承来的 stdin 往往是「永不 EOF」的管道
   （`Start-Process -WindowStyle Hidden`／父 shell 退出后尤其如此），于是每条
   命令都要熬到超时被 taskkill —— 现象就是**所有设备一起超时、整卡变红**，
   日志只剩 8.2s / 5.2s 的 `慢命令`，还留下一堆「父进程已死、ssh 还连着」的
   孤儿和远端 stale `sshd: user@notty` 会话。改成 `stdin=subprocess.DEVNULL`
   后 ssh 立刻读到 EOF，完成即退出：实测 0.4~1.1s，200 秒 50 次采样 0 失败。
   **别删这一行**，`tests/test_ssh_pool.py::test_exec_system_passes_devnull_stdin`
   会卡住。排查同类问题用 `DGXM_SSH_TRACE=1`（会加 `-v` 并打印 start/end/TIMEOUT
   与远端 stderr 尾巴，默认关闭）。

1. **目的地改写**（`ssh._system_ssh_argv`）：设备配了 `host`（IP 字面量）时，
   ssh 的**主机名参数仍是 alias**（保住 `~/.ssh/config` 里 `Host <alias>` 段的
   `User` / `IdentityFile`），另加 `-o HostName=<ip>` 改目的地、
   `-o HostKeyAlias=<alias>` 让 known_hosts 仍按别名校验。
   原因：alias 是 `*.local`，每条命令都要走一次 mDNS，而**DNS 解析阶段不受
   `ConnectTimeout` 约束**——回包一丢就吃满整个命令预算。真机实测 alias 偶尔
   8s+，换 IP 稳定 0.4s。`_ip_literal()` 只认 IP，域名不覆盖（可能是过期名字，
   而别名还能通过 mDNS 解析）。
2. **错误分类**（`ssh.ERROR_KINDS` / `error_kind()`）：returncode → `timeout`
   （-1）/ `auth`（-5）/ `connect`（-7）/ `env` / `exec` / `config` / `session`。
   `collector.collect` 的离线结果带 `error_kind`，`_tick` 写进 `state[*].error_kind`
   与 `fail_count`（成功清零），`/api/overview` 的 `status` 多出
   `errorKind` / `failCount` / `state`。
3. **服务端定档**（`app._device_status`，`OFFLINE_AFTER_FAILURES = 2`）：
   `state = "timeout"` 仅当「本轮超时 **且** 连续失败 < 2」，其余一律 `"offline"`。
   `health` 口径不变（超时仍是 `offline`），前端只按 `state` 换文案与配色：
   黄条 `.overview-card.is-slow` + 「⏱ 本轮采集超时，正在重试」 vs 灰红
   `.is-offline` + 按 `errorKind` 分流的「认证失败 / 无法连接 / 配置错误」。
   **别再让前端自己判断 `error` 字符串**——分类只在后端做一次。

## 设备状态报警（改动前务必对照）

面板顶部横幅的告警（降频 / OOM / 网络 / 硬件 / 离线）**判定只在后端**：
`dgx_monitor/alerts.py` 的 `evaluate()` 出条件，`AlertTracker` 维护
`firstSeen` / `count` / `resolved`，`_tick` 末尾写入 `state["alerts"]`，
`/api/overview` 原样透出，`app.js renderAlerts()` 只做渲染。**别再让前端
自己解析阈值**——否则阈值会在 app.js / settings.js 各写一份并漂移。

- 阈值在 `config.json` 的 `alerts` 段（可选，缺省见 `DEFAULT_ALERTS`）。
  `warn` 必须小于 `critical`，`_validate_cfg` 会在保存时挡住反了的配置。
  内存默认 97/99（不是通用 Linux 的 90）：统一内存 = 显存，权重常驻后
  95~96% 是设计常态，和 `_device_status` 的档位口径保持一致。
- **单轮超时不告警**：`evaluate()` 只认 `status.state == "offline"`
  （连续失败 ≥ `OFFLINE_AFTER_FAILURES`，或认证/配置类立即离线）。
  `state=timeout` 只由卡片黄条提示。改动这里前先看「采集超时 ≠ 设备离线」。
- **OOM / Xid 看本轮增量**：内核计数（NV_ERR_NO_MEMORY / oom-kill / NVRM Xid）
  是自开机累计值，`DeviceCollector` 用 `_prev_klog` 差分，首次采样只建基线
  （`*Delta = 0`）。直接拿累计值告警会让一次历史 OOM 永远挂横幅。
- 探针里 `===NVERR===` 段现在是**一行** `nverr=N oom=N xid=N`（一次
  `journalctl --grep` 扫描，见 `KLOG_CMD`），`parse_probe` 仍兼容旧的裸数字
  格式。新增内核计数时改 `KLOG_CMD` + `parse_probe` + `DeviceCollector`
  三处，并同步 `tests/test_smoke.py`。
- `Runtime.reload()` **保留** `rt.alerts`（和 tasks/persist 一样）：保存配置
  不该把「已持续 20 分钟」的告警重置成刚出现。
- 前端契约：`#alert-banner`（sticky，四档 `is-critical/warn/info/ok`）、
  `.alert-row`、`.alert-sev`、`.alert-meta`、`.alert-dismiss`；`×` 只静音
  本次会话（sessionStorage `dgxm.alert.dismiss`），标识带 `firstSeen` /
  `resolvedAt`，恢复后再次出现会重新展示。告警数量同时写进 `document.title`。
- `tests/test_alerts.py` 锁死阈值、离线防抖、增量口径、Tracker 生命周期、
  `/api/overview` 契约与前端静态 id；改告警逻辑必须同时改它。

## Architecture (the parts that are easy to get wrong)

- `app.py` is the only entrypoint. `create_app()` builds the Flask app and a `Runtime` (dgx_monitor/runtime.py) held in a process-global via `get_runtime()`/`set_runtime()`. `PUT /api/config` hot-applies via `rt.reload(new_cfg)`（**不要**再换一个新的 `Runtime`：那会丢任务历史并泄漏 SQLite 连接）。保存语义是「提交什么改什么」（`_deep_merge` / `_merge_devices`），写盘走同目录临时文件 + `os.replace` 原子替换。
  **保存顺序不能改**：`_normalize_devices`（补 `name`/`role`/`alias`/`port` 默认值）→ `_validate_cfg` → 写盘 → `reload`；`reload` 抛异常时必须把旧文件原文写回（否则磁盘上留下校验通过但启动即崩的配置）。设备缺 `name`/`alias` 曾经能通过校验，写盘后 `Runtime._init_state` / `DeviceCollector` 抛 `KeyError` → 500，重启直接起不来。运行时侧同样用 `.get` 兜底（手改 config.json 不经过 PUT）。
- `_tick` 开头缓存的 `rt.state` 不能用于发布结果：`Runtime.reload()` 会**原地替换** state/store 并把 `generation+1`。采集完成后要比较 `rt.generation` 快照，变了就丢弃本轮（否则结果写进被丢弃的旧对象）；各 `with _lock` 块内再取一次 `rt.state`，防止发布途中被换。
- Two metric stores run in parallel per sample: in-memory `MetricsStore` (ring buffer for realtime sparklines) and `SQLiteStore` (durable history). **SQLite timestamps are milliseconds internally; every query/API returns seconds.** `series(..., limit=n)` 截断的是**最近** n 个点（先 `ORDER BY ts DESC` 取再升序返回），不是最早的 n 个。
- `collector.py` builds a shell probe script per device; the probe differs by `role` — head 用 `unit_pattern`（默认 `dspark-*,dsv41*`）派生的正则查 service 状态（多个 unit 任一 active 即 active），workers 用 `roll-managed` marker（它们的推理服务由 head 管理，绝不在 worker 上查 systemd）。**别再硬编码 `dspark-vllm.service`**：本项目实际跑的是 `dsv41.service`。`parse_probe`/`parse_metrics` 是单元测试的解析器。
- SSH (`dgx_monitor/ssh.py`): paramiko when a device has `host` + `password`/`key_file`; otherwise falls back to system `ssh` with the NVIDIA Sync alias (`DGX-Spark0x`)。系统路径下若 `host` 是 IP 字面量，改用 `_system_ssh_argv` 的 `-o HostName=<ip> -o HostKeyAlias=<alias>` 直连 IP；Popen **必须** `stdin=DEVNULL`（否则 ssh 收完结果仍挂在 stdin 上等 EOF，见上文「采集超时 ≠ 设备离线」）。Gotcha: paramiko `read(timeout)` treats the arg as a **byte count**, not a timeout — call `read()` with no args. 建连握手必须在全局 `_pool_lock` **之外**（按设备 `_conn_locks` 串行化），否则一台设备 8s 握手会把其余设备全堵住。
- Inference-service status: direct LAN API first, SSH curl on the head node as fallback. `vllm.head_cfg_of` is the **唯一** head 判定入口（`head_device` 优先，过期/改名时回退第一个 `role=head`），被 `fetch_status`、`control._find_head`、`_tick` 的指标落盘与 `/api/vllm/logs` 共用——别在别处直接读 `vllm.head_device`，否则面板有数据但历史写到幽灵 id、日志接口 400。
- SSH 兜底的 `curl` **必须取 HTTP 状态码**（`vllm._fetch_ssh_text` 用 `-w '<marker>%{http_code}'`）：不带 `-f` 时 404 也返回退出码 0，只看「命令成功 + 输出非空」会把 404 错误体当指标数据，SGLang 未开 `--enable-metrics` 时「指标未启用」提示会静默消失。

## 引擎适配：vLLM / SGLang（改动前务必对照）

面板**不能假设跑的一定是 vLLM**。本项目实际跑的是 SGLang（unit `dsv41.service`、
镜像 `lmsysorg/sglang:dev-dsv41`），两者接口兼容但 Prometheus 指标前缀不同
（`vllm:` vs `sglang:`）。

- `dgx_monitor/engine.py` 是引擎的**唯一判定入口**：`ENGINE_SPECS`（展示名/前缀）、
  `detect_engine()`、`engine_from_metrics_text()`、`normalized_engine_id()`。
  判定优先级：`/metrics` 前缀 → `/get_server_info` 特征字段 → `/version` 可用 →
  启动链/镜像名文本兜底（服务没起来也能判）。config 里 `vllm.engine` 可强制指定
  （`"vllm"` / `"sglang"` / `"auto"`，默认 auto）。
- `vllm.py` 的 `_GAUGE_KEYS` / `_HISTOGRAM_SUM` / `_HISTOGRAM_COUNT` **同时收录两套前缀**，
  映射到同一组输出键；SGLang 的 `token_usage`、`cache_hit_rate` 是 0~1 比率，
  在 `parse_metrics` 末尾换算成与 vLLM 一致的百分比。新增指标必须两套前缀都加。
- 服务发现：`vllm.unit_pattern` 支持**逗号分隔多个通配**，默认 `dspark-*,dsv41*`。
  单 pattern 会漏掉命名不同的真实服务（dsv41.service 不叫 dspark-*）。
  每个 unit 带 `engine` 标记；目录级 `engine` 取 active unit 的引擎。
- **`unit_pattern` 是纯名字通配，会顺带命中非推理 unit**（如 `dsv41-watchdog.service`
  是集群看护，不承载模型）。这类 unit 由 `discover._is_auxiliary_unit()` 判为
  `auxiliary=True`：口径是「挖不到 model/container **且** 名字/描述命中
  watchdog|monitor|health|guard|agent|exporter 等关键字」，挖到模型的一律照常展示。
  - `_dedupe_models()` **跳过**辅助 unit → 它们不会出现在「切换模型」卡片里；
    `units` 视图仍完整保留（诊断要看得到），配置显式声明的 unit 不判辅助。
  - `control.vllm_switch()` 的 `others` 与容器清理只用 `_switchable_units()`，
    **绝不能把辅助 unit 当「其它服务」stop**——否则一次模型切换就把看门狗停掉；
    把辅助 unit 当切换目标会直接 400 拒绝，而不是停掉真服务去「启动看门狗」。
  - `tests/test_discover.py` / `tests/test_control.py` 锁死这三点。
- 服务控制（`control.unit_control_plan`）：按授权情况自动选方式 ——
  ① unit 在 `sudo -n -l` 里 → `sudo systemctl {action} <unit>`；
  ② 否则若有自带脚本（unit 同目录 `svc.sh`）→ `cd <dir> && ./svc.sh {action}`（免 root）；
  ③ 都没有 → `authorized=False`，面板禁用按钮并给出 sudoers 命令。
  **预检没拿到结果（`None`）时按 systemd 放行**，不能因一次 SSH 抖动把控制判死。
- `/metrics` 可能整个不存在（SGLang 需 `--enable-metrics`，本项目当前是 404）。
  `fetch_status` 用 `metrics_available` + `metrics_note` 把原因透出，前端显示
  「⚠ 指标未启用」——不要默默显示一堆 `-`。
- 前端禁止硬编码引擎名：标题/按钮/确认文案一律用 `ENGINE.label`（`app.js` 的
  `applyEngine()`）；指标名与口径说明用 `data-label-sglang` / `data-tip-sglang`
  属性按引擎切换。设置页、历史页同样按探测结果替换。
- **token「生成速率」是计数器差分口径**（`_tick` → `app._instant_rate`：
  `generation_tokens_total` 增量 ÷ 真实时间差），窗口内没有解码产出
  （空闲/请求间歇/窗口盖住 prefill）时为 0 **属正常**，与引擎日志的瞬时解码吞吐
  不是一回事。`genthr`（引擎自报 `sglang:gen_throughput`）与它并列展示，供用户
  交叉验证「口径不同」还是「采集坏了」。
- **窗口不能固定除 `collect_interval`**：SGLang 的 `sglang:generation_tokens_total`
  按请求/批量 flush，实测（deepseek-v4.1-flash，`num_running_reqs=1`、
  `gen_throughput` 42~76 tok/s 持续解码）计数器每 8~10s 才跳一次，5s 采样窗口
  因此大部分落在两次 flush 之间 —— 真机上 8 分钟 93 个样本有 **76 个是 0 tok/s**，
  看着像「没有请求」其实一直在解码。`_instant_rate` 的处理：计数器没动且引擎忙
  （`running`/`waiting` > 0）→ **不动基线**，等下次 flush 后用拉宽窗口算真实均值；
  计数器没动且引擎空闲 → 只把基线时间戳推到当前（否则空闲后的第一波突发会被
  摊到整段空档上，显示成远小于真实的速率）；窗口超过 `interval×6`（下限 60s）
  仍没动 → 重建基线。基线按计数器分开存（`prev_gen_ts` / `prev_prompt_ts`）。
- **0 值要能回退到历史值，但必须看得出是历史值**：`_tick` 额外透出
  `gen_rate_hold` / `prefill_rate_hold`（`{value, age_s}`，最近一次非零速率），
  前端 `renderRate()` 在速率为 0 或缺失时显示 `≈N tok/s` + `.is-hold`（变暗斜体）
  + tooltip 写明「N 秒前」。非 0 真值永远优先，历史值绝不覆盖实测。
  `tests/test_stats.py` 锁死窗口拉宽、空闲基线前推、窗口上限、回退展示四点。
- **`fetch_status` 超预算沿用上次结果时必须跳过 token 差分**（`vstatus["stale"]`）：
  超时分支是 `dict(prev)` 浅拷贝，`metrics` 是同一份冻结 dict，照常差分恒为 0——
  历史上这让面板长期显示「0 tok/s / 平均速率单调缩水」却仍报在线。stale 轮沿用
  上一轮速率、不更新基线（恢复后差分窗口自动覆盖超时期间）、不落盘瞬时速率；
  前端用 `#vllm-metrics-note` 显示「⚠ 数据已冻结（采集超时）」（`reachable=true`
  时也要露，错误不能只在 `!reachable` 分支展示）。差分基线（`prev_gen/prev_prompt/
  prev_ts`）**只在拿到本轮计数时更新**，一轮探测失败不清空。`tests/test_stats.py`
  锁死这些行为；VLLM_METRICS 清单同步由 `tests/test_config_save.py` 的
  `test_vllm_metric_ids_are_in_sync_and_all_consumed` 锁死。

## sparkDash 采集口径（字段命名，改动前务必对照）

`collector.parse_probe` 输出 sparkDash 风格结构，与旧版本字段名不兼容：

| 域 | 字段 |
| --- | --- |
| gpu | `name`, `usage`, `temperature`, `power.{draw,limit,systemDraw}`, `vram.{used,total,percentage}`, `processes[]`, `throttle.{active,reason,detail,smClockPct}`, `nvErrNoMemory` |
| cpu | `usage`, `temperature`, `draw`, `tdp` |
| ram | `used`, `total`, `percentage`（**不再是 `mem`**） |
| unifiedMemory | `total`, `gpuUsed`, `cpuUsed`, `used`, `available`, `percentage`, `oomRisk`, `bandwidth` |
| storage[] | `label`（**不再是 `target`**）, `percentage`（数字，**不是 `"42%"`**）, `used`, `total`, `readSpeed`, `writeSpeed` |
| network | `interfaces[].{name,rxSpeed,txSpeed,...}`, `primaryInterface`, `linkSpeedMbps`（**不再是 `net_rate{}`**） |
| sys / hardware | `hostname`, `uptime`, `load`, `cores` / `fan`, `temps.acpitz` |
| services | `vllm_active`, `vllm_managed_by` |

旧字段 `cpu.pct / mem.total / mem.used / disk[].pct / net_rate{} / gpu.temp / gpu.util / gpu.power` **已全部废弃**，新代码不要再引用。

- `app._device_metrics(data)` 把一次采集摊平成 `{指标名: 数值}`，内存环缓冲与 SQLite **共用这一个函数**（新增指标只改这里，不要两处各写一遍）。
- `app._device_status(dev_cfg, data)` 生成 `/api/overview` 里每台的 `status` 摘要，并在**服务端**算好 `health`（`ok` / `warn` / `critical` / `offline`），前端只做展示不再判定。

  **阈值必须贴合 DGX Spark 的真实运行形态**（见 `app.py` 该函数内的长注释）：
  统一内存 = host RAM 就是显存，权重常驻后 `ram`/`umem` 稳定在 95~96% 是
  **设计常态**（`MEM_FRACTION_STATIC ≥ 0.944`），不是异常。按通用 Linux 的
  「内存 ≥90% 告警」来判会让三台在服务正常时也全红，彻底失去告警意义。

  实际档位：
  - **critical**：`throttle.active`，或磁盘 ≥95%，或 `ram`/`umem` ≥99%
  - **warn**：CPU 或 GPU 温度 ≥85，或 `ram`/`umem` ≥97%，或磁盘 ≥90%，或 `nvErrNoMemory > 0`
  - 其余 `ok`

  注意：`oomRisk` **不参与**档位判定（只在 `status.unifiedMemory.oomRisk` 里透出给前端展示）。
  这是刻意的——`test_status.py` 有用例锁死「96% + oomRisk=high 仍判 ok」。

## Conventions / gotchas

- Metric whitelist for `/api/persist/*`: `KNOWN_METRICS`（在 `dgx_monitor/store.py`）plus dynamic prefixes `net_*` and `disk_pct_*`. Disk metric names derive from mount points (`/` → `disk_pct_root`, `/srv` → `disk_pct_srv`). CPU 温度取 acpitz 热区最大值（`cpu_temp`），GPU 温度走 `gpu_temp`。
- `/api/persist/export.csv` 的 `device_id` / `metric` 都支持逗号分隔多值，`limit` **按每个 (设备, 指标) 组合分别生效**（不要改回全局 remaining 预算：那样第一个组合会吃满额度，后面所有组合被静默跳过）。前端历史页的这两个下拉是 `multiple`，多选只作用于导出，查询仍取第一项。
- `fanboard.device_status()` 是 sparkDash 口径的**第二个消费者**，字段必须与 `collector.parse_probe` 对齐（`cpu.usage` / `gpu.usage` / `ram` / `gpu.power.draw` / `gpu.temperature`）。曾经它读的是已废弃的 `cpu.pct` / `mem` / `gpu.util` / `gpu.power` / `gpu.temp`，在真机上取到的全是 None，等于给主板的温控数据整片缺失——`tests/test_fanboard.py::test_device_status_ignores_legacy_field_names` 专门锁死这一点。**新增采集域字段时，`app._device_metrics` 与 `fanboard.device_status` 都要看一遍。**
- 历史页指标下拉的中文标签在 `static/history.js` 的 `METRIC_LABELS`（补 `store.KNOWN_METRICS` 的全部静态指标，动态前缀走 `metricLabel()`）；推理服务那几项要按实际引擎加前缀，清单是 `ENGINE_METRICS`。缺标签会让用户看到裸 metric 名，`tests/test_history_export.py` 会卡住。
- `dashboard.charts`: key missing → all charts shown; explicit `[]` means "user deselected everything" and must be preserved as-is. sparkDash 化后这些 id 的语义变成「**哪些面板画 sparkline**」，不再是 ECharts 卡片；`static/charts.js` 的 id 必须与 app.py 的 `DEFAULT_CHARTS` 保持同步。
- Auth: when `auth.token` is set, every `/api/*` route requires `Authorization: Bearer <token>` (401 otherwise; static pages exempt). All write routes (POST/PUT/DELETE under `/api/`) reject non-JSON bodies with 415 (CSRF guard) — even in no-token mode.
- `PUT /api/config` semantics: secrets submitted blank keep their old values (`_keep_secrets`); derived fields (`_has_*`, `token_configured`) are stripped before writing to disk; `listen` is always preserved from the old config. `GET /api/config` never returns plaintext secrets — only `_has_*` flags.

## Frontend（static/）

- `style.css` 是两层令牌：主题 `light / dark / white / oled`（`html[data-theme]`）× 密度 `compact / comfortable`（`html[data-density]`）。组件类：`.panel`、`.overview-card`、`.chip`、`.pill-nav`、`.metric-bar`（含 `.is-stacked`）、`.spark-wrap/.spark-slot`。旧的 `.card/.btn/.badge/.modal/.pc-*` 仍然保留 —— **历史页/设置页/进程页还在用，别删**。
- `index.html` = 概览卡片区 + **置顶的推理服务监控卡片** + 设备详情区 + 任务 + 一个折叠控制面板（推理服务控制 / 设备开关机 / FanBoard 风扇）。主题与密度由 `app.js` 存 `localStorage`（`dgxm.theme`、`dgxm.density`）并在 `<html>` 上切 `data-*` 属性。
- 服务相关的 DOM id：`#svc-engine-title`（卡片标题）、`#svc-control-title`（控制面板标题）、`#svc-engine-tag`（引擎徽标）、`#vllm-metrics-note`（指标未启用提示）、`#svc-control-mode`（控制方式与授权状态）。带 `.svc-name` 类的元素会被统一替换成实际引擎名。
- `app.js`：`sparklineSVG(points)` 手写 SVG 折线（100×30 viewBox），数据来自 `/api/history`（默认 900s 窗）。改图表相关逻辑时不要引入第三方库。
- `charts.js` 是图表 id 的单一数据源，供 `app.js` 与 `settings.js` 共用；改 id 需同步 app.py `DEFAULT_CHARTS`、charts.js、index.html 三处。

### 设备详情面板的紧凑布局（改动前务必对照）

详情区刻意做得很紧凑，**不要改回纵向堆叠的大卡片**。三件套：

- `#detail-panel .detail-grid` 用 **CSS 多列（`column-count: 3`）而非 grid**。卡片高矮不一时 grid 会按行对齐、在右侧留下大片空白；多列让卡片沿纵向依次填满每列（实测详情区 1003px → 671px）。
  改这里记得保留 `.detail-grid > .panel { break-inside: avoid; display: inline-block; width: 100% }`——少了 `inline-block/width` 多列测量会错、卡片会溢出。
- `statGrid(items, cls)` 生成「`cols-2` / `cols-3` 并排指标格」，替代旧的纵向 `statBlock`（已删除）。指标格类名是 `.stat-grid` / `.sg-cell` / `.sg-k` / `.sg-v`。
- `collapsibleList(rows, labelText, initial, single)` 把长列表（显存 Top 进程、网卡明细）默认收起到 N 条，其余 `.is-collapsed` 隐藏 + 「展开其余 N 项」按钮。`single=true` 用单列：网卡名 + 速率在窄列两列排布会被截成 `e…`。
- 长键必须能截断：`#detail-grid .kv .k { min-width:0; text-overflow: ellipsis }`，`.v { flex: 0 0 auto }`。flex 子项默认 `min-width:auto` 会拒绝收缩，导致进程全路径顶到数值列上重叠。

### 控制面板的可用性约定（别再踩）

- **`TaskManager` 任务只有抛异常才是 `failed`；`fn` 返回字符串一律记 `done`。**
  所以控制类任务里「命令失败」必须 `raise`，不能只把失败写进返回的 message——
  否则 `HTTP 200 + status=done`，前端弹「操作成功」但设备根本没关机（这就是历史上
  「设备控制失效」的成因，属静默失败）。`control.device_power` / `vllm_control` 已按此修。
- 设备电源失败判定：`reboot/poweroff` 成功后设备立刻落网，SSH 以 255 或 Connection
  类报错结束，这算「已触发」不算失败——见 `control._is_link_drop`。多设备时只要有一台
  真失败，整体判 `failed` 并在消息里点名是哪台。
- 前端 `postAction()` 的成功弹窗标题是「**操作已提交**」，不再写「操作成功」（异步任务
  此时还没跑完）。真正的失败由 `renderTasks` → `maybeAnnounceFailures()` 弹模态框兜底，
  失败行加 `.is-failed` 标红；首轮 poll 只登记历史失败、不补弹窗。
- `power_auth=false` 的设备**不再 disabled 按钮**，而是保留可点、点击后弹「未授权 + 修复命令」，
  设备行加 `.is-noauth`（虚线边框 + 「电源未授权」徽标）。直接置灰会让人以为按钮坏了。
  注意 `power_auth` 有三态：`true` / `false` / **`null`（后台探测尚未回结果）**，
  前端只把 `=== false` 当未授权——写成 `!d.power_auth` 会在启动瞬间误报。
- `renderServiceControlMode()` 每次都要显式重置按钮 `disabled`（含 `!units.length` 的早退分支）：
  早退分支若不重置，上一轮因授权/activating 置灰的按钮会永远禁用，从现象看就是「控制坏了」。
- unit 处于 systemd `activating`（oneshot 启动中）时禁用 `start` 按钮并给出 `is-warn` 提示，
  否则用户会以为「点了启动没反应」而反复点击。
- **FanBoard 风扇模式的选中态由实际模式驱动**（`setFanModeActive()`，按 `st.mode` 加
  `.is-active`）。**别在 HTML 里给某个模式按钮写死 `btn warn`**——那会让自动温控下
  「手动」按钮也一直橙着，用户以为当前就是手动。
- **轮询回读绝不能覆盖用户正在编辑的滑块**：`refreshFanState()` 回写 `#fan-speed`
  必须受 `fanDirty` 守卫（`input` 置脏、`change` 清除）。板子状态有 15s 缓存
  （`_fan_state_ttl`），应用后立刻回读拿到的还是旧 duty，照写回就把用户刚设的值冲掉
  （现象：风速要调好几次、第一次应用又跳回滑块的初始 60%）。下发时用 `fanExpected`
  乐观显示刚下发的值，板子跟上或超过 `FAN_EXPECT_TTL_MS` 才交回真实值。
  `tests/test_fanboard.py` 的 `test_polling_does_not_overwrite_user_speed_edit` /
  `test_manual_button_has_no_hardcoded_warn_color` 锁死这两点。
