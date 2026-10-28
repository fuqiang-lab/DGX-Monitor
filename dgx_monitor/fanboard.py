"""FanBoard 风扇控制板集成：状态上报 与 风扇调速控制（HTTP 方案）。

连接方式（2025 实测确立，方案①）
--------------------------------
FanBoard 板子已连入局域网，自带 HTTP API，基础地址 `http://fanboard-cdb4.local`
（mDNS，解析到 192.168.0.101）。**风扇调速直接走板子自己的 HTTP API**，
不再需要 USB 写手代理、也不需要猜私有 USB 指令。

已实测确认的调速 HTTP 序列（来自控制页 XHR + 直连验证）：
    1) PUT   {base}/api/config/thermal
       body: {"control_sources":{"core":true,"ds1":true},
              "weights":{"core":60,"ds1":40},
              "fan_mode":"manual"|"auto",
              "manual_duty":{"fan1":N},        # 仅 manual 时
              "curves":{"fan1":[{temp,duty}...]}}
       -> 200 {"ok":true,"message":"thermal draft updated"}
    2) POST  {base}/api/actions/apply
       body: {"sections":["thermal"]}
       -> 200 {"ok":true,"message":"config applied",...}

只读端点（无需鉴权，直连已验证）：
    GET {base}/api/realtime        -> 诊断 JSON，含 fans[].mode/duty
    GET {base}/api/config/network  -> WiFi / mDNS 配置
    GET {base}/api/network/status  -> connected/ip/hosts_bound
    GET {base}/api/config/hosts    -> 板子去拉 DGX 状态的配置

风扇模型：板子固件最多支持 3 个风扇(fan1/2/3，表格形式)，实测实际只接 1 个
(fan1)。调速字段 = fan_mode(auto/manual) + manual_duty(0-100)。dgx-monitor 固定
写 `fan_id`(默认 fan1)。

本模块同时保留 `build_message`/`device_status`（供 `/api/fanboard/status`
被板子轮询时输出独立 fanboard_agent 兼容的上报 JSON）。
"""
from __future__ import annotations

import json
import threading
import time
import urllib.request
import urllib.error

# 建议的板子 HTTP 地址（mDNS 域名，勿改成 IP）。仅作配置提示：
# 未在 config.json 显式填写 fanboard.base_url 就不会去连（见 base_url property）。
DEFAULT_BASE_URL = "http://fanboard-cdb4.local"

# 风速合法区间（百分比）
FAN_SPEED_MIN = 0
FAN_SPEED_MAX = 100


class FanboardError(Exception):
    """FanBoard 控制操作异常（用于返回清晰的 API 错误，而非静默失败）。"""


def device_ip(dev_cfg: dict) -> str:
    """返回设备应上报给主板的主机 IP：优先 mgmt_ip，其次 host，最后空串。"""
    return (dev_cfg.get("mgmt_ip") or "").strip() or (dev_cfg.get("host") or "").strip()


