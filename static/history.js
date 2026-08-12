/* 历史数据查询 / 导出页面 */
"use strict";
(function () {
  const $ = (id) => document.getElementById(id);
  const METRIC_LABELS = {
    cpu_pct: "CPU 使用率 (%)", gpu_util: "GPU 利用率 (%)",
    gpu_temp: "GPU 温度 (°C)", cpu_temp: "CPU 温度 (°C)", mem_pct: "内存使用率 (%)",
    vllm_running: "vLLM 运行请求", vllm_waiting: "vLLM 等待请求",
  };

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
      const prevDev = dev.value, prevMet = met.value;
      dev.textContent = ""; met.textContent = "";
      if (!m.devices || m.devices.length === 0) {
        dev.innerHTML = '<option value="" >(暂无数据)</option>';
      } else {
        m.devices.forEach((d) => {
          const o = document.createElement("option");
          o.value = d; o.textContent = d;
          if (d === prevDev) o.selected = true;
          dev.appendChild(o);
        });
      }
      const metrics = (m.metrics || []).sort();
      if (metrics.length === 0) {
        met.innerHTML = '<option value="" >(暂无数据)</option>';
      } else {
        metrics.forEach((mtr) => {
          const o = document.createElement("option");
          o.value = mtr; o.textContent = METRIC_LABELS[mtr] || mtr;
          if (mtr === prevMet) o.selected = true;
          met.appendChild(o);
        });
      }
    } catch (e) {
      msg("加载存储概览失败: " + e.message, false);
    }
  }

  async function doQuery() {
    const device = $("h-device").value, metric = $("h-metric").value;
    if (!device || !metric) { msg("请选择设备与指标", false); return; }
    const params = {
      device_id: device, metric: metric,
      start: $("h-start").value || undefined, end: $("h-end").value || undefined,
    };
    try {
      const r = await apiFetch("/api/persist/query" + qs(params));
      const data = await r.json();
      if (!r.ok) { msg(data.error || "HTTP " + r.status, false); return; }
      const tbody = $("h-table").querySelector("tbody");
      const pts = data.points || [];
      if (pts.length === 0) {
        tbody.innerHTML = '<tr><td colspan="4" class="hs-empty">无匹配数据</td></tr>';
      } else {
        tbody.innerHTML = pts.map(([ts, v]) =>
          `<tr><td>${fmtTime(ts)}</td><td>${device}</td><td>${metric}</td><td>${v}</td></tr>`
        ).join("");
      }
      msg(`查询到 ${pts.length} 条数据`, true);
    } catch (e) {
      msg("查询失败: " + e.message, false);
    }
  }

  function exportCsv(all) {
    const device = $("h-device").value, metric = $("h-metric").value;
    let url = "/api/persist/export.csv?device_id=" + encodeURIComponent(device) +
               "&metric=" + encodeURIComponent(metric);
    if (!all) {
      // 当前查询：带上时间范围
      if ($("h-start").value) url += "&start=" + encodeURIComponent($("h-start").value);
      if ($("h-end").value) url += "&end=" + encodeURIComponent($("h-end").value);
    }
    window.location.href = url;
  }

  $("h-query").addEventListener("click", doQuery);
  $("h-export").addEventListener("click", () => {
    const device = $("h-device").value, metric = $("h-metric").value;
    if (!device || !metric) { msg("请先选择设备与指标", false); return; }
    exportCsv(false);
  });
  $("h-export-all").addEventListener("click", () => {
    const device = $("h-device").value, metric = $("h-metric").value;
    if (!device || !metric) { msg("请先选择设备与指标", false); return; }
    exportCsv(true);
  });
  $("h-clear").addEventListener("click", async () => {
    if (!window.confirm("确定清空全部持久化历史数据？此操作不可恢复。")) return;
    try {
      const r = await apiFetch("/api/persist/clear");
      const data = await r.json();
      msg(data.message || (r.ok ? "已清空" : "HTTP " + r.status), r.ok);
      loadMeta();
    } catch (e) {
      msg("清空失败: " + e.message, false);
    }
  });

  loadMeta();
})();
