/* DGX Spark 集群监控仪表盘 — 前端逻辑 */
"use strict";

const POLL = Math.max(3, (window.__collectInterval || 5));
let deviceOrder = [];
let charts = {};
let confirmCb = null;

/* ---------- 工具 ---------- */
const $ = (id) => document.getElementById(id);

function fmtBytes(n) {
  if (n == null || isNaN(n)) return "-";
  if (n >= 1e12) return (n / 1e12).toFixed(2) + " TB";
  if (n >= 1e9)  return (n / 1e9).toFixed(1) + " GB";
  if (n >= 1e6)  return (n / 1e6).toFixed(1) + " MB";
  if (n >= 1e3)  return (n / 1e3).toFixed(1) + " KB";
  return n + " B";
}
function fmtRate(bps) { return fmtBytes(bps) + "/s"; }
function fmtCount(n) {
  if (n == null || isNaN(n)) return "-";
  if (n >= 1e9) return (n / 1e9).toFixed(2) + "B";
  if (n >= 1e6) return (n / 1e6).toFixed(1) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1) + "K";
  return String(Math.round(n));
}
function barClass(pct) {
  if (pct == null) return "";
  return pct >= 85 ? "danger" : pct >= 60 ? "warn" : "";
}
function badgeEl(text, cls) {
  const s = document.createElement("span");
  s.className = "badge " + cls;
  s.textContent = text;
  return s;
}
function showModal(title, body) {
  $("modal-title").textContent = title;
  $("modal-body").textContent = body;
  $("modal").classList.remove("hidden");
}
function askConfirm(title, text, cb) {
  $("confirm-title").textContent = title;
  $("confirm-text").textContent = text;
  $("confirm").classList.remove("hidden");
  confirmCb = cb;
}

/* ---------- 设备卡片 ---------- */
function deviceCard(d) {
  const card = document.createElement("div");
  card.className = "card device" + (d.online ? "" : " offline");

  const h2 = document.createElement("h2");
  h2.textContent = "🖥 " + (d.name || d.id);
  const role = document.createElement("span");
  role.className = "role" + (d.role === "worker" ? " worker" : "");
  role.textContent = d.role === "head" ? "head(API)" : "worker";
  h2.appendChild(role);
  h2.appendChild(badgeEl(d.online ? "在线" : "离线",
    d.online ? "ok" : "off"));
  card.appendChild(h2);

  const data = d.data || {};
  if (!d.online) {
    const err = document.createElement("div");
    err.className = "error";
    err.textContent = "⚠ 无法连接: " + (d.error || "SSH 不可达");
    card.appendChild(err);
  } else {
    const grid = document.createElement("div");
    grid.className = "metrics";

    // CPU
    const cpu = data.cpu || {};
    grid.appendChild(metricDiv(
      "CPU (" + (data.sys?.cores || "?") + " 核)",
      (cpu.pct != null ? cpu.pct.toFixed(1) + "%" : "-"),
      cpu.pct, data.sys?.load || ""));
    // 内存
    const mem = data.mem || {};
    const memPct = mem.total ? (mem.used / mem.total * 100) : null;
    grid.appendChild(metricDiv(
      "内存",
      (mem.total ? fmtBytes(mem.total) + " / 已用 " + fmtBytes(mem.used) : "-"),
      memPct,
      "可用 " + fmtBytes(mem.available)));
    // GPU
    const gpu = data.gpu || {};
    const gpuSub = [
      gpu.temp != null ? gpu.temp + "°C" : null,
      gpu.power != null ? gpu.power + "W" : null,
      gpu.mem_used != null ? "显存 " + fmtBytes(gpu.mem_used * 1048576) : null,
    ].filter(Boolean).join(" · ");
    grid.appendChild(metricDiv(
      "GPU" + (gpu.name ? " " + gpu.name.replace("NVIDIA ", "") : ""),
      (gpu.util != null ? gpu.util.toFixed(0) + "%" : "-"),
      gpu.util, gpuSub));
    // 磁盘
    const disks = (data.disk || []).map((x) => {
      const pct = parseInt(x.pct, 10);
      return metricDiv(
        "磁盘 " + x.target,
        x.pct + " · 已用 " + fmtBytes(x.used) + " / " + fmtBytes(x.size),
        pct, "可用 " + fmtBytes(x.avail));
    });
    disks.forEach((el) => grid.appendChild(el));
    // 网络
    const nr = data.net_rate || {};
    const ifaces = Object.keys(nr);
    const netLines = ifaces.map((name) => {
      const r = nr[name];
      return metricDiv(
        "网络 " + (name === "enp1s0f0np0" ? "fabric 200GbE" : "WiFi"),
        "↓ " + fmtRate(r.rx_bps) + "　↑ " + fmtRate(r.tx_bps),
        null, (data.net?.[name]?.rx != null ? "累计 ↓ " + fmtBytes(data.net[name].rx) + " ↑ " + fmtBytes(data.net[name].tx) : ""));
    });
    if (netLines.length === 0) {
      netLines.push(metricDiv("网络", "无数据", null, ""));
    }
    netLines.forEach((el) => grid.appendChild(el));
    // 硬件：温度卡（跨三列，去风扇，含 GPU 温度）
    const hw = data.hardware || {};
    const temps = hw.temps || {};
    const cpuMax = temps.acpitz && temps.acpitz.length ? Math.max(...temps.acpitz) : null;
    const ssdT = temps.nvme && temps.nvme.length ? Math.max(...temps.nvme) : null;
    const netT = temps.mlx5 && temps.mlx5.length ? Math.max(...temps.mlx5) : null;
    const wifiT = temps.mt7925_phy0 && temps.mt7925_phy0.length ? temps.mt7925_phy0[0] : null;
    const gpuT = gpu.temp != null ? gpu.temp : null;
    const hwCard = document.createElement("div");
    hwCard.className = "hw-card";
    hwCard.appendChild(hwItem("CPU", cpuMax, 90));
    hwCard.appendChild(hwItem("GPU", gpuT, 90));
    hwCard.appendChild(hwItem("SSD", ssdT, 75));
    hwCard.appendChild(hwItem("网卡", netT, 90));
    hwCard.appendChild(hwItem("WiFi", wifiT, 90));
    grid.appendChild(hwCard);

    card.appendChild(grid);
  }

  // 进程查看按钮（新窗口查看各设备运行进程）
  const procsBtn = document.createElement("button");
  procsBtn.className = "btn procs-btn";
  procsBtn.textContent = "🔍 进程";
  procsBtn.title = "在新窗口查看各设备 " + d.name + " 的运行进程";
  procsBtn.addEventListener("click", () => {
    window.open("/processes.html?device=" + encodeURIComponent(d.id),
                "_blank", "noopener,width=1400,height=900");
  });
  card.appendChild(procsBtn);

  return card;
}

