<div align="center">
  <img src="assets/readme/hero.svg" width="100%" alt="示意图：Windows 管理主机上的 DGX Monitor，经 SSH 查看 DGX Spark 的 GPU、内存、推理引擎、告警与历史数据">
</div>

# DGX Monitor

**在 Windows 管理主机运行的 DGX Spark 监控面板。** Flask 提供界面与 API，SSH 从远程设备采集数据；在浏览器里查看系统资源、推理服务健康与历史指标，并在具备权限时执行运维操作。

> 以上为原创示意图，不是实际界面或实测数据截图。项目没有要求监控服务与 DGX 运行在同一台机器上：**界面在管理端，被监控的是远程 DGX Spark。**

## 能看到什么

- **设备资源**：CPU、内存、GPU 的温度／利用率／功耗／显存、磁盘、网络吞吐、板载温度与进程。界面提供仪表盘、设备列表、进程页与主题／密度切换。
- **推理服务**：自动识别 vLLM 或 SGLang，查看引擎健康、版本、模型、运行与等待请求、Token 计数、生成与 prefill 速率、KV／Prefix 缓存、TTFT／E2E 等延迟及实时日志。需要引擎暴露指标时，面板会给出提示。
- **告警与历史**：温度、内存、磁盘阈值，以及降频、OOM、硬件错误、网络和设备离线等状态；SQLite 保存历史，可查询并导出 CSV。
- **远程操作**：任务式展示的启动／重启／停止、设备重启／关机，以及可选的 FanBoard 风扇控制。实际可用范围取决于远端配置与授权。

管理端侧的界面是原生 JavaScript 与手写 SVG 迷你图，无前端构建步骤。采集端使用 SSH 连接复用、超时预算和批量写入；一轮未结束时会跳过重叠的采集周期。

## 从 Windows 开始

准备 Python 3、能访问 DGX Spark 的 SSH，以及 PowerShell。项目依赖见 `requirements.txt`（Flask、requests、Paramiko）。

```powershell
pip install -r requirements.txt
Copy-Item config.example.json config.json
# 编辑 config.json：至少核对设备 SSH、推理服务地址与 auth.token
.\start.ps1
```

在 Git Bash 或 Linux 中可用 `cp config.example.json config.json` 与 `./dgx-monitor.sh` 启动。`config.json`、历史库和运行日志均被忽略，不要提交。

| 入口 | 环境 | 用法 |
|---|---|---|
| `start.ps1` | Windows PowerShell + Python，**推荐** | `.\start.ps1` |
| `dgx-monitor.cmd` | Git for Windows，可双击 | `.\dgx-monitor.cmd` |
| `dgx-monitor.sh` | Git Bash / Linux | `./dgx-monitor.sh` |

不带参数会进入菜单：运行中可重启／停止，未运行可前台／后台启动。也可直接指定动作：

```powershell
.\start.ps1 status      # 0 = 在运行，3 = 未运行
.\start.ps1 start-bg    # 后台启动
.\start.ps1 start-fg    # 前台启动；Ctrl+C 停止
.\start.ps1 restart
.\start.ps1 stop
```

启动器同时检查 PID、回环探活和残留进程，避免把端口占用误判成已启动。PID 与日志分别位于 `.dgx-monitor.pid`、`.dgx-monitor.log`；日志每次启动会覆盖，不做轮转。

默认打开 **<http://127.0.0.1:5000>**，按 `collect_interval`（默认 5 秒）刷新。也可以直接运行 Flask 入口：

```powershell
python app.py --config config.json --host 127.0.0.1 --port 5000
```

用 `--config` 指定其他配置文件，或通过 `DGX_MONITOR_CONFIG` 环境变量覆盖配置路径。

## 配置你的部署

`config.example.json` 是可复制的起点，**其中的地址、密钥和设备名都是样例**。`node01`（head）与 `node02`（worker）只是两台机器的示例拓扑；`devices` 可增减到任意数量，不需要改代码。

- **设备与 SSH**：在 `devices[]` 中设置唯一的 `id`，以及 `name`、`role`、`mgmt_ip`、`host`、`port`、`user`；认证可用 `password` 或 `key_file`。Paramiko 路径使用 `host` 与密码／私钥；使用 SSH config 别名时，`alias` 必须与 `Host` 条目**逐字一致**（包括 `.local` 后缀）。若使用 NVIDIA Sync 生成的别名，可以直接沿用，不必在配置里写明文密码。
- **推理服务**：`vllm.api_base` 指向推理 API，`vllm.api_key`、`vllm.head_device`、`vllm.unit_pattern` 与 `engine` 决定探测入口与引擎判定；`engine` 默认 `auto`，可显式指定 `vllm` 或 `sglang`。`vllm.services` 是可选的已知服务目录，用于维护服务名称、模型与 unit 等的对应关系。内置的模型／unit 切换按“同一时刻一个引擎”设计，假设各候选共用 GPU 与 8888 端口，不是并发调度多个引擎。
- **采集与存储**：`collect_interval` 默认 5 秒；`history_points` 控制内存期历史点数（样例 600）；`storage.db_path`、`storage.retention_days` 控制 SQLite 路径与保留期。间隔应留出足够的采集时间，过短只会跳过更多轮次。
- **告警**：`alerts` 可设置启用开关、CPU／GPU 温度、内存、磁盘的警告与严重阈值及恢复后保留时间。默认值见配置模板；不要为了“看着全绿”随意调高阈值。

