"""一次性清理 data/metrics.db：删除孤儿设备行与保留期外的过期行，然后 VACUUM。

按用户确认：数据已无用，不需要备份。

关键技术点（都由 validate 脚本发现并验证）：
- 用**完整主键 (ts, device_id, metric)** 定位待删行。ts 是毫秒时间戳且不唯一
  （同一轮采集的所有指标共用同一 ts），只按 `ts IN (...)` 删会误删其他设备
  同刻的数据，并且会提前判定完成而留下残留。
- 循环终止条件看「是否还有候选行」，不看 rowcount < LIMIT（主键完全匹配后
  rowcount 可能略小于 LIMIT，会导致提前退出）。
- 分块提交（每块 20 万行）：单事务删 2900 万行会长时间持锁且中断即全回滚，
  这正是过期行堆积的原因。
- 删除后 VACUUM 才真正回收磁盘（DELETE 只把页标为空闲，文件不缩小）。
"""
import json
import os
import sqlite3
import time

DB = "data/metrics.db"
CHUNK = 200_000


def main():
    cfg = json.load(open("config.json", encoding="utf-8"))
    live = [d["id"] for d in cfg["devices"]]
    ret_days = int(cfg.get("storage", {}).get("retention_days", 0) or 0)

    print("清理前大小: %.1f MB" % (os.path.getsize(DB) / 1024 / 1024))
    c = sqlite3.connect(DB)
    c.execute("PRAGMA busy_timeout=120000")

    before = c.execute("SELECT COUNT(*) FROM metrics").fetchone()[0]
    print("清理前行数: %d" % before)
    print("config 在用设备: %s ; retention_days=%d" % (live, ret_days))
    print()

    deleted_total = 0

    # ── 1) 孤儿设备（历史上改过名的设备，不再被采集）──────────────────
    all_devs = [r[0] for r in c.execute("SELECT DISTINCT device_id FROM metrics")]
    orphans = [d for d in all_devs if d not in live]
    for dev in orphans:
        n_before = c.execute(
            "SELECT COUNT(*) FROM metrics WHERE device_id=?", (dev,)).fetchone()[0]
        done = 0
        while True:
            cur = c.execute(
                "DELETE FROM metrics WHERE (ts, device_id, metric) IN ("
                " SELECT ts, device_id, metric FROM metrics"
                " WHERE device_id=? LIMIT ?)", (dev, CHUNK))
            c.commit()
            done += cur.rowcount
            if not c.execute(
                    "SELECT 1 FROM metrics WHERE device_id=? LIMIT 1", (dev,)).fetchone():
                break
        deleted_total += done
        print("  孤儿设备 %-12s 删除 %8d 行 (原 %d)" % (dev, done, n_before))

    # ── 2) 保留期外的过期行 ───────────────────────────────────────────
    if ret_days > 0:
        cutoff_ms = int((time.time() - ret_days * 86400) * 1000)
        n_exp = c.execute("SELECT COUNT(*) FROM metrics WHERE ts < ?",
                          (cutoff_ms,)).fetchone()[0]
        print("  过期行（>%d 天）: %d，开始分块删除…" % (ret_days, n_exp))
        done = 0
        t0 = time.perf_counter()
        while True:
            cur = c.execute(
                "DELETE FROM metrics WHERE (ts, device_id, metric) IN ("
                " SELECT ts, device_id, metric FROM metrics"
                " WHERE ts < ? LIMIT ?)", (cutoff_ms, CHUNK))
            c.commit()
            done += cur.rowcount
            if done and done % (CHUNK * 20) == 0:
                print("    已删 %d / ~%d (%.0fs)"
                      % (done, n_exp, time.perf_counter() - t0))
            if not c.execute("SELECT 1 FROM metrics WHERE ts < ? LIMIT 1",
                             (cutoff_ms,)).fetchone():
                break
        deleted_total += done
        print("  过期行共删除 %d 行，耗时 %.0fs" % (done, time.perf_counter() - t0))

    after = c.execute("SELECT COUNT(*) FROM metrics").fetchone()[0]
    print()
    print("清理后行数: %d (删除 %d)" % (after, before - after))
    print("各设备剩余:")
    for dev, n in c.execute(
            "SELECT device_id, COUNT(*) FROM metrics GROUP BY device_id"):
        print("   %-14s %9d" % (dev, n))
    c.close()

    print()
    size_mb = os.path.getsize(DB) / 1024 / 1024
    print("VACUUM 回收磁盘空间（当前 %.1f MB，库越大越慢）…" % size_mb)
    t0 = time.perf_counter()
    c = sqlite3.connect(DB)
    c.execute("PRAGMA busy_timeout=900000")
    c.execute("VACUUM")
    c.close()
    print("VACUUM 完成，耗时 %.0fs" % (time.perf_counter() - t0))
    print("清理后大小: %.1f MB" % (os.path.getsize(DB) / 1024 / 1024))


if __name__ == "__main__":
    main()