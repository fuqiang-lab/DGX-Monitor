"""历史指标环形缓冲：按 (设备, 指标名) 保存带时间戳的序列，供前端图表。"""
from __future__ import annotations

import sqlite3
import threading
import time
from collections import deque
from pathlib import Path


_CLEANUP_CHUNK = 50_000
#: 单轮清理最多删除的行数（分块提交，中断只回滚一块）
_CLEANUP_MAX_ROWS = 500_000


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


# 已知指标名（用于历史查询/导出页的白名单校验，避免任意 metric 注入查询）
# 动态前缀指标由 app._is_known_metric 另行放行：net_*、disk_pct_*
#
# 命名口径跟随 sparkDash 采集域（见 collector.parse_probe 的返回结构）：
#   cpu_*      ← cpu.{usage,temperature,draw}
#   gpu_*      ← gpu.{usage,temperature,power,vram,throttle}
#   mem_*      ← ram.{percentage,used,total}
#   umem_*     ← unifiedMemory.*（GB10 共享 HBM 池）
#   disk_*     ← storage[]（挂载点维度走动态 disk_pct_<挂载点>）
#   net_rx/tx  ← network.interfaces[]（动态前缀 net_*）
KNOWN_METRICS = {
    # CPU
    "cpu_pct", "cpu_temp", "cpu_power", "cpu_temp_acpitz",
    # GPU
    "gpu_util", "gpu_temp", "gpu_power", "gpu_power_limit", "gpu_power_system",
    "gpu_vram_pct", "gpu_vram_used", "gpu_vram_total", "gpu_sm_clock_pct",
    # 内存 / 统一内存
    "mem_pct", "mem_used", "mem_total",
    "umem_pct", "umem_gpu", "umem_cpu", "umem_used", "umem_available",
    # 存储 / 网络（聚合值；分挂载点/分网卡为动态前缀）
    "disk_read_bps", "disk_write_bps",
    # 风扇 / 显存分配失败计数
    "fan_rpm", "nv_err",
    # vLLM
    "vllm_running", "vllm_waiting", "gen_rate", "prefill_rate",
    "vllm_kv_cache", "vllm_prefix_hit", "vllm_ttft",
}


