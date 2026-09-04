# FanBoard 调速协议「离线」探测 · 操作清单

> 目标：确认 FanBoard 风扇控制板的**真实调速指令格式**（当前代码里是假设默认值）。
> 约束：**连板子 WiFi 会断开与 vLLM 集群/局域网的联系**，无法实时监控，所以采用
> 「离线抓包 → 切回 → 分析」的模式。全程不需要外网。

---

## 0. 记录「开始前」状态（重要，别跳过）

在连接板子 WiFi 之前，先把集群/服务当前状态记下来，方便回来核对是否被影响：

```bash
# 在 Spark02（或管理机）上：
curl -s http://192.168.0.86:8888/health; echo            # vLLM 是否还活着
systemctl is-active dspark-vllm.service                  # head 机 vLLM 服务
ping -c2 192.168.0.84                                    # 本机(02)联网正常
```

把输出贴回给助手/存档。

---

## 1. 部署并启动串口抓帧脚本（在 Spark02 本机，root，离线可选）

板子的 USB 插在 Spark02（192.168.0.84）。脚本在 spark02 本机以 root 跑，
**断 WiFi 也不影响**它抓串口（它只读 /dev/ttyACM0，不依赖网络）。

```bash
# 1) 拷到 spark02 并以 root 部署
sudo mkdir -p /opt/fanboard
sudo cp scripts/fanboard-serial-capture.py /opt/fanboard/
# 2) 启动「无限时」离线侦听，用 nohup 让它脱离 SSH 会话（SSH 断了也不停）
sudo nohup python3 /opt/fanboard/fanboard-serial-capture.py \
     --out /tmp/fan_cap.log --quiet &
# 3) 确认已起来、能看到它在写文件
sleep 4; sudo tail -5 /tmp/fan_cap.log; echo '---'; pgrep -af fanboard-serial-capture
```

日志写在 **`/tmp/fan_cap.log`**（行缓冲，断电/断网也不丢）。

> 若想顺带「猜着发」几条候选指令看板子回包（有写入副作用，可选）：
> 停掉上面的，另跑 `sudo python3 ... --probe-commands --out /tmp/fan_probe.log --quiet`
> （发送：fan_mode_auto / fan_mode_manual / fan_speed=60 / fan_speed=30）。

---

## 2. 在另一台带 WiFi 的设备上连接 FanBoard 热点

**不要在 Spark02 上连热点**（那会挤出它的局域网/SSH）。用笔记本或手机：

1. 打开 WiFi 列表，找到一个 `FanBoard-Setup-xxxx` 之类的 AP，连接它。
2. 这个设备会暂时脱离你的局域网/外网 —— 属预期。
3. 浏览器打开 **`http://192.168.4.1`**（若打不开，试 `http://fanboard.local` 或
   看路由器/板子说明书的地址）。

---

## 3. 安装「浏览器下发命令嗅探器」

在配网页所在标签页：

1. 按 **F12** 打开 DevTools → **Console**。
2. 把 `scripts/fanboard-web-sniffer.js` 的**全部内容**粘贴进 Console，回车。
3. 应看到一行绿字：`[FB-SNIFF] 挂钩完成…`。

---

## 4. 在页面上触发风扇调速（让嗅探器抓它自己发的帧）

按你惯常的调速方式操作一遍，**最好覆盖所有动作**：

- 切「自动/温控」→ 应用；
- 切「手动」→ 把滑杆拖到不同值（如 30%、60%、100%）→ 每次点「应用/保存」；
- 若有不改速但会下发「温度/状态」的按钮，也点一下（能顺带确认上报协议）。

每做一个动作，Console 会打印对应 `[FB-SNIFF]` 记录（含 URL、请求体、响应体）。

---

## 5. 收集证据并切回

1. 在 Console 里**全选复制**所有 `[FB-SNIFF]` 记录，存到本地文本。
2. 回 spark02：`sudo tail -50 /tmp/fan_cap.log`（看板子在调速时串口回了什么）
   并把 `/tmp/fan_cap.log` 拷出来（先切回网络再 scp，或存到 spark02 本地稍后取）。
3. 断开板子热点，重新连回你原来的 WiFi。
4. 复核「第 0 步」的 vLLM/服务是否恢复（若 vLLM 被中断，冷启动约 8-10 分钟）。

---

## 6. 把下面三样交给助手/写入笔记

1. **嗅探器输出**（[FB-SNIFF] 全记录）—— 最关键，能直接反推真实指令格式；
2. **`/tmp/fan_cap.log`** 全文 —— 板子侧串口原始回显/日志；
3. 「第 0 步」开始前状态 + 「第 5 步」切回后状态。

助手据此校准 `config.json` 的 `fanboard.commands`（代码无需改），随后即可端到端实测。

---

## 常见问题

- **打不开 192.168.4.1**：确认已连 `FanBoard-Setup-*` 热点；试 `fanboard.local`；
  或在手机「浏览器设置」里关闭「智能流量/省流量」拦截。
- **嗅探器没抓到东西**：断言页面确实是用浏览器请求调风扇的；若是蓝牙/其他通道调速，
  改用「串口抓帧 + 你手动调速」也够（板子可能在串口回显命令）。
- **连热点后发现 vLLM/IP 变了**：不要慌，切回原 WiFi 后按第 0 步核对即可。
