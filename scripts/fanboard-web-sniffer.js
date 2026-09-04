/**
 * FanBoard 配网页「下发命令嗅探器」（浏览器 DevTools 控制台脚本）
 *
 * 用途
 * ----
 * 当你在笔记本/手机上连上 FanBoard 的 AP 热点、打开配网页(通常是
 * http://192.168.4.1 )时，页面自身的 JS 会通过 XHR / fetch / WebSocket
 * 向主板发送「调风扇转速」等命令。
 * 本脚本在控制台里挂钩(sniff)这些请求/响应，把【页面实际发给主板】的
 * 真实命令格式原样打印出来 —— 这是确认私有调速协议最直接、最可靠的一手证据，
 * 无需连任何外网，纯离线。
 *
 * 用法
 * ----
 * 1. 连上 FanBoard 热点，浏览器打开配网页（如 http://192.168.4.1 ）。
 * 2. 打开 DevTools（F12）→ Console。
 * 3. 粘贴本脚本回车（会在一个 setTimeout 里运行，避免线程冲突）。
 * 4. 在页面上操作：切 自动/手动、拖动风扇滑杆、点应用等。
 * 5. 观察 Console 里打印的 [FB-SNIFF] 记录，复制全部贴回给助手/存档。
 *
 * 说明
 * ----
 * - 只读挂钩，不改页面行为、不发送任何东西，安全。
 * - 覆盖 XMLHttpRequest.open/send、fetch、WebSocket。
 * - 打印：HTTP 方法+URL、请求体、响应状态+响应体（截断 500 字符）。
 */
(function () {
  const seen = new Set();
  let n = 0;

  function log(kind, url, reqBody, status, respBody) {
    n++;
    const sig = kind + url + String(reqBody) + String(status) + String(respBody);
    if (seen.has(sig)) return;
    seen.add(sig);
    const ts = new Date().toTimeString().slice(0, 8);
    console.log(`%c[FB-SNIFF #${n} ${ts}] ${kind} ${url}`, "color:#0a0;font-weight:bold");
    if (reqBody != null && reqBody !== "") console.log("  REQ_BODY:", reqBody);
    if (status !== undefined) console.log("  RESP_STATUS:", status);
    if (respBody) console.log("  RESP_BODY:", String(respBody).slice(0, 500));
    console.log("  ----");
  }

  // ---- XHR ----
  const _open = XMLHttpRequest.prototype.open;
  const _send = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url) {
    this.__fb = { method: method, url: url };
    return _open.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function (body) {
    const self = this;
    const pb = this.__fb;
    if (pb) {
      this.addEventListener("load", function () {
        if (pb && self.response !== undefined) {
          const rb = typeof self.response === "string" ? self.response
            : self.responseText;
          log("XHR", pb.url, body, self.status, rb);
        }
      });
    }
    return _send.apply(this, arguments);
  };

  // ---- fetch ----
  const _fetch = window.fetch;
  if (_fetch) {
    window.fetch = function (input, init) {
      const url = typeof input === "string" ? input : (input && input.url) || String(input);
      const method = (init && init.method) || "GET";
      const body = init && init.body;
      return _fetch.apply(this, arguments).then(function (resp) {
        resp.clone().text().then(function (txt) {
          log("fetch", method + " " + url, body, resp.status, txt);
        }).catch(function () {
          log("fetch", method + " " + url, body, resp.status, "");
        });
        return resp;
      });
    };
  }

  // ---- WebSocket ----
  const _WS = window.WebSocket;
  if (_WS) {
    const Orig = function (url, protocols) {
      const ws = protocols !== undefined ? new _WS(url, protocols) : new _WS(url);
      ws.addEventListener("open", function () { log("WS-OPEN", url, "", null, ""); });
      ws.addEventListener("message", function (ev) {
        let d = ev.data;
        if (typeof d !== "string") { try { d = JSON.stringify(d); } catch (e) {} }
        log("WS-RECV", url, "", null, d);
      });
      const _send2 = ws.send.bind(ws);
      ws.send = function (data) {
        log("WS-SEND", url, data, null, "");
        return _send2(data);
      };
      return ws;
    };
    Orig.prototype = _WS.prototype;
    window.WebSocket = Orig;
  }

  console.log("%c[FB-SNIFF] 挂钩完成：现在请在配网页上操作风扇调速。共打印带时间戳的真实请求。",
    "color:#080;font-weight:bold");
})();