function metricDiv(label, value, pct, sub) {
  const el = document.createElement("div");
  el.className = "dm";
  const l = document.createElement("div");
  l.className = "sub";
  l.textContent = label;
  el.appendChild(l);
  const b = document.createElement("b");
  b.textContent = value;
  el.appendChild(b);
  if (sub) {
    const s = document.createElement("div");
    s.className = "sub";
    s.textContent = sub;
    el.appendChild(s);
  }
  if (pct != null) {
    const bar = document.createElement("div");
    bar.className = "bar";
    const i = document.createElement("i");
    i.style.width = Math.min(100, Math.max(0, pct)) + "%";
    i.className = barClass(pct);
    bar.appendChild(i);
    el.appendChild(bar);
  }
  return el;
}

/* 硬件温度项：单个部件温度，超阈值预警着色；无数据显 '-' */
function hwItem(name, tempC, warnThreshold) {
  const el = document.createElement("div");
  el.className = "hw-item";
  const l = document.createElement("div");
  l.className = "hw-name";
  l.textContent = name;
  el.appendChild(l);
  const v = document.createElement("div");
  v.className = "hw-val";
  if (tempC != null) {
    const t = Number(tempC);
    v.textContent = t.toFixed(0) + "°C";
    if (warnThreshold != null && t >= warnThreshold) {
      v.classList.add("hot");
      l.classList.add("hot");
    }
  } else {
    v.textContent = "-";
    v.classList.add("na");
  }
  el.appendChild(v);
  return el;
}

/* ---------- vLLM 卡片 ---------- */
/* 秒值格式化：自适应精度（TPOT 约 0.01-0.1s 需保留 4 位小数） */
function fmtSec(v) {
  if (v == null || isNaN(v)) return "-";
  if (v >= 100) return v.toFixed(1) + " s";
  if (v >= 1) return v.toFixed(3) + " s";
  return v.toFixed(4) + " s";
}

/* 上下文长度友好显示：1048576 → 1M；4096 → 4K */
function fmtCtxLen(n) {
  if (n == null || isNaN(n)) return "-";
  const v = Number(n);
  if (v >= 1e6) {
    const mv = v / 1e6;
    return (Number.isInteger(mv) ? mv : mv.toFixed(1)) + "M";
  }
  if (v >= 1e3) {
    const kv = v / 1e3;
    return (Number.isInteger(kv) ? kv : kv.toFixed(1)) + "K";
  }
  return String(Math.round(v));
}

/* 当前运行的模型档案（/v1/models 实时）细节文本，供 tooltip */
function modelDetail(m0) {
  if (!m0) return "";
  const parts = [];
  if (m0.root) parts.push("检查点 " + m0.root);
  if (m0.max_model_len) parts.push("上下文长度 ≤ " + fmtCtxLen(m0.max_model_len) + " tokens");
  if (m0.owned_by) parts.push("owned_by " + m0.owned_by);
  if (m0.created) parts.push("启动 " + new Date(m0.created * 1000).toLocaleString());
  return parts.join("\n");
}

