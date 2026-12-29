/* DGX Spark 集群监控仪表盘 — 前端逻辑（sparkDash 化）

 * 页面结构：
 *   1. 集群概览  —— 每台设备一张 overview-card（含 GPU 利用率 sparkline）
 *   2. 设备详情  —— 选中设备的两栏面板：GPU / CPU / RAM / 统一内存 / Storage / Network
 *   3. vLLM 卡片 —— Prometheus 指标 + 服务切换
 *   4. 控制面板  —— vLLM 服务控制 / 设备开关机 / FanBoard 风扇控制
 *
 * 趋势曲线不再依赖 ECharts：全部用 sparklineSVG() 手写 SVG（viewBox 0 0 100 30 +
 * preserveAspectRatio=none 自适应宽度），数据来自 /api/history/<device>/<metric>。
 */
"use strict";

// 轮询间隔必须**惰性**求值：init() 拿到 /api/config 之后才给
// window.__collectInterval 赋值，在模块顶层直接算会永远读到 undefined，
// 于是无论 collect_interval 配成多少都按 5s 轮询（改配置不生效）。
function pollIntervalMs() {
  const iv = Number(window.__collectInterval);
  return Math.max(3, Number.isFinite(iv) && iv > 0 ? iv : 5) * 1000;
}
const SPARK_WINDOW = 900;          // sparkline 时间窗（秒）
let deviceOrder = [];
let devById = {};                  // id -> overview 的 device 对象
let selectedId = null;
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
/* sparkDash 的内存/显存口径统一是 MB，这里按 MB 输入展示 */
function fmtMB(mb) {
  if (mb == null || isNaN(mb)) return "-";
  const v = Number(mb);
  if (v >= 1048576) return (v / 1048576).toFixed(2) + " TB";
  if (v >= 1024)    return (v / 1024).toFixed(1) + " GB";
  return Math.round(v) + " MB";
}
function fmtCount(n) {
  if (n == null || isNaN(n)) return "-";
  if (n >= 1e9) return (n / 1e9).toFixed(2) + "B";
  if (n >= 1e6) return (n / 1e6).toFixed(1) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1) + "K";
  return String(Math.round(n));
}
function fmtSec(v) {
  if (v == null || isNaN(v)) return "-";
  if (v >= 100) return v.toFixed(1) + " s";
  if (v >= 1) return v.toFixed(3) + " s";
  return v.toFixed(4) + " s";
}
/* 缓存占用显示为百分比：vLLM 系（含 spark-engine）的 *_usage_perc 原始值是
   0~1 比率（0.42 表示 42%），后端未换算的字段（如 gpu_cache_pct）与
   vllm 语义在这里兜底；>1 视为已是百分数原样显示。 */
function fmtCachePct(v) {
  if (v == null || isNaN(v)) return "-";
  const n = Number(v);
  return fmtCount(n >= 0 && n <= 1 ? n * 100 : n) + " %";
}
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
function pctClass(pct) {
  if (pct == null) return "";
  return pct >= 85 ? "is-danger" : pct >= 60 ? "is-warn" : "";
}

/* ---------- 小组件工厂 ---------- */
function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
}
function chip(text, variant) {
  return el("span", "chip" + (variant ? " is-" + variant : ""), text);
}
function badge(text, cls) {
  return el("span", "badge " + cls, text);
}
/* 键值行：<div class="kv"><span class="k">…</span><span class="v">…</span></div> */
function kvRow(k, v) {
  const row = el("div", "kv");
  row.appendChild(el("span", "k", k));
  row.appendChild(el("span", "v", v == null ? "-" : String(v)));
  return row;
}
/* 占比条：<div class="metric-bar"><i style="width:x%"></i></div> */
function bar(pct, extraCls) {
  const b = el("div", "metric-bar" + (pctClass(pct) ? " " + pctClass(pct) : "") + (extraCls ? " " + extraCls : ""));
  const i = el("i");
  i.style.width = Math.min(100, Math.max(0, Number(pct) || 0)) + "%";
  b.appendChild(i);
  return b;
}
/* 分段条（统一内存：GPU 段 + CPU 段各占总量的百分比） */
function stackedBar(gpuPct, cpuPct) {
  const b = el("div", "metric-bar is-stacked");
  const g = el("i", "gpu");
  const c = el("i", "cpu");
  g.style.width = Math.min(100, Math.max(0, Number(gpuPct) || 0)) + "%";
  c.style.width = Math.min(100 - (Number(gpuPct) || 0), Math.max(0, Number(cpuPct) || 0)) + "%";
  g.title = "GPU 占用 " + (Number(gpuPct) || 0) + "%";
  c.title = "CPU 侧占用 " + (Number(cpuPct) || 0) + "%";
  b.appendChild(g); b.appendChild(c);
  return b;
}
/* 紧凑指标格：一行内并排若干「标签/数值」，替代原来的纵向大块，压缩高度。
   items 为 [[label, value, pct?], ...]；pct 给定时在该格内画细占比条。 */
function statGrid(items, cls) {
  const g = el("div", "stat-grid" + (cls ? " " + cls : ""));
  items.forEach(([label, value, pct]) => {
    const cell = el("div", "sg-cell");
    cell.appendChild(el("span", "sg-k", label));
    cell.appendChild(el("span", "sg-v", value == null ? "-" : String(value)));
    if (pct != null) cell.appendChild(bar(pct));
    g.appendChild(cell);
  });
  return g;
}
/* 已展开的折叠列表（key → true）。详情区每轮轮询都会整体重建 DOM，
   若不记住展开状态，用户一点「展开其余 N 项」就会在下一个周期被打回折叠，
   长列表实际无法阅读。 */
const expandedLists = {};

/* 可折叠明细：默认只显示前 N 条，剩余收起。用于显存 Top 进程与网卡列表，
   这两处是详情页拔高的主因（实测 GPU 卡片 430px、Network 480px）。
   single 为 true 时用单列布局——窄列里两列排布会把长键截成 "e…"。
   key 用于跨重建保留展开状态（同一设备同一列表用同一个 key）。 */
function collapsibleList(rows, labelText, initial, single, key) {
  const cls = single ? "kv-list" : "kv-list is-2col";
  const box = el("div", "kv-list");
  box.appendChild(el("div", "panel-sub", labelText));
  const more = el("div", cls);
  let expanded = !!(key && expandedLists[key]);
  // children 与 rows 一一对应（labelText 在 box 上，不在 more 里），故按下标折叠
  rows.forEach((r, i) => {
    if (!expanded && i >= initial) r.classList.add("is-collapsed");
    more.appendChild(r);
  });
  box.appendChild(more);
  const extra = Math.max(0, rows.length - initial);
  if (extra === 0) return box;
  const toggle = el("button", "btn link-like",
    expanded ? "收起" : "展开其余 " + extra + " 项");
  toggle.addEventListener("click", () => {
    const nowExpanded = !Array.from(more.children).some((n) =>
      n.classList.contains("is-collapsed"));
    Array.from(more.children).forEach((n, i) =>
      n.classList.toggle("is-collapsed", nowExpanded && i >= initial));
    toggle.textContent = nowExpanded ? "展开其余 " + extra + " 项" : "收起";
    if (key) expandedLists[key] = nowExpanded;
  });
  box.appendChild(toggle);
  return box;
}
/* 面板容器：标题行 + 内容区；返回 {sec, body} 便于填充 */
function buildPanel(icon, title, subText, chips) {
  const sec = el("section", "panel");
  const head = el("div", "panel-head");
  const t = el("div", "panel-title");
  t.appendChild(el("span", null, icon + " " + title));
  if (subText) t.appendChild(el("span", "panel-sub", subText));
  head.appendChild(t);
  if (chips && chips.length) {
    const box = el("div", "panel-sub");
    box.style.display = "flex";
    box.style.gap = "6px";
    chips.forEach((c) => box.appendChild(c));
    head.appendChild(box);
  }
  sec.appendChild(head);
  const body = el("div", "panel-body");
  sec.appendChild(body);
  return { sec, body };
}
/* sparkline 占位块：渲染后由 refreshSparks() 注入 SVG */
function sparkSlot(devId, metric) {
  const wrap = el("div", "spark-wrap");
  const slot = el("div", "spark-slot");
  slot.dataset.spark = "1";
  slot.dataset.dev = devId;
  slot.dataset.metric = metric;
  slot.innerHTML = '<div class="spark-empty">载入中…</div>';
  wrap.appendChild(slot);
  return wrap;
}

/* ---------- 手写 SVG sparkline ---------- */
/* points 为 [[ts, value], ...]；输出固定 viewBox 的 SVG 字符串，宽度由 CSS 决定。 */
function sparklineSVG(points) {
  const W = 100, H = 30, PAD = 3;
  const vals = (points || [])
    .map((p) => (p && p[1] != null ? Number(p[1]) : null))
    .filter((v) => v != null && !isNaN(v));
  if (vals.length < 2) {
    return '<svg class="sparkline" viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="none" '
      + 'aria-hidden="true"><line class="spark-flat" x1="0" y1="' + (H / 2) + '" x2="' + W + '" y2="' + (H / 2) + '"/></svg>';
  }
  const max = Math.max.apply(null, vals);
  const min = Math.min.apply(null, vals);
  const span = (max - min) || 1;
  const stepX = W / (vals.length - 1);
  const yOf = (v) => PAD + (1 - (v - min) / span) * (H - PAD * 2);
  const coords = vals.map((v, i) => [i * stepX, yOf(v)]);
  const line = coords.map((c, i) => (i ? "L" : "M") + c[0].toFixed(2) + " " + c[1].toFixed(2)).join(" ");
  const area = line + " L" + W + " " + H + " L0 " + H + " Z";
  const last = coords[coords.length - 1];
  return '<svg class="sparkline" viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="none" aria-hidden="true">'
    + '<path class="spark-area" d="' + area + '"/>'
    + '<path class="spark-line" d="' + line + '"/>'
    + '<circle class="spark-dot" cx="' + last[0].toFixed(2) + '" cy="' + last[1].toFixed(2) + '" r="1.4"/></svg>';
}

