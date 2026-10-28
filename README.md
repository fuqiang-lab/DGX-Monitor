# DGX Spark 集群监控仪表盘 (dgx-monitor)

用于监控 DGX Spark Cluster 上的系统资源与推理服务（**vLLM / SGLang 自动识别**，当前部署为 SGLang + DeepSeek-V4.1-Flash），并支持远程控制（设备重启/关机、服务启停）。运行于 Windows 管理机，通过 SSH（paramiko 密码/密钥，兼容 NVIDIA Sync 免密回退）采集与控制。**支持任意数量的设备**（2 台及以上均可，添加/删除无需改代码）。

## 功能

| 类别 | 内容 |
|---|---|
| 设备监控 | CPU/内存、GPU（温度/利用率/功耗/显存）、磁盘、网络速率（fabric 200GbE + WiFi）、硬件温度卡（CPU/GPU/SSD/网卡/WiFi，超阈值标红）、全量进程页（按设备动态分列，支持按 CPU/MEM 排序） |
| 设备告警 | 页面顶部 sticky 横幅（标签页标题同步提示）：GPU 降频（温度/硬件保护/功耗墙）、OOM（NV_ERR_NO_MEMORY / 内核 OOM killer）、网络故障（默认路由/主网卡链路/IP）、硬件错误（Xid）、温度/内存/磁盘越限、设备离线；持续时长与「已恢复」状态由后端维护，阈值可在 `alerts` 配置 |
| vLLM 监控 | `/health` 状态、版本、运行/等待请求数、prompt tokens 累计、生成/输入(prefill)速率、KV 占用、Prefix 缓存命中率、TTFT/E2E 延迟、容器状态、实时日志 |
| 实时图表 | CPU/GPU 利用率、内存/硬盘使用率、GPU 功耗、fabric 与有线/WiFi 网络吞吐、设备温度、服务请求数与 **Token 生成速率**（tok/s）等曲线；设置页可勾选仪表盘显示哪些图表 |
| 历史数据 | `/history` 页查询持久化指标（SQLite），设备/指标**均可多选**并按逗号分隔导出 CSV（多选作用于导出，查询取第一项）；`limit` 按每个「设备 × 指标」组合分别生效 |
| 设备控制 | 一键关机/一键重启（先停服务 → 按 worker→head 顺序）、各设备单独重启/关机（需设备端电源免密 sudo） |
| 服务控制 | **自动发现** head 机推理服务 systemd unit 与承载模型（启动链挖掘，无需手填），控制区按模型列出可切换项（互斥：共用 GPU 与 8888 端口，同刻仅一个）、启动/重启/停止（已授权走 `systemctl`、未授权回退服务自带 `svc.sh`，冷启动约 6-13 分钟，后台任务显示进度）；顶部卡片实时展示运行中模型的档案（id / 检查点路径 / 上下文长度，来自 `/v1/models`） |
| FanBoard 风扇控制 | 直接调用板子局域网 HTTP API 下发**手动调速/自动温控**、读取实时风扇状态；并可把 A/B 状态经 `/api/fanboard/status` 供给板子轮询 |
| 配置 | 内置配置页 `/settings`：运行时编辑主机地址/SSH 用户名密码/vLLM/图表显示等，保存后**热应用**（免重启） |

![系统截图](系统截图.jpeg)

## 快速开始

```bash
pip install -r requirements.txt
# 从脱敏模板生成本地配置（config.json 含 SSH 密码/IP/API key，已被 .gitignore 排除不入库）
cp config.example.json config.json    # 然后编辑填写你的设备/SSH/vLLM
```

**启动器**（三个入口功能等价，任选其一；不带参数时进交互菜单，会先检测服务是否在运行）：

| 入口 | 环境要求 | 用法 |
|---|---|---|
| `start.ps1` | Windows 自带 PowerShell + Python | `.\start.ps1`（**推荐**，不依赖 Git Bash） |
| `dgx-monitor.cmd` | Git for Windows | 双击即可 |
| `dgx-monitor.sh` | Git Bash / Linux | `./dgx-monitor.sh` |

菜单会按当前状态给出**不同**选项：