function renderVllm(v, cfg) {
  const badge = $("vllm-badge");
  if (v.reachable) {
    badge.className = "badge ok";
    badge.textContent = "● 运行中";
  } else {
    badge.className = "badge bad";
    badge.textContent = "○ 不可用";
  }
  // 模型 = /v1/models 实时档案（权威，不再信任手填配置）；meta 行展示关键档案
  const m0 = (v.models && v.models.length) ? v.models[0] : null;
  const modelEl = $("vllm-model");
  modelEl.textContent = (m0 && m0.id) || v.model || "-";
  const detail = modelDetail(m0);
  if (detail) modelEl.dataset.tip = detail;
  const metaEl = $("vllm-model-meta");
  if (m0 && (m0.root || m0.max_model_len)) {
    const parts = [];
    if (m0.max_model_len) parts.push("上下文 " + fmtCtxLen(m0.max_model_len) + " tokens");
    if (m0.root) parts.push(m0.root);
    metaEl.textContent = parts.join(" · ");
    metaEl.title = detail;
  } else {
    metaEl.textContent = "";
  }
  $("vllm-version").textContent = v.version || "-";
  const m = v.metrics || {};
  $("vllm-running").textContent = m.running != null ? fmtCount(m.running) : "-";
  $("vllm-waiting").textContent = m.waiting != null ? fmtCount(m.waiting) : "-";
  // 累计输入 tokens（自 vLLM 启动）与累计生成 tokens（自最近一次重置）分开展示
  $("vllm-prompt").textContent = fmtCount(m.prompt_tokens_total);
  $("vllm-gentotal").textContent = fmtCount(v.gen_total);

  // token 速率（瞬时）：直接复用后端在采集 tick 内计算的 gen_rate（相邻两次
  // 采样 generation 差值 ÷ 时间差）。前端不再做二次差分——否则会在后端已抹平
  // 的长窗口上再叠加一层前端轮询差分，让数值更滞后、与 DSH 等实时工具对不上。
  $("vllm-genrate").textContent =
    (v.gen_rate != null) ? fmtCount(v.gen_rate) + " tok/s" : "-";
  // 平均生成速率（自最近一次重置以来的累计生成 / 耗时）
  $("vllm-genavg").textContent =
    (v.gen_avg_tps != null && !isNaN(v.gen_avg_tps))
      ? fmtCount(v.gen_avg_tps) + " tok/s" : "-";
  // prefill 输入速率（后端按 prompt_tokens_total 差值计算）
  $("vllm-prefill").textContent =
    v.prefill_rate != null ? fmtCount(v.prefill_rate) + " tok/s" : "-";
  $("vllm-kvcache").textContent = m.kv_cache_pct != null ? fmtCount(m.kv_cache_pct) + " %" : "-";
  $("vllm-gpucache").textContent = m.gpu_cache_pct != null ? fmtCount(m.gpu_cache_pct) + " %" : "-";
  $("vllm-prefixh").textContent = m.prefix_hit_rate != null ? fmtCount(m.prefix_hit_rate) + " %" : "-";
  $("vllm-ttft").textContent = fmtSec(m.ttft_avg);
  $("vllm-tpot").textContent = fmtSec(m.tpot_avg);
  $("vllm-e2e").textContent = fmtSec(m.e2e_avg);
  $("vllm-queue").textContent = fmtSec(m.queue_avg);
  $("vllm-infer").textContent = fmtSec(m.infer_avg);
  $("vllm-avgprompt").textContent = m.req_prompt_avg != null ? fmtCount(m.req_prompt_avg) : "-";
  $("vllm-avggen").textContent = m.req_gen_avg != null ? fmtCount(m.req_gen_avg) : "-";
  $("vllm-swapped").textContent = m.swapped != null ? fmtCount(m.swapped) : "-";
  $("vllm-preempt").textContent = m.preemptions_total != null ? fmtCount(m.preemptions_total) : "-";
  $("vllm-success").textContent = m.success_total != null ? fmtCount(m.success_total) : "-";
  if (v.error && !v.reachable) $("vllm-ttft").textContent = "⚠ " + v.error;
}

/* ---------- 任务列表 ---------- */
function renderTasks(tasks) {
  const ul = $("task-list");
  ul.textContent = "";
  if (!tasks || tasks.length === 0) {
    const li = document.createElement("li");
    li.className = "muted";
    li.textContent = "暂无任务";
    ul.appendChild(li);
    return;
  }
  tasks.slice(0, 12).forEach((t) => {
    const li = document.createElement("li");
    const time = new Date(t.started * 1000).toLocaleTimeString();
    li.textContent = `[${time}] ${t.label} — ${t.message}`;
    const s = document.createElement("span");
    s.className = "t-status t-" + t.status;
    s.textContent = t.status === "running" ? "进行中" :
      t.status === "done" ? "完成" : "失败";
    li.appendChild(s);
    ul.appendChild(li);
  });
}

/* ---------- 图表 ---------- */
function ensureChart(id, unit, colors) {
  if (!charts[id]) {
    charts[id] = echarts.init(document.getElementById(id), null, { renderer: "canvas" });
  }
  return charts[id];
}
function timeOption(seriesList, unit) {
  return {
    backgroundColor: "transparent",
    tooltip: { trigger: "axis", valueFormatter: (v) => fmtAxis(v, unit) },
    legend: { textStyle: { color: "#7c89a3" }, top: 0 },
    grid: { left: 55, right: 14, top: 28, bottom: 24 },
    xAxis: { type: "time", axisLabel: { color: "#7c89a3" }, splitLine: { lineStyle: { color: "#232d45" } } },
    yAxis: {
      type: "value",
      axisLabel: { color: "#7c89a3", formatter: (v) => fmtTick(v, unit) },
      splitLine: { lineStyle: { color: "#232d45" } },
    },
    series: seriesList,
  };
}
/* y 轴刻度：简短无重复单位，避免拥挤与 "0.0 KB/s" 观感 */
function fmtTick(v, unit) {
  if (v == null || isNaN(v)) return "";
  const n = Number(v);
  if (unit === "B/s") {
    if (n >= 1e6) return (n / 1e6).toFixed(0) + "M";
    if (n >= 1e3) return (n / 1e3).toFixed(0) + "K";
    if (n >= 1) return String(Math.round(n));
    return String(n !== 0 ? n.toFixed(1) : "0");
  }
  if (unit === "%") {
    return (n >= 100 ? "100" : String(Math.round(n))) + "%";
  }
  if (unit) return String(Math.round(n)) + unit;
  return n >= 1000 ? (n / 1000).toFixed(1) + "K" : String(Math.round(n));
}
/* tooltip/组合框：完整可读单位 */
function fmtAxis(v, unit) {
  if (v == null || isNaN(v)) return "-";
  if (!unit || unit === "%" || unit === "") {
    return (Number(v) >= 1000 ? Math.round(v).toLocaleString() : Number(v).toFixed(1)) + (unit || "");
  }
  if (unit === "B/s") {
    const n = Number(v);
    if (n >= 1e9) return (n / 1e9).toFixed(2) + " GB/s";
    if (n >= 1e6) return (n / 1e6).toFixed(1) + " MB/s";
    if (n >= 1e3) return (n / 1e3).toFixed(1) + " KB/s";
    return n.toFixed(0) + " B/s";
  }
  return Number(v).toFixed(0) + (unit || "");
}
function lineSeries(name, points, color, unit, dash) {
  return {
    name, type: "line", showSymbol: false, smooth: true,
    lineStyle: { width: 1.5, type: dash || "solid" }, itemStyle: { color },
    data: (points || []).map((p) => [p[0] * 1000, p[1]]),
  };
}