def mem_pct(dev_data: dict) -> float | None:
    """从设备采集 data 计算内存占用百分比。

    ⚠️ 口径是 sparkDash 结构：内存域字段名是 `ram`（**不是 `mem`**），
    见 collector.parse_probe / AGENTS.md 的字段表。早期版本读 `mem` 时
    实际总是取到 None，主板侧内存一栏恒为空，温控曲线里 mem 权重形同虚设。
    """
    mem = (dev_data or {}).get("ram") or {}
    total = mem.get("total")
    used = mem.get("used")
    if not total or used is None:
        return None
    try:
        return round(float(used) / float(total) * 100.0, 1)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def device_status(host_label: str, dev_cfg: dict, dev_data: dict,
                  vllm_state: dict | None = None) -> dict:
    """把单台设备的采集数据映射为 fanboard_agent 兼容的 host 条目。

    host_label: 主板展示的主机标签（"A" / "B"）。
    返回字段与独立部署脚本 fanboard_agent.py 一致（host/ip/cpu/gpu/mem/power/
    gpu_temp 等），板子轮询 `/api/fanboard/status` 后自行归入其 hosts[]。

    ⚠️ 字段全部取自 sparkDash 口径（collector.parse_probe 的输出）：
    `cpu.usage` / `gpu.usage` / `ram` / `gpu.power.draw` / `gpu.temperature`。
    旧口径的 `cpu.pct` / `gpu.util` / `gpu.power`（裸数字）/ `gpu.temp` / `mem`
    已废弃，读它们只会得到 None —— 上报给主板的数值会整片缺失。
    """
    d = dev_data or {}
    gpu = d.get("gpu") or {}
    entry: dict = {"host": host_label}
    ip = device_ip(dev_cfg)
    if ip:
        entry["ip"] = ip
    cpu = (d.get("cpu") or {}).get("usage")
    if cpu is not None:
        try:
            entry["cpu"] = round(float(cpu), 1)
        except (TypeError, ValueError):
            pass
    gpu_util = gpu.get("usage")
    if gpu_util is not None:
        try:
            entry["gpu"] = round(float(gpu_util), 1)
        except (TypeError, ValueError):
            pass
    m = mem_pct(d)
    if m is not None:
        entry["mem"] = m
    # GPU 功耗：新口径下是 gpu.power.draw（dict）。旧口径的 gpu.power 是裸数字，
    # 这里不兼容它（避免把废弃口径又读回来），但必须容忍它是数字而不抛异常——
    # 采集侧万一给出异常结构，不能把整个上报打挂。
    power_src = gpu.get("power")
    power = power_src.get("draw") if isinstance(power_src, dict) else None
    if power is not None:
        try:
            entry["power"] = round(float(power), 1)
        except (TypeError, ValueError):
            pass
    gpu_temp = gpu.get("temperature")
    if gpu_temp is not None:
        try:
            entry["gpu_temp"] = round(float(gpu_temp), 1)
        except (TypeError, ValueError):
            pass
    # vLLM token 速率（可选）
    if vllm_state:
        metrics = vllm_state.get("metrics") or {}
        gen_rate = vllm_state.get("gen_rate")
        prefill_rate = vllm_state.get("prefill_rate")
        if gen_rate is not None:
            entry["tok_out"] = round(float(gen_rate), 1)
        if prefill_rate is not None:
            entry["tok_in"] = round(float(prefill_rate), 1)
        running = metrics.get("running")
        if running is not None:
            try:
                entry["vllm_running"] = int(running)
            except (TypeError, ValueError):
                pass
        kv = metrics.get("kv_cache_pct")
        if kv is not None:
            try:
                entry["vllm_kv_pct"] = round(float(kv), 2)
            except (TypeError, ValueError):
                pass
    return entry