/* ---------- 主题 / 密度（sparkDash 设计系统） ---------- */
function applyTheme(t) {
  document.documentElement.dataset.theme = t;
  document.querySelectorAll("#nav-theme .pill").forEach((b) => {
    b.classList.toggle("is-active", b.dataset.theme === t);
  });
}
function applyDensity(d) {
  document.documentElement.dataset.density = d;
  document.querySelectorAll("#nav-density .pill").forEach((b) => {
    b.classList.toggle("is-active", b.dataset.density === d);
  });
}
function bindThemeNav() {
  const savedT = localStorage.getItem("dgxm.theme") || "dark";
  const savedD = localStorage.getItem("dgxm.density") || "comfortable";
  applyTheme(savedT);
  applyDensity(savedD);
  document.querySelectorAll("#nav-theme .pill").forEach((b) => {
    b.addEventListener("click", () => {
      localStorage.setItem("dgxm.theme", b.dataset.theme);
      applyTheme(b.dataset.theme);
    });
  });
  document.querySelectorAll("#nav-density .pill").forEach((b) => {
    b.addEventListener("click", () => {
      localStorage.setItem("dgxm.density", b.dataset.density);
      applyDensity(b.dataset.density);
    });
  });
}

/* ---------- 图表开关（沿用 dashboard.charts 配置） ---------- */
/* 设置页勾选的图表 id 现在决定「哪些面板画 sparkline」：
 *   cpu/gpu/mem/disk/gpupower/net/temp → 设备详情各面板；
 *   req/tokrate → vLLM 卡片。未配置（undefined）时全部显示。 */
function chartEnabled(id) {
  const cfg = window.__cfg;
  const list = (cfg && cfg.dashboard && Array.isArray(cfg.dashboard.charts))
    ? cfg.dashboard.charts : null;
  return list ? list.indexOf(id) >= 0 : true;
}

/* ---------- 概览卡片 ---------- */
// 离线文案按错误类别区分：单轮超时只是「这一轮没在预算里跑完」，mDNS/链路
// 抖一下就会自己恢复，不该和密码错误、连不上一样报「无法连接」并整卡变红。
const OFFLINE_PREFIX = {
  auth: "⚠ SSH 认证失败：",
  connect: "⚠ 无法连接：",
  env: "⚠ SSH 环境异常：",
  config: "⚠ 设备配置错误：",
  internal: "⚠ 采集异常：",
};

function isTransientTimeout(st) {
  return !!st && st.errorKind === "timeout" && (st.failCount || 0) < 2;
}
function offlineText(st, err) {
  if (isTransientTimeout(st)) {
    return "⏱ 本轮采集超时，正在重试：" + (err || st.error || "");
  }
  const kind = (st && st.errorKind) || "";
  const prefix = OFFLINE_PREFIX[kind] || "⚠ 无法连接：";
  return prefix + (err || (st && st.error) || "SSH 不可达");
}

function overviewCard(d) {
  const st = d.status || {};
  const soft = !d.online && isTransientTimeout(st);
  const card = el("div", "overview-card" + (d.online ? "" : (soft ? " is-slow" : " is-offline"))
    + (d.id === selectedId ? " is-active" : ""));
  card.dataset.health = st.health || (d.online ? "ok" : "offline");
  card.addEventListener("click", () => { selectedId = d.id; renderAll(); });

  const head = el("div", "ov-head");
  const nameBox = el("div");
  nameBox.appendChild(el("span", "ov-name", d.name || d.id));
  nameBox.appendChild(document.createTextNode(" "));
  nameBox.appendChild(chip(st.hostname || "", ""));
  head.appendChild(nameBox);
  const chips = el("div", "ov-chips");
  chips.style.display = "flex";
  chips.style.gap = "6px";
  chips.appendChild(chip(d.role === "head" ? "head" : (d.role || "worker"),
    d.role === "head" ? "is-accent" : ""));
  chips.appendChild(chip(soft ? "采集超时" : healthText(st.health),
    soft ? "" : healthVariant(st.health)));
  head.appendChild(chips);
  card.appendChild(head);

  if (!d.online) {
    card.appendChild(el("div", "ov-host" + (soft ? " is-slow" : ""),
      offlineText(st, d.error)));
    return card;
  }

  const gpu = st.gpu || {}, cpu = st.cpu || {}, umem = st.unifiedMemory || {};
  const stats = el("div", "ov-stats");
  const mkStat = (k, v) => {
    const s = el("div", "ov-stat");
    s.appendChild(el("span", "k", k));
    s.appendChild(el("span", "v", v));
    return s;
  };
  stats.appendChild(mkStat("GPU", (gpu.usage != null ? gpu.usage : 0) + "%"));
  stats.appendChild(mkStat("CPU", (cpu.usage != null ? cpu.usage : 0) + "%"));
  stats.appendChild(mkStat("统一内存", (umem.percentage != null ? umem.percentage : 0) + "%"));
  card.appendChild(stats);

  const gpuBar = el("div", "ov-bars");
  gpuBar.appendChild(bar(gpu.usage));
  card.appendChild(gpuBar);

  const foot = el("div", "ov-foot");
  foot.appendChild(el("span", "ov-host",
    [st.uptime, gpu.temperature != null ? "GPU " + gpu.temperature + "°C" : null]
      .filter(Boolean).join(" · ")));
  const actions = el("div", "actions");
  actions.style.marginTop = "0";
  const pbtn = el("button", "btn", "🔍 进程");
  pbtn.title = "在新窗口查看 " + (d.name || d.id) + " 的运行进程";
  pbtn.addEventListener("click", (e) => {
    e.stopPropagation();
    window.open("/processes.html?device=" + encodeURIComponent(d.id),
                "_blank", "noopener,width=1400,height=900");
  });
  actions.appendChild(pbtn);
  foot.appendChild(actions);
  card.appendChild(foot);

  if (chartEnabled("gpu")) card.appendChild(sparkSlot(d.id, "gpu_util"));
  return card;
}

function healthText(h) {
  return h === "ok" ? "正常" : h === "warn" ? "注意" :
    h === "critical" ? "异常" : "离线";
}
function healthVariant(h) {
  return h === "ok" ? "is-ok" : h === "warn" ? "is-warn" :
    h === "critical" ? "is-danger" : "";
}

/* ---------- 设备详情：六个面板 ---------- */
function gpuPanel(d) {
  const data = d.data || {};
  const st = d.status || {};
  const gpu = st.gpu || {};
  const thr = st.throttle || {};
  const raw = data.gpu || {};
  const vram = gpu.vramTotal ? (gpu.vramUsed / gpu.vramTotal * 100) : 0;

  const chips = [];
  if (gpu.name) chips.push(chip(gpu.name, "is-accent"));
  chips.push(chip(thr.active ? ("降频 · " + thr.reason) : "频率正常",
    thr.active ? "is-danger" : "is-ok"));
  if (st.nvErrNoMemory) chips.push(chip("NV_ERR_NO_MEMORY " + st.nvErrNoMemory, "is-warn"));
  if (st.nvErrDelta) chips.push(chip("本轮 NV_ERR +" + st.nvErrDelta, "is-danger"));
  const hwst = st.hardware || {};
  if (hwst.xidDelta) chips.push(chip("GPU Xid +" + hwst.xidDelta, "is-danger"));

  const p = buildPanel("🎮", "GPU", gpu.name || "", chips);
  // 紧凑布局：利用率/显存并排一行，KV 明细两列网格，不再纵向堆大块
  p.body.appendChild(statGrid([
    ["利用率", (gpu.usage != null ? gpu.usage : 0) + "%", gpu.usage],
    ["显存", fmtMB(gpu.vramUsed) + " / " + fmtMB(gpu.vramTotal), vram],
  ], "cols-2"));
  const kv = el("div", "kv-list is-2col");
  kv.appendChild(kvRow("温度", gpu.temperature != null ? gpu.temperature + " °C" : "-"));
  kv.appendChild(kvRow("功耗", (gpu.power != null ? gpu.power + " W" : "-")
    + " / 整机 " + (gpu.systemPower != null ? gpu.systemPower + " W" : "-")));
  kv.appendChild(kvRow("SM 频率", thr.smClockPct != null ? thr.smClockPct + "% 上限" : "-"));
  kv.appendChild(kvRow("计算进程", (gpu.processCount != null ? gpu.processCount : 0) + " 个"));
  if (thr.detail) kv.appendChild(kvRow("降频详情", thr.detail));
  p.body.appendChild(kv);

  // 显存占用 Top 进程（sparkDash 的 compute-apps 口径，默认显示前 3，其余折叠）
  const procs = raw.processes || [];
  if (procs.length) {
    const rows = procs.map((x) => kvRow("#" + x.pid + " " + (x.name || "unknown"),
      fmtMB(x.vramMB)));
    p.body.appendChild(collapsibleList(rows, "显存占用 Top " + procs.length, 3,
      false, "procs:" + d.id));
  }
  if (chartEnabled("gpu")) p.body.appendChild(sparkSlot(d.id, "gpu_util"));
  if (chartEnabled("gpupower")) p.body.appendChild(sparkSlot(d.id, "gpu_power"));
  return p.sec;
}