/* 合并多条序列：按 6s 时间窗口聚合求和，适应各设备采样时间戳不同步。
 * 每个 6s 桶内所有样本求和，返回 [[桶中点ts, sum], ...] 升序。 */
function mergeSum(...seriesLists) {
  const windowSec = 6;   // 与采集间隔 5s 匹配，容纳采样不同步
  const map = new Map();
  seriesLists.forEach((list) => {
    (list || []).forEach(([ts, v]) => {
      if (v == null) return;
      const bucket = Math.floor(ts / windowSec) * windowSec;
      map.set(bucket, (map.get(bucket) || 0) + v);
    });
  });
  return Array.from(map.entries())
    .map(([ts, sum]) => [ts + windowSec / 2, sum])
    .sort((x, y) => x[0] - y[0]);
}

/* 图表是否启用：依据设置页保存的 dashboard.charts 列表。
 * 后端保证该字段为数组；仅当配置缺失（undefined，异常兜底）时回退全显，
 * 空数组（用户全部取消勾选）表示全部不显示。 */
function chartEnabled(id) {
  const cfg = window.__cfg;
  const list = (cfg && cfg.dashboard && Array.isArray(cfg.dashboard.charts))
    ? cfg.dashboard.charts : null;
  return list ? list.indexOf(id) >= 0 : true;
}

/* 按配置显示/隐藏图表卡片；隐藏时释放 ECharts 实例避免空转 */
function applyChartVisibility() {
  const cfg = window.__cfg;
  const list = (cfg && cfg.dashboard && Array.isArray(cfg.dashboard.charts))
    ? cfg.dashboard.charts : null;
  const enabled = list
    ? new Set(list)
    : new Set((window.DASHBOARD_CHARTS || []).map((c) => c.id));
  (window.DASHBOARD_CHARTS || []).forEach(({ id }) => {
    const card = document.querySelector(`.chart-card[data-chart="${id}"]`);
    if (!card) return;
    const show = enabled.has(id);
    card.style.display = show ? "" : "none";
    if (!show && charts[id]) {
      charts[id].dispose();
      delete charts[id];
    }
  });
}

/* 按配置显示/隐藏 vLLM 卡片参数框（dashboard.vllm_metrics，语义同 charts）。
 * 未配置（undefined）时回退全显；显式空数组表示全部不显示（模型/版本不受控）。 */
function applyVllmVisibility() {
  const cfg = window.__cfg;
  const list = (cfg && cfg.dashboard && Array.isArray(cfg.dashboard.vllm_metrics))
    ? cfg.dashboard.vllm_metrics : null;
  const enabled = list
    ? new Set(list)
    : new Set((window.VLLM_METRICS || []).map((c) => c.id));
  document.querySelectorAll("#vllm-card .metric[data-vmetric]").forEach((box) => {
    box.style.display = enabled.has(box.dataset.vmetric) ? "" : "none";
  });
}

