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
