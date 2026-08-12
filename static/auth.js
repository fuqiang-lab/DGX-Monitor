/* auth.js — API 认证辅助：自动附加 Bearer token，401 时提示输入并重试。
 * token 存 sessionStorage（关标签页即失效）；未配置 auth.token 时后端兼容放行，
 * 本文件不产生任何影响。用户取消输入后 60 秒内静默，避免轮询重复弹窗。 */
(function () {
  "use strict";
  var TOKEN_KEY = "dgx_monitor_token";
  var DISMISS_KEY = "dgx_monitor_auth_dismiss";
  var DISMISS_MS = 60000;
  var token = sessionStorage.getItem(TOKEN_KEY) || "";

  function storeToken(t) {
    token = t;
    try { sessionStorage.setItem(TOKEN_KEY, t); } catch (e) { /* 隐私模式忽略 */ }
  }
  function dismissedAt() {
    try { return parseInt(sessionStorage.getItem(DISMISS_KEY) || "0", 10) || 0; }
    catch (e) { return 0; }
  }

  window.apiFetch = async function (url, opts) {
    opts = opts || {};
    var headers = Object.assign({}, opts.headers || {});
    if (token) headers["Authorization"] = "Bearer " + token;
    var r = await fetch(url, Object.assign({}, opts, { headers: headers }));
    if (r.status === 401) {
      if (opts._authed) {
        // 刚输入的 token 仍 401：令牌错误，冷却 60 秒避免轮询刷屏
        try { sessionStorage.setItem(DISMISS_KEY, String(Date.now())); } catch (e) { /* ignore */ }
        return r;
      }
      if (Date.now() - dismissedAt() >= DISMISS_MS) {
        var input = window.prompt(
          "此面板已启用 API 认证（config.json 的 auth.token）。\n请输入令牌：");
        if (input && input.trim()) {
          storeToken(input.trim());
          try { sessionStorage.removeItem(DISMISS_KEY); } catch (e) { /* ignore */ }
          return window.apiFetch(url, Object.assign({}, opts, { _authed: true }));
        }
        try { sessionStorage.setItem(DISMISS_KEY, String(Date.now())); } catch (e) { /* ignore */ }
      }
    }
    return r;
  };
})();