async function refreshCharts() {
  const ids = deviceOrder;
  if (ids.length === 0) return;

  // 每台设备一种颜色，超出循环复用
  const COLORS = ["#4f9cf9", "#3ecf7a", "#f0a33c", "#e5534b", "#b48ce8", "#e87c4f"];
  const colorOf = (i) => COLORS[i % COLORS.length];

  // CPU / GPU / 内存：每台设备一条线
  if (chartEnabled("cpu")) {
    const cpuPts = await Promise.all(ids.map((id) => fetchJson(`/api/history/${id}/cpu_pct`)));
    ensureChart("chart-cpu").setOption(timeOption(
      ids.map((id, i) => lineSeries(deviceName(id), cpuPts[i].points, colorOf(i))), "%"));
  }

  if (chartEnabled("gpu")) {
    const gpuPts = await Promise.all(ids.map((id) => fetchJson(`/api/history/${id}/gpu_util`)));
    ensureChart("chart-gpu").setOption(timeOption(
      ids.map((id, i) => lineSeries(deviceName(id), gpuPts[i].points, colorOf(i))), "%"));
  }

  if (chartEnabled("mem")) {
    const memPts = await Promise.all(ids.map((id) => fetchJson(`/api/history/${id}/mem_pct`)));
    ensureChart("chart-mem").setOption(timeOption(
      ids.map((id, i) => lineSeries(deviceName(id), memPts[i].points, colorOf(i))), "%"));
  }

  // 硬盘使用率：每台设备每个挂载点一条线（/ 实线、/srv 虚线）
  if (chartEnabled("disk")) {
    const diskSeries = [];
    for (let i = 0; i < ids.length; i++) {
      const color = colorOf(i);
      const root = await fetchJson(`/api/history/${ids[i]}/disk_pct_root`);
      const srv = await fetchJson(`/api/history/${ids[i]}/disk_pct_srv`);
      if (root.points.length) diskSeries.push(lineSeries(`${deviceName(ids[i])} /`, root.points, color));
      if (srv.points.length) diskSeries.push(lineSeries(`${deviceName(ids[i])} /srv`, srv.points, color, "%", "dashed"));
    }
    if (diskSeries.length) ensureChart("chart-disk").setOption(timeOption(diskSeries, "%"));
  }

  // GPU 功耗：每台设备一条线（W）
  if (chartEnabled("gpupower")) {
    const pwPts = await Promise.all(ids.map((id) => fetchJson(`/api/history/${id}/gpu_power`)));
    ensureChart("chart-gpupower").setOption(timeOption(
      ids.map((id, i) => lineSeries(deviceName(id), pwPts[i].points, colorOf(i))), "W"));
  }

  // 网络接口：优先从设备实时数据推断网卡名，避免硬编码新设备取不到
  if (chartEnabled("net")) {
    const netRx = await Promise.all(ids.map((id) => fetchJson(`/api/history/${id}/net_rx_${netIface(id)}`)));
    const netTx = await Promise.all(ids.map((id) => fetchJson(`/api/history/${id}/net_tx_${netIface(id)}`)));
    const rxTotal = mergeSum(...netRx.map((r) => r.points));
    const txTotal = mergeSum(...netTx.map((r) => r.points));
    ensureChart("chart-net").setOption(timeOption([
      lineSeries("RX 合计(↓)", rxTotal, "#3ecf7a"),
      lineSeries("TX 合计(↑)", txTotal, "#e5534b"),
    ], "B/s"));
  }

  // vLLM 请求数：取 head 设备的 vllm_running/waiting（不再硬编码 ids[0]）
  if (chartEnabled("req")) {
    const headId = vllmHeadId() || ids[0];
    const running = await fetchJson(`/api/history/${headId}/vllm_running`);
    const waiting = await fetchJson(`/api/history/${headId}/vllm_waiting`);
    ensureChart("chart-req").setOption(timeOption([
      lineSeries("运行中", running.points, "#4f9cf9"),
      lineSeries("等待中", waiting.points, "#f0a33c"),
    ], ""));
  }

  // Token 生成速率：head 设备瞬时生成速率（tok/s）
  if (chartEnabled("tokrate")) {
    const headId = vllmHeadId() || ids[0];
    const gen = await fetchJson(`/api/history/${headId}/gen_rate`);
    ensureChart("chart-tokrate").setOption(timeOption([
      lineSeries("生成速率", gen.points, "#3ecf7a"),
    ], "tok/s"));
  }

  // 设备温度：每台设备一种颜色，CPU 实线 / GPU 虚线
  if (chartEnabled("temp")) {
    const tempSeries = [];
    for (let i = 0; i < ids.length; i++) {
      const color = colorOf(i);
      const [cpuT, gpuT] = await Promise.all([
        fetchJson(`/api/history/${ids[i]}/cpu_temp`),
        fetchJson(`/api/history/${ids[i]}/gpu_temp`),
      ]);
      tempSeries.push(lineSeries(`${deviceName(ids[i])} CPU`, cpuT.points, color, "°C"));
      tempSeries.push(lineSeries(`${deviceName(ids[i])} GPU`, gpuT.points, color, "°C", "dashed"));
    }
    ensureChart("chart-temp").setOption(timeOption(tempSeries, "°C"));
  }

  // 有线 & WiFi 网络流量（每台设备独立画线）：从各设备实时数据推断接口名
  if (chartEnabled("netall")) {
    const perDevNet = await Promise.all(ids.map(async (id) => {
      const ifaces = deviceIfaces(devById[id]);   // {wired, wifi}
      const prev = await Promise.all([
        fetchJson(`/api/history/${id}/net_rx_${ifaces.wired}`),
        fetchJson(`/api/history/${id}/net_tx_${ifaces.wired}`),
      ]);
      const wf = ifaces.wifi ? await Promise.all([
        fetchJson(`/api/history/${id}/net_rx_${ifaces.wifi}`),
        fetchJson(`/api/history/${id}/net_tx_${ifaces.wifi}`),
      ]) : [{ points: [] }, { points: [] }];
      return { ifaces, prev, wf };
    }));
    const netallSeries = [];
    perDevNet.forEach((p, i) => {
      const c = colorOf(i);
      netallSeries.push(lineSeries(`${deviceName(ids[i])} 有线`,
        mergeSum(p.prev[0].points, p.prev[1].points), c));
      if (p.ifaces.wifi) {
        netallSeries.push(lineSeries(`${deviceName(ids[i])} WiFi`,
          mergeSum(p.wf[0].points, p.wf[1].points), c));
      }
    });
    ensureChart("chart-netall").setOption(timeOption(netallSeries, "B/s"));
  }
}

/* ---------- 数据获取 ---------- */
async function fetchJson(url) {
  try {
    const r = await apiFetch(url);
    if (!r.ok) throw new Error("HTTP " + r.status);
    return await r.json();
  } catch (e) {
    return { points: [], error: String(e) };
  }
}

async function poll() {
  try {
    const r = await apiFetch("/api/overview");
    if (!r.ok) throw new Error("HTTP " + r.status);
    const data = await r.json();
    $("refresh-time").textContent = "更新于 " + new Date().toLocaleTimeString();
    renderDevices(data.devices);
    renderVllm(data.vllm, window.__cfg || {});
    renderTasks(data.tasks);
    refreshCharts();
    refreshFanState();
    // 模型/服务目录低频刷新（每 12 轮 ≈ 60s，7-8 条轻量只读 SSH）
    window.__svcPollN = (window.__svcPollN || 0) + 1;
    if (window.__svcPollN % 12 === 0) refreshVllmServices();
  } catch (e) {
    $("refresh-time").textContent = "⚠ 连接后端失败: " + e.message;
  }
}

/* 设备元数据缓存：最新一轮 overview 的设备明细与各设备网卡名（动态推断） */
let devById = {};        // id -> overview 的 device 对象
let devIfaceMap = {};    // id -> { wired, wifi }，实时数据推断

/* 从实时设备数据推断有线/无线网卡名：
   网卡指标可能因设备型号不同而异，优先按 200GbE fabric（enp1s0f0np0）判断有线，
   其余取非回环首个 ipv4 网卡为 WiFi/第二网卡；无法判断时回退默认命名。 */
function inferIfaces(d) {
  const netRate = (d && d.data && d.data.net_rate) || {};
  const keys = Object.keys(netRate);
  if (!keys.length) return { wired: "enp1s0f0np0", wifi: null };
  const wired = keys.find((k) => /enp1s0f0np0/.test(k))
    || keys.find((k) => /^en/.test(k));
  let wifi = null;
  for (const k of keys) {
    if (k !== wired && !/^lo/.test(k)) { wifi = k; break; }
  }
  return { wired: wired || "enp1s0f0np0", wifi };
}
function deviceIfaces(id) { return devIfaceMap[id] || { wired: "enp1s0f0np0", wifi: null }; }