function cpuPanel(d) {
  const st = d.status || {};
  const cpu = st.cpu || {};
  const p = buildPanel("🧮", "CPU", (st.cores ? st.cores + " 核" : ""),
    [cpu.tdp ? chip("TDP " + cpu.tdp + " W") : chip("TDP 未知")]);
  p.body.appendChild(statGrid([
    ["使用率", (cpu.usage != null ? cpu.usage : 0) + "%", cpu.usage],
    ["温度", cpu.temperature != null ? cpu.temperature + " °C" : "-"],
    ["功耗估算", cpu.draw != null ? cpu.draw + " W" : "-"],
  ], "cols-3"));
  const kv = el("div", "kv-list is-2col");
  kv.appendChild(kvRow("负载", st.load || "-"));
  kv.appendChild(kvRow("开机时长", st.uptime || "-"));
  p.body.appendChild(kv);
  if (chartEnabled("cpu")) p.body.appendChild(sparkSlot(d.id, "cpu_pct"));
  if (chartEnabled("temp")) p.body.appendChild(sparkSlot(d.id, "cpu_temp"));
  return p.sec;
}

function ramPanel(d) {
  const st = d.status || {};
  const ram = st.ram || {};
  const p = buildPanel("🧠", "RAM", ram.total ? fmtMB(ram.total) + " 总量" : "");
  // 原实现把「已用/总量/占用率」在 statBlock 与 kv-list 里重复渲染了两遍，这里合并为一行
  p.body.appendChild(statGrid([
    ["已用", fmtMB(ram.used) + " / " + fmtMB(ram.total)],
    ["占用率", (ram.percentage != null ? ram.percentage : 0) + "%", ram.percentage],
  ], "cols-2"));
  if (chartEnabled("mem")) p.body.appendChild(sparkSlot(d.id, "mem_pct"));
  return p.sec;
}

function unifiedPanel(d) {
  const st = d.status || {};
  const u = st.unifiedMemory || {};
  const total = u.total || 0;
  const gpuPct = total ? (u.gpuUsed / total * 100) : 0;
  const cpuPct = total ? (u.cpuUsed / total * 100) : 0;
  const p = buildPanel("🔗", "统一内存（UMA）", total ? fmtMB(total) + " 共享池" : "",
    [chip("OOM 风险 " + ({ low: "低", medium: "中", high: "高" }[u.oomRisk] || u.oomRisk || "-"),
      u.oomRisk === "high" ? "is-danger" : u.oomRisk === "medium" ? "is-warn" : "is-ok")]
      .concat(u.oomKillDelta ? [chip("本轮 OOM 杀进程 +" + u.oomKillDelta, "is-danger")] : []));
  const m = el("div", "metric");
  m.appendChild(el("label", null, "已用 " + fmtMB(u.used) + " / " + fmtMB(total)));
  m.appendChild(el("span", null, (u.percentage != null ? u.percentage : 0) + "%"));
  m.appendChild(stackedBar(gpuPct, cpuPct));
  p.body.appendChild(m);
  const kv = el("div", "kv-list is-2col");
  kv.appendChild(kvRow("GPU 侧占用", fmtMB(u.gpuUsed) + "（" + gpuPct.toFixed(1) + "%）"));
  kv.appendChild(kvRow("CPU 侧占用", fmtMB(u.cpuUsed) + "（" + cpuPct.toFixed(1) + "%）"));
  kv.appendChild(kvRow("可用", fmtMB(u.available)));
  p.body.appendChild(kv);
  if (chartEnabled("mem")) p.body.appendChild(sparkSlot(d.id, "umem_pct"));
  return p.sec;
}

function storagePanel(d) {
  const data = d.data || {};
  const st = d.status || {};
  const list = data.storage || st.storage || [];
  const p = buildPanel("💾", "Storage", list.length ? list.length + " 个挂载点" : "");
  if (!list.length) {
    p.body.appendChild(el("div", "panel-sub", "未采集到挂载点"));
    return p.sec;
  }
  list.forEach((s) => {
    const m = el("div", "metric");
    m.appendChild(el("label", null, s.label + "  " + fmtMB(s.used) + " / " + fmtMB(s.total)));
    m.appendChild(el("span", null, (s.percentage != null ? s.percentage : 0) + "%"));
    m.appendChild(bar(s.percentage));
    p.body.appendChild(m);
  });
  const io = el("div", "kv-list");
  const rSum = list.reduce((a, s) => a + (Number(s.readSpeed) || 0), 0);
  const wSum = list.reduce((a, s) => a + (Number(s.writeSpeed) || 0), 0);
  io.appendChild(kvRow("读速率（合计）", fmtRate(rSum)));
  io.appendChild(kvRow("写速率（合计）", fmtRate(wSum)));
  p.body.appendChild(io);
  if (chartEnabled("disk")) p.body.appendChild(sparkSlot(d.id, diskMetric(list)));
  return p.sec;
}

function networkPanel(d) {
  const data = d.data || {};
  const st = d.status || {};
  const net = data.network || {};
  const sum = st.network || {};
  const ifaces = net.interfaces || [];
  const p = buildPanel("🌐", "Network",
    net.primaryInterface || "",
    [net.linkSpeedMbps ? chip(net.linkSpeedMbps + " Mbps") : chip("链路速率未知")]);
  const kv = el("div", "kv-list is-2col");
  kv.appendChild(kvRow("主接口", net.primaryInterface || "-"));
  kv.appendChild(kvRow("合计下行", fmtRate(sum.rxSpeed)));
  kv.appendChild(kvRow("合计上行", fmtRate(sum.txSpeed)));
  p.body.appendChild(kv);
  if (ifaces.length) {
    // 网卡列表默认只显示前 4 张（多数是 0 流量的虚拟口），其余折叠——
    // 这是 Network 卡片拔高的主因（实测 480px）。
    // 用单列（no2col）：网卡名 + 速率在窄列里两列排布会被截成 "e…"，不可读。
    const rows = ifaces.map((i) => kvRow(i.name + (i.ip ? " · " + i.ip : ""),
      "↓ " + fmtRate(i.rxSpeed) + "  ↑ " + fmtRate(i.txSpeed)));
    p.body.appendChild(collapsibleList(rows, "接口明细", 4, true, "ifaces:" + d.id));
  } else {
    p.body.appendChild(el("div", "panel-sub", "无物理接口数据"));
  }
  if (chartEnabled("net")) {
    p.body.appendChild(sparkSlot(d.id, "net_rx_" + (net.primaryInterface || ifaces[0]?.name || "")));
    p.body.appendChild(sparkSlot(d.id, "net_tx_" + (net.primaryInterface || ifaces[0]?.name || "")));
  }
  return p.sec;
}