- **已在运行** → `1) 重启（后台）`　`2) 停止`　`3) 查看状态`
- **未运行** → `1) 前台启动（占用终端）`　`2) 后台启动（可关闭窗口）`

```powershell
# 也可以直接指定动作，不进菜单
.\start.ps1 status          # 查看状态（0=在运行，3=未运行）
.\start.ps1 start-bg        # 后台启动：进程脱离窗口，关掉终端也继续跑
.\start.ps1 start-fg        # 前台启动（Ctrl+C 停止）
.\start.ps1 restart         # 重启
.\start.ps1 stop            # 停止
```

```bash
# dgx-monitor.sh 用法完全一致
./dgx-monitor.sh status
./dgx-monitor.sh start-bg
./dgx-monitor.sh stop
```

日志写在 `.dgx-monitor.log`（每次启动会清空，便于定位本次失败原因），
PID 记录在 `.dgx-monitor.pid`。两个文件都已被 `.gitignore` 排除。

> **端口被占用怎么办**：启动器启动前会检查 `listen.port` 是否已被占用。
> 若被占用，会直接拒绝启动并列出占用进程的 PID 与名字，同时打印失败原因，
> **不会**假装启动成功。释放端口后重试即可。
>
> **「PID 文件丢了但服务还在跑」**（手动 kill、异常退出后残留）：启动器的
> `status` 会识别出游离进程并给出 PID，菜单也会给「停止/重启」而不是「启动」，
> 避免又启一个撞端口。

打开 `http://127.0.0.1:5000` 即可看到仪表盘。数据每 5 秒自动刷新（间隔由 `collect_interval` 决定）。