/* 网络图表用的统一有线接口名：取第一台设备的推断结果 */
function netIface(id) {
  const f = deviceIfaces(id);
  return f.wired || "enp1s0f0np0";
}

/* 当前 head 设备 id：来源于实时设备 role 或配置 */
function vllmHeadId() {
  const role0 = Object.values(devById).find((d) => d.role === "head");
  if (role0) return role0.id;
  return (window.__cfg && window.__cfg.vllm && window.__cfg.vllm.head_device) || null;
}

function deviceName(id) {
  const d = window.__cfg?.devices?.find((x) => x.id === id);
  return d ? d.name : id;
}

function renderDevices(devices) {
  const wrap = $("devices");
  const grid = document.createElement("div");
  grid.className = "device-grid";
  deviceOrder = Object.keys(devices);
  devById = devices;
  Object.values(devices).forEach((d) => { devIfaceMap[d.id] = inferIfaces(d); });
  deviceOrder.forEach((id) => grid.appendChild(deviceCard(devices[id])));
  wrap.textContent = "";
  wrap.appendChild(grid);
  renderPowerControl(devices);   // 设备控制卡（页面最下方）
}

/* 设备控制卡：一键关机/重启 + 各设备单独关机/重启 */
function renderPowerControl(devices) {
  const box = $("pc-devices");
  box.textContent = "";
  deviceOrder.forEach((id) => {
    const d = devices[id];
    const row = document.createElement("div");
    row.className = "pc-device";
    const name = document.createElement("span");
    name.className = "pc-device-name";
    name.textContent = d.name + (d.role === "head" ? " (head/API)" : " (worker)");
    name.appendChild(badgeEl(d.online ? "在线" : "离线", d.online ? "ok" : "off"));
    row.appendChild(name);

    const btns = document.createElement("div");
    btns.className = "actions pc-btns";

    const reboot = document.createElement("button");
    reboot.className = "btn warn";
    reboot.textContent = "重启";
    reboot.disabled = !d.power_auth;
    reboot.title = d.power_auth
      ? "重启 " + d.name + "（先停止 vLLM）"
      : "未授权：需在设备上执行 scripts/setup-dgx-power.sh";
    reboot.addEventListener("click", () =>
      askConfirm("重启设备", "将重启 " + d.name + "，vLLM 服务会先被停止。确认执行？",
        () => postAction("/api/device/" + d.id + "/reboot", "重启任务已触发")));

    const shutdown = document.createElement("button");
    shutdown.className = "btn danger";
    shutdown.textContent = "关机";
    shutdown.disabled = !d.power_auth;
    shutdown.title = d.power_auth
      ? "仅关闭 " + d.name + "，vLLM 服务会先被停止。该操作需人工开机恢复。"
      : "未授权：需在设备上执行 scripts/setup-dgx-power.sh";
    shutdown.addEventListener("click", () =>
      askConfirm("关机设备", "将单独关闭 " + d.name + "，vLLM 服务会先被停止。该操作需人工开机恢复。确认执行？",
        () => postAction("/api/device/" + d.id + "/shutdown", "关机任务已触发")));

    btns.appendChild(reboot);
    btns.appendChild(shutdown);
    row.appendChild(btns);
    box.appendChild(row);
  });
}

/* ---------- 控制 ---------- */
async function postAction(url, okMsg) {
  // 控制类请求必须以 JSON 提交（后端拒绝 form 编码，阻断 CSRF）
  const r = await apiFetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });
  const data = await r.json().catch(() => ({}));
  if (r.ok) {
    const tid = data.task_id;
    showModal("操作成功",
      okMsg + (tid ? "\n任务 ID: " + tid + "\n可在「最近任务」中查看进度。" : ""));
  } else {
    // 优先展示后端返回的具体错误；否则用通用提示帮助定位（如服务未加载最新代码）
    showModal("操作失败",
      data.error || `HTTP ${r.status} — 后端处理请求失败，请确认服务已加载最新代码（必要时重启监测服务后重试）。`);
  }
  setTimeout(poll, 500);
}

/* ---------- FanBoard 风扇控制 ---------- */
function setFanManualVisible(show) {
  $("fan-manual").style.display = show ? "block" : "none";
}

async function refreshFanState() {
  const r = await apiFetch("/api/fanboard/fan").catch(() => null);
  if (!r || !r.ok) return;
  const st = await r.json().catch(() => null);
  if (!st) return;
  const stateEl = $("fanboard-state");
  const noteEl = $("fanboard-note");
  if (!st.commandable) {
    stateEl.textContent = "（未配置 USB 通道）";
    noteEl.textContent = "需在 config 配置 fanboard.usb_host 并部署头机 USB 写手代理后可用。";
    $("fan-mode-auto").disabled = true;
    $("fan-mode-manual").disabled = true;
    $("fan-apply").disabled = true;
    setFanManualVisible(false);
    return;
  }
  $("fan-mode-auto").disabled = false;
  $("fan-mode-manual").disabled = false;
  $("fan-apply").disabled = false;
  let modeTxt = st.mode === "manual" ? ("手动 · 风速 " + (st.speed != null ? st.speed + "%" : "?"))
    : st.mode === "auto" ? "自动温控" : "未知";
  stateEl.textContent = "当前: " + modeTxt;
  if (st.mode === "manual" && st.speed != null) {
    $("fan-speed").value = st.speed;
    $("fan-speed-val").textContent = st.speed + "%";
    setFanManualVisible(true);
  }
  if (st.commandable && st.mode !== "manual") setFanManualVisible(false);
}

