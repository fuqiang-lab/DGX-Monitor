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
python -m pytest tests/          # 253 tests, all offline — no SSH/network needed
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

## Architecture (the parts that are easy to get wrong)

- `app.py` is the only entrypoint. `create_app()` builds the Flask app and a `Runtime` (dgx_monitor/runtime.py) held in a process-global via `get_runtime()`/`set_runtime()`. `PUT /api/config` hot-applies by constructing a **new** `Runtime` and swapping it.
- Two metric stores run in parallel per sample: in-memory `MetricsStore` (ring buffer for realtime sparklines) and `SQLiteStore` (durable history). **SQLite timestamps are milliseconds internally; every query/API returns seconds.**
- `collector.py` builds a shell probe script per device; the probe differs by `role` — head queries `systemctl is-active dspark-vllm.service`, workers use a `roll-managed` marker (their inference service is head-managed, never query systemd there). `parse_probe`/`parse_metrics` are the unit-tested parsers.
- SSH (`dgx_monitor/ssh.py`): paramiko when a device has `host` + `password`/`key_file`; otherwise falls back to system `ssh` with the NVIDIA Sync alias (`DGX-Spark0x`). Gotcha: paramiko `read(timeout)` treats the arg as a **byte count**, not a timeout — call `read()` with no args.
- Inference-service status: direct LAN API first, SSH curl on the head node as fallback. `vllm._head_cfg_of` falls back to the first `role=head` device when `vllm.head_device` is stale (device ids get renamed more often than config does).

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
- `renderServiceControlMode()` 每次都要显式重置按钮 `disabled`（含 `!units.length` 的早退分支）：
  早退分支若不重置，上一轮因授权/activating 置灰的按钮会永远禁用，从现象看就是「控制坏了」。
- unit 处于 systemd `activating`（oneshot 启动中）时禁用 `start` 按钮并给出 `is-warn` 提示，
  否则用户会以为「点了启动没反应」而反复点击。
