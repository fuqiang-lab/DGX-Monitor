"""采集循环的韧性测试：超时保护、故障隔离、批量写入（离线，无真实 SSH）。

这些用例锁死的是「单台设备/单个子系统卡住不能拖垮整轮采集」这一前提：
改造前 _tick 用的是 `with ThreadPoolExecutor(...)`（退出时 shutdown(wait=True))
且 fut.result() 没有超时，任何一台设备 SSH 挂起都会让整轮等到 command_timeout
（默认 90s）——现象就是「所有设备一起卡住、面板长时间不刷新」。
"""
from __future__ import annotations

import threading
import time

import pytest

import app as app_mod


@pytest.fixture
def flask_app(tmp_path):
    cfg = tmp_path / "config.json"
    ret = tmp_path / "data" / "metrics.db"
    cfg.write_text("""
    {
      "listen": {"host": "127.0.0.1", "port": 5099},
      "ssh": {"connect_timeout": 3, "batch_mode": true, "command_timeout": 10},
      "collect_interval": 2,
      "history_points": 100,
      "storage": {"db_path": "%s", "retention_days": 0},
      "devices": [
        { "id": "spark01", "alias": "DGX-Spark01", "name": "s1", "role": "head",   "mgmt_ip": "192.168.0.86" },
        { "id": "spark02", "alias": "DGX-Spark02", "name": "s2", "role": "worker", "mgmt_ip": "192.168.0.84" }
      ],
      "vllm": {
        "api_base": "http://192.168.0.86:8888",
        "api_key": "k", "model": "m", "head_device": "spark01",
        "service": "dspark-vllm.service", "container_name": "c"
      }
    }
    """ % str(ret).replace("\\", "\\\\"), encoding="utf-8")
    app = app_mod.create_app(str(cfg), start_loop=False)
    app.config["TESTING"] = True
    yield app
    app_mod.set_runtime(None)


def _ok_status(_cfg=None, *a, **k):
    return {"reachable": True, "health": 200, "version": "v", "model": "m",
            "metrics": {"generation_tokens_total": 1.0, "running": 1.0},
            "source": "lan", "error": "", "ts": time.time()}


def test_slow_device_does_not_block_others(flask_app, monkeypatch):
    """一台设备卡住时，其余设备仍必须完成采集（故障隔离）。"""
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status", _ok_status)
    rt = app_mod.get_runtime()

    order: list[str] = []

    def fake_collect(collector, timeout=None):
        did = collector.device_id
        if did == "spark01":
            time.sleep(30)          # 模拟卡死的设备
            order.append(did)
            return {"online": True}
        order.append(did)
        return {"online": True, "cpu": {"usage": 1.0}}

    monkeypatch.setattr(app_mod, "_collect_device", fake_collect)

    start = time.time()
    app_mod._tick()
    elapsed = time.time() - start

    # interval=2 => budget = max(10, 2*2) = 10s；绝不能等到 30s（卡住的时长）
    assert elapsed < 20, "整轮被卡住的设备拖住了（耗时 %.1fs）" % elapsed
    assert "spark02" in order, "正常设备应已完成采集"
    state = rt.state["devices"]
    # 卡住的设备本轮标为离线并带明确原因，而不是让整轮无结果
    assert state["spark01"]["online"] is False
    assert "超时" in (state["spark01"].get("error") or "")
    # 未卡住的设备必须成功
    assert state["spark02"]["online"] is True