function postFanAction(mode, value) {
  const payload = { mode };
  if (mode === "manual") {
    const v = parseInt(value != null ? value : $("fan-speed").value, 10);
    if (isNaN(v)) v = 60;
    payload.value = Math.max(0, Math.min(100, v));
  }
  (async () => {
    const r = await apiFetch("/api/fanboard/fan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await r.json().catch(() => ({}));
    if (r.ok) {
      showModal("操作成功",
        (mode === "manual" ? ("已下发手动风速 " + payload.value + "%") : "已切换自动温控（主板内置）")
        + (data.task_id ? "\n任务 ID: " + data.task_id + "\n可在「最近任务」中查看进度。" : ""));
    } else {
      showModal("操作失败", data.error || ("HTTP " + r.status));
    }
    setTimeout(refreshFanState, 500);
  })();
}

function bindFanControl() {
  const speed = $("fan-speed");
  speed.addEventListener("input", () => {
    $("fan-speed-val").textContent = speed.value + "%";
  });
  $("fan-mode-auto").addEventListener("click", () => {
    askConfirm("切换自动温控",
      "将让 FanBoard 主板恢复内置温控，由主板按温度自动调速（之前手动设置的风速将失效）。确认执行？",
      () => postFanAction("auto"));
  });
  $("fan-mode-manual").addEventListener("click", () => {
    setFanManualVisible(true);
    askConfirm("切换手动模式",
      "将由 dgx-monitor 固定风扇风速" + $("fan-speed").value + "%。确认执行？",
      () => postFanAction("manual"));
  });
  $("fan-apply").addEventListener("click", () => {
    askConfirm("应用风速",
      "将把 FanBoard 风扇风速设置为 " + $("fan-speed").value + "%。确认下发？",
      () => postFanAction("manual"));
  });
}

/* ---------- vLLM 模型自动发现与切换（目录来自 /api/vllm/services） ---------- */
let activeVllmModel = null;   // 当前运行中的模型 id（自动发现目录标注 active 者）

/* 更新页头模型/后端信息：跟随自动发现的运行模型，而非写死配置 */
function updateModelInfo() {
  const cfg = window.__cfg || {};
  const v = cfg.vllm || {};
  const modelTxt = activeVllmModel
    ? activeVllmModel
    : (v.model ? (v.model + "（未运行）") : "未运行");
  const apiTxt = v.api_base || "-";
  $("model-info").textContent = `模型 ${modelTxt} · 后端 ${apiTxt}`;
}

/* 渲染「切换模型」列表：目录已按模型 id 去重；同一模型多个承载服务时
 * 只展示主承载（active > default > enabled 优先），用户点模型即切换。 */
function renderVllmSwitch(data) {
  const wrap = $("vllm-svc-switch");
  const statusEl = $("vllm-switch-status");
  wrap.textContent = "";
  const models = (data && data.models) || [];
  const active = models.find((m) => m.active === "active") || null;
  activeVllmModel = null;
  if (active) {
    activeVllmModel = active.model || active.label || "";
  }
  if (active) {
    const extra = [active.unit, active.container && ("容器 " + active.container)]
      .filter(Boolean).join(" · ");
    statusEl.textContent = `当前运行：${active.model || "(模型未识别)"}${extra ? "（" + extra + "）" : ""}`;
  } else {
    statusEl.textContent = (data && data.error && !data.detected)
      ? ("⚠ " + data.error + "（显示配置记录，未实时探测）")
      : "当前无运行中的 vLLM 服务";
  }
  if (models.length === 0) {
    const p = document.createElement("div");
    p.className = "pc-note muted";
    p.textContent = (data && data.error) || "未发现可用模型/服务";
    wrap.appendChild(p);
    updateModelInfo();
    return;
  }
  models.forEach((m) => {
    const title = m.model || m.label || m.unit || "未命名模型";
    const card = document.createElement("div");
    card.className = "pc-svc-card" + (m.active === "active" ? " on" : "");
    const head = document.createElement("div");
    head.className = "pc-svc-head";
    head.textContent = title;
    if (!m.model) {
      const t = document.createElement("span");
      t.className = "badge";
      t.textContent = "模型未识别";
      t.title = "该服务承载模型未知（未运行或无法从启动链识别），切换后由 /v1/models 自动补全";
      head.appendChild(t);
    }
    if (m.default) {
      const d = document.createElement("span");
      d.className = "badge";
      d.textContent = "默认";
      head.appendChild(d);
    }
    if (m.active === "active") {
      const b = document.createElement("span");
      b.className = "badge ok";
      b.textContent = "运行中";
      head.appendChild(b);
    } else if (m.active === "activating") {
      const b = document.createElement("span");
      b.className = "badge warn";
      b.textContent = "启动中";
      head.appendChild(b);
    }
    card.appendChild(head);
    const meta = document.createElement("div");
    meta.className = "pc-svc-meta muted";
    const metaParts = [];
    if (m.max_model_len) metaParts.push("上下文 " + fmtCtxLen(m.max_model_len) + " tokens");
    if (m.container) metaParts.push("容器 " + m.container);
    if (m.unit && m.unit !== title) metaParts.push(m.unit);
    if (m.carriers > 1) metaParts.push("承载 " + m.carriers + " 个服务");
    meta.textContent = metaParts.join(" · ") || " ";
    card.appendChild(meta);
    const btn = document.createElement("button");
    btn.className = "btn" + (m.active === "active" ? "" : " ok");
    const running = m.active === "active" || m.active === "activating";
    btn.disabled = running;
    btn.textContent = m.active === "active" ? "运行中（当前）"
      : m.active === "activating" ? "启动中…" : "切换到该模型";
    btn.title = running
      ? "该模型正在运行，无法切换"
      : "先停当前运行的服务并清理容器，再启动承载「" + title + "」的服务（冷启动 6-13 分钟）";
    btn.addEventListener("click", () => {
      const curTxt = active ? (active.model || active.label || active.unit) : "当前运行的服务";
      askConfirm("切换 vLLM 模型到「" + title + "」",
        "将先停止 " + curTxt + " 并清理残留容器（服务中断），再启动承载该模型的 systemd 服务 "
        + m.unit + "（若同 id 模型有多个承载服务，自动选 active/default/enabled 优先者）。"
        + "冷启动约 6-13 分钟，期间服务不可用。确认执行？",
        () => postModelSwitch(m));
    });
    card.appendChild(btn);
    wrap.appendChild(card);
  });
  updateModelInfo();
}

async function refreshVllmServices() {
  const r = await apiFetch("/api/vllm/services").catch(() => null);
  let data = null;
  if (r && r.ok) data = await r.json().catch(() => null);
  renderVllmSwitch(data || { models: [], error: "读取失败" });
  updateModelInfo();
}

function postModelSwitch(m) {
  const target = m.model ? m.model : (m.unit || "");
  const label = m.model || m.unit || "";
  (async () => {
    const r = await apiFetch("/api/vllm/switch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(m.model ? { model: m.model } : { service: m.unit }),
    });
    const data = await r.json().catch(() => ({}));
    if (r.ok) {
      showModal("切换任务已触发",
        "正在停其它服务并启动「" + label + "」。\n任务 ID: " + (data.task_id || "") +
        "\n可在「最近任务」中查看进度；完成后模型状态会自动刷新。");
      setTimeout(poll, 500);
      setTimeout(refreshVllmServices, 3000);
    } else {
      showModal("切换失败", data.error || ("HTTP " + r.status));
    }
  })();
}

