"""可热重载的运行配置与采集器容器。

PUT 配置时重建该 Runtime（新 collectors、新 generation），后台采集循环每轮
检查 generation，变化则改用新 Runtime——实现"保存后热应用"而无需重启进程。
"""
from __future__ import annotations

import threading
import time
import uuid
from collections import deque

from .collector import DeviceCollector
from .store import MetricsStore, SQLiteStore
from .control import TaskManager
from .fanboard import FanboardReporter


class Runtime:
    def __init__(self, cfg: dict):
        self.cfg: dict = cfg
        self.generation: int = 0
        self.state: dict = self._init_state(cfg)
        self.store = MetricsStore(int(cfg.get("history_points", 600)))
        self.persist = SQLiteStore(
            cfg.get("storage", {}).get("db_path", "data/metrics.db"),
            retention_days=cfg.get("storage", {}).get("retention_days", 0),
        )
        self.tasks = TaskManager()
        self.cfg_path = None
        self._ssb = None
        self.collectors = self._init_collectors(cfg)
        self.last_power_check = 0.0
        self.fanboard = FanboardReporter(cfg, self.state)

    def _init_collectors(self, cfg) -> dict:
        ssh_cfg = cfg.get("ssh", {})
        return {d["id"]: DeviceCollector(d, ssh_cfg) for d in cfg.get("devices", [])}

    @staticmethod
    def _init_state(cfg) -> dict:
        return {
            "devices": {
                d["id"]: {"id": d["id"], "name": d["name"], "role": d["role"],
                          "alias": d.get("alias", ""), "mgmt_ip": d.get("mgmt_ip", ""),
                          "online": False, "power_auth": False, "data": None, "error": None}
                for d in cfg.get("devices", [])
            },
            "vllm": {"reachable": False, "error": "尚未采集"},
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
        return int(self.cfg.get("collect_interval", 5))

    def reload(self, new_cfg: dict) -> None:
        """热应用新配置：重建 state/collectors，generation+1。"""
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
        self.store = MetricsStore(int(new_cfg.get("history_points", 600)))
        # 持久化存储：沿指向原文件（不改路径），仅刷新保留天数
        self.persist.retention_days = int(
            new_cfg.get("storage", {}).get("retention_days", 0) or 0)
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