def test_tick_discards_results_when_config_reloaded(flask_app, monkeypatch):
    """采集期间热重载：本轮结果必须丢弃，不能写进刚替换的新 state。

    回归：_tick 开头缓存了 `state = rt.state`，而 PUT /api/config 会**替换**
    rt.state。保存那一刻正在跑的这轮会把设备结果/alerts/vllm 全写进即将被
    丢弃的旧对象——表现为「保存后一屏空白 / 告警消失一个周期」。
    """
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status", _ok_status)
    rt = app_mod.get_runtime()

    def reload_then_collect(collector, timeout=None):
        rt.reload(dict(rt.cfg))     # 模拟保存配置：state/collectors 全换新
        return {"online": True, "cpu": {"usage": 1.0}}

    monkeypatch.setattr(app_mod, "_collect_device", reload_then_collect)
    app_mod._tick()

    state = rt.state
    assert all(not d["online"] for d in state["devices"].values()), \
        "旧配置的采集结果不该发布到新 state"
    assert rt.store.series("spark01", "cpu_pct") == []
    # vLLM 段同样整轮跳过（fetch_status 未调用，仍是初始占位）
    assert state["vllm"].get("reachable") is False


def test_device_exception_is_isolated(flask_app, monkeypatch):
    """单台采集抛异常不能影响其他设备。"""
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status", _ok_status)
    rt = app_mod.get_runtime()

    def fake_collect(collector, timeout=None):
        if collector.device_id == "spark01":
            raise RuntimeError("boom")
        return {"online": True, "cpu": {"usage": 2.0}}

    monkeypatch.setattr(app_mod, "_collect_device", fake_collect)
    app_mod._tick()
    state = rt.state["devices"]
    assert state["spark01"]["online"] is False
    assert "boom" in (state["spark01"].get("error") or "")
    assert state["spark02"]["online"] is True


def test_vllm_timeout_keeps_previous_status(flask_app, monkeypatch):
    """推理服务状态采集超时时应沿用上一轮结论，不能把面板刷成离线。"""
    rt = app_mod.get_runtime()
    monkeypatch.setattr(app_mod, "_collect_device",
                        lambda c, timeout=None: {"online": True, "cpu": {"usage": 1.0}})

    # 首轮：正常
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status", _ok_status)
    app_mod._tick()
    assert rt.state["vllm"]["reachable"] is True

    # 次轮：fetch_status 卡住（远超 interval=2 的预算）
    def hang(*a, **k):
        time.sleep(30)
        return _ok_status()

    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status", hang)
    start = time.time()
    app_mod._tick()
    elapsed = time.time() - start
    # vLLM 的预算同样有下限 3s；绝不能等到 30s
    assert elapsed < 20, "vLLM 采集超时未生效（耗时 %.1fs）" % elapsed
    # 沿用上次结果：仍然可达，且带超时提示
    assert rt.state["vllm"]["reachable"] is True
    assert "超时" in (rt.state["vllm"].get("error") or "")


def test_vllm_timeout_without_previous_marks_unreachable(flask_app, monkeypatch):
    """首轮就超时时，没有可沿用的结论，应显式标为不可达而非留空。"""
    rt = app_mod.get_runtime()
    monkeypatch.setattr(app_mod, "_collect_device",
                        lambda c, timeout=None: {"online": True, "cpu": {"usage": 1.0}})
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status",
                        lambda *a, **k: (time.sleep(30), _ok_status())[1])
    app_mod._tick()
    assert rt.state["vllm"]["reachable"] is False
    assert rt.state["vllm"].get("error")