function bindActions(cfg) {
  document.querySelectorAll("[data-vllm]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const action = btn.dataset.vllm;
      const map = {
        start: ["启动 vLLM", "将启动「当前/默认」的 vLLM 模型服务。冷启动约 6-13 分钟（权重加载 + JIT），期间服务不可用。确认执行？"],
        restart: ["重启 vLLM", "将重启当前运行的 vLLM 模型服务，服务会中断约 6-13 分钟。确认执行？"],
        stop: ["停止 vLLM", "将停止当前运行的 vLLM 模型服务（先 worker 后 head）。确认执行？"],
      };
      askConfirm(map[action][0], map[action][1],
        () => postAction("/api/vllm/" + action, "vLLM " + map[action][0] + " 已触发"));
    });
  });

  // 一键关机/一键重启：先停 vLLM → 依次关闭/重启各设备（后端 all 路径按 worker→head 顺序 + 先停 vLLM）
  const orderText = deviceOrder
    .map((id) => devById[id] && devById[id].name ? devById[id].name : id)
    .join(" → ");
  const allOrderLabel = "先停 vLLM → " + orderText;
  $("btn-shutdown-all").addEventListener("click", () =>
    askConfirm("一键关机",
      "将依次执行：① 停止 vLLM 服务 → ② " + orderText + " 依次关机。" +
      "关机后需人工到现场开机才能恢复。确认执行？",
      () => postAction("/api/device/all/shutdown", "一键关机任务已触发（" + allOrderLabel + "）")));
  $("btn-reboot-all").addEventListener("click", () =>
    askConfirm("一键重启",
      "将依次执行：① 停止 vLLM 服务 → ② " + orderText + " 依次重启。" +
      "重启后 systemd 自启会自动恢复 vLLM（约 8-10 分钟）。确认执行？",
      () => postAction("/api/device/all/reboot", "一键重启任务已触发（" + allOrderLabel + "）")));
  $("btn-reset-stats").addEventListener("click", () =>
    askConfirm("重置统计数据",
      "将清空自最近的 token 统计，平均生成速率与累计生成量将从 0 重新开始统计。确认执行？",
      () => postAction("/api/stats/reset", "统计数据已重置")));
  $("btn-logs").addEventListener("click", async () => {
    showModal("正在获取 vLLM 日志…", "请稍候");
    const r = await apiFetch("/api/vllm/logs?lines=150");
    const data = await r.json().catch(() => ({}));
    if (r.ok) {
      showModal("vLLM 日志（head 机容器，最后 150 行）", data.logs || "(无日志)");
    } else {
      showModal("获取日志失败", data.error || "HTTP " + r.status);
    }
  });
  $("modal-close").addEventListener("click", () => $("modal").classList.add("hidden"));
  $("confirm-no").addEventListener("click", () => { $("confirm").classList.add("hidden"); confirmCb = null; });
  $("confirm-yes").addEventListener("click", () => {
    const cb = confirmCb; confirmCb = null;
    $("confirm").classList.add("hidden");
    if (cb) cb();
  });
  $("modal").addEventListener("click", (e) => { if (e.target === $("modal")) $("modal").classList.add("hidden"); });
  $("confirm").addEventListener("click", (e) => { if (e.target === $("confirm")) $("confirm").classList.add("hidden"); });
  bindFanControl();
  window.addEventListener("resize", () => Object.values(charts).forEach((c) => c.resize()));
}

/* ---------- 启动 ---------- */
async function init() {
  const cfg = await fetchJson("/api/config");
  if (cfg && !cfg.error) {
    window.__cfg = cfg;
    const v = cfg.vllm || {};
    const apiTxt = v.api_base || "-";
    $("model-info").textContent = `模型 探测中… · 后端 ${apiTxt}`;
    applyChartVisibility();   // 按设置页勾选的图表列表显示/隐藏图表卡片
    applyVllmVisibility();    // 按设置页勾选的参数列表显示/隐藏 vLLM 参数框
  }
  bindActions(cfg || {});
  refreshVllmServices();   // 自动探测 vLLM 服务与可用模型并渲染切换区（含当前运行模型档案）
  poll();
  setInterval(poll, POLL * 1000);
}
init();