> **采集性能**：一轮采集的耗时决定了面板的「新鲜度」。本项目做过针对性优化
> （SSH 连接复用、SQLite 批量写入、前端请求合并），详见[性能与容量](#性能与容量)。
> 若把 `collect_interval` 调得比单轮采集耗时还短，会持续丢轮次、面板反而更迟钝。

## Docker 部署

将监控服务容器化运行（推荐用于长期部署/开机自启），仓库内置完整 Docker 配置：

| 文件 | 说明 |
|---|---|
| `Dockerfile` | 基于 `python:3.11-slim`，安装运行时依赖与 `openssh-client`（SSH 别名免密回退需要） |
| `docker-compose.yml` | 端口映射、数据卷、config/SSH 挂载、时区、`restart: unless-stopped` 自启 |
| `.dockerignore` | 排除 `config.json`（敏感）与运行产物，确保不入镜像 |
| `docker-entrypoint.sh` | 容器入口：修正挂载 SSH 文件权限 + 合并 NVIDIA Sync 别名 |

### 启动

```bash
cd dgx-monitor
docker compose up -d --build    # 首次构建并后台启动
```

打开 `http://127.0.0.1:5000` 即可看到仪表盘（端口取 `config.json` 的 `listen.port`）。

### 容器挂载与敏感信息

- **`config.json` 不 COPY 进镜像**：含 SSH 密码/IP/API key，通过 `- ./config.json:/app/config.json` 运行时挂载（可写，设置页保存会写回热应用）；镜像内只有脱敏模板。
- **历史数据持久化**：`- ./data:/app/data`，SQLite（`data/metrics.db`）落在宿主机，容器重建/重启不丢数据。
- **SSH 免密回退**：宿主机 `~/.ssh` 只读挂载到 `/host-ssh`，NVIDIA Sync 配置
  （`%LOCALAPPDATA%\NVIDIA Corporation\Sync\config`，含 `ssh_config` 与 `nvsync.key`）
  只读挂载到 `/nvsync`。entrypoint 启动时将其复制到容器可写层 `/root/.ssh`、
  修正权限（目录 700/私钥与 config 600，Windows 挂载默认 777 会被 OpenSSH 拒绝）、
  并把 `DGX-Spark0x` 别名与 Windows 绝对路径重写为容器内路径——`alias` 免密模式开箱即用。
- ⚠️ **compose 里必须用 `${USERPROFILE}/.ssh` 而不是 `${HOME}/.ssh`**：Docker Desktop
  在 Windows 上**不设置 `HOME`**（PowerShell 里 `$HOME` 也常为空），`${HOME}/.ssh` 会被
  解析成不存在的 `/.ssh` 而挂成一个空目录 → 容器内没有 `known_hosts` → 全部设备
  `Host key verification failed`。entrypoint 另会写入 `Host *` +
  `StrictHostKeyChecking accept-new` 作为兜底（与 paramiko 的 AutoAddPolicy 一致）。

### 日常运维

```bash
docker compose up -d --build    # 构建并启动
docker compose logs -f          # 查看日志
docker compose restart          # 重启
docker compose down             # 停止（数据保留在 ./data）
docker compose ps               # 状态（含 HEALTHCHECK）
```

### 注意事项

- **镜像加速**：Docker Hub 直连失败时，在 `~/.docker/daemon.json` 配置国内镜像加速器
  （如 `https://docker.1ms.run`、`https://docker.m.daocloud.io`）后重启 Docker Desktop 再构建。
- **环境变量依赖**：compose 中 `${USERPROFILE}` / `${LOCALAPPDATA}` 取自当前 Windows 用户，换机器/用户需相应调整。**不要用 `${HOME}`**（Windows 上通常为空，见上一条）。
- 容器内固定监听 `0.0.0.0`（`app.py --host 0.0.0.0`），由 compose 映射到宿主机端口。

## 配置说明 (config.json)

配置页 `/settings` 可直接编辑并热应用；也可手动编辑 `config.json`：

| 键 | 说明 |
|---|---|
| `listen.host/port` | 监听地址与端口（`127.0.0.1` 仅本机；`0.0.0.0` 局域网访问） |
| `auth.token` | **API 认证令牌（可选但强烈建议）**。配置后所有 `/api/*` 需携带 `Authorization: Bearer <token>`；不配置则保持开放（仅建议本机/可信网络使用） |
| `ssh` | SSH 连接超时、批量模式、命令超时 |
| `collect_interval` / `history_points` | 采集间隔（秒）/ 历史点数。**间隔不要小于单轮采集耗时**（3 台设备实测一轮约 3~5s，Windows 本机无 SSH 复用时更接近 5s） |
| `storage.db_path` | SQLite 持久化文件路径（默认 `data/metrics.db`） |
| `storage.retention_days` | 历史保留天数：`0` = **永久保存（默认，会无限增长）**；建议改成 `30` 之类。按天清理过期行（分块提交，中断只回滚一小块）。**实测 3 台设备 / 5s 间隔约 71 万行/天（峰值 97 万）**，即约 0.7GB/月、8.4GB/年 |

> ⚠️ `retention_days` 默认是 `0`（永久保存），长期运行会把磁盘吃满——
> 曾经因此积到 **2.5GB / 3258 万行**。生产部署请显式设一个天数，
> 或用 `python scripts/clean-metrics-db.py` 定期清理（含 `VACUUM` 回收空间）。
| `dashboard.charts` | 仪表盘显示的图表 id 列表（缺省全部）。在设置页「📊 图表显示」勾选，保存后立即生效 |
| `alerts` | 报警阈值（可选）：`enabled`（默认 true）、`gpu_temp_warn`/`gpu_temp_critical`（默认 85/90）、`cpu_temp_warn`/`cpu_temp_critical`（85/90）、`mem_warn`/`mem_critical`（97/99）、`disk_warn`/`disk_critical`（90/95）、`resolved_keep_s`（已恢复告警在横幅保留秒数，默认 180）。`warn` 必须小于 `critical` |
| `devices[i]` | 每台设备（**可配置任意数量**）：`id`/`name`/`role`(head/worker)/`host`(IP)/`port`/`user`/`password`（留空=密钥免密）/`alias`(免密回退别名) |
| `fanboard` | FanBoard 上报与控制（可选）：`enabled`/`base_url`(板子 HTTP 地址，默认 `http://fanboard-cdb4.local`)/`fan_id`(实际风扇，默认 fan1)/`timeout`/`poll_interval_s`/`device_map`(A/B 映射)/`thermal_defaults`(调速默认载荷) |
| `vllm.api_base` | 推理服务 API 地址（head 机局域网 IP）；运行中模型的档案（id/root/上下文长度）实时取自 `/v1/models` |
| `vllm.api_key` | API Key（/v1/* 鉴权，健康检查免鉴权） |
| `vllm.head_device` | head 设备 id（控制/状态查询在此设备执行；未命中时自动回退第一个 `role=head` 的设备） |
| `vllm.unit_pattern` | **自动发现**的 systemd unit 通配，支持**逗号分隔多个**（默认 `dspark-*,dsv41*`；head 机 `systemctl list-unit-files` 按此过滤）。命名不同的服务必须都列上，否则会漏掉真正在跑的那个 |
| `vllm.engine` | 推理引擎：`auto`（默认，自动探测）/`vllm`/`sglang`。自动探测依据 `/metrics` 前缀 → `/get_server_info` 特征字段 → `/version` → 启动链镜像名；面板标题与指标口径据此显示 |
| `vllm.services[]` | **可选覆盖层**：不再需要维护服务/模型清单（head 自动发现），仅当想覆盖某 unit 的展示字段（`label`/`description`/`container_name`/`model` 提示）时配置；每项 `service` 为 systemd 服务名（须带 `.service` 后缀），与发现的 unit 同名即命中。设置页保存不会删除该覆盖层 |

> 模型/服务均为**自动探测**：候选服务 = head 机匹配 `unit_pattern` 的 systemd unit；
> 每个 unit 承载的模型从启动链脚本（`--served-model-name` / `SERVED_MODEL_NAME` 等）尽力挖掘；
> 运行中服务的模型档案以 `/v1/models` 实时响应为准。无需手填「当前运行模型」。
> 同一模型 id 被多个服务承载时，切换自动选 active → default → enabled 优先的承载服务。
> 旧单服务键（`model`/`service`/`container_name`）仍被兼容读取，仅用于回退/覆盖提示。

**引擎无关（vLLM / SGLang）**：面板不假设跑的是 vLLM —— 实际引擎自动探测，
卡片与控制面板的标题、按钮文案、指标口径说明全部按探测结果渲染。SGLang 的
Prometheus 指标前缀是 `sglang:`（且需 `--enable-metrics` 才暴露 `/metrics`），
两套前缀在 `dgx_monitor/vllm.py` 里映射到同一组输出键。

**服务控制的三种方式**（`control.unit_control_plan` 自动选择）：

1. unit 已配 sudo 免密 → `sudo systemctl {action} <unit>`
2. 未配免密但 unit 目录里有自带脚本（如 `dsv41.service` 的 `svc.sh`）→
   `cd <dir> && ./svc.sh {action}`（以服务用户身份执行，不需要 root）
3. 两者都没有 → 面板禁用按钮并给出可直接执行的 sudoers 配置命令

> `/metrics` 返回 404（SGLang 未开 `--enable-metrics`）时，卡片会显示
> 「⚠ 指标未启用」并说明原因，而不是留下一片 `-`。

**SSH 认证**（paramiko，支持通用 IP+用户名+密码）：
- 配置了 `host` + `password` → 走 paramiko 密码认证
- 配置 `key_file` → 走 paramiko 密钥
- 均未配置但给了 `alias` → 回退系统 ssh 的 NVIDIA Sync 免密别名（兼容旧部署）

> `config.json` 含敏感信息，已 `.gitignore` 排除**不入库**；仓库仅保留脱敏模板
> `config.example.json`，克隆后 `cp config.example.json config.json` 填写。

## 安全说明

- **API 认证（可选）**：在 `config.json` 配置 `auth.token` 后，所有 `/api/*` 请求必须携带
  `Authorization: Bearer <token>`。前端首次访问遇到 401 会提示输入令牌（存于
  sessionStorage，关标签页即失效）。未配置 token 时保持兼容，仅建议本机使用。
- **控制请求强制 JSON**：所有写操作（重启/关机/vLLM 启停/保存配置）必须以
  `Content-Type: application/json` 提交；浏览器 form 编码提交会被拒绝（HTTP 415），
  从根上阻断跨站请求伪造（CSRF）。
- **凭据不回显**：`GET /api/config` 不回显 SSH 密码、`key_file` 路径与 vLLM API key，
  仅返回「已配置」标志；设置页对应输入框留空 = 保持不变，填入新值才覆盖。

## 权限要求

1. **SSH 连接**：配 `host`+`password` 即可（paramiko）；或用 SSH 密钥/系统别名。
2. **服务控制**：head 机配置 `/etc/sudoers.d/vllm`
   （`systemctl start/stop/status/restart` 各服务 unit 与 `docker` 容器清理免密）。
   未进 sudoers 的 unit（如 `dsv41.service`）若其目录自带 `svc.sh`，面板会自动改用
   脚本直控（免 root）；两者都没有时按钮禁用并提示要执行的 sudoers 命令。
3. **设备电源控制**：各设备配置 `/etc/sudoers.d/dgx-power`
   （`systemctl reboot/poweroff` 免密）。未配置时面板按钮禁用并提示。

   ```bash
   # 各设备各执行一次（需 sudo 密码）：
   ssh DGX-Spark01 'bash -s' < scripts/setup-dgx-power.sh
   ssh DGX-Spark02 'bash -s' < scripts/setup-dgx-power.sh
   #（按实际设备数量/别名逐台执行）
   ```

## 控制操作说明

- 所有控制操作（重启/关机/停 vLLM）都会**真实执行**，前端有二次确认。
- 页面最下方「🎛 设备控制」卡（默认折叠，点击展开）集中控制：
  - **一键关机** / **一键重启**：先停止 vLLM → 再按 worker → head 顺序执行各设备
  - **🧠 vLLM 模型切换**：控制卡列出 head 机**自动发现**的可用模型（含承载服务/容器/上下文长度），
    标注当前运行项；「▶ 启动 / ↻ 重启 / ⏹ 停止」作用于当前运行或默认承载服务
  - **各设备单独**重启 / 关机（带在线徽标与未授权禁用提示）
- **切换模型**：点目标模型卡片会二次确认（提示先停当前服务、冷启动 6-13 分钟、服务中断），
  系统自动执行「停其它承载服务 → 容器兜底清理（head + worker 经跳板）→ 启动目标并等待就绪」。
  同一模型 id 被多个服务承载时只展示一个条目（自动选 active → default → enabled 优先的承载服务，
  列表标注「承载 N 个服务」）。切换在后台线程执行，进度见「最近任务」；完成后页头模型名与
  vLLM 卡片档案自动刷新（每 60s 低频重探服务目录）。
- 设备重启/关机：自动先停 vLLM 再按 worker→head 顺序；重启后 systemd 自启恢复 vLLM。
- 操作在后台线程执行，进度显示「最近任务」；vLLM 卡「📜 日志」查看实时输出。

**「最近任务」卡片说明**：
- 仅记录**控制操作**（vLLM 启动/重启/停止、设备重启/关机），纯监控/浏览不产生任务；
  未执行过任何控制操作时卡片显示「暂无任务」属正常现象。
- 设备重启/关机按钮在设备未安装电源免密 sudo（`scripts/setup-dgx-power.sh`）时显示
  「未授权」并禁用，此时无法触发对应任务；vLLM 启停按钮不受此限制。
- 任务状态为「进行中 / 完成 / 失败」，最多保留最近 50 条（前端展示前 12 条）。
- 任务记录仅存于内存：进程重启（`dgx-monitor.sh restart`）后历史清空；
  设置页保存配置（热应用）不会清空。
- 设备卡片「🔍 进程」按钮：新窗口按设备动态分列查看各设备全部进程，点 CPU%/MEM% 表头排序。

## FanBoard 风扇控制板（HTTP 方案①）

FanBoard 板子已连入局域网，自带 **HTTP API**（无鉴权），基础地址用 mDNS 域名
`http://fanboard-cdb4.local`（解析到板子 IP，如 192.168.0.101）。dgx-monitor
**直接调用板子 HTTP API** 下发风扇调速、读取实时状态；上报仍可经
`/api/fanboard/status` 被板子轮询。

> 2025 实测确立的调速协议（来自控制页 XHR + 直连验证，非猜测）：
> 调速 = `PUT /api/config/thermal`（草稿）→ `POST /api/actions/apply`（应用）。

### 调速（已实测，硬件生效）

`POST /api/fanboard/fan`（`{"mode":"manual"|"auto","value":0-100}`）→ 后台任务 →
调用板子 HTTP API。状态读取：`GET /api/fanboard/fan`（读板子 `/api/realtime` 实测值）。

- **手动 manual**：`PUT /api/config/thermal` body 含
  `"fan_mode":"manual","manual_duty":{"fan1":N}`（N=0-100，只写实际接的风扇）。
- **自动 auto**：`PUT ...` body 为 `"fan_mode":"auto"`（切回主板温控）。

每次 `PUT` 都按 `thermal_defaults` 带上完整默认块（control_sources/weights/curves）。

### `fanboard` 配置节

```json
"fanboard": {
  "enabled": true,
  "base_url": "http://fanboard-cdb4.local",  // 板子 HTTP 地址（mDNS，勿改 IP）
  "fan_id": "fan1",                          // 实际接的风扇（fan1/fan2/fan3）
  "timeout": 8,
  "poll_interval_s": 3,                      // 后台刷新实时状态间隔
  "device_map": {"spark01": "A", "spark02": "B"},
  "thermal_defaults": {
    "control_sources": {"core": true, "ds1": true},
    "weights": {"core": 60, "ds1": 40},
    "curves": {
      "fan1": [ {"temp": 40, "duty": 30}, {"temp": 50, "duty": 60}, {"temp": 60, "duty": 100} ]
    }
  }
}
```

前端：设备控制卡 →「🌬 FanBoard 风扇控制」面板（自动温控 / 手动滑动风速 + 应用，均有二次确认）。

### 板子 HTTP API（已实测，无鉴权）

| 端点 | 说明 |
|---|---|
| `PUT /api/config/thermal` | 写入温控草稿（mode/手动 duty/曲线） |
| `POST /api/actions/apply` | 应用保存（`{"sections":["thermal"]}`） |
| `GET /api/realtime` | 实时诊断（含 `fans[].mode/duty`、`hosts[]`） |
| `GET /api/config/network` | WiFi / mDNS 配置 |
| `GET /api/network/status` | 连接状态 / IP / hosts_bound |
| `GET /api/config/hosts` | 板子去拉 DGX 状态的配置（host_a/host_b address/port/path） |

### 上报（A/B 主机状态给板子）

板子按其 `/api/config/hosts` 里配置的 `host_a/host_b` 地址去拉取 DGX 状态（默认
`path=/api/status`）。dgx-monitor 提供 `/api/fanboard/status`，返回与
`fanboard_agent.py` 兼容的 `{"type":"hosts","hosts":[...]}`。要让板子展示 A/B，
把板子配置里的 `host_a.address` 填成 dgx-monitor 服务地址并匹配其 path。

> ⚠️ **注意**：板子的 mDNS 域名只能在能解析 `.local`（mDNS）的环境访问。
> 若 dgx-monitor 与板子不同网段/无法解析，可用 `base_url` 配成板子实际 IP
> （如 `http://192.168.0.101`）；本项目按需求默认用域名 `http://fanboard-cdb4.local`。

## 设备状态报警

告警判定集中在 `dgx_monitor/alerts.py`，前端只把 `/api/overview` 的 `alerts`
渲染成页面顶部横幅（`renderAlerts()`）。覆盖：

| 类别 | 触发条件 | 级别 |
|---|---|---|
| GPU 降频 | `clocks_throttle_reasons`：温度 / 硬件保护 → 严重；功耗墙 → 注意 | critical / warn |
| 温度 | GPU / CPU ≥ `*_temp_warn`（默认 85°C）→ 注意；≥ `*_temp_critical`（90°C）→ 严重 | warn / critical |
| OOM | `NV_ERR_NO_MEMORY` 或内核 OOM killer 计数**本轮新增** > 0 | critical |
| 内存 | 统一内存 / RAM ≥ `mem_warn`（97%）→ 注意；≥ `mem_critical`（99%）→ 严重 | warn / critical |
| 磁盘 | 任一挂载点 ≥ `disk_warn`（90%）→ 注意；≥ `disk_critical`（95%）→ 严重 | warn / critical |
| 网络 | 默认路由缺失、主网卡 `operstate=down`、主网卡无 IPv4 | warn / critical |
| 硬件 | 内核 Xid / Hardware Error / mce 计数本轮新增 > 0 | critical |
| 离线 | 连续 2 轮采集失败；认证/配置错误立即告警 | critical |

几个刻意的口径：

- **单轮超时不告警**：与设备卡片的「⏱ 重试中」一致，mDNS/链路抖动一次就弹
  横幅会让告警失去意义；连续 2 轮失败（`status.state == "offline"`）才报。
- **OOM / Xid 看增量**：内核计数自开机以来累计，直接拿累计值告警会让一次历史
  事件永远挂着横幅；`DeviceCollector` 负责差分，首次采样只建基线。
- **内存阈值贴合 DGX Spark**：统一内存就是显存，权重常驻后 95~96% 是常态，
  所以 97% 才提示，不按通用 Linux 的 90%。
- 横幅上的「×」只静音**本次会话**中的该条告警；同一条告警恢复后再次出现会
  重新展示（标识里带 `firstSeen` / `resolvedAt`）。已恢复条目保留
  `resolved_keep_s` 秒后自动消失。

## 性能与容量

面板的「数据更新慢 / 数值不准」几乎都出在**一轮采集没跑完下一轮就开始了**。
下面是真机实测的耗时构成与已做的优化，**改动采集/存储/图表相关代码前请先看这一节**。

### 一轮采集的耗时构成（3 台设备实测）

| 环节 | 耗时 | 说明 |
|---|---|---|
| SSH **握手** | **~1.1s / 次** | 最主要的固定成本：`echo ok` 1.13s、`nvidia-smi` 1.18s、`df` 1.21s——**命令本身几乎不耗时** |
| 远端脚本**执行** | ~0.87s | 整条探测脚本在设备上真正跑的时间 |
| SQLite 写入 | 167ms → **1.9ms** | 优化前逐条 commit，优化后单事务批量 |

> 注：横跨三台设备的单轮总耗时 ≈ 各设备并行，取最慢的那台（实测 head 机较重）。

### 已做的四项优化

| # | 优化 | 位置 | 实测效果 |
|---|---|---|---|
| 1 | **SSH 连接复用**（paramiko 常驻连接池 + 系统 ssh 的 `ControlMaster`） | `dgx_monitor/ssh.py` | 机制验证 **9.1×**：5 次独立调用 11.40s → 合并等效 1.26s |
| 2 | **SQLite 批量写入**（`append_many`，单事务单 commit） | `dgx_monitor/store.py`、`app.py` | **90×**：1.84ms/行 → 0.02ms/行；每轮节省 ~164ms |
| 3 | **采集超时预算**（每台设备独立超时，不再无限等） | `app.py` `_tick()` | 一台卡死时 **35.5s → 受控在预算内**，其余设备照常刷新 |
| 4 | **图表请求合并**（`/api/history/batch` 一次取回全部序列） | `app.py`、`static/app.js` | 每轮 **20 个 HTTP → 1 个** |

另外：`poll()` 在标签页不可见时空转，切回前台（`visibilitychange`）立即补刷一次。

### ⚠️ Windows 上的重要限制

**第 1 项优化在 Windows 本机拿不到收益。** Windows OpenSSH 不支持 `ControlPath`
（实测报 `getsockname failed: Not a socket`），代码里已按平台自动关闭。
本机因此每轮仍要重新握手，单轮约 3~5s。

- **生产（Linux 容器）**：`ControlMaster` 生效，握手只做一次，收益最大。
- **Windows 本机**：只剩第 2、4 项的收益（这两项与平台无关）。
- 若你的设备在 `config.json` 里配了 `password` 或 `key_file`，则走 paramiko 连接池，
  **Windows 上同样能复用**（不受上述限制）。

### 数据库维护

```bash
# 一次性清理：删除已下线设备的孤儿行 + 保留期外的过期行，然后 VACUUM 回收磁盘
python scripts/clean-metrics-db.py
```

清库前建议先确认服务已停（否则会争锁），并检查库是否完好：

```bash
python -c "import sqlite3;print(sqlite3.connect('data/metrics.db').execute('PRAGMA quick_check').fetchall())"
```

> **排障提示**：若清理脚本长时间无进展、或查询结果与记录数对不上，先跑上面这条
> `quick_check`。索引损坏（报 `wrong # of entries in index`）会让「按条件查」和
> 「按主键扫」得到不同结果，表现为数据莫名消失或删除空转。索引损坏但表完好时可
> `REINDEX` 修复；确认数据可丢时直接删库重建（启动时自动重建表结构）。

## 测试

```bash
python -m pytest tests/    # 解析逻辑 + API 路由 + 配置校验 单测（325 项，全部离线）
```

性能相关的回归护栏（改动上述四处前请确认它们仍绿）：
`tests/test_ssh_pool.py`、`tests/test_collect_loop.py`、
`tests/test_history_batch.py`、`tests/test_persist.py`。

## 项目结构

```
dgx-monitor/
├── app.py                    # Flask 入口（采集循环 + API + 静态页面）
├── config.example.json       # 脱敏配置模板（config.json 不入库）
├── dgx-monitor.sh            # 一键启动脚本（Git Bash，交互菜单）
├── dgx-monitor.cmd           # Windows 启动器（cmd 双击，带 pause 防闪退）
├── Dockerfile                # 容器镜像构建（python:3.11-slim + openssh-client）
├── docker-compose.yml        # 容器编排（端口/数据卷/config/SSH 挂载）
├── .dockerignore             # 构建上下文排除（敏感配置与运行产物）
├── docker-entrypoint.sh      # 容器入口（SSH 权限修正 + NVIDIA Sync 别名合并）
├── dgx_monitor/
│   ├── runtime.py            # 可热重载的运行容器（配置热应用）
│   ├── ssh.py                # SSH 执行（paramiko 常驻连接池 + 系统 ssh/ControlMaster 复用与回退）
│   ├── collector.py          # 设备指标采集与解析（含硬件温度）
│   ├── vllm.py               # vLLM /health /v1/models /metrics 监控（局域网直连 + SSH 兜底）
│   ├── discover.py           # vLLM 服务/模型自动发现（systemd unit + 启动链挖掘 + 按模型去重）
│   ├── control.py            # 电源/vLLM 控制（后台任务；切换目标由 discover 目录解析）
│   ├── engine.py             # 推理引擎判定（vLLM / SGLang，唯一判定入口）
│   ├── fanboard.py           # FanBoard 聚合上报 + 风扇调速（直连板子 HTTP API）
│   └── store.py              # 历史指标环形缓冲 + SQLite 持久化（批量写、分块清理）
├── static/                   # 前端（原生 JS + 手写 SVG sparkline，无图表库/无构建）
│   ├── index.html            # 仪表盘主页
│   ├── charts.js             # 图表清单（仪表盘显隐 & 设置页勾选共用）
│   ├── settings.html/.js     # 配置页（编辑并热应用，含图表显示选项）
│   ├── history.html/.js      # 历史数据查询与 CSV 导出（支持多设备/多指标）
│   └── processes.html/.js    # 全量进程并排页（可排序）
├── scripts/setup-dgx-power.sh
├── scripts/clean-metrics-db.py         # 存量库清理（孤儿设备行 + 过期行 + VACUUM）
├── scripts/fanboard-serial-capture.py  # FanBoard 串口离线抓帧探测（选装，root）
├── scripts/fanboard-web-sniffer.js     # 配网页 XHR/fetch/WS 嗅探（选装，DevTools 粘贴）
├── scripts/fanboard-protocol-probe-checklist.md # 探测协议的操作清单
└── tests/                    # pytest 单测（325 项，全部离线）
```
