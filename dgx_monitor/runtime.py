"""可热重载的运行配置与采集器容器。

PUT 配置时重建该 Runtime（新 collectors、新 generation），后台采集循环每轮
检查 generation，变化则改用新 Runtime——实现"保存后热应用"而无需重启进程。
"""
from __future__ import annotations

import math
import threading
import time
import uuid
from collections import deque

from .collector import DeviceCollector
from .store import MetricsStore, SQLiteStore
from .control import TaskManager
from .fanboard import FanboardReporter
from .alerts import AlertTracker


class Runtime:
    def __init__(self, cfg: dict):
        self.cfg: dict = cfg
        self.generation: int = 0
        self.state: dict = self._init_state(cfg)
        self.store = MetricsStore(self._history_points(cfg))
        self.persist = SQLiteStore(
            cfg.get("storage", {}).get("db_path", "data/metrics.db"),
            retention_days=cfg.get("storage", {}).get("retention_days", 0),
        )
        self.tasks = TaskManager()
        # 告警生命周期跨轮次维护；热重载时**保留**（见 reload），否则保存一次配置
        # 就会把「已持续 20 分钟」的告警重置成刚出现。
        self.alerts = AlertTracker()
        self.cfg_path = None
        self._ssb = None
        self.collectors = self._init_collectors(cfg)
        self.last_power_check = 0.0
        self.fanboard = FanboardReporter(cfg, self.state)

    @staticmethod
    def _history_points(cfg: dict) -> int:
        """内存环缓冲长度（至少 10）。手改配置成非数字时回退默认，避免启动即崩。"""
        try:
            return max(10, int(cfg.get("history_points", 600)))
        except (TypeError, ValueError):
            return 600

    def _init_collectors(self, cfg) -> dict:
        ssh_cfg = cfg.get("ssh", {})
        vllm_cfg = cfg.get("vllm", {})
        # 缺 id 的设备直接跳过：手改 config.json 不走 PUT 校验，一个坏条目
        # 不该让整个 Runtime 构造失败（那样连面板都打不开）。
        return {d["id"]: DeviceCollector(d, ssh_cfg, vllm_cfg)
                for d in (cfg.get("devices") or []) if d.get("id")}

    @staticmethod
    def _init_state(cfg) -> dict:
        devices: dict[str, dict] = {}
        for d in cfg.get("devices") or []:
            did = d.get("id")
            if not did:
                continue
            alias = d.get("alias") if isinstance(d.get("alias"), str) else ""
            name = d.get("name") if isinstance(d.get("name"), str) else ""
            role = d.get("role") if isinstance(d.get("role"), str) else ""
            # 一律 .get + 兜底：历史上这里用 d["name"]/d["role"] 下标取值，
            # 手改配置少写一个键就会让 create_app 直接抛 KeyError。
            devices[did] = {
                "id": did, "name": name or alias or did, "role": role or "worker",
                "alias": alias, "mgmt_ip": d.get("mgmt_ip", ""),
                # power_auth=None 表示「尚未探测」——探测已挪到后台线程，
                # 初值不能用 False，否则启动瞬间会误报「电源未授权」。
                "online": False, "power_auth": None, "data": None, "error": None,
            }
        return {
            "devices": devices,
            "vllm": {"reachable": False, "error": "尚未采集"},
            # 当前运行的推理服务身份（由 /api/vllm/services 的发现结果写入）：
            # 面板标题要显示「正在运行的 LLM 服务名」，而不是写死某个引擎名。
            "service": {"unit": "", "name": "", "label": "", "model": ""},
            # 报警快照由 _tick 末尾写入；初值给空集合，保证首屏 /api/overview
            # 结构稳定（前端不必做 undefined 判断）。
            "alerts": {"active": [], "resolved": [],
                       "counts": {"critical": 0, "warn": 0, "info": 0, "total": 0},
                       "updated": 0},
            "started": time.time(),
        }

    @property
    def devices_cfg(self) -> list[dict]:
        return self.cfg.get("devices", [])

    @property
    def ssh_cfg(self) -> dict:
        return self.cfg.get("ssh", {})

    @property
    def vllm_cfg(self) -> dict:
        return self.cfg.get("vllm", {})

    @property
    def interval(self) -> int:
        """采集间隔（秒，至少 1）。

        用 round 而不是 int：`collect_interval: 2.5` 被 `int()` 截成 2 属静默
        丢精度。配置被手改成非数字时回退默认值——绝不能让后台采集循环因为
        一次属性解析失败而退出（那样面板会永久停在旧数据）。
        """
        try:
            # floor(x+0.5) 而非 round()：round 是银行家舍入（round(2.5)==2），
            # 把 2.5s 配成 2s 与直觉相反；这里一律四舍五入。
            return max(1, int(math.floor(float(self.cfg.get("collect_interval", 5)) + 0.5)))
        except (TypeError, ValueError):
            return 5

    def reload(self, new_cfg: dict) -> None:
        """热应用新配置：重建 state/collectors，generation+1。

        刻意**保留** `self.tasks`、`self.persist` 与 `self.alerts`：热应用不该让
        正在跑/刚失败的任务记录凭空消失，不该在每次保存时泄漏一个 SQLite 连接，
        也不该把「已持续 N 分钟的告警」重置成刚出现。
        旧实现是 `set_runtime(Runtime(new_cfg))`，两者都会发生（见 app.py 的
        api_config_save 注释），现已改为调用本方法。
        """
        # 关闭旧 FanBoard 上报连接，随新 config 重建
        try:
            if getattr(self, "fanboard", None) is not None:
                self.fanboard.close()
        except Exception:  # noqa: BLE001 - 关闭失败不影响热应用
            pass
        new_state = self._init_state(new_cfg)
        new_collectors = self._init_collectors(new_cfg)
        self.cfg = new_cfg
        self.state = new_state
        self.collectors = new_collectors
        self.store = MetricsStore(self._history_points(new_cfg))
        # 持久化存储：路径不变则沿用原连接（只刷新保留天数）；变了才换连接
        storage = new_cfg.get("storage") or {}
        retention = int(storage.get("retention_days", 0) or 0)
        new_db_path = storage.get("db_path", "data/metrics.db")
        if str(getattr(self.persist, "db_path", "")) != str(new_db_path):
            old_persist = self.persist
            self.persist = SQLiteStore(new_db_path, retention_days=retention)
            try:
                old_persist.close()
            except Exception:  # noqa: BLE001
                pass
        else:
            self.persist.retention_days = retention
        self.last_power_check = 0.0
        self.fanboard = FanboardReporter(new_cfg, self.state)
        self.generation += 1


# 全局唯一的运行容器（进程级）。create_app 初始化并持有引用。
_runtime: Runtime | None = None
_runtime_lock = threading.Lock()


def get_runtime() -> Runtime | None:
    with _runtime_lock:
        return _runtime


def set_runtime(rt: Runtime) -> None:
    global _runtime
    with _runtime_lock:
        _runtime = rt
