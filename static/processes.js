/* 双机进程查看页：读取 /api/processes/<id> 每机全量进程，并排展示，表头 CPU/MEM 可点排序 */
"use strict";
(function () {
  const POLL_MS = 5000;
  const titles = [document.getElementById("title0"), document.getElementById("title1")];
  const bodies = [document.getElementById("body0"), document.getElementById("body1")];
  const lastUpdate = document.getElementById("last-update");

  // 每列独立排序状态：{ key: 'cpu'|'mem'|null, dir: 1(降)|-1(升) }
  const sortState = [{ key: null, dir: 1 }, { key: null, dir: 1 }];
  // 每列缓存：原始进程数组 + 设备对象（排序/重渲染用）
  const procsCache = [[], []];
  const deviceCache = [{}, {}];

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function arrow(key, state) {
    if (state.key !== key) return "";
    return state.dir === -1 ? " ▲" : " ▼";
  }

  function sortedProcs(idx) {
    const s = sortState[idx];
    if (!s.key) return procsCache[idx];
    const arr = procsCache[idx].slice();
    const num = (p) => parseFloat(p[s.key]) || 0;
    arr.sort((a, b) => (num(b) - num(a)) * s.dir);
    return arr;
  }

  function headerHtml(idx) {
    const s = sortState[idx];
    return `<tr>
      <th data-col="pid">PID</th>
      <th data-col="user">用户</th>
      <th data-col="cpu" class="sortable">CPU%${arrow("cpu", s)}</th>
      <th data-col="mem" class="sortable">MEM%${arrow("mem", s)}</th>
      <th data-col="cmd">命令</th>
    </tr>`;
  }

  function rowHtml(p) {
    return `<tr>
      <td>${esc(p.pid)}</td>
      <td>${esc(p.user)}</td>
      <td>${esc(p.cpu)}%</td>
      <td>${esc(p.mem)}%</td>
      <td class="cmd" title="${esc(p.cmd)}">${esc(p.cmd)}</td>
    </tr>`;
  }

  function renderCol(idx, device) {
    const hasProcs = procsCache[idx].length > 0;
    titles[idx].innerHTML = (device.name || device.id) +
      (device.role === "head" ? " <span class='role'>head/API</span>" : " <span class='role worker'>worker</span>") +
      ` <span class='muted'>(${hasProcs ? procsCache[idx].length : 0} 个进程)</span>`;
    if (!device.online) {
      bodies[idx].innerHTML = "<div class='pc-empty'>⚠ 设备离线：" + esc(device.error || "") + "</div>";
      return;
    }
    if (!hasProcs) {
      bodies[idx].innerHTML = "<div class='pc-empty'>暂无进程数据</div>";
      return;
    }
    const rows = sortedProcs(idx).map(rowHtml).join("");
    bodies[idx].innerHTML =
      `<table class="pc-table" data-idx="${idx}"><thead>${headerHtml(idx)}</thead><tbody>${rows}</tbody></table>`;
  }

  async function loadProcesses(idx, deviceId) {
    try {
      const r = await fetch(`/api/processes/${deviceId}`, { cache: "no-store" });
      if (!r.ok) throw new Error("HTTP " + r.status);
      const data = await r.json();
      procsCache[idx] = data.procs || [];
    } catch (e) {
      procsCache[idx] = [];
      titles[idx].innerHTML = (deviceId) + " <span class='muted'>（获取失败）</span>";
      bodies[idx].innerHTML = "<div class='pc-empty'>获取进程失败: " + esc(e.message) + "</div>";
    }
  }

  async function poll() {
    let overview;
    try {
      const r = await fetch("/api/overview", { cache: "no-store" });
      if (!r.ok) throw new Error("HTTP " + r.status);
      overview = await r.json();
    } catch (e) {
      lastUpdate.textContent = "连接失败: " + e.message;
      return;
    }
    const ids = Object.keys(overview.devices || {});
    // 先并行拉取两机全量进程
    await Promise.all([0, 1].map((i) => loadProcesses(i, ids[i])));
    for (let i = 0; i < 2; i++) {
      deviceCache[i] = overview.devices[ids[i]];
      renderCol(i, deviceCache[i]);
    }
    lastUpdate.textContent = "更新于 " + new Date().toLocaleTimeString();
  }

  // 表头点击排序（事件委托）：从 table 的 data-idx 取列索引
  document.getElementById("cols").addEventListener("click", (e) => {
    const th = e.target.closest("th.sortable");
    if (!th) return;
    const table = th.closest("table");
    const idx = parseInt((table && table.dataset.idx) || "0", 10);
    const colKey = th.dataset.col;
    const s = sortState[idx];
    if (s.key === colKey) {
      s.dir = s.dir === 1 ? -1 : 1;   // 同列切换升降
    } else {
      s.key = colKey;
      s.dir = 1;                       // 默认降序（大→小）
    }
    if (deviceCache[idx] && deviceCache[idx].name) {
      renderCol(idx, deviceCache[idx]);
    }
  });

  poll();
  setInterval(poll, POLL_MS);
})();
