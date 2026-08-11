# DGX Spark 双机监控仪表盘 (dgx-monitor)

用于监控 2× DGX Spark（FQ-Spark-Cluster）上的系统资源与 DeepSeek vLLM 服务，
并支持远程控制（设备重启/关机、vLLM 启停）。运行于 Windows 管理机，
通过 SSH（复用 NVIDIA Sync 已配置的免密别名）采集与控制。

## 功能

| 类别 | 内容 |
|---|---|
| 设备监控 | CPU 使用率/负载、内存、GPU（温度/利用率/功耗/显存占用，UMA 走 compute-apps）、磁盘、网络速率（fabric 200GbE + WiFi）、systemd/docker 服务、Top 进程 |
| vLLM 监控 | `/health` 健康状态、版本、运行/等待请求数、prompt/generation tokens 与速率、TTFT/E2E 平均延迟、容器状态、实时日志 |
| 设备控制 | 重启、关机（按 worker→head 顺序，自动先停 vLLM；需设备端电源免密 sudo） |
| vLLM 控制 | 启动、重启、停止（head 机 `systemctl dspark-vllm.service`，冷启动约 8-10 分钟，后台任务显示进度） |

## 快速开始

```bash
pip install -r requirements.txt
# 首次使用：从模板复制生成本地配置（填好设备/SSH/vLLM 后运行）
cp config.example.json config.json   # 或直接见下方「配置说明」
python app.py                  # 默认仅本机 http://127.0.0.1:5000
python app.py --host 0.0.0.0   # 允许局域网访问（可选）
```

打开 `http://127.0.0.1:5000` 即可看到仪表盘。数据每 5 秒自动刷新。

> `config.json` 含 SSH 密码/主机 IP/API key 等敏感信息，**已加入 .gitignore 不入库**；仓库只保留脱敏模板 `config.example.json`，克隆后复制并填写即可。

## 访问范围（可选）

- **仅本机**（默认）：`config.json` → `listen.host = "127.0.0.1"`
- **局域网访问**：改为 `"0.0.0.0"`（或用 `--host 0.0.0.0` 启动），
  局域网内其它设备通过 `http://<本机IP>:5000` 访问。

## 配置说明 (config.json)

| 键 | 说明 |
|---|---|
| `listen.host/port` | 监听地址与端口（访问范围） |
| `ssh` | SSH 连接超时、批量模式、命令超时 |
| `collect_interval` | 采集间隔（秒） |
| `devices` | 设备清单：`id`/`alias`(SSH 别名)/`name`/`role`(head/worker)/`mgmt_ip` |
| `vllm.api_base` | vLLM API 地址（head 机局域网 IP） |
| `vllm.api_key` | API Key（/v1/* 鉴权用，健康检查免鉴权） |
| `vllm.service` | systemd 服务名（必须带 `.service` 后缀，sudoers 精确匹配） |

## 权限要求

1. **SSH 免密**：`~/.ssh/config` 含 `DGX-Spark01/02` 别名（NVIDIA Sync 已配置）。
2. **vLLM 控制**：head 机已配置 `/etc/sudoers.d/fuqiang-vllm`
   （`systemctl start/stop/status/restart dspark-vllm.service` 免密）。
3. **设备电源控制**：两机需配置 `/etc/sudoers.d/dgx-power`
   （`systemctl reboot/poweroff` 免密）。未配置时面板按钮禁用并提示。

   ```bash
   # 在两台设备上各执行一次（需 sudo 密码）：
   ssh DGX-Spark01 'bash -s' < scripts/setup-dgx-power.sh
   ssh DGX-Spark02 'bash -s' < scripts/setup-dgx-power.sh
   ```

   > 当前两台设备均已配置，电源按钮可用。

## 控制操作说明

- 所有控制操作（重启/关机/停 vLLM）都会**真实执行**，前端有二次确认。
- 页面最下方「🎛 设备控制」卡集中了全部控制按钮：
  - **一键关机** / **一键重启**：先停止 vLLM → 再按 `fq-spark-02` → `fq-spark-01` 顺序执行
  - **🧠 vLLM 服务控制**：启动 / 重启 / 停止（head 机 systemd）
  - **各设备单独**重启 / 关机（带在线徽标与未授权禁用提示）
- 设备重启/关机：自动先停止 vLLM 服务，再按 worker→head 顺序触发；
  重启后 head 机 systemd 自启会自动恢复 vLLM（约 8-10 分钟）。
- 操作在后台线程执行，进度显示在「最近任务」；vLLM 状态卡片上可点「📜 日志」查看实时输出。

## 测试

```bash
python -m pytest tests/    # 解析逻辑 + API 路由单测
```

## 项目结构

```
dgx-monitor/
├── app.py                 # Flask 入口（采集循环 + API + 静态页面）
├── config.json            # 运行配置
├── dgx_monitor/
│   ├── ssh.py             # SSH 执行封装（系统 ssh 命令，复用别名/免密）
│   ├── collector.py       # 设备指标采集与解析
│   ├── vllm.py            # vLLM /health /metrics 监控（局域网直连 + SSH 兜底）
│   ├── control.py         # 电源/vLLM 控制（后台任务）
│   └── store.py           # 历史指标环形缓冲
├── static/                # 前端（原生 JS + 本地化 ECharts）
├── scripts/setup-dgx-power.sh
└── tests/                 # pytest 单测
```
