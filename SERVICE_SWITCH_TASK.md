# 集成任务提示词：dgx-monitor 服务控制改造（多服务切换版）

> 用法：把本文件内容粘贴给新会话的 coding agent，工作目录设为 `D:\Apps\dgx-monitor`。
> 本文件是**唯一的需求来源**；新会话应先通读本提示词 + 项目 `AGENTS.md` + 相关源码，再动手。

---

## 一、背景与目标

dgx-monitor 是一个 Flask + SSH(paramiko) 的 DGX Spark 双机监控面板，前端为 vanilla JS + 本地 ECharts（无构建步骤），代码注释用中文。
当前它只有**单个 vLLM 服务**的启停控制（`/api/vllm/<start|stop|restart>`，驱动 `config.json` 里 `vllm.service` 指定的 systemd 服务）。

**现状已变化**：DGX Spark 上现在存在 **3 个互斥的服务**（共用同一对 GPU 与 8888 端口，同一时刻只能运行一个，切换前必须先停当前在跑的），均由 head 机（fq-spark-01 / SSH 别名 DGX-Spark01）的 systemd 管理：

| 服务名 | 内容 | 容器名 | 备注 |
|---|---|---|---|
| `dspark-0731-stage.service` | 0731 文本 on stage-c runtime | `vllm_ds4_0731` | **默认**（enabled 开机自启） |
| `dspark-vision.service` | Vision-Exp on stage-c runtime | `vllm_ds4_vision` | 需手动启 |
| `dspark-vllm.service` | 0731 文本 on anemll 旧镜像（备份） | `dspark-vllm-gx10-vllm-dspark-1` | 需手动启，回退用 |

**目标**：把面板的 vLLM 控制从"单个服务启停"升级为"三服务互斥切换"，即用户可在界面上选择启动哪个服务，系统自动处理「先停其它 → 启动所选 → 等待就绪」，并展示当前实际在跑哪个服务/模型。

---

## 二、服务控制的远端事实（新会话可直接据此实现，勿臆造）

所有控制命令都在 head 机执行（fuqiang 用户，systemctl 已配置 sudoers 免密，**必须带 `.service` 后缀**）：

```bash
# 状态查询（免密可用）
systemctl is-active dspark-0731-stage.service     # active / inactive / activating
systemctl is-enabled dspark-0731-stage.service    # enabled / disabled
systemctl status <svc>.service --no-pager -n 5

# 启动（oneshot：阻塞至双机就绪，冷启动 6-13 分钟；activating 期间 SSH 会话长挂）
sudo systemctl start dspark-0731-stage.service
# 停止（ExecStop 会先 worker 后 head 清理容器，秒级返回）
sudo systemctl stop dspark-0731-stage.service

# 容器兜底清理（某服务手动起过容器、不在 systemd 会话里时 stop 可能不删，需补删；head 与 worker 都要）
docker ps -aq --filter name=vllm_ds4_0731 --filter name=vllm_ds4_vision | xargs -r docker rm -f
ssh -o BatchMode=yes -i ~/.ssh/id_ed25519_nvsync_cluster_assistant fuqiang@10.100.232.2 \
  'docker ps -aq --filter name=vllm_ds4_0731 --filter name=vllm_ds4_vision | xargs -r docker rm -f'
```

三服务与"默认启哪台"的语义：
- **切换语义 = 互斥**：启动任一服务前必须保证其它两个 inactive + 无残留容器（用 `systemctl stop` 其它两个 + 容器兜底清理）。
- **服务与模型对照**（面板应展示当前服务对应哪个模型）：
  - `dspark-0731-stage.service` → API 模型 id `deepseek-v4-flash-0731`，容器 `vllm_ds4_0731`
  - `dspark-vision.service` → API 模型 id `deepseek-v4-flash-vision-exp`，容器 `vllm_ds4_vision`
  - `dspark-vllm.service` → API 模型 id `deepseek-v4-flash-0731`，容器 `dspark-vllm-gx10-vllm-dspark-1`
- API 端点不变：head 机 `http://192.168.0.86:8888`（vLLM），`/health`、`/v1/models`（需 `Authorization: Bearer fq-dgx`）。

Windows 侧已有一键切换脚本可作**行为参考**（不是要集成的代码，只是语义参照）：
`C:\Users\fuqia\.local\bin\dspark-switch.sh` —— 菜单含「停止全部 / 启动 0731-stage / 启动 Vision / 启动 anemll 备份」，其 stop 与互斥清理逻辑是目标行为。

---

## 三、要改什么（后端）

### 3.1 配置（config.example.json 与 config.json 的 vllm 段 + settings 前端）

现 `vllm` 段是：
```json
"vllm": {
  "api_base": "http://192.168.0.86:8888",
  "api_key": "fq-dgx",
  "model": "deepseek-v4-flash-0731",
  "service": "dspark-vllm.service",
  "head_device": "spark01",
  "container_name": "dspark-vllm-gx10-vllm-dspark-1"
}
```
设计（可调整，但需自洽并同步 settings 前端）：
- 把单值 `service`/`container_name` 扩展为**服务定义表**，例如 `services: [...]`，每项含 `id/label/service/container_name/model/description`；保留 `service` 作为"当前/默认服务"兼容键或迁移为 `default_service`。**兼容性优先**：现有 `api_vllm_logs` 等用 `container_name` 的代码不要破坏。
- 面板需要能在**不重启**的情况下知道当前跑的是哪个服务 → 状态检测应实时 SSH 查询（见 3.2），config 只作默认值与展示映射。

### 3.2 `dgx_monitor/control.py`：新增服务切换能力

