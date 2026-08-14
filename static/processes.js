/* 设备进程查看页：读取 /api/processes/<id> 每台设备全量进程，动态列并排展示，表头 CPU/MEM 可点排序
   支持 ?device=<id> 参数：只展示该设备的进程，否则展示全部设备 */
"use strict";
(function () {
  const POLL_MS = 5000;
  const onlyId = new URLSearchParams(location.search).get("device");
  const colsEl = document.getElementById("cols");
  const lastUpdate = document.getElementById("last-update");

  // 动态列：每列一个索引，维护排序状态 / 进程缓存 / 设备对象
  const idxs = [];              // 设备 id 数组（与列一一对应）
  const sortState = [];         // 每列 { key, dir }
  const procsCache = [];        // 每列进程数组
  const deviceCache = [];       // 每列设备对象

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
    const title = deviceCache[idx].titleEl;
    const body = deviceCache[idx].bodyEl;
    const hasProcs = procsCache[idx].length > 0;
    title.innerHTML = (device.name || device.id) +
      (device.role === "head" ? " <span class='role'>head/API</span>" : " <span class='role worker'>worker</span>") +
      ` <span class='muted'>(${hasProcs ? procsCache[idx].length : 0} 个进程)</span>`;
    if (!device.online) {
      body.innerHTML = "<div class='pc-empty'>⚠ 设备离线：" + esc(device.error || "") + "</div>";
      return;
    }
    if (!hasProcs) {
      body.innerHTML = "<div class='pc-empty'>暂无进程数据</div>";
      return;
    }
    const rows = sortedProcs(idx).map(rowHtml).join("");
    body.innerHTML =
      `<table class="pc-table" data-idx="${idx}"><thead>${headerHtml(idx)}</thead><tbody>${rows}</tbody></table>`;
  }

  async function loadProcesses(idx, deviceId) {
    try {
      const r = await apiFetch(`/api/processes/${deviceId}`);
      if (!r.ok) throw new Error("HTTP " + r.status);
      const data = await r.json();
      procsCache[idx] = data.procs || [];
    } catch (e) {
      procsCache[idx] = [];
      deviceCache[idx].titleEl.innerHTML = (deviceId) + " <span class='muted'>（获取失败）</span>";
      deviceCache[idx].bodyEl.innerHTML = "<div class='pc-empty'>获取进程失败: " + esc(e.message) + "</div>";
    }
  }

  async function poll() {
    let overview;
    try {
      const r = await apiFetch("/api/overview");
      if (!r.ok) throw new Error("HTTP " + r.status);
      overview = await r.json();
    } catch (e) {
      lastUpdate.textContent = "连接失败: " + e.message;
      return;
    }
    let ids = Object.keys(overview.devices || {});
    if (onlyId) {
      ids = ids.filter((id) => id === onlyId);
      if (ids.length === 0) {
        colsEl.textContent = "";
        idxs.length = 0; sortState.length = 0; procsCache.length = 0; deviceCache.length = 0;
        lastUpdate.textContent = "未找到设备: " + esc(onlyId);
        return;
      }
    }
    // 重建列：设备集合变化时（增多/减少）重建列容器
    if (JSON.stringify(ids) !== JSON.stringify(idxs)) {
      colsEl.textContent = "";
      idxs.length = 0; sortState.length = 0; procsCache.length = 0; deviceCache.length = 0;
      ids.forEach((id, i) => {
        idxs.push(id);
        sortState.push({ key: null, dir: 1 });
        procsCache.push([]);
        const col = document.createElement("div");
        col.className = "pc-col";
        col.innerHTML = `<h2 id="title${i}">加载中…</h2><div id="body${i}" class="pc-empty">获取数据中…</div>`;
        colsEl.appendChild(col);
        deviceCache.push({
          titleEl: col.querySelector(`#title${i}`),
          bodyEl: col.querySelector(`#body${i}`),
        });
      });
    }
    // 全部设备并行拉取进程
    await Promise.all(ids.map((id, i) => loadProcesses(i, id)));
    ids.forEach((id, i) => {
      deviceCache[i].device = overview.devices[id];
      renderCol(i, overview.devices[id]);
    });
    lastUpdate.textContent = "更新于 " + new Date().toLocaleTimeString();
  }

  // 表头点击排序（事件委托）
  colsEl.addEventListener("click", (e) => {
    const th = e.target.closest("th.sortable");
    if (!th) return;
    const table = th.closest("table");
    if (!table) return;
    const idx = parseInt((table && table.dataset.idx) || "0", 10);
    const colKey = th.dataset.col;
    const s = sortState[idx];
    if (s.key === colKey) {
      s.dir = s.dir === 1 ? -1 : 1;   // 同列切换升降
    } else {
      s.key = colKey;
      s.dir = 1;                       // 默认降序（大→小）
    }
    if (deviceCache[idx] && deviceCache[idx].device && deviceCache[idx].device.name) {
      renderCol(idx, deviceCache[idx].device);
    }
  });

  poll();
  setInterval(poll, POLL_MS);
})();