/* 磁盘 sparkline 指标名：取第一个挂载点（'/' → disk_pct_root） */
function diskMetric(list) {
  const label = (list && list[0] && list[0].label) || "/";
  return "disk_pct_" + (String(label).replace(/^\//, "").replace(/\//g, "_") || "root");
}

/* ---------- 渲染入口 ---------- */
function renderOverview(devices) {
  const grid = $("overview-grid");
  grid.textContent = "";
  deviceOrder.forEach((id) => grid.appendChild(overviewCard(devices[id])));
  const online = deviceOrder.filter((id) => devices[id] && devices[id].online).length;
  const bad = deviceOrder.filter((id) => {
    const h = (devices[id] && devices[id].status || {}).health;
    return h === "warn" || h === "critical";
  }).length;
  $("overview-summary").textContent =
    deviceOrder.length + " 台 · 在线 " + online + (bad ? " · 告警 " + bad : "");
}

/* 设备切换 pill-nav */
function renderDeviceNav(devices) {
  const nav = $("nav-device");
  nav.textContent = "";
  deviceOrder.forEach((id) => {
    const b = el("button", "pill" + (id === selectedId ? " is-active" : ""),
      devices[id].name || id);
    b.addEventListener("click", () => { selectedId = id; renderAll(); });
    nav.appendChild(b);
  });
}

function renderDetail(devices) {
  const grid = $("detail-grid");
  grid.textContent = "";
  const chips = $("detail-chips");
  chips.textContent = "";
  const d = devices[selectedId];
  if (!d) {
    $("detail-title").textContent = "选择设备后显示";
    return;
  }
  $("detail-title").textContent = (d.name || d.id) + (d.role === "head" ? "（head/API）" : "（worker）");
  if (!d.online) {
    const st0 = d.status || {};
    chips.textContent = isTransientTimeout(st0)
      ? offlineText(st0, d.error)
      : "⚠ 设备离线：" + (d.error || "SSH 不可达");
    grid.appendChild(el("div", "panel-sub",
      isTransientTimeout(st0) ? "本轮未拿到数据，下一轮自动重试" : "离线设备无详情数据"));
    return;
  }
  const st = d.status || {};
  chips.appendChild(chip(healthText(st.health), healthVariant(st.health)));
  if (st.hostname) chips.appendChild(chip(st.hostname));
  if (st.uptime) chips.appendChild(chip(st.uptime));
  const svc = st.services || {};
  if (svc.vllm_active === "active") chips.appendChild(chip(ENGINE.label + " active", "is-ok"));
  else if (svc.vllm_active) chips.appendChild(chip(ENGINE.label + " " + svc.vllm_active, "is-warn"));
  else if (svc.managed_by === "head") chips.appendChild(chip(ENGINE.label + " 由 head 托管"));

  grid.appendChild(gpuPanel(d));
  grid.appendChild(cpuPanel(d));
  grid.appendChild(ramPanel(d));
  grid.appendChild(unifiedPanel(d));
  grid.appendChild(storagePanel(d));
  grid.appendChild(networkPanel(d));
}

/* 统一重绘（概览 + 详情 + 切换导航 + 控制面板） */
function renderAll() {
  const devices = devById;
  if (selectedId && !devices[selectedId]) selectedId = null;
  if (!selectedId && deviceOrder.length) selectedId = deviceOrder[0];
  renderOverview(devices);
  renderDeviceNav(devices);
  renderDetail(devices);
  renderPowerControl(devices);
  refreshSparks();
}

/* ---------- sparkline 数据刷新 ---------- */
/* 一次轮询里所有 sparkline 合并成**一个**请求（/api/history/batch）。
 *
 * 原实现是每个 sparkline 各发一次 /api/history/<dev>/<metric>：详情区展开时
 * 有 ~20 个 sparkline，等于每 5s 打 20 个 HTTP + 20 次 SQLite 查询。合并后
 * 只打 1 个请求（后端一次 SQL 取全部序列），请求数与查询数都降一个数量级。
 *
 * 失败时退化为逐个请求，保证后端未升级的老部署仍能出图。 */
async function refreshSparks() {
  const nodes = Array.from(document.querySelectorAll("[data-spark]"));
  if (!nodes.length) return;
  const items = [];
  const seen = {};
  nodes.forEach((n) => {
    const dev = n.dataset.dev, metric = n.dataset.metric;
    if (!dev || !metric) return;
    const key = dev + "\u0000" + metric;
    if (!seen[key]) {
      seen[key] = true;
      items.push({ device_id: dev, metric: metric });
    }
  });
  if (!items.length) return;

  let series = null;
  try {
    // GET + 逗号分隔参数：避免 POST 带来的 CSRF/JSON 头要求，且天然可缓存
    const devs = [], mets = [];
    items.forEach((it) => {
      devs.push(encodeURIComponent(it.device_id));
      mets.push(encodeURIComponent(it.metric));
    });
    const r = await fetchJson("/api/history/batch?window=" + SPARK_WINDOW
      + "&device_id=" + devs.join(",") + "&metric=" + mets.join(","));
    if (r && r.series) series = r.series;
  } catch (e) {
    series = null;
  }
  if (series) {
    nodes.forEach((n) => {
      const dev = n.dataset.dev, metric = n.dataset.metric;
      // 后端按 "<dev>/<metric>" 作为键返回（与 /api/history 的路由形态一致）
      const pts = series[dev + "/" + metric] || [];
      n.innerHTML = sparklineSVG(pts);
    });
    return;
  }

  // 兜底：批量接口不可用时逐个取（老后端）
  await Promise.all(nodes.map(async (n) => {
    const dev = n.dataset.dev, metric = n.dataset.metric;
    if (!dev || !metric) return;
    try {
      const r = await fetchJson("/api/history/" + encodeURIComponent(dev)
        + "/" + encodeURIComponent(metric) + "?window=" + SPARK_WINDOW);
      n.innerHTML = sparklineSVG(r.points);
    } catch (e) { /* 单个失败不影响其他 */ }
  }));
}

/* ---------- 引擎适配：vLLM / SGLang ----------
 * 实际跑的引擎由后端探测（/metrics 前缀 → /get_server_info → 启动链镜像名），
 * 前端不再硬编码 "vLLM"：卡片标题、控制面板标题、按钮与确认文案、指标口径说明
 * 全部按 ENGINE 动态渲染。引擎未知时退化成中性的「推理服务」。 */
const ENGINE_FALLBACK = {
  id: "unknown", label: "推理服务", title: "推理服务", control_title: "推理服务控制",
};
let ENGINE = Object.assign({}, ENGINE_FALLBACK);
/* 当前正在运行的 LLM 服务名（systemd unit 去掉 .service，如 spark-engine /
   dsv41）。由后端 /api/vllm/services 的 active_service 发现并经 /api/overview
   的 vllm.service_name 透出；卡片标题显示它，而不是写死「SGLang 服务」或只
   按引擎类型命名——同一引擎也可能对应不同服务。 */
let ACTIVE_SERVICE_NAME = "";

function applyServiceName(name, unit) {
  ACTIVE_SERVICE_NAME = String(name || "").trim();
  const titleEl = $("svc-engine-title");
  const ctrlEl = $("svc-control-title");
  const suffix = ACTIVE_SERVICE_NAME
    ? (ACTIVE_SERVICE_NAME.endsWith("服务") ? ACTIVE_SERVICE_NAME : ACTIVE_SERVICE_NAME + " 服务")
    : "";
  if (titleEl) {
    titleEl.textContent = suffix || ENGINE.title;
    titleEl.title = ACTIVE_SERVICE_NAME
      ? "正在运行的服务：" + (unit ? unit : ACTIVE_SERVICE_NAME) : "";
  }
  if (ctrlEl) ctrlEl.textContent = suffix ? suffix + "控制" : ENGINE.control_title;
}

/* 指标名与口径说明随引擎切换：SGLang 的指标前缀是 sglang:，且 KV 占用、
 * 缓存命中率的表达方式与 vLLM 不同，不能把 vLLM 的指标名显示给 SGLang。 */
function applyEngineMetricLabels() {
  const isSg = ENGINE.id === "sglang";
  document.querySelectorAll("#vllm-card .metric[data-vmetric]").forEach((box) => {
    const labelEl = box.querySelector("label");
    const valEl = box.querySelector("span[data-tip]");
    // 首次运行缓存引擎无关的原文，便于引擎变化时来回还原
    if (!box.dataset.labelBase && labelEl) box.dataset.labelBase = labelEl.textContent;
    if (!box.dataset.tipBase && valEl) box.dataset.tipBase = valEl.getAttribute("data-tip") || "";
    if (labelEl) {
      labelEl.textContent = (isSg && box.dataset.labelSglang)
        ? box.dataset.labelSglang : (box.dataset.labelBase || "");
    }
    if (valEl) {
      valEl.setAttribute("data-tip", (isSg && box.dataset.tipSglang)
        ? box.dataset.tipSglang : (box.dataset.tipBase || ""));
    }
  });
}

function applyEngineButtons() {
  const L = ENGINE.label;
  const titles = {
    start: "启动当前/默认 " + L + " 服务（冷启动约 6-13 分钟）",
    restart: "重启当前 " + L + " 服务",
    stop: "停止当前运行的 " + L + " 服务",
  };
  document.querySelectorAll("[data-vllm]").forEach((b) => {
    if (titles[b.dataset.vllm]) b.title = titles[b.dataset.vllm];
  });
}

function applyEngine(spec) {
  if (!spec || !spec.id) return;
  ENGINE = Object.assign({}, ENGINE_FALLBACK, spec);
  const set = (id, txt) => { const n = $(id); if (n) n.textContent = txt; };
  // 标题优先显示「正在运行的服务名」；没有发现到运行服务时才退回引擎通用名
  applyServiceName(ACTIVE_SERVICE_NAME);
  const tag = $("svc-engine-tag");
  if (tag) {
    tag.textContent = ENGINE.id === "unknown" ? "引擎未知" : ENGINE.label;
    tag.className = "chip" + (ENGINE.id === "unknown" ? "" : " is-ok");
    tag.title = "实际探测到的推理引擎：" + ENGINE.label
      + (ENGINE.evidence ? "（依据：" + ENGINE.evidence + "）" : "");
  }
  document.querySelectorAll(".svc-name").forEach((n) => { n.textContent = ENGINE.label; });
  applyEngineMetricLabels();
  applyEngineButtons();
}

/* 服务控制可用性：unit 未获 sudo 免密、且没有自带控制脚本时禁用按钮并给出提示，
   避免用户点了才发现失败（后台会返回同样的错误，这里做前置拦截）。 */
function renderServiceControlMode(data) {
  const node = $("svc-control-mode");
  if (!node) return;
  const units = (data && data.units) || [];
  const btns = document.querySelectorAll("[data-vllm]");
  if (!units.length) {
    // 重新启用按钮：目录可能只是本轮探测失败（SSH 抖动），
    // 若此处不重置，上一轮置灰的按钮会一直保持禁用，看起来像「控制坏了」。
    btns.forEach((b) => { b.disabled = false; });
    node.textContent = "未能发现服务 unit，控制不可用";
    node.className = "pc-note is-danger";
    return;
  }
  const target = units.find((u) => u.active === "active")
    || units.find((u) => u.default) || units[0];
  const ctl = (target && target.control) || {};
  if (ctl.authorized === false) {
    node.textContent = "⚠ " + (ctl.note || "该服务未授权控制");
    node.className = "pc-note is-danger";
    btns.forEach((b) => { b.disabled = true; });
    return;
  }
  // systemd 的 activating（oneshot 启动中）会让「启动」看起来点了没反应：
  // 明确提示仍在启动中，并把 start 按钮置为禁用，避免重复触发。
  const activating = (target && target.active === "activating");
  node.className = activating ? "pc-note is-warn" : "pc-note muted";
  node.textContent = (activating
    ? "⏳ " + (target.unit || "-") + " 正在启动中（activating），冷启动可能需要 6-13 分钟，请等待其变为 active；"
    : "")
    + "控制方式：" + (ctl.mode === "script"
      ? "服务自带脚本 " + (target.script || "svc.sh") + "（" + (target.script_dir || "") + "，免 sudo）"
      : "systemd systemctl")
    + " · 目标 " + (target.unit || "-");
  btns.forEach((b) => {
    b.disabled = activating && b.dataset.vllm === "start";
  });
}

/* ---------- vLLM 卡片 ---------- */
/* 速率格渲染：真实差分值优先；为 0/缺失时回退「最近一次非零速率」。
   后端 gen_rate 是「本轮窗口内的真实平均」，空闲时确实是 0——但用户的诉求
   是「别一直挂 0，看不出这台机器到底能跑多少」，而 SGLang 的 token 计数器
   按 ~10s 批量 flush，5s 采样窗口经常整段落空，连活跃解码也会显示 0。
   所以 0 值回退到历史值，但必须**看得出是历史值**：
   - 前缀 ≈、class is-hold 变暗、tooltip 写明「N 前」；
   - 只在 rate 为 0/无样本时回退，非 0 的真值永远优先，绝不覆盖实测。 */
function fmtAge(sec) {
  const s = Math.max(0, Math.round(Number(sec) || 0));
  if (s < 60) return s + " 秒前";
  if (s < 3600) return Math.round(s / 60) + " 分钟前";
  return Math.round(s / 3600) + " 小时前";
}

function renderRate(id, rate, hold) {
  const el = $(id);
  if (!el) return;
  const base = el.dataset.tipBase || el.getAttribute("data-tip") || "";
  el.classList.remove("is-hold");
  if (rate != null && !isNaN(rate) && rate > 0) {
    el.textContent = fmtCount(rate) + " tok/s";
    el.setAttribute("data-tip", base);
    return;
  }
  if (hold && hold.value != null && !isNaN(hold.value)) {
    el.textContent = "≈" + fmtCount(hold.value) + " tok/s";
    el.classList.add("is-hold");
    el.setAttribute("data-tip", "当前无解码产出（本轮采样窗口内计数无增量）："
      + "显示最近一次非零速率 " + fmtCount(hold.value) + " tok/s（" + fmtAge(hold.age_s) + "）。"
      + "带 ≈ 的数值是历史值，不是当前实测。口径：" + base);
    return;
  }
  el.textContent = (rate != null && !isNaN(rate)) ? fmtCount(rate) + " tok/s" : "-";
  el.setAttribute("data-tip", base);
}

/* 标题行的「模型 xxx」：数据只来自后端 vllm.model。
   空值不显示「-」而是「未知」——用户看这行是为了确认加载的是哪个模型，
   "-" 与 "未知" 语义不同（前者像没取到，后者是确实没识别出来）。

   点击整格即复制模型 id（填进客户端配置时最常要的就是这串）。 */
let svcModelId = "";

function copyText(text) {
  // navigator.clipboard 只在安全上下文（https / localhost）可用；仪表盘常年
  // 跑在 LAN 的 http:// 上，所以必须有 execCommand 兜底，否则点了没反应。
  if (navigator.clipboard && navigator.clipboard.writeText) {
    return navigator.clipboard.writeText(text)
      .then(() => true).catch(() => legacyCopy(text));
  }
  return Promise.resolve(legacyCopy(text));
}

function legacyCopy(text) {
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return ok;
  } catch (e) {
    return false;
  }
}

function flashCopied(el, text) {
  // 成功给短反馈（改文本 1.2s，之后由下一轮 poll 自然还原）；失败弹窗
  // 把模型名摆出来，让用户自己选中复制——静默失败等于什么也没做。
  copyText(text).then((ok) => {
    if (ok) {
      el.classList.add("is-copied");
      setTimeout(() => el.classList.remove("is-copied"), 1200);
    } else {
      showModal("复制失败", "请手动复制模型 id：\n" + text);
    }
  });
}

function renderSvcModel(v) {
  const el = $("svc-model");
  if (!el) return;
  const model = ((v && v.model) || "").trim();
  svcModelId = model;
  const apiProfile = ((v && v.models) || [])[0] || null;
  const live = !!(v && v.reachable && model);
  let txt;
  if (!model) {
    txt = "模型 未知";
  } else if (live) {
    txt = "模型 " + model + "（点击复制）";
  } else {
    // 不可达时 model 只是配置里的旧记录，不能当成当前加载的
    txt = "模型 " + model + "（未运行）";
  }
  el.textContent = txt;
  el.classList.toggle("is-copyable", !!model);
  const tips = [];
  if (apiProfile && apiProfile.root) tips.push("检查点路径 " + apiProfile.root);
  if (apiProfile && apiProfile.max_model_len) {
    tips.push("上下文 " + fmtCtxLen(apiProfile.max_model_len) + " tokens");
  }
  if (!live) {
    tips.push(model ? "服务未运行，显示的是配置记录的模型"
      : "服务未运行，配置里也没有模型名");
  }
  if (model) tips.push("点击复制模型 id：" + model);
  el.title = (tips.length ? tips.join(" · ") : "当前加载的模型")
    + (ENGINE.id === "unknown" ? "" : "（" + ENGINE.label + "）");
}

function bindSvcModelCopy() {
  const el = $("svc-model");
  if (!el) return;
  el.addEventListener("click", () => {
    if (!svcModelId) return;
    flashCopied(el, svcModelId);
  });
}

function renderVllm(v) {
  // 引擎/服务身份都由后端探测：先刷新称谓，再渲染指标。
  // 标题显示的是「正在运行的 LLM 服务名」（v.service_name），不是引擎品牌名。
  applyEngine(v && v.engine);
  applyServiceName(v && v.service_name, v && v.service_unit);
  const badgeEl = $("vllm-badge");
  badgeEl.className = "chip " + (v.reachable ? "is-ok" : "is-danger");
  badgeEl.textContent = v.reachable ? "● 运行中" : "○ 不可用";

  /* 当前加载的模型：显示在标题行「● 运行中」右侧。
     模型名与引擎名一样由后端 /api/overview 的 vllm.model 给出
     （fetch_status 用 /v1/models 首个 id 覆盖配置旧值），前端不自查。
     不可达时 model 仍是配置里的记录值，必须标「未运行」以免误读成实测。 */
  renderSvcModel(v);

  /* 注：「版本」展示格已按需求从卡片移除，v.version 由后端继续返回，此处不再渲染。 */

  /* 指标不可用要明说原因：SGLang 默认不暴露 /metrics（需 --enable-metrics），
     否则满屏 "-" 用户只会以为面板坏了，实际是服务端没开指标。 */
  const noteEl = $("vllm-metrics-note");
  if (noteEl) {
    if (v.reachable && v.metrics_available === false && v.metrics_note) {
      noteEl.textContent = "⚠ 指标未启用";
      noteEl.title = v.metrics_note;
      noteEl.className = "chip is-danger";
    } else if (v.reachable && v.stale) {
      /* 状态采集超时、沿用上次结果：指标是冻结快照，速率既非实测也非 0。
         必须明说，否则「恒 0 tok/s」会被当成真值、平均缩水会被当成实测
         （历史上这个提示被吞掉过：错误只在 !reachable 时才展示）。 */
      noteEl.textContent = "⚠ 数据已冻结（采集超时）";
      noteEl.title = v.error || "状态采集超时，正在沿用上次结果";
      noteEl.className = "chip is-warn";
    } else {
      noteEl.textContent = "";
      noteEl.className = "chip hidden";
    }
  }

  const m = v.metrics || {};
  $("vllm-running").textContent = m.running != null ? fmtCount(m.running) : "-";
  $("vllm-waiting").textContent = m.waiting != null ? fmtCount(m.waiting) : "-";
  $("vllm-prompt").textContent = fmtCount(m.prompt_tokens_total);
  $("vllm-gentotal").textContent = fmtCount(v.gen_total);
  /* 瞬时速率直接复用后端 tick 内算好的 gen_rate，前端不再二次差分。
     引擎空闲或计数器这轮还没 flush 时会拿到 0：此时回退显示「最近一次非零
     速率」并标注时间（≈ + is-hold 变暗），而不是把 0 tok/s 一直挂在那里。 */
  renderRate("vllm-genrate", v.gen_rate, v.gen_rate_hold);
  $("vllm-genavg").textContent =
    (v.gen_avg_tps != null && !isNaN(v.gen_avg_tps)) ? fmtCount(v.gen_avg_tps) + " tok/s" : "-";
  /* 引擎自报速率（SGLang 的 gen_throughput gauge；vLLM 无此指标显示 -）：
     与差分口径的「生成速率」并列展示，用于交叉验证——两者差异大通常只是
     口径与窗口不同（窗口均值 vs 引擎近窗瞬时），不是采集坏了 */
  $("vllm-genthr").textContent =
    (m.gen_throughput != null && !isNaN(m.gen_throughput)) ? fmtCount(m.gen_throughput) + " tok/s" : "-";
  renderRate("vllm-prefill", v.prefill_rate, v.prefill_rate_hold);
  $("vllm-kvcache").textContent = m.kv_cache_pct != null ? fmtCachePct(m.kv_cache_pct) : "-";
  $("vllm-gpucache").textContent = m.gpu_cache_pct != null ? fmtCachePct(m.gpu_cache_pct) : "-";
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
/* 失败任务弹一次模态框，避免「点了没反应」——控制面板最怕静默失败。
   只对本次会话中新出现的失败任务弹窗（seenTaskFail 记录已提示过的 id）。 */
const seenTaskFail = new Set();
let tasksPrimed = false;

function maybeAnnounceFailures(tasks) {
  const failed = (tasks || []).filter((t) => t.status === "failed");
  if (!tasksPrimed) {
    // 首轮只登记，不补弹历史失败（否则一进页面就弹一堆旧告警）
    failed.forEach((t) => seenTaskFail.add(t.id));
    tasksPrimed = true;
    return;
  }
  failed.forEach((t) => {
    if (seenTaskFail.has(t.id)) return;
    seenTaskFail.add(t.id);
    showModal("操作失败", t.label + "\n\n" + t.message
      + "\n\n可在「最近任务」中查看，或检查设备的 sudo 免密授权与 SSH 连通性。");
  });
}

function renderTasks(tasks) {
  const ul = $("task-list");
  ul.textContent = "";
  maybeAnnounceFailures(tasks);
  if (!tasks || tasks.length === 0) {
    ul.appendChild(el("li", "muted", "暂无任务"));
    return;
  }
  tasks.slice(0, 12).forEach((t) => {
    const li = el("li", t.status === "failed" ? "is-failed" : "");
    li.textContent = "[" + new Date(t.started * 1000).toLocaleTimeString() + "] "
      + t.label + " — " + t.message;
    li.appendChild(el("span", "t-status t-" + t.status,
      t.status === "running" ? "进行中" : t.status === "done" ? "完成" : "失败"));
    ul.appendChild(li);
  });
}

/* ---------- 设备状态报警横幅 ----------
 * 告警判定与阈值全部在后端（dgx_monitor/alerts.py），这里只渲染 active /
 * resolved。dismiss 用 sessionStorage 记住「已忽略」的条目：标识里带
 * firstSeen / resolvedAt，所以同一条告警恢复后再次出现会重新展示，
 * 不会因为一次关闭就永久静音。
 */
const ALERT_DISMISS_KEY = "dgxm.alert.dismiss";
let alertCollapsed = false;
const ALERT_SEV = {
  critical: { label: "严重", icon: "🚨", cls: "is-critical" },
  warn:     { label: "注意", icon: "⚠", cls: "is-warn" },
  info:     { label: "提示", icon: "ℹ", cls: "is-info" },
};
const BASE_TITLE = "DGX Spark 集群监控仪表盘";

function alertIdentity(a) {
  return (a.key || a.title || "") + "|"
    + (a.resolved ? "r" + (a.resolvedAt || 0) : (a.firstSeen || 0));
}
function loadAlertDismissed() {
  try { return JSON.parse(sessionStorage.getItem(ALERT_DISMISS_KEY) || "{}") || {}; }
  catch (e) { return {}; }
}
function saveAlertDismissed(map) {
  try { sessionStorage.setItem(ALERT_DISMISS_KEY, JSON.stringify(map)); }
  catch (e) { /* 隐私模式忽略 */ }
}
function fmtElapsed(sec) {
  sec = Math.max(0, Math.round(Number(sec) || 0));
  if (sec < 60) return sec + " 秒";
  if (sec < 3600) return Math.floor(sec / 60) + " 分 " + (sec % 60) + " 秒";
  return Math.floor(sec / 3600) + " 小时 " + Math.floor((sec % 3600) / 60) + " 分";
}
function fmtClock(ts) {
  if (!ts) return "-";
  return new Date(ts * 1000).toLocaleTimeString();
}
function alertRow(a, now, payload) {
  const sev = ALERT_SEV[a.severity] || ALERT_SEV.warn;
  const li = el("li", "alert-row " + (a.resolved ? "is-resolved" : sev.cls));
  li.dataset.device = a.deviceId || "";
  li.appendChild(el("span", "alert-sev", a.resolved ? "已恢复" : sev.label));

  const main = el("span", "alert-main");
  main.appendChild(el("span", "alert-title",
    (a.resolved ? "✅ " : "") + (a.title || "告警")));
  const detail = [a.device || a.deviceId, a.detail].filter(Boolean).join(" · ");
  main.appendChild(el("span", "alert-detail", detail || " "));
  li.appendChild(main);

  li.appendChild(el("span", "alert-meta", a.resolved
    ? "已恢复于 " + fmtClock(a.resolvedAt)
    : "已持续 " + fmtElapsed(now - (a.firstSeen || now))));

  const x = el("button", "alert-dismiss", "×");
  x.title = "本次会话内不再提示该告警";
  x.addEventListener("click", (e) => {
    e.stopPropagation();
    const map = loadAlertDismissed();
    map[alertIdentity(a)] = 1;
    saveAlertDismissed(map);
    renderAlerts(payload);
  });
  li.appendChild(x);

  if (a.deviceId) {
    li.title = "点击查看 " + (a.device || a.deviceId) + " 的设备详情";
    li.addEventListener("click", () => {
      selectedId = a.deviceId;
      renderAll();
      // 详情区才是告警对应的指标位置（GPU 温度 / 统一内存 / 网卡）；
      // overview-panel 只更新卡片选中态，滚过去仍要再往下找。
      const panel = $("detail-panel");
      if (panel) panel.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  }
  return li;
}

function renderAlerts(payload) {
  const box = $("alert-banner");
  if (!box) return;
  const now = Date.now() / 1000;
  const active = ((payload && payload.active) || []).slice().sort((a, b) => {
    const rank = (x) => x.severity === "critical" ? 0 : x.severity === "warn" ? 1 : 2;
    return rank(a) - rank(b) || (a.firstSeen || 0) - (b.firstSeen || 0);
  });
  const resolved = ((payload && payload.resolved) || []).slice()
    .sort((a, b) => (b.resolvedAt || 0) - (a.resolvedAt || 0));

  const dismissed = loadAlertDismissed();
  const visibleActive = active.filter((a) => !dismissed[alertIdentity(a)]);
  const visibleResolved = resolved.filter((a) => !dismissed[alertIdentity(a)]);

  // 只保留当前仍存在的 dismiss 记录，避免 sessionStorage 随告警历史无限增长
  const keep = {};
  active.concat(resolved).forEach((a) => {
    const id = alertIdentity(a);
    if (dismissed[id]) keep[id] = 1;
  });
  if (JSON.stringify(keep) !== JSON.stringify(dismissed)) saveAlertDismissed(keep);

  const nCrit = visibleActive.filter((a) => a.severity === "critical").length;
  const nWarn = visibleActive.filter((a) => a.severity === "warn").length;
  const total = visibleActive.length;

  // 标签页标题也带上告警数：后台标签页看不到横幅，标题是唯一的提示。
  document.title = (nCrit ? "🚨 " : total ? "⚠ " : "")
    + (total ? total + " 条告警 · " : "") + BASE_TITLE;

  if (!total && !visibleResolved.length) {
    box.classList.add("hidden");
    box.textContent = "";
    return;
  }

  const level = nCrit ? "critical" : total ? (nWarn ? "warn" : "info") : "ok";
  box.className = "alert-banner is-" + level;
  box.textContent = "";

  const head = el("div", "alert-head");
  head.appendChild(el("span", "alert-icon",
    nCrit ? "🚨" : total ? "⚠" : "✅"));
  const parts = [];
  if (nCrit) parts.push(nCrit + " 条严重告警");
  if (nWarn) parts.push(nWarn + " 条注意");
  const other = total - nCrit - nWarn;
  if (other > 0) parts.push(other + " 条提示");
  if (!total) parts.push("最近告警均已恢复");
  if (visibleResolved.length) parts.push(visibleResolved.length + " 条已恢复");
  const summary = el("span", "alert-summary", parts.join(" · "));
  summary.title = "告警由后端按采集指标判定；点击条目可跳转到对应设备";
  head.appendChild(summary);

  if (total + visibleResolved.length > 1) {
    const toggle = el("button", "alert-toggle btn link-like",
      alertCollapsed ? "展开" : "收起");
    toggle.addEventListener("click", () => {
      alertCollapsed = !alertCollapsed;
      renderAlerts(payload);
    });
    head.appendChild(toggle);
  }
  box.appendChild(head);

  const list = el("ul", "alert-list" + (alertCollapsed ? " is-collapsed" : ""));
  visibleActive.forEach((a) => list.appendChild(alertRow(a, now, payload)));
  visibleResolved.forEach((a) => list.appendChild(alertRow(a, now, payload)));
  box.appendChild(list);
  box.classList.remove("hidden");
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

async function poll() {
  // 标签页不可见时跳过整轮刷新：浏览器对隐藏标签的定时器本就会降频，但仍会
  // 持续打后端（历史页多开时尤其明显）。回到前台靠 visibilitychange 立即补一次。
  if (document.hidden) return;
  try {
    const r = await apiFetch("/api/overview");
    if (!r.ok) throw new Error("HTTP " + r.status);
    const data = await r.json();
    $("refresh-time").textContent = "更新于 " + new Date().toLocaleTimeString();
    deviceOrder = Object.keys(data.devices);
    devById = data.devices;
    renderAll();
    renderVllm(data.vllm);
    renderTasks(data.tasks);
    renderAlerts(data.alerts);
    refreshFanState();
    // 模型/服务目录低频刷新（每 12 轮 ≈ 60s，7-8 条轻量只读 SSH）
    window.__svcPollN = (window.__svcPollN || 0) + 1;
    if (window.__svcPollN % 12 === 0) refreshVllmServices();
  } catch (e) {
    $("refresh-time").textContent = "⚠ 连接后端失败: " + e.message;
  }
}

/* ---------- 控制面板：设备开关机 ---------- */
function renderPowerControl(devices) {
  const box = $("pc-devices");
  box.textContent = "";
  deviceOrder.forEach((id) => {
    const d = devices[id];
    // power_auth: true / false / null（后台探测尚未回结果）。只有明确的 false
    // 才算「未授权」——探测已改成异步，初值是 null，别再把它当成未授权。
    const auth = d.power_auth;
    const row = el("div", "pc-device" + (auth === false ? " is-noauth" : ""));
    const name = el("span", "pc-device-name", d.name + (d.role === "head" ? " (head/API)" : " (worker)"));
    name.appendChild(badge(d.online ? "在线" : "离线", d.online ? "ok" : "off"));
    // 未授权必须看得见：否则用户会以为按钮能用，点了才发现不行
    if (auth === false) {
      const b = badge("电源未授权", "warn");
      b.title = "该设备未配置电源免密 sudo，重启/关机不可用";
      name.appendChild(b);
    }
    row.appendChild(name);

    const btns = el("div", "actions pc-btns");
    // 未授权时不禁用按钮，而是允许点击后给出明确原因与修复命令。
    // 之前直接 disabled 会让人以为「按钮坏了」，且看不到为什么。
    const authTip = "点击查看原因：该设备未配置电源免密 sudo";

    const mkPowerBtn = (cls, text, action, confirmTitle, confirmText, okMsg) => {
      const b = el("button", "btn " + cls, text);
      b.title = auth === false ? authTip : ("执行 " + confirmTitle + "：" + d.name);
      b.addEventListener("click", () => {
        if (auth === false) {
          showModal("无法执行：" + d.name + " 未授权",
            "设备 " + d.name + " 尚未配置电源免密 sudo，因此无法远程" + action + "。\n\n"
            + "在本机执行下面这条命令，把 setup-dgx-power.sh 通过 SSH 管道送过去安装"
            + "（脚本在本仓库 scripts/ 目录，设备上不需要预先存在该文件）：\n\n"
            + "  ssh " + d.name + " 'bash -s' < scripts/setup-dgx-power.sh\n\n"
            + "它会写入 /etc/sudoers.d/dgx-power（NOPASSWD 的 systemctl reboot/poweroff）"
            + "并用 visudo 校验。\n\n"
            + "若该设备已有 `(ALL) NOPASSWD: ALL` 之类的全量免密，面板应识别为已授权；"
            + "若仍显示未授权，请检查 SSH 是否可达。\n\n"
            + "完成后约 30 秒内面板会自动刷新授权状态。");
          return;
        }
        askConfirm(confirmTitle, confirmText, () => postAction(
          "/api/device/" + d.id + "/" + action, okMsg));
      });
      return b;
    };

    btns.appendChild(mkPowerBtn("warn", "重启", "reboot", "重启设备",
      "将重启 " + d.name + "，" + ENGINE.label + " 服务会先被停止。确认执行？",
      "重启任务已提交（" + d.name + "）"));
    btns.appendChild(mkPowerBtn("danger", "关机", "shutdown", "关机设备",
      "将单独关闭 " + d.name + "，" + ENGINE.label + " 服务会先被停止。该操作需人工开机恢复。确认执行？",
      "关机任务已提交（" + d.name + "）"));

    row.appendChild(btns);
    box.appendChild(row);
  });
}

/* ---------- 控制请求 ---------- */
async function postAction(url, okMsg) {
  // 控制类请求必须以 JSON 提交（后端拒绝 form 编码，阻断 CSRF）
  const r = await apiFetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  });
  const data = await r.json().catch(() => ({}));
  if (r.ok) {
    showModal("操作已提交", okMsg + (data.task_id
      ? "\n任务 ID: " + data.task_id + "\n可在「最近任务」中查看进度与最终结果（失败会标红）。" : ""));
  } else {
    showModal("操作失败", data.error
      || ("HTTP " + r.status + " — 后端处理请求失败，请确认服务已加载最新代码（必要时重启监测服务后重试）。"));
  }
  setTimeout(poll, 500);
}

/* ---------- 控制面板：FanBoard 风扇 ---------- */
// 用户正在编辑风速（拖过滑块）→ 轮询回来的旧值不得覆盖输入框。
// 这是「调好几次才设置成功、第一次应用总是跳回 60%」的根因之一：
// 板子状态有 15s 缓存，应用后立刻回读拿到的还是旧 duty，前端照写回就冲掉了输入。
let fanDirty = false;
// 最后一次下发的期望状态 {mode, speed, at}：板子还没跟上时以它为准（乐观显示）
let fanExpected = null;
// 「期望状态」的有效期：板子两段式（PUT thermal → POST apply）生效通常 <15s，
// 超过这个时间还没对齐，就认为下发没成功，交回板子真实值显示。
const FAN_EXPECT_TTL_MS = 30000;

function setFanManualVisible(show) {
  $("fan-manual").style.display = show ? "block" : "none";
}

function setFanModeActive(mode) {
  // 选中态必须由实际模式驱动：两个按钮互斥高亮，未知模式都不高亮
  $("fan-mode-auto").classList.toggle("is-active", mode === "auto");
  $("fan-mode-manual").classList.toggle("is-active", mode === "manual");
}

async function refreshFanState() {
  const r = await apiFetch("/api/fanboard/fan").catch(() => null);
  if (!r || !r.ok) return;
  const st = await r.json().catch(() => null);
  if (!st) return;
  const stateEl = $("fanboard-state");
  const noteEl = $("fanboard-note");
  if (!st.commandable) {
    // 未配置 FanBoard（fanboard.enabled=false 或无 base_url）：说清真正要配的是什么。
    // 别再提「USB 写手代理 / fanboard.usb_host」——方案早已改为直连板子 HTTP API
    // （见 fanboard.py 顶部说明），那个配置项和代理脚本都不存在，照着提示配只会白折腾。
    stateEl.textContent = "（FanBoard 未启用）";
    noteEl.textContent = "需在 config.json 的 fanboard 段配置 base_url（板子 HTTP 地址，"
      + "默认 http://fanboard-cdb4.local）并置 enabled=true。";
    $("fan-mode-auto").disabled = true;
    $("fan-mode-manual").disabled = true;
    $("fan-apply").disabled = true;
    setFanModeActive(null);
    setFanManualVisible(false);
    return;
  }
  $("fan-mode-auto").disabled = false;
  $("fan-mode-manual").disabled = false;
  $("fan-apply").disabled = false;

  // 刚下发、板子尚未跟上时以期望值为准，避免「点了应用又被旧值刷回去」
  const expect = fanExpected
    && (Date.now() - fanExpected.at) < FAN_EXPECT_TTL_MS ? fanExpected : null;
  if (!expect) fanExpected = null;
  const reconcile = (reported, expected) => {
    if (reported == null) return expected;
    // 转速按 step(5) 容差比较：板子可能按自己的档位取整
    return Math.abs(Number(reported) - Number(expected)) <= 5 ? expected : reported;
  };
  const mode = expect && reconcile(st.mode === expect.mode ? st.mode : null, expect.mode)
    ? expect.mode : st.mode;
  const speed = expect && mode === "manual"
    ? reconcile(st.mode === "manual" ? st.speed : null, expect.speed)
    : st.speed;
  if (expect && st.mode === expect.mode
      && (expect.mode !== "manual" || Math.abs(Number(st.speed) - Number(expect.speed)) <= 5)) {
    fanExpected = null;  // 板子已对齐，交回真实值
  }

  const modeTxt = mode === "manual"
    ? ("手动 · 风速 " + (speed != null ? speed + "%" : "?"))
    : mode === "auto" ? "自动温控" : "未知";
  stateEl.textContent = "当前: " + modeTxt;
  setFanModeActive(mode === "manual" || mode === "auto" ? mode : null);

  if (mode === "manual" && speed != null && !fanDirty) {
    // 用户没在编辑时才回写滑块：手拖动中直接覆盖会让滑块「跳回去」
    $("fan-speed").value = speed;
    $("fan-speed-val").textContent = speed + "%";
  }
  // 自动温控下不暴露风速滑块（没有意义）；手动模式下始终显示
  setFanManualVisible(mode === "manual");
}

function postFanAction(mode, value) {
  const payload = { mode };
  if (mode === "manual") {
    let v = parseInt(value != null ? value : $("fan-speed").value, 10);
    // 不再静默兜底成 60：读不到值说明确实没拿到用户输入，按当前滑块值重读一次
    if (isNaN(v)) v = parseInt($("fan-speed").value, 10);
    if (isNaN(v)) v = 60;
    payload.value = Math.max(0, Math.min(100, v));
  }
  // 下发即锁定期望值：确认框/滑块显示的都是用户刚选的值，不被 15s 缓存冲回旧值。
  // speed 用滑块值（手动/应用都走这里），保证「切手动」与「应用」口径一致。
  fanExpected = {
    mode: mode,
    speed: mode === "manual" ? payload.value : null,
    at: Date.now(),
  };
  fanDirty = false;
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
      // 下发任务跑完再回读一次，拿到板子真实状态后撤销期望值（见 refreshFanState）
      setTimeout(refreshFanState, 500);
      if (data.task_id) {
        setTimeout(() => {
          if (fanExpected && (Date.now() - fanExpected.at) >= FAN_EXPECT_TTL_MS) {
            fanExpected = null;
          }
          refreshFanState();
        }, 4000);
      }
    } else {
      fanExpected = null;  // 下发失败：不要继续用注定不会实现的期望值
      showModal("操作失败", data.error || ("HTTP " + r.status));
      setTimeout(refreshFanState, 500);
    }
  })();
}