class SQLiteStore:
    """持久化历史指标（单文件 SQLite）。

    与内存 MetricsStore 并行：后者服务实时图表，本类负责长期落盘供后期分析。
    - 表 metrics(ts, device_id, metric, value)，主键 (ts, device_id, metric) 防重复写入
    - 保留策略：retention_days>0 时按天清理过期行；0 表示永久保存
    - 线程安全：内部串行化写入；清理低频执行（默认每 6 小时一次）
    """

    def __init__(self, db_path: str | Path, retention_days: int = 0,
                 cleanup_every_sec: int = 6 * 3600):
        self.db_path = str(db_path)
        self.retention_days = int(retention_days or 0)
        self._cleanup_every = int(cleanup_every_sec)
        self._next_cleanup = 0.0
        self._lock = threading.Lock()
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        # 写入被其他连接短暂占用时最多等待 10s，降低 'database is locked' 上抛概率
        self._conn.execute("PRAGMA busy_timeout=10000")
        # 注意：不使用 WAL 模式（PRAGMA journal_mode=WAL）。本应用在 Windows 上
        # 通过 Docker bind mount 把 data/ 挂载到 NTFS 文件系统，WAL 依赖 -shm
        # 共享内存与跨进程文件锁，在 NTFS 挂载上会残留不可释放的写锁，导致
        # 后续写入抛出 'database is locked'。SQLite 默认的 rollback journal
        # 模式不依赖 shm 锁，对单采集进程足够可靠。
        self._conn.execute(
            "PRAGMA journal_mode=DELETE"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS metrics ("
            " ts INTEGER NOT NULL,"
            " device_id TEXT NOT NULL,"
            " metric TEXT NOT NULL,"
            " value REAL NOT NULL,"
            " PRIMARY KEY (ts, device_id, metric)) WITHOUT ROWID"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_metrics_lookup "
            "ON metrics (device_id, metric, ts)"
        )
        self._conn.commit()

    def append(self, device_id: str, metric: str, value: float | None) -> None:
        if value is None:
            return
        # 用毫秒时间戳存储，避免同秒多次采样被主键去重；查询接口统一转回秒
        now = int(time.time() * 1000)
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO metrics (ts, device_id, metric, value) "
                "VALUES (?,?,?,?)",
                (now, device_id, metric, float(value)),
            )
            self._conn.commit()
            self._maybe_cleanup(int(time.time()))

    def append_many(self, rows) -> int:
        """批量写入一批指标值（单事务、单次 commit）。

        rows 为可迭代的 (device_id, metric, value) 三元组，value 为 None 的
        项被跳过。返回实际写入的行数。

        **为什么需要它**：采集每轮要写「设备数 × 指标数」个值（3 台 × ~30
        指标 ≈ 90 个）。逐个调 append() 会执行 90 次 commit，实测 1.84ms/行；
        合并成单事务后 0.02ms/行，**快约 93 倍**。在 Docker 绑定挂载（NTFS）
        上单次 commit 还要同步文件系统元数据，差距会更明显。

        同一批内所有行共用同一个时间戳，与本项目「一轮采集 = 一个采样点」
        的语义一致（同轮各指标本就同一时刻）。
        """
        items = [(d, m, float(v)) for d, m, v in rows if v is not None]
        if not items:
            return 0
        now = int(time.time() * 1000)
        with self._lock:
            self._conn.executemany(
                "INSERT OR IGNORE INTO metrics (ts, device_id, metric, value) "
                "VALUES (?,?,?,?)",
                [(now, d, m, v) for d, m, v in items],
            )
            self._conn.commit()
            self._maybe_cleanup(int(time.time()))
        return len(items)

    def _maybe_cleanup(self, now: int) -> None:
        """按保留期清理过期行（分块删除，见 _CLEANUP_CHUNK）。

        原先是一条 `DELETE FROM metrics WHERE ts < ?` 一次性删掉全部过期行。
        当积压很大时（例如刚部署就继承了几千万行历史），这条语句要在一个
        事务里删掉整个库的绝大部分：耗时长、长时间持锁，一旦进程重启就全部
        回滚——于是过期行永远清不掉（实测线上库里 5 天保留期下积压了 29 天
        → 2.5GB）。改为每轮最多删 _CLEANUP_MAX_ROWS 行、每块独立提交，
        这样任何一次中断都只回滚一小块，清理由后续轮次继续推进。

        删除量本身也要有上限：清理是在采集写入路径上同步调用的，不能让它
        把一轮采集拖长。剩余积压留给下一轮（_cleanup_every 之后）。
        """
        if self.retention_days <= 0:
            return
        if now < self._next_cleanup:
            return
        self._next_cleanup = now + self._cleanup_every
        cutoff_ms = (now - self.retention_days * 86400) * 1000
        removed = 0
        while removed < _CLEANUP_MAX_ROWS:
            # 用完整主键 (ts,device_id,metric) 定位：ts 是毫秒时间戳且**不唯一**
            # （同一轮采集的所有指标共用同一 ts），只按 ts 删除会连其他设备的
            # 同刻数据一起删掉。DELETE 的内层 SELECT 用 LIMIT 限制单块大小。
            cur = self._conn.execute(
                "DELETE FROM metrics WHERE (ts, device_id, metric) IN ("
                " SELECT ts, device_id, metric FROM metrics"
                " WHERE ts < ? LIMIT ?)",
                (cutoff_ms, _CLEANUP_CHUNK),
            )
            self._conn.commit()
            n = cur.rowcount
            removed += n
            # 结束条件用「是否还有过期行」而非 rowcount < CHUNK：内层 SELECT 的
            # LIMIT 计的是候选行数，而主键完全匹配后 rowcount 可能略小，
            # 用它判断会提前退出、留下残留。
            if not self._conn.execute(
                    "SELECT 1 FROM metrics WHERE ts < ? LIMIT 1",
                    (cutoff_ms,)).fetchone():
                break
            if n == 0:
                break

    def series(self, device_id: str, metric: str,
               start_ts: int | None = None, end_ts: int | None = None,
               limit: int = 100000) -> list[list[float]]:
        """按时间范围查询，返回 [[ts, value], ...]（ts 为秒）。

        limit 截断的是**最近**的 N 个点，不是最早的 N 个：直接
        `ORDER BY ts ASC LIMIT n` 在数据量超过 n 时只会返回最老的一段，
        面板/导出看到的是「很久以前」的数据（历史页默认 100000 点时更容易
        在长保留期的库上踩到）。先按 ts DESC 取 n 条，再按 ASC 排回来。
        """
        sql = "SELECT ts, value FROM metrics WHERE device_id=? AND metric=?"
        args: list = [device_id, metric]
        if start_ts is not None:
            sql += " AND ts >= ?"
            args.append(int(start_ts) * 1000)
        if end_ts is not None:
            sql += " AND ts <= ?"
            args.append(int(end_ts) * 1000)
        sql = (f"SELECT ts, value FROM ({sql} ORDER BY ts DESC LIMIT ?) "
               "ORDER BY ts ASC")
        args.append(int(limit))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [[ts / 1000.0, v] for ts, v in rows]

    def device_list(self, metric: str | None = None) -> list[str]:
        """列出有持久化数据的设备 id（可按指标过滤）。"""
        sql = "SELECT DISTINCT device_id FROM metrics"
        args: list = []
        if metric:
            sql += " WHERE metric=?"
            args.append(metric)
        with self._lock:
            return [r[0] for r in self._conn.execute(sql, args).fetchall()]

    def metric_list(self) -> list[str]:
        """列出已持久化的指标名。"""
        with self._lock:
            return [r[0] for r in self._conn.execute(
                "SELECT DISTINCT metric FROM metrics").fetchall()]

    def count(self) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM metrics").fetchone()[0]

    def clear(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM metrics")
            self._conn.commit()

    def close(self) -> None:
        """关闭底层连接（热应用切换 db_path / 进程退出时调用）。"""
        with self._lock:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001 - 已关闭/已损坏都不影响退出
                pass
