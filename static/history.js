/* 历史数据查询 / 导出页面 */
"use strict";
(function () {
  const $ = (id) => document.getElementById(id);
  /* 指标中文标签：覆盖 store.KNOWN_METRICS 的全部静态指标（动态前缀
   * net_* / disk_pct_* 见 metricLabel()）。缺标签时下拉框会显示裸 metric 名，
   * 用户根本认不出 umem_available 是什么，所以这里必须补齐。 */
  const METRIC_LABELS = {
    // CPU
    cpu_pct: "CPU 使用率 (%)", cpu_temp: "CPU 温度 (°C)",
    cpu_temp_acpitz: "CPU 温度 · acpitz (°C)", cpu_power: "CPU 功耗 (W)",
    // GPU
    gpu_util: "GPU 利用率 (%)", gpu_temp: "GPU 温度 (°C)",
    gpu_power: "GPU 功耗 (W)", gpu_power_limit: "GPU 功耗上限 (W)",
    gpu_power_system: "整机功耗 (W)", gpu_sm_clock_pct: "SM 时钟占比 (%)",
    gpu_vram_pct: "显存占用 (%)", gpu_vram_used: "显存已用 (MB)",
    gpu_vram_total: "显存总量 (MB)",
    // 内存 / 统一内存（GB10 共享 HBM 池）
    mem_pct: "内存使用率 (%)", mem_used: "内存已用 (MB)", mem_total: "内存总量 (MB)",
    umem_pct: "统一内存占用 (%)", umem_used: "统一内存已用 (MB)",
    umem_available: "统一内存可用 (MB)", umem_gpu: "统一内存 · GPU 段 (MB)",
    umem_cpu: "统一内存 · CPU 段 (MB)",
    // 存储 / 网络（分挂载点、分网卡是动态指标名）
    disk_read_bps: "磁盘读速率 (B/s)", disk_write_bps: "磁盘写速率 (B/s)",
    // 风扇 / 显存分配失败
    fan_rpm: "风扇转速 (RPM)", nv_err: "NV_ERR_NO_MEMORY 计数",
    // 推理服务（vLLM / SGLang，前缀在下方按实际引擎替换）
    vllm_running: "运行请求", vllm_waiting: "等待请求",
    vllm_kv_cache: "KV 缓存占用 (%)", vllm_prefix_hit: "Prefix 缓存命中 (%)",
    vllm_ttft: "TTFT 均值 (s)",
    gen_rate: "Token 生成速率 (tok/s)", prefill_rate: "输入(prefill)速率 (tok/s)",
  };

  /* 指标名 → 展示标签。动态指标按前缀/挂载点生成中文名，
   * 其余取 METRIC_LABELS，都没有就退回裸指标名（至少不会显示成 undefined）。 */
  function metricLabel(name) {
    if (METRIC_LABELS[name]) return METRIC_LABELS[name];
    if (name.startsWith("disk_pct_")) {
      const mount = name.slice("disk_pct_".length).replace(/_/g, "/");
      return "磁盘使用率 · /" + mount.replace(/^root$/, "") + " (%)";
    }
    if (name.startsWith("net_rx_")) return "网络接收 · " + name.slice(7) + " (B/s)";
    if (name.startsWith("net_tx_")) return "网络发送 · " + name.slice(7) + " (B/s)";
    return name;
  }

  /* 推理服务指标的中文标签带「引擎前缀」，集群实际跑的可能是 SGLang，
   * 不能写死 vLLM。前缀从 /api/overview 的探测结果取，拿不到就保持中性。 */
  const ENGINE_METRICS = ["vllm_running", "vllm_waiting", "vllm_kv_cache",
                          "vllm_prefix_hit", "vllm_ttft"];

  async function applyEngineLabel() {
    try {
      const r = await apiFetch("/api/overview");
      if (!r.ok) return;
      const d = await r.json();
      const label = (((d || {}).vllm || {}).engine || {}).label;
      if (!label || label === "推理服务") return;
      ENGINE_METRICS.forEach((k) => { METRIC_LABELS[k] = label + " " + METRIC_LABELS[k]; });
    } catch (e) { /* 拿不到就保持中性标签，不影响查询 */ }
  }

  function msg(text, ok) {
    const el = $("hs-msg");
    el.textContent = text;
    el.className = "hs-msg " + (ok ? "ok" : "err");
  }
  function fmtTime(ts) {
    const d = new Date(ts * 1000);
    return isNaN(d.getTime()) ? String(ts) : d.toLocaleString();
  }

  function qs(params) {
    const usp = new URLSearchParams();
    Object.keys(params).forEach((k) => {
      const v = params[k];
      if (v !== undefined && v !== null && v !== "") usp.set(k, String(v));
    });
    const s = usp.toString();
    return s ? "?" + s : "";
  }

  async function loadMeta() {
    try {
      const r = await apiFetch("/api/persist/meta");
      const m = await r.json();
      $("meta-db").textContent = m.db_path || "-";
      $("meta-retention").textContent = m.retention_days + " 天";
      $("meta-count").textContent = m.count.toLocaleString();

      const dev = $("h-device"), met = $("h-metric");
      // 多选框：记住已勾选项（value 只给第一项，必须走 selectedOptions）
      const prevDev = new Set(selectedValues("h-device"));
      const prevMet = new Set(selectedValues("h-metric"));
      dev.textContent = ""; met.textContent = "";
      if (!m.devices || m.devices.length === 0) {
        dev.innerHTML = '<option value="" >(暂无数据)</option>';
      } else {
        m.devices.forEach((d) => {
          const o = document.createElement("option");
          o.value = d; o.textContent = d;
          if (prevDev.has(d)) o.selected = true;
          dev.appendChild(o);
        });
        // 首次加载（或原选择已失效）时至少选中一项，否则查询/导出会直接报「请选择」
        if (!dev.selectedOptions.length) dev.options[0].selected = true;
      }
      const metrics = (m.metrics || []).sort();
      if (metrics.length === 0) {
        met.innerHTML = '<option value="" >(暂无数据)</option>';
      } else {
        metrics.forEach((mtr) => {
          const o = document.createElement("option");
          o.value = mtr; o.textContent = metricLabel(mtr);
          if (prevMet.has(mtr)) o.selected = true;
          met.appendChild(o);
        });
        if (!met.selectedOptions.length) met.options[0].selected = true;
      }
    } catch (e) {
      msg("加载存储概览失败: " + e.message, false);
    }
  }

  /* 查询按钮在途守卫。大范围查询（limit 默认 20000，见 app.py 的 /api/persist/query）
   * 要等几秒，期间用户会以为「没反应」而反复点击，每次点击都并发打一次查询。
   * 这里在请求期间置灰按钮并改文案，既挡住重复提交，也让用户知道在跑。 */
  let querying = false;

  async function doQuery() {
    if (querying) return;               // 双保险：disabled 之外再挡一次（如回车触发）
    // 查询接口一次只接受单个 device_id/metric：取第一个勾选项（多选是给导出用的）
    const device = selectedValues("h-device")[0] || "";
    const metric = selectedValues("h-metric")[0] || "";
    // 参数不合法时直接返回，**不能**在这里置灰——否则早退分支会让按钮永远锁死
    if (!device || !metric) { msg("请选择设备与指标", false); return; }
    const params = {
      device_id: device, metric: metric,
      start: $("h-start").value || undefined, end: $("h-end").value || undefined,
    };
    const btn = $("h-query");
    querying = true;
    btn.disabled = true;
    btn.textContent = "查询中…";
    msg("正在查询，请稍候…", true);
    try {
      const r = await apiFetch("/api/persist/query" + qs(params));
      const data = await r.json().catch(() => ({}));
      if (!r.ok) { msg(data.error || "HTTP " + r.status, false); return; }
      const tbody = $("h-table").querySelector("tbody");
      const pts = data.points || [];
      if (pts.length === 0) {
        tbody.innerHTML = '<tr><td colspan="4" class="hs-empty">无匹配数据</td></tr>';
      } else {
        tbody.innerHTML = pts.map(([ts, v]) =>
          `<tr><td>${fmtTime(ts)}</td><td>${device}</td><td>${metricLabel(metric)}</td><td>${v}</td></tr>`
        ).join("");
      }
      msg(`查询到 ${pts.length} 条数据`, true);
    } catch (e) {
      msg("查询失败: " + e.message, false);
    } finally {
      // 无论成功、失败还是中途 return，都必须恢复按钮，否则一次异常就再也查不了
      querying = false;
      btn.disabled = false;
      btn.textContent = "查询";
    }
  }

  /* 导出 CSV。后端 /api/persist/export.csv 支持 device_id 与 metric 都传
   * 逗号分隔的多值（见 app.py 的 docstring），因此优先用多选框里勾中的项；
   * 一个都没勾时退回当前下拉选中的单项，保证老用法不变。
   *
   * 必须走 apiFetch 取 blob，不能直接 `window.location.href = url`：
   * 配置 auth.token 后，浏览器导航不会带 Authorization 头，导出只会得到
   * 401 页面（还会把当前页面导航走）。 */
  async function exportCsv(all) {
    const devices = selectedValues("h-device");
    const metrics = selectedValues("h-metric");
    const device = devices.length ? devices : [$("h-device").value].filter(Boolean);
    const metric = metrics.length ? metrics : [$("h-metric").value].filter(Boolean);
    if (!device.length || !metric.length) { msg("请先选择设备与指标", false); return; }
    let url = "/api/persist/export.csv?device_id=" + encodeURIComponent(device.join(",")) +
               "&metric=" + encodeURIComponent(metric.join(","));
    if (!all) {
      // 当前查询：带上时间范围
      if ($("h-start").value) url += "&start=" + encodeURIComponent($("h-start").value);
      if ($("h-end").value) url += "&end=" + encodeURIComponent($("h-end").value);
    }
    try {
      const r = await apiFetch(url);
      if (!r.ok) throw new Error("HTTP " + r.status);
      const blob = await r.blob();
      const stamp = new Date().toISOString().slice(0, 19).replace(/[-:T]/g, "");
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = "dgx-metrics-" + stamp + ".csv";
      document.body.appendChild(a);
      a.click();
      setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 0);
    } catch (e) {
      msg("导出失败: " + e.message, false);
    }
  }

  function selectedValues(id) {
    const sel = $(id);
    return Array.from(sel.selectedOptions || []).map((o) => o.value).filter(Boolean);
  }

  $("h-query").addEventListener("click", doQuery);
  $("h-export").addEventListener("click", () => exportCsv(false));
  $("h-export-all").addEventListener("click", () => exportCsv(true));
  $("h-clear").addEventListener("click", async () => {
    if (!window.confirm("确定清空全部持久化历史数据？此操作不可恢复。")) return;
    try {
      const r = await apiFetch("/api/persist/clear", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      const data = await r.json();
      msg(data.message || (r.ok ? "已清空" : "HTTP " + r.status), r.ok);
      loadMeta();
    } catch (e) {
      msg("清空失败: " + e.message, false);
    }
  });

  // 先拿到实际引擎名再渲染指标下拉，否则「运行请求」会带错引擎前缀
  applyEngineLabel().finally(loadMeta);
})();