def test_tick_writes_metrics_to_both_stores(flask_app, monkeypatch):
    """一轮采集后，内存环缓冲与 SQLite 都必须拿到数据（批量写入路径）。"""
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status", _ok_status)
    rt = app_mod.get_runtime()
    monkeypatch.setattr(app_mod, "_collect_device", lambda c, timeout=None: {
        "online": True,
        "cpu": {"usage": 42.0, "temperature": 50.0, "draw": 5.0, "tdp": 65},
        "gpu": {"usage": 30.0, "temperature": 45.0,
                "power": {"draw": 20.0, "limit": 60.0},
                "vram": {"used": 1, "total": 2, "percentage": 50.0},
                "processes": []},
        "ram": {"used": 1, "total": 2, "percentage": 25.0},
        "unifiedMemory": {"total": 128, "gpuUsed": 1, "cpuUsed": 1, "used": 2,
                          "available": 126, "percentage": 2.0, "oomRisk": "low",
                          "bandwidth": {"current": 0.0, "peak": 400.0}},
        "storage": [{"label": "/", "percentage": 42.0, "used": 1, "total": 2}],
        "network": {"interfaces": [], "primaryInterface": None,
                    "linkSpeedMbps": None, "wolMac": ""},
        "sys": {"hostname": "h", "uptime": "u", "load": "0", "cores": 20},
        "hardware": {"temps": {}, "fan": None},
        "services": {"vllm_active": None, "sudo_ok": True, "containers": []},
        "procs": [],
    })

    app_mod._tick()

    # 内存 store
    assert rt.store.series("spark01", "cpu_pct"), "内存环缓冲未写入"
    # SQLite（批量路径）与内存口径必须一致
    assert rt.persist.series("spark01", "cpu_pct"), "SQLite 未写入"
    assert rt.persist.series("spark01", "cpu_temp")[-1][1] == 50.0
    assert rt.persist.series("spark01", "mem_pct")[-1][1] == 25.0
    # 动态磁盘指标（disk_pct_root）
    assert rt.persist.series("spark01", "disk_pct_root")[-1][1] == 42.0


def test_tick_tolerates_device_missing_from_state(flask_app, monkeypatch):
    """state 里缺某台设备时，该台应被补建，且不能连累其后的设备。

    回归用例：_tick 原先先对 state["devices"][did] 下标赋值、之后才判断
    `if did not in state["devices"]`，顺序颠倒。一旦 state 与 devices_cfg
    不一致（热重载/设备集合变动），第一台就抛 KeyError，整个 for 循环中断——
    现象是「一批设备永远不刷新」，很容易被误判成设备离线。
    """
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status", _ok_status)
    rt = app_mod.get_runtime()
    # 模拟不一致：把第一台从 state 里摘掉（state 会少 spark01、多一个幽灵设备）
    rt.state["devices"].pop("spark01")
    rt.state["devices"]["ghost"] = {"id": "ghost", "name": "ghost", "role": "",
                                    "online": False, "power_auth": False,
                                    "data": None, "error": None}

    monkeypatch.setattr(app_mod, "_collect_device", lambda c, timeout=None: {
        "online": True, "cpu": {"usage": 1.0},
        "sys": {"hostname": c.device_id, "uptime": "u", "load": "0", "cores": 20},
    })

    app_mod._tick()   # 修复前这里抛 KeyError

    # 缺失的设备被补建并写入结果
    assert rt.state["devices"]["spark01"]["online"] is True, "缺失设备应被补建"
    assert rt.state["devices"]["spark01"]["status"]["health"] == "ok"
    # 关键是「后续设备仍被写入」——这正是原 bug 的受害面
    assert rt.state["devices"]["spark02"]["online"] is True, "后续设备被中途的 KeyError 连累"
    # 幽灵设备不应产生影响，更不应被误当成采集结果
    assert rt.state["devices"]["ghost"]["online"] is False


def test_collect_timeout_follows_tick_budget(flask_app, monkeypatch):
    """单台采集的命令超时必须服从本轮预算，而不是固定的 command_timeout。

    回归用例：_tick 只用 fut.result(timeout=...) 放弃等待，底层 ssh 进程
    仍按 command_timeout（默认 90s）继续跑。卡住的 ssh 因此跨轮累积，把
    线程/子进程越堆越多。修复后由 _submit_collect 把「本轮剩余时间」折算
    成**本次调用**的超时参数，命令会在本轮内自行超时并回收。
    """
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status", _ok_status)
    rt = app_mod.get_runtime()
    seen: list[int] = []

    def fake_collect(collector, timeout=None):
        # 记录本次采集实际使用的命令超时
        assert timeout is not None, "超时必须通过参数传入，不能改 collector.timeout"
        seen.append(timeout)
        return {"online": True, "cpu": {"usage": 1.0}}

    monkeypatch.setattr(app_mod, "_collect_device", fake_collect)

    app_mod._tick()

    # 测试配置 command_timeout=10、interval=2 ⇒ budget=max(10, 4)=10
    # 命令超时必须是「预算 - 余量」，因此严格小于配置的 10。
    # （若实现退化成直接用 collector.timeout，这里会拿到 10 而失败）
    assert seen, "采集未被调用"
    assert all(t < 10 for t in seen), f"命令超时未服从本轮预算，仍是配置值: {seen}"
    assert all(t >= 3 for t in seen), f"命令超时不应低于下限 3s: {seen}"
    # 共享的 collector.timeout 不能被改写（上一轮卡住的 worker 可能还在跑，
    # 两个线程同时改同一字段会互相覆盖）
    for c in rt.collectors.values():
        assert c.timeout == 10, "collector.timeout 被临时改写了（应改用参数传入）"


