/* 设置页：编辑主机/SSH/vLLM/采集配置，保存后热应用 */
"use strict";
(function () {
  const listEl = document.getElementById("device-list");
  const form = document.getElementById("cfg-form");
  const msg = document.getElementById("st-msg");
  let devices = [];       // 配置中的设备数组
  let nextId = 100;

  function showMsg(text, ok) {
    msg.textContent = text;
    msg.className = "st-msg " + (ok ? "ok" : "err");
  }

  function deviceRow(d) {
    d = d || {};
    const block = document.createElement("div");
    block.className = "device-block";
    block.dataset.uid = nextId++;
    block.innerHTML = `
      <h3>🤖 主机 ${block.dataset.uid}</h3>
      <div class="form-grid">
        <div class="fmt"><label>ID（唯一标识）</label><input class="f-id" value="${esc(d.id || "")}" placeholder="node01"></div>
        <div class="fmt"><label>显示名</label><input class="f-name" value="${esc(d.name || "")}" placeholder="fq-spark-01"></div>
        <div class="fmt"><label>角色</label>
          <select class="f-role">
            <option value="head"${d.role === "head" ? " selected" : ""}>head（API 主控）</option>
            <option value="worker"${d.role === "worker" ? " selected" : ""}>worker</option>
          </select>
        </div>
        <div class="fmt"><label>主机地址（IP/域名）</label><input class="f-host" value="${esc(d.host || "")}" placeholder="192.168.0.86"></div>
        <div class="fmt"><label>SSH 端口</label><input class="f-port" type="number" value="${d.port || 22}" min="1" max="65535"></div>
        <div class="fmt"><label>SSH 别名（密钥免密回退，可选）</label><input class="f-alias" value="${esc(d.alias || "")}" placeholder="DGX-Spark01"></div>
        <div class="fmt"><label>SSH 用户名</label><input class="f-user" value="${esc(d.user || "")}" placeholder="fuqiang"></div>
        <div class="fmt"><label>SSH 密码（留空=用密钥免密/保持不变）</label><input class="f-pass" type="password" value="" placeholder="${d._has_password ? '已设置，留空保持不变' : '••••••'}"></div>
        <div class="fmt"><label>管理 IP（仅显示）</label><input class="f-mgmt" value="${esc(d.mgmt_ip || "")}" placeholder="192.168.0.86"></div>
      </div>
      <div class="actions"><button type="button" class="btn danger btn-del">✕ 删除主机</button></div>
    `;
    block.querySelector(".btn-del").addEventListener("click", () => {
      block.remove();
    });
    return block;
  }

  function esc(s) {
    return String(s == null ? "" : s).replace(/"/g, "&quot;").replace(/</g, "&lt;");
  }

  document.getElementById("btn-add-device").addEventListener("click", () => {
    listEl.appendChild(deviceRow({}));
  });

  // 收集表单值（**只需提交表单里真正编辑过的字段**）
  //
  // 后端 PUT /api/config 是「提交什么改什么」的合并语义（见 app.py 的
  // _deep_merge）：没提交的键保持旧值。所以这里刻意不拼 db_path / listen /
  // fanboard / vllm.engine 等本页没有输入框的字段——以前把它们连同上一次的
  // 表单快照一起提交（db_path 写死成默认库、listen 写死成 127.0.0.1:5000），
  // 会把用户的真实配置覆盖掉。
  function collect() {
    const devs = [];
    listEl.querySelectorAll(".device-block").forEach((b) => {
      const g = (sel) => b.querySelector(sel).value.trim();
      devs.push({
        id: g(".f-id"), name: g(".f-name"), role: g(".f-role"),
        host: g(".f-host"), port: parseInt(g(".f-port"), 10) || 22,
        alias: g(".f-alias"), user: g(".f-user"),
        password: b.querySelector(".f-pass").value,  // 密码不去空格
        mgmt_ip: g(".f-mgmt"),
      });
    });
    return {
      devices: devs.filter((dx) => dx.id),
      collect_interval: parseInt(document.getElementById("collect_interval").value, 10) || 5,
      history_points: parseInt(document.getElementById("history_points").value, 10) || 600,
      storage: {
        // db_path 不提交：后端合并时保留原值（本页没有该输入框）
        retention_days: parseInt(document.getElementById("retention_days").value, 10) || 0,
      },
      dashboard: {
        charts: Array.from(document.querySelectorAll("#chart-options input[type=checkbox]"))
          .filter((cb) => cb.checked)
          .map((cb) => cb.value),
        // 首页 vLLM 卡片显示哪些参数（与 charts 同语义：空数组=全部不显示）
        vllm_metrics: Array.from(document.querySelectorAll("#vllm-metric-options input[type=checkbox]"))
          .filter((cb) => cb.checked)
          .map((cb) => cb.value),
      },
      ssh: {
        connect_timeout: parseInt(document.getElementById("ssh_connect_timeout").value, 10) || 8,
        command_timeout: parseInt(document.getElementById("ssh_command_timeout").value, 10) || 90,
      },
      vllm: {
        api_base: document.getElementById("vllm_api_base").value.trim(),
        api_key: document.getElementById("vllm_api_key").value,
        head_device: document.getElementById("vllm_head").value.trim(),
        // 留空即清空，由后端回退默认通配（dspark-*,dsv41*）。
        // 以前兜底成 "dspark-*" 会在用户清空时**悄悄收窄**成只匹配 vLLM，
        // 正是「SGLang 服务发现不到」的成因。
        unit_pattern: document.getElementById("vllm_unit_pattern").value.trim(),
      },
    };
  }

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const payload = collect();
    showMsg("保存中…", true);
    try {
      const r = await apiFetch("/api/config", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await r.json().catch(() => ({}));
      if (r.ok && data.ok) {
        showMsg("✅ " + (data.message || "配置已保存并热应用生效"), true);
      } else {
        showMsg("❌ " + (data.error || "HTTP " + r.status), false);
      }
    } catch (err) {
      showMsg("❌ " + err.message, false);
    }
  });

  document.getElementById("btn-reload").addEventListener("click", load);

  // 图表显示选项：依据共享清单 DASHBOARD_CHARTS 渲染复选框
  function renderChartOptions(cfg) {
    const box = document.getElementById("chart-options");
    box.textContent = "";
    const defs = window.DASHBOARD_CHARTS || [];
    const charts = cfg.dashboard && Array.isArray(cfg.dashboard.charts)
      ? cfg.dashboard.charts : null;
    // 空数组（用户全不选）保持全不勾选；未配置（null）时默认全选
    const enabled = new Set(charts ? charts : defs.map((c) => c.id));
    defs.forEach((c) => {
      const label = document.createElement("label");
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.value = c.id;
      cb.checked = enabled.has(c.id);
      label.appendChild(cb);
      label.appendChild(document.createTextNode(c.title));
      box.appendChild(label);
    });
  }

  // vLLM 参数显示选项：依据共享清单 VLLM_METRICS 渲染复选框（语义同图表勾选）
  function renderVllmMetricOptions(cfg) {
    const box = document.getElementById("vllm-metric-options");
    box.textContent = "";
    const defs = window.VLLM_METRICS || [];
    const items = cfg.dashboard && Array.isArray(cfg.dashboard.vllm_metrics)
      ? cfg.dashboard.vllm_metrics : null;
    const enabled = new Set(items ? items : defs.map((c) => c.id));
    defs.forEach((c) => {
      const label = document.createElement("label");
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.value = c.id;
      cb.checked = enabled.has(c.id);
      label.appendChild(cb);
      label.appendChild(document.createTextNode(c.title));
      box.appendChild(label);
    });
  }

  /* 设置页服务配置标题保持通用的「推理服务」，不随探测结果改成某个引擎名；只更新右侧引擎徽标。 */
  function applyEngineLabel(spec) {
    if (!spec || !spec.label) return;
    /* 通用标题不随引擎变化；这里不再改任何 .svc-name */
    const tag = document.getElementById("svc-engine-tag-st");
    if (tag) {
      tag.textContent = spec.label;
      tag.title = "实际探测到的推理引擎"
        + (spec.evidence ? "（依据：" + spec.evidence + "）" : "");
    }
  }

  function engineLabelOf(id) { return id === "sglang" ? "SGLang" : id === "vllm" ? "vLLM" : id === "spark-engine" ? "spark-engine" : "推理服务"; }

  async function loadEngineLabel() {
    try {
      const r = await apiFetch("/api/vllm/services");
      if (!r.ok) return;
      const d = await r.json();
      applyEngineLabel(d && d.engine);
    } catch (e) { /* 探测失败保持中性称谓 */ }
  }

  async function load() {
    try {
      const r = await apiFetch("/api/config");
      const cfg = await r.json();
      listEl.textContent = "";
      devices = cfg.devices || [];
      devices.forEach((d) => listEl.appendChild(deviceRow(d)));

      const v = cfg.vllm || {};
      document.getElementById("vllm_api_base").value = v.api_base || "";
      document.getElementById("vllm_api_key").value = "";
      document.getElementById("vllm_api_key").placeholder =
        v._has_api_key ? "已设置，留空保持不变" : "";
      document.getElementById("vllm_head").value = v.head_device || "";
      document.getElementById("vllm_unit_pattern").value = v.unit_pattern || "dspark-*,dsv41*,spark-engine*";
      // 引擎可手工指定时回显提示（实际探测结果优先，见 applyEngineLabel）
      if (v.engine && v.engine !== "auto") {
        applyEngineLabel({ id: v.engine, label: engineLabelOf(v.engine) });
      }

      document.getElementById("collect_interval").value = cfg.collect_interval || 5;
      document.getElementById("history_points").value = cfg.history_points || 600;
      document.getElementById("retention_days").value =
        (cfg.storage && cfg.storage.retention_days != null) ? cfg.storage.retention_days : 0;
      renderChartOptions(cfg);
      renderVllmMetricOptions(cfg);
      const ssh = cfg.ssh || {};
      document.getElementById("ssh_connect_timeout").value = ssh.connect_timeout || 8;
      document.getElementById("ssh_command_timeout").value = ssh.command_timeout || 90;
      if (cfg.auth && cfg.auth.token_configured) {
        showMsg("🔐 已启用 API 认证（auth.token），页面请求自动附带令牌。", true);
      }
    } catch (err) {
      showMsg("加载配置失败: " + err.message, false);
    }
  }

  load();
  loadEngineLabel();
})();
