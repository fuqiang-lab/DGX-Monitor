"""历史指标环形缓冲：按 (设备, 指标名) 保存带时间戳的序列，供前端图表。"""
from __future__ import annotations

import threading
import time
from collections import deque


class MetricsStore:
    def __init__(self, max_points: int = 600):
        self._max = max_points
        self._data: dict[tuple[str, str], deque] = {}
        self._lock = threading.Lock()

    def append(self, device_id: str, metric: str, value: float | None) -> None:
        if value is None:
            return
        key = (device_id, metric)
        with self._lock:
            buf = self._data.get(key)
            if buf is None:
                buf = deque(maxlen=self._max)
                self._data[key] = buf
            buf.append((time.time(), float(value)))

    def series(self, device_id: str, metric: str) -> list[list[float]]:
        """返回 [[ts, value], ...] 供 ECharts 使用。"""
        key = (device_id, metric)
        with self._lock:
            buf = self._data.get(key)
            if not buf:
                return []
            return [[ts, v] for ts, v in buf]