参考现有 `vllm_control()`（单服务 systemctl + TaskManager 后台线程）与 `device_power()`（多步 + 日志拼接）的写法，新增/扩展：
- `vllm_control(cfg, devices, ssh_cfg, action, tasks)` 支持 action 增加/改为 **service 切换**语义，或新增独立函数（如 `vllm_switch(cfg, devices, ssh_cfg, service_id, tasks)`）。关键行为：
  1. 先并行/顺序 `systemctl stop` 其它两个服务（含 `--no-block` 与否自行斟酌——stop 本身秒级，可同步）；
  2. 容器兜底清理（head + worker 两跳 SSH）；
  3. `systemctl start <目标服务>`（同步等待，timeout 给足，如 1200-1500s，参考现有 start 的 1200）；
  4. 返回任务日志（"已停止旧服务 X → 已启动 Y，等待就绪"）。
- 新增 `vllm_status(cfg, devices, ssh_cfg)` 查询函数：SSH 查三个服务 `is-active` + `is-enabled`，返回列表；供前端状态展示。**注意 collector.py 里 head 角色目前只查 `dspark-vllm.service`** —— 若面板总览/健康判断也要反映"当前实际服务"，需要一并考虑（先只做控制页展示，或同步扩展探测，二选一并与现有逻辑不冲突；倾向：探测扩展为三个服务 is-active，但保持向后兼容）。
- `check_power_auth` 等现有函数不动。

### 3.3 `app.py`：路由

- 保留 `/api/vllm/<start|stop|restart>` 兼容（可继续作用于"默认服务"），或按下面新增替代——**由你判断，避免前端旧按钮失效**。
- 新增（建议）：
  - `GET /api/vllm/services` → 服务定义表 + 实时状态（三服务 is-active/is-enabled + 当前 API 上的真实模型 id）
  - `POST /api/vllm/switch` body `{"service": "<id>"}` → 触发切换任务，返回 task_id（走 TaskManager，前端轮询 `/api/tasks`）
- 写路由走现有 `_task_response()` 与 CSRF/认证约定（见 AGENTS.md：所有 `/api/*` 需 Bearer；POST 需 JSON body 否则 415）。

### 3.4 前端（static/index.html + app.js）

现有 `[data-vllm]` 按钮组（app.js `bindActions()`，约 770 行）触发 `/api/vllm/<action>`。改造为：
- 控制区展示**当前服务状态**（调用新 `/api/vllm/services`）：哪个 active、对应模型 id、容器；非 active 时显示"无运行中 vLLM 服务"。
- 提供「切换运行服务」交互：三个服务卡片/下拉（标注默认=0731-stage-c），选目标后 `askConfirm`（说明会先停当前服务、冷启动时长、服务中断影响）→ POST `/api/vllm/switch` → 轮询任务状态（复用现有 task 轮询机制）→ 完成后刷新状态 + 刷新 vLLM 指标（注意：切换后 api_base/model 实际变了，图表与模型名要跟随——前端从 `/api/vllm/services` 的实时状态取，别写死）。
- 保留或整合现有 stop/start/restart 与「一键关机/重启」文案（其提示语引用了"vLLM 8-10 分钟"——现默认服务冷启动 6-13 分钟，文案可微调但非必须）。

---

## 四、测试与验收

- 项目测试为 `python -m pytest tests/`（51 个全离线用例，mock SSH：monkeypatch `dgx_monitor.collector.ssh.run`，fake clock：monkeypatch `app_mod.time.time`）。新功能**必须补离线用例**：服务表解析、status 结果解析、切换命令构造（断言 mock 收到的 ssh.run 调用序列：先停其它 → 容器清理 → start 目标）、互斥逻辑（当前 active 的服务不会被再次 start 前漏停）。
- 所有用例不得真连 SSH / 真启服务；`config.json` 含机密不得提交，只改 `config.example.json`。
- 新注释/README 用中文；不要引入构建步骤（无 lint/typecheck，pytest 是唯一验证）。

## 五、范围与约束（重要）

- **不要**在本任务中改动 DGX 上的任何服务、systemd 配置、脚本（那些已就绪，远端只读查询/控制按既有方式走）。集成只发生在 dgx-monitor 仓库内。
- **不要**假设 SSH 密码可交互输入：一律 `BatchMode=yes` + 既有 ssh_cfg（paramiko 或系统 ssh 别名回退，见 AGENTS.md）。
- 远端 sudo 只有 systemctl 与 docker 免密；**不要**尝试其它 sudo 命令（会要密码挂死）。查状态用 `systemctl is-active/is-enabled`（免密可用）。
- worker 机（fq-spark-02，10.100.232.2）从 head 用 `~/.ssh/id_ed25519_nvsync_cluster_assistant` 免密跳转（见上文命令），或复用项目里已有的设备 SSH 配置——但注意项目 config 的设备清单可能只把 head 当可 SSH 目标，worker 相关操作按"经 head 跳板"处理更稳。
- 若你（新会话）需要现场验证远端命令，只做**查询类**（is-active / is-enabled / curl /health），**不要实际 start/stop**（会影响生产服务；如需实测启停，先向用户确认时间窗）。

## 六、交付物

1. 后端：`dgx_monitor/control.py`（切换 + 状态函数）、`app.py`（路由）、`config.example.json`（服务表 schema）、`dgx_monitor/vllm.py` 如有必要；
2. 前端：`static/index.html`（控制区 UI）、`static/app.js`（状态展示 + 切换交互）；
3. 测试：`tests/` 新增/修改的离线用例；
4. `README.md` 相关段落更新（中文）；
5. 汇报：改了哪些文件、新增 API、前端交互流程、测试结果（pytest 全绿），以及你认为需要我确认的取舍点。