多数设置在 `/settings` 保存后热应用。**监听地址与端口由配置文件或启动参数管理，设置页不会修改它们**；要调整 `listen.host`／`listen.port`，请编辑 `config.json`（或使用启动参数），然后重启服务。保存会保留留空的密钥字段，接口也不会回传明文密钥。

## 认证与运行边界

当 `auth.token` 非空时，每个 `/api/*` 请求都必须携带完全匹配的 `Authorization: Bearer <token>`，否则返回 401；HTML 与静态资源本身不校验令牌。浏览器只在当前标签页的 `sessionStorage` 保存令牌，请使用足够长、足够随机的值，并确认设备可信。

空令牌假定服务只在可信本机使用。**需要从其他机器访问时，请先设置令牌并考虑在可信网络内使用 TLS 反向代理。** 这是 API 访问保护，不是用户账号／权限系统。所有 `/api/*` 写请求还要求 JSON 请求体，用于降低跨站请求风险。

`/api/config` 对密钥只返回存在性标记；保存时留空会保留旧值。重启后 SQLite 历史仍在，内存中的任务与控制状态不会保留。不要将真实配置、密钥、历史数据库或日志当作文档素材。

## 可选：Docker 部署

仓库提供 Dockerfile 与 Compose 配置，适合希望容器化运行的场景；普通 Windows 本地启动不需要它。先准备 `config.json`，再在仓库根目录执行：

```bash
docker compose up -d --build   # 构建并后台启动
docker compose ps              # 查看状态
docker compose logs -f         # 跟踪日志
docker compose restart         # 重启
docker compose down            # 停止并移除容器；宿主机 config/data 保留
```

镜像基于 `python:3.11-slim`，安装 OpenSSH 客户端；Compose 默认把宿主机 `5000` 映射到容器 `5000`，并挂载 `./config.json`（可写）、`./data`（SQLite）与只读的 `./static`。因此本地配置修改与历史数据留在宿主机。若用 NVIDIA Sync 的 SSH 别名，Compose 还只读挂载宿主机 `.ssh` 与 NVIDIA Sync 配置目录，入口脚本再复制到容器内可写位置、修正权限并改写别名路径。也可以采用密码或 `key_file` 认证；使用 `key_file` 时，私钥路径必须在容器内可读。

容器发布端口后即具有网络可达性：请设置强令牌，避免无令牌对外暴露。Compose 示例绑定固定端口，若同时修改容器监听端口，请保持端口映射一致。

## 告警解读与历史维护

内存阈值默认较高有实际原因：DGX Spark 的统一内存同时服务系统与 GPU，权重常驻后内存占用约 95%–96% 可以是正常状态。**空闲 VRAM 不等于空闲 RAM，GPU 利用率高本身也不等于故障。** 告警还区分设备降频、OOM 与硬件错误的增量等条件，并记录持续时间和恢复状态。

单次采集超时只表示正在重试；连续两次采集失败才进入离线告警，认证或配置错误会立即失败。SGLang 未启用 `--enable-metrics` 时可能缺少推理指标，这不等于引擎不健康。面板的生成速率由请求计数器差分估算，和引擎自报的瞬时速率口径可能不同。告警横幅可暂不显示当前提示，但再次满足条件仍可能出现。

在 `/history` 查询 SQLite 中持久化的指标并导出 CSV：查询按第一个选中设备显示，多选设备与指标作用于导出，导出条数按每个“设备 × 指标”组合分别计算。`storage.retention_days` 为 `0` 表示不限保留期；长期运行建议设置有限保留期，以免数据库持续增长。需要清理已有历史时，先停止写入并备份，再按 [scripts/clean-metrics-db.py](scripts/clean-metrics-db.py) 的说明处理，不要直接删除正在使用的数据库。

## 可选：FanBoard 风扇控制

只有实际连接并确认型号、设备映射与温控曲线后才启用 `fanboard`，否则将 `fanboard.enabled` 设为 `false`，不要配置对应控制。它通过板载局域网 HTTP API 读取风扇状态、下发手动调速或自动温控；相关采集脚本位于 `scripts/`。**手动调速与曲线的改动会影响真实散热**，应用前应确认设备对应关系，不要把示例温度、占空比和映射当作所有硬件的默认值。

## 开发与验证

```powershell
python -m pytest tests/
```

测试位于 `tests/`，使用离线模拟的 SSH 与临时配置。如果本机同时运行着会写入同一历史库的 Docker 实例，先执行 `docker compose down` 再跑完整测试，以免 SQLite 报 `database is locked`。项目没有前端构建或打包步骤，贡献时保持原生 JS／SVG 的风格，以及代码注释与 README 的中文约定。

- `app.py`：唯一 Flask 入口与 HTTP API。
- `dgx_monitor/`：采集、SSH、推理引擎识别、告警、存储与控制。
- `static/`：仪表盘、设备／进程、历史页、设置页及原生样式脚本。
- `scripts/`：可选的 FanBoard 工具与历史库清理脚本。