function bindFanControl() {
  const speed = $("fan-speed");
  speed.addEventListener("input", () => {
    $("fan-speed-val").textContent = speed.value + "%";
    fanDirty = true;           // 用户正在调：轮询别覆盖
    fanExpected = null;        // 一旦手调，之前的期望值作废
  });
  // 拖动结束（鼠标/触摸松开）才清 dirty：期间轮询一律不碰滑块
  speed.addEventListener("change", () => { fanDirty = false; });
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

/* ---------- 控制面板：推理服务发现与切换（引擎无关） ---------- */



function renderVllmSwitch(data) {
  const wrap = $("vllm-svc-switch");
  const statusEl = $("vllm-switch-status");
  wrap.textContent = "";
  // 控制面板消费服务目录的「当前运行服务名」。目录级 engine 只在实时探测还
  // 判不出引擎（unknown）时兜底，绝不覆盖 /api/overview 的实时结论：目录里
  // 还有 inactive 的历史服务，曾把运行中的 spark-engine 错标成 SGLang，
  // 导致卡片标题与各项指标口径/tooltip 全按 SGLang 显示。
  if (data && data.engine && data.engine.id && (!ENGINE || ENGINE.id === "unknown")) {
    applyEngine(data.engine);
  }
  applyServiceName(data && data.service_name, data && data.active_unit);
  renderServiceControlMode(data);
  const models = ((data && data.models) || [])
    // 辅助 unit（监控/看护类，如 dsv41-watchdog）不承载模型，不能出现在切换卡上。
    // 后端 discover 已把它们从 models 里剔除并打上 auxiliary 标记；这里再兜一层，
    // 防止旧版本后端/缓存把「模型未识别 · dsv41-watchdog.service」这种卡片画出来。
    .filter((m) => m && !m.auxiliary);
  const active = models.find((m) => m.active === "active") || null;
  if (active) {
    const extra = [active.unit, active.container && ("容器 " + active.container)]
      .filter(Boolean).join(" · ");
    statusEl.textContent = "当前运行：" + (active.model || "(模型未识别)")
      + (extra ? "（" + extra + "）" : "");
  } else {
    statusEl.textContent = (data && data.error && !data.detected)
      ? ("⚠ " + data.error + "（显示配置记录，未实时探测）")
      : "当前无运行中的" + ENGINE.label + "服务";
  }
  if (models.length === 0) {
    wrap.appendChild(el("div", "pc-note muted", (data && data.error) || "未发现可用模型/服务"));
    return;
  }
  models.forEach((m) => {
    const title = m.model || m.label || m.unit || "未命名模型";
    const card = el("div", "pc-svc-card" + (m.active === "active" ? " on" : ""));
    const head = el("div", "pc-svc-head", title);
    if (!m.model) {
      const t = el("span", "badge", "模型未识别");
      t.title = "该服务承载模型未知（未运行或无法从启动链识别），切换后由 /v1/models 自动补全";
      head.appendChild(t);
    }
    if (m.default) head.appendChild(el("span", "badge", "默认"));
    if (m.active === "active") head.appendChild(badge("运行中", "ok"));
    else if (m.active === "activating") head.appendChild(badge("启动中", "warn"));
    card.appendChild(head);
    const metaParts = [];
    if (m.max_model_len) metaParts.push("上下文 " + fmtCtxLen(m.max_model_len) + " tokens");
    if (m.container) metaParts.push("容器 " + m.container);
    if (m.unit && m.unit !== title) metaParts.push(m.unit);
    if (m.carriers > 1) metaParts.push("承载 " + m.carriers + " 个服务");
    card.appendChild(el("div", "pc-svc-meta muted", metaParts.join(" · ") || " "));
    const btn = el("button", "btn" + (m.active === "active" ? "" : " ok"));
    const running = m.active === "active" || m.active === "activating";
    btn.disabled = running;
    btn.textContent = m.active === "active" ? "运行中（当前）"
      : m.active === "activating" ? "启动中…" : "切换到该模型";
    btn.title = running ? "该模型正在运行，无法切换"
      : "先停当前运行的服务并清理容器，再启动承载「" + title + "」的服务（冷启动 6-13 分钟）";
    btn.addEventListener("click", () => {
      const curTxt = active ? (active.model || active.label || active.unit) : "当前运行的服务";
      askConfirm("切换到「" + title + "」",
        "将先停止 " + curTxt + " 并清理残留容器（服务中断），再启动承载该模型的服务 "
        + m.unit + "（若同 id 模型有多个承载服务，自动选 active/default/enabled 优先者）。"
        + "冷启动约 6-13 分钟，期间服务不可用。确认执行？",
        () => postModelSwitch(m));
    });
    card.appendChild(btn);
    wrap.appendChild(card);
  });
}

async function refreshVllmServices() {
  const r = await apiFetch("/api/vllm/services").catch(() => null);
  let data = null;
  if (r && r.ok) data = await r.json().catch(() => null);
  renderVllmSwitch(data || { models: [], error: "读取失败" });
}

function postModelSwitch(m) {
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
        "正在停其它服务并启动「" + label + "」。\n任务 ID: " + (data.task_id || "")
        + "\n可在「最近任务」中查看进度；完成后模型状态会自动刷新。");
      setTimeout(poll, 500);
      setTimeout(refreshVllmServices, 3000);
    } else {
      showModal("切换失败", data.error || ("HTTP " + r.status));
    }
  })();
}