# ─── 电源授权探测必须异步 ────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _quiet_power_auth(monkeypatch):
    """默认把电源授权探测打桩成「立即放行」。

    它现在是后台线程：真机路径会发 SSH，单测里必须挡住（本项目测试要求全离线）。
    需要观察异步行为的用例在自己的函数体内再 patch 一次即可覆盖。
    """
    monkeypatch.setattr(app_mod, "check_power_auth", lambda d, s: True)
    with app_mod._power_probe_lock:
        app_mod._power_probe["running"] = False
        app_mod._power_probe["started"] = 0.0
    yield


def _wait_power_probe_idle(timeout: float = 3.0) -> None:
    """等后台探测线程收尾，避免用例之间互相污染。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        with app_mod._power_probe_lock:
            if not app_mod._power_probe["running"]:
                return
        time.sleep(0.02)


def test_power_auth_probe_never_blocks_tick(flask_app, monkeypatch):
    """电源授权探测不能出现在 _tick 的关键路径上。

    回归用例：它原本在 _tick 里**串行**跑（每台一条 `sudo -n -l`，超时 20s），
    链路一抖就把整轮采集卡成 3×20s——历史库实测 61.7 / 70.9s 的面板空档，
    同期页面完全不动。现在只触发后台线程，本轮的采集结果照常发布。
    """
    monkeypatch.setattr(app_mod.vllm_mod, "fetch_status", _ok_status)
    monkeypatch.setattr(app_mod, "_collect_device",
                        lambda c, timeout=None: {"online": True, "cpu": {"usage": 1.0}})

    calls: list[str] = []
    release = threading.Event()

    def slow_check(dev_cfg, ssh_cfg):
        calls.append(dev_cfg["id"])
        release.wait(10)          # 模拟探测卡住（真实环境里由 timeout 兜底）
        return True

    monkeypatch.setattr(app_mod, "check_power_auth", slow_check)
    rt = app_mod.get_runtime()
    rt.last_power_check = 0.0     # 让本轮触发探测

    start = time.time()
    app_mod._tick()
    elapsed = time.time() - start
    assert elapsed < 2.5, f"_tick 被电源授权探测拖住了（{elapsed:.1f}s）"

    # 后台线程确实起来了
    deadline = time.time() + 2
    while not calls and time.time() < deadline:
        time.sleep(0.02)
    assert calls, "电源授权探测的后台线程没有被启动"

    # 上一次还没跑完时，即便又到了 30s 周期也不能再叠加一个
    rt.last_power_check = 0.0
    app_mod._tick()
    assert len(calls) == 1, f"探测未完成却又起了一轮（{calls}）"

    # 结果最终要写回 state（电源按钮的授权徽标依赖它）
    release.set()
    deadline = time.time() + 3
    while time.time() < deadline:
        if rt.state["devices"]["spark01"].get("power_auth") is True:
            break
        time.sleep(0.02)
    assert rt.state["devices"]["spark01"]["power_auth"] is True, "探测结果没有写回 state"
    _wait_power_probe_idle()


def test_power_auth_initial_value_is_unknown(flask_app):
    """power_auth 初值是 None（未探测），不能是 False——否则启动瞬间误报未授权。"""
    rt = app_mod.get_runtime()
    assert rt.state["devices"]["spark01"]["power_auth"] is None