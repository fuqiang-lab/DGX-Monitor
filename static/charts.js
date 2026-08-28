/* 仪表盘图表清单（单一数据源）：
 *  - app.js    根据 dashboard.charts 配置控制各卡片显隐并渲染
 *  - settings.js 渲染「图表显示」勾选项
 * id 与 index.html 中 .chart-card 的 data-chart 属性、图表 DOM id (chart-<id>) 对应。
 */
window.DASHBOARD_CHARTS = [
  { id: "cpu",      title: "CPU 使用率" },
  { id: "gpu",      title: "GPU 利用率" },
  { id: "mem",      title: "内存使用率" },
  { id: "disk",     title: "硬盘使用率" },
  { id: "gpupower", title: "GPU 功耗" },
  { id: "net",      title: "fabric 网络吞吐（合计）" },
  { id: "netall",   title: "有线 & WiFi 网络流量" },
  { id: "req",      title: "vLLM 请求数" },
  { id: "tokrate",  title: "Token 生成速率" },
  { id: "temp",     title: "设备温度（CPU / GPU）" },
];

/* vLLM 卡片参数清单（单一数据源）：
 *  - app.js    根据 dashboard.vllm_metrics 配置控制各参数框显隐并填充数值
 *  - settings.js 渲染「vLLM 参数显示」勾选项
 * id 与 index.html 中 .metric 的 data-vmetric 属性、app.js 的 DOM id (vllm-<id>) 对应。
 */
window.VLLM_METRICS = [
  { id: "running",   title: "运行请求" },
  { id: "waiting",   title: "等待请求" },
  { id: "prompt",    title: "输入 tokens" },
  { id: "gentotal",  title: "生成 tokens" },
  { id: "genrate",   title: "生成速率" },
  { id: "genavg",    title: "平均生成速率" },
  { id: "prefill",   title: "输入(prefill)速率" },
  { id: "kvcache",   title: "KV 占用" },
  { id: "gpucache",  title: "GPU 缓存" },
  { id: "prefixh",   title: "Prefix 命中" },
  { id: "ttft",      title: "TTFT 均值" },
  { id: "tpot",      title: "TPOT 均值" },
  { id: "e2e",       title: "E2E 均值" },
  { id: "queue",     title: "排队均值" },
  { id: "infer",     title: "推理均值" },
  { id: "avgprompt", title: "平均输入长度" },
  { id: "avggen",    title: "平均生成长度" },
  { id: "swapped",   title: "交换请求" },
  { id: "preempt",   title: "抢占次数" },
  { id: "success",   title: "完成请求" },
];