/* 按配置显示/隐藏 vLLM 参数框（dashboard.vllm_metrics） */
function applyVllmVisibility() {
  const cfg = window.__cfg;
  const list = (cfg && cfg.dashboard && Array.isArray(cfg.dashboard.vllm_metrics))
    ? cfg.dashboard.vllm_metrics : null;
  const enabled = list ? new Set(list)
    : new Set((window.VLLM_METRICS || []).map((c) => c.id));
  document.querySelectorAll("#vllm-card .metric[data-vmetric]").forEach((box) => {
    box.style.display = enabled.has(box.dataset.vmetric) ? "" : "none";
  });
}

/* ---------- 事件绑定 ---------- */
function bindActions() {
  document.querySelectorAll("[data-vllm]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const action = btn.dataset.vllm;
      const L = ENGINE.label;
      const map = {
        start: ["启动 " + L, "将启动「当前/默认」的 " + L + " 服务。冷启动约 6-13 分钟（权重加载 + JIT），期间服务不可用。确认执行？"],
        restart: ["重启 " + L, "将重启当前运行的 " + L + " 服务，服务会中断约 6-13 分钟。确认执行？"],
        stop: ["停止 " + L, "将停止当前运行的 " + L + " 服务（先 worker 后 head）。确认执行？"],
      };
      askConfirm(map[action][0], map[action][1],
        () => postAction("/api/vllm/" + action, L + " " + map[action][0] + " 已触发"));
    });
  });

  const orderText = deviceOrder
    .map((id) => (devById[id] && devById[id].name) ? devById[id].name : id).join(" → ");
  $("btn-shutdown-all").addEventListener("click", () =>
    askConfirm("一键关机",
      "将依次执行：① 停止 " + ENGINE.label + " 服务 → ② " + orderText
      + " 依次关机。关机后需人工到现场开机才能恢复。确认执行？",
      () => postAction("/api/device/all/shutdown", "一键关机任务已触发")));
  $("btn-reboot-all").addEventListener("click", () =>
    askConfirm("一键重启",
      "将依次执行：① 停止 " + ENGINE.label + " 服务 → ② " + orderText
      + " 依次重启。重启后 systemd 自启会自动恢复 " + ENGINE.label + "（约 8-10 分钟）。确认执行？",
      () => postAction("/api/device/all/reboot", "一键重启任务已触发")));
  $("btn-reset-stats").addEventListener("click", () =>
    askConfirm("重置统计数据",
      "将清空自最近的 token 统计，平均生成速率与累计生成量将从 0 重新开始统计。确认执行？",
      () => postAction("/api/stats/reset", "统计数据已重置")));
  $("btn-logs").addEventListener("click", async () => {
    showModal("正在获取 " + ENGINE.label + " 日志…", "请稍候");
    const r = await apiFetch("/api/vllm/logs?lines=150");
    const data = await r.json().catch(() => ({}));
    if (r.ok) showModal(ENGINE.label + " 日志（head 机容器，最后 150 行）", data.logs || "(无日志)");
    else showModal("获取日志失败", data.error || "HTTP " + r.status);
  });
  $("modal-close").addEventListener("click", () => $("modal").classList.add("hidden"));
  $("confirm-no").addEventListener("click", () => {
    $("confirm").classList.add("hidden"); confirmCb = null;
  });
  $("confirm-yes").addEventListener("click", () => {
    const cb = confirmCb; confirmCb = null;
    $("confirm").classList.add("hidden");
    if (cb) cb();
  });
  $("modal").addEventListener("click", (e) => {
    if (e.target === $("modal")) $("modal").classList.add("hidden");
  });
  $("confirm").addEventListener("click", (e) => {
    if (e.target === $("confirm")) $("confirm").classList.add("hidden");
  });
  bindFanControl();
}

/* ---------- 启动 ---------- */
async function init() {
  bindThemeNav();
  bindSvcModelCopy();
  const cfg = await fetchJson("/api/config");
  if (cfg && !cfg.error) {
    window.__cfg = cfg;
    window.__collectInterval = cfg.collect_interval || window.__collectInterval;
    applyVllmVisibility();
  }
  bindActions();
  refreshVllmServices();
  pollLoop();
  // 从后台标签页切回来时立刻补一次刷新（poll 在隐藏期间是空转的），
  // 否则用户会看到最长一个轮询周期的旧数据。
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) poll();
  });
}

/* 自调度轮询：每轮结束后按「当前」配置的间隔再排下一次。
   用 setTimeout 而不是 setInterval：既能在 config 热更新后生效，也不会在
   某一轮变慢时把请求堆起来。 */
async function pollLoop() {
  try {
    await poll();
  } catch (e) {
    /* poll 内部已逐个接口兜底；这里防止单次异常终止整条轮询链 */
  }
  setTimeout(pollLoop, pollIntervalMs());
}
init();
