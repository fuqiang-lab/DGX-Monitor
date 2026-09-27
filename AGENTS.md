# AGENTS.md

Flask dashboard that monitors a DGX Spark cluster over SSH (paramiko) plus a DeepSeek vLLM service, with remote control (reboot/shutdown, vLLM start/stop) and hot-reloadable config. Frontend is vanilla JS with **hand-written SVG sparklines — no chart library, no build step** (ECharts was dropped in the sparkDash refactor; do not re-introduce it). Code comments and README are written in Chinese — keep that convention when adding comments.

## Setup / run

- `pip install -r requirements.txt` (flask, requests, paramiko)
- `config.json` is **gitignored and holds secrets** (SSH passwords, vLLM API key). It does not exist fresh-checkout; copy from `config.example.json`. Never commit `config.json`, `data/`, or `.dgx-monitor.*`.
- Run: `python app.py [--host 0.0.0.0] [--port N] [--config PATH]`. Config path also overridable via `DGX_MONITOR_CONFIG` env var.
- Docker: `docker compose up -d --build`. `config.json` and `data/` (SQLite) are mounted volumes, never baked into the image; `docker-entrypoint.sh` fixes SSH file perms (Windows mounts default to 777, which OpenSSH rejects) and rewrites NVIDIA Sync SSH aliases into the container.
- **Docker gotcha (cost me an hour once)**: compose must use `${USERPROFILE}/.ssh`, **not** `${HOME}/.ssh`. Docker Desktop on Windows does not set `HOME`, so `${HOME}/.ssh` resolves to a nonexistent `/.ssh` and mounts as an **empty dir** → no `known_hosts` in the container → every device fails with `Host key verification failed`. Symptom looks like an SSH/alias problem, but the real cause is the empty mount. The entrypoint also injects `Host *` + `StrictHostKeyChecking accept-new` as a fallback (mirrors paramiko's `AutoAddPolicy`), and its appended managed block is idempotent (`MARKER`) so restarts don't duplicate NVIDIA Sync aliases.
- Device `alias` in `config.json` **must match the `Host` entry in the SSH config exactly** — NVIDIA Sync generates `fq-dgx-01.local`, so `alias: "fq-dgx-01"` (no `.local`) fails. Verify with `ssh -o BatchMode=yes <alias> hostname`.
- When the dashboard is running in Docker, tests that touch SQLite can hit `database is locked` from the live container writing `data/metrics.db` — `docker compose down` before a full `pytest` run.

## Tests

```powershell
python -m pytest tests/          # 190 tests, all offline — no SSH/network needed
```

- Every fixture builds a temp `config.json` and calls `app_mod.create_app(path, start_loop=False)` so the background collect thread never starts; teardown resets the process-global runtime with `app_mod.set_runtime(None)`.
- New tests should follow the existing mock pattern: monkeypatch `app_mod.time.time` for a fake clock and `dgx_monitor.collector.ssh.run` to fake SSH results.
- `tests/test_smoke.py` covers the `collector.parse_*` parsers; `tests/test_stats.py` covers what `_tick()` writes into both stores; `tests/test_status.py` covers the `/api/overview` status summary; `tests/test_engine.py` covers vLLM/SGLang engine detection, Prometheus mapping and service-control fallbacks; `tests/test_history_export.py` covers the CSV export contract and the history-page metric labels.
- `tests/fake_remote.py` 的 `FakeRemote` 也响应 `sudo -n -l`（返回 `SUDOERS_TEXT`，
  可用 `sudo_authorized=False` 模拟未授权）与 `ls <dir>/svc.sh`（`svc_scripts`）。
- 跑测试前先 `docker compose down`：容器与测试会争同一个 `data/metrics.db`（sqlite locked）。
- No lint/typecheck config exists; pytest is the only verification.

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
- `app._device_status(dev_cfg, data)` 生成 `/api/overview` 里每台的 `status` 摘要，并在**服务端**算好 `health`（`ok` / `warn` / `critical` / `offline`），前端只做展示不再判定。档位顺序：降频或 `oomRisk=high` 或磁盘 ≥95% → critical；温度/内存/统一内存/磁盘 ≥90% 或 `nvErrNoMemory>0` → warn。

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