class FanboardReporter:
    """FanBoard 上报与控制（HTTP 方案）。

    dgx-monitor(Windows 管理机)运行；通过板子 HTTP API 直接下发风扇调速、
    读取实时状态；同时为 `/api/fanboard/status` 提供聚合上报 JSON 供板子轮询。
    板子地址可用 mDNS 域名（默认 `http://fanboard-cdb4.local`）。
    """

    def __init__(self, cfg: dict, state: dict):
        self.cfg = cfg
        self.state = state
        self._fan_state_cache = {}
        #: 缓存时间戳 + 有效期：fan_state() 优先读缓存，避免每个前端轮询都打板子
        self._fan_state_at = 0.0
        self._fan_state_ttl = 15.0
        # 防止非阻塞轮询与前一次拉取重叠（板子响应慢时可能耗时数秒）
        self._fetch_lock = threading.Lock()

    # ---- 配置读取 ----
    @property
    def enabled(self) -> bool:
        # 默认 **False**：绝大多数部署没有 FanBoard 板子。以前默认 True + 默认
        # base_url，会让每台机器都每 3s 发起一次（可能阻塞数秒的 mDNS）请求，
        # 白白拖慢采集、日志里还全是连接失败。必须显式 opt-in。
        return bool((self.cfg.get("fanboard") or {}).get("enabled", False))

    @property
    def base_url(self) -> str:
        # 不设默认地址：未配置即视为「没接板子」，调用方靠 falsy 跳过。
        # 默认值只用于 UI 提示（见 static 里的说明文案）。
        v = (self.cfg.get("fanboard") or {}).get("base_url", "")
        return (v or "").strip().rstrip("/")

    @property
    def fan_id(self) -> str:
        v = (self.cfg.get("fanboard") or {}).get("fan_id", "fan1")
        return (v or "fan1").strip() or "fan1"

    @property
    def timeout(self) -> float:
        try:
            return max(2.0, float((self.cfg.get("fanboard") or {}).get("timeout", 8)))
        except (TypeError, ValueError):
            return 8.0

    @property
    def poll_interval_s(self) -> float:
        try:
            return max(1.0, float((self.cfg.get("fanboard") or {}).get("poll_interval_s", 3)))
        except (TypeError, ValueError):
            return 3.0

    def thermal_defaults(self) -> dict:
        """PUT /api/config/thermal 的基础载荷（实测照带的默认块）。"""
        return (self.cfg.get("fanboard") or {}).get("thermal_defaults") or {
            "control_sources": {"core": True, "ds1": True},
            "weights": {"core": 60, "ds1": 40},
            "curves": {
                self.fan_id: [
                    {"temp": 40, "duty": 30},
                    {"temp": 50, "duty": 60},
                    {"temp": 60, "duty": 100},
                ]
            },
        }

    def device_map(self) -> dict:
        """返回 {device_id: host_label}。默认按角色：head→A、worker→B。"""
        explicit = (self.cfg.get("fanboard") or {}).get("device_map") or {}
        if explicit:
            return dict(explicit)
        out: dict = {}
        for d in self.cfg.get("devices", []):
            role = d.get("role", "worker")
            out[d["id"]] = "A" if role == "head" else "B"
        return out

    # ---- HTTP 工具 ----
    def _http(self, method: str, path: str, body: dict | None = None):
        """发起 HTTP 请求到板子；返回 (status, 解析后的 JSON dict)。

        连接失败/超时/非 JSON 时抛 FanboardError。板子 API 无鉴权（已验证）。
        """
        url = self.base_url + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                try:
                    obj = json.loads(raw)
                except ValueError:
                    obj = {"raw": raw}
                return resp.status, obj
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read().decode("utf-8", "replace"))
            except Exception:  # noqa: BLE001
                err = {"error": str(e)}
            raise FanboardError(f"FanBoard HTTP {method} {path} 返回 {e.code}: {err}")
        except Exception as e:  # noqa: BLE001 - 网络层
            raise FanboardError(f"FanBoard HTTP 请求失败 {method} {path}: {e}")

    # ---- 风扇调速控制（HTTP，方案①） ----
    def set_fan_mode_http(self, mode: str, speed: int | None = None) -> dict:
        """通过板子 HTTP API 设置风扇：manual(固定风速 0-100) / auto(内置温控)。

        序列：PUT /api/config/thermal -> POST /api/actions/apply。
        返回 {"ok":True,"mode":...,"speed":...,"realtime":{...}}。
        参数非法 / 板子不可达 / 非 200 时抛 FanboardError。
        """
        self._require_channel()
        mode = (mode or "").strip().lower()
        if mode not in ("auto", "manual"):
            raise FanboardError(f"不支持的风扇模式: {mode}（应为 auto 或 manual）")

        if mode == "manual":
            if speed is None:
                raise FanboardError("手动模式必须指定风速 value（0-100）")
            try:
                speed = int(speed)
            except (TypeError, ValueError):
                raise FanboardError(f"风速应为整数: {speed!r}")
            if not (FAN_SPEED_MIN <= speed <= FAN_SPEED_MAX):
                raise FanboardError(f"风速需在 {FAN_SPEED_MIN}-{FAN_SPEED_MAX} 之间")

        # 组装 thermal 载荷：实测每次 PUT 都带完整默认块，仅 fan_mode/manual_duty 变化
        thermal = dict(self.thermal_defaults())
        thermal["fan_mode"] = mode
        if mode == "manual":
            thermal["manual_duty"] = {self.fan_id: speed}
        else:
            thermal.pop("manual_duty", None)

        st, _ = self._http("PUT", "/api/config/thermal", thermal)
        if st != 200:
            raise FanboardError(f"FanBoard thermal draft 更新失败 (HTTP {st})")
        st2, apply_obj = self._http("POST", "/api/actions/apply", {"sections": ["thermal"]})
        if st2 != 200:
            raise FanboardError(f"FanBoard 配置应用失败 (HTTP {st2})")

        # 记录并读回实时状态做实底
        self.state["fanboard"] = {
            "mode": mode, "speed": speed if mode == "manual" else None,
            "ts": time.time(), "ok": True,
        }
        realtime = {}
        try:
            realtime = self.fetch_realtime()
        except FanboardError:
            pass
        return {"ok": True, "mode": mode,
                "speed": speed if mode == "manual" else None,
                "realtime": realtime}

    def _require_channel(self) -> None:
        """控制类操作要求已配置板子地址，否则抛清晰错误。"""
        if not self.enabled:
            raise FanboardError("FanBoard 上报未启用（fanboard.enabled=false）")
        if not self.base_url:
            raise FanboardError("未配置 FanBoard 地址（fanboard.base_url）。")

    # ---- 实时状态读取 ----
    def fetch_realtime(self) -> dict:
        """读取板子实时诊断 GET /api/realtime（含 fans[]/control/hosts）。

        板子不可达时抛 FanboardError。
        """
        st, obj = self._http("GET", "/api/realtime")
        if st != 200:
            raise FanboardError(f"FanBoard 实时状态读取失败 (HTTP {st})")
        self._fan_state_cache = obj
        self._fan_state_at = time.time()
        return obj

    def poll_fetch_nonblocking(self) -> None:
        """非阻塞刷新板子实时状态缓存：立即返回，不阻塞采集主循环。

        板子 HTTP 响应可能慢（数秒）。若让采集主循环同步等待，会显著拉长
        整个采集周期（表现为仪表盘刷新变慢）。这里起一个 daemon 线程执行
        fetch_realtime，用锁避免与上一次仍在途的拉取重叠；命中失败静默跳过。
        """
        if not self._fetch_lock.acquire(blocking=False):
            return  # 上一次拉取仍在途中，本轮跳过，避免重叠
        def _run():
            try:
                self.fetch_realtime()
            except Exception:  # noqa: BLE001 - 板子故障静默降级
                pass
            finally:
                self._fetch_lock.release()
        threading.Thread(target=_run, daemon=True).start()

    def fan_state(self) -> dict:
        """返回当前风扇运行状态（优先用缓存,必要时才同步读板子）。

        ⚠️ 必须优先用 `_fan_state_cache`：前端每个轮询周期都会调这个接口，
        旧实现每次都同步 `fetch_realtime()`（板子慢时数秒、掉线时等到 timeout），
        等于把采集线程绑在板子上。采集循环已通过 `poll_fetch_nonblocking()`
        每 poll_interval_s 后台刷新缓存，这里只在缓存过期/为空时才同步补一次。
        """
        if not self.enabled or not self.base_url:
            return {"mode": "unknown", "speed": None, "manual_speed": None,
                    "commandable": False}
        rt = self._fan_state_cache
        age = time.time() - self._fan_state_at
        if not rt or age > self._fan_state_ttl:
            try:
                rt = self.fetch_realtime()
            except FanboardError:
                rt = self._fan_state_cache or {}
        fans = rt.get("fans") or []
        # fan_id 形如 "fan1" / "1"，板子 fans[] 的 fan 字段是数字
        try:
            fid_int = int(self.fan_id.replace("fan", "") or -1)
        except (AttributeError, ValueError):
            fid_int = -1

        def _fan_no(f) -> int:
            """板子给的 fan 字段不保证是数字（可能是 "fan1"/None）→ 解析失败当 -1。"""
            try:
                return int(f.get("fan", -1))
            except (TypeError, ValueError):
                return -1

        target = next((f for f in fans if _fan_no(f) == fid_int), None)
        if target is not None:
            return {
                "mode": target.get("mode", "unknown"),
                "speed": target.get("duty"),
                "manual_speed": target.get("manual_duty"),
                "commandable": True,
                "server_fan_count": len(fans),
            }
        mem = self.state.get("fanboard") or {}
        return {
            "mode": mem.get("mode", "unknown"),
            "speed": mem.get("speed"),
            "manual_speed": None,
            "commandable": bool(self.enabled and self.base_url),
        }

    # ---- 聚合上报（供 /api/fanboard/status 被板子轮询） ----
    def build_message(self) -> str:
        """把 state 中多台设备聚合为 fanboard_agent 兼容协议 JSON 字符串。"""
        vllm_state = self.state.get("vllm") or {}
        hosts: list[dict] = []
        seen: set[tuple] = set()
        for d in self.cfg.get("devices", []):
            did = d["id"]
            label = self.device_map().get(did, "B")
            dev_data = (self.state.get("devices") or {}).get(did) or {}
            entry = device_status(label, d, dev_data.get("data"), vllm_state)
            key = (label, entry.get("ip", ""), entry.get("cpu"))
            if entry.get("ip"):
                if key in seen or (label, entry.get("ip", "")) in {
                    (h.get("host"), h.get("ip", "")) for h in hosts}:
                    continue
            seen.add(key)
            hosts.append(entry)
        return json.dumps({"type": "hosts", "hosts": hosts}, ensure_ascii=False)

    def close(self) -> None:
        """HTTP 无长连接，无需清理。保留接口一致性。"""
