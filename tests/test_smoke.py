"""核心解析函数的单元测试（不依赖真实 SSH/网络）。

采集口径与解析规则移植自 sparkDash 的 SystemCollector。
"""
import pytest

from dgx_monitor.collector import (
    build_probe,
    parse_cpu_stat,
    parse_disk_parent,
    parse_meminfo,
    parse_network,
    parse_probe,
    parse_storage,
    _cpu_usage_from_stat,
    _estimate_cpu_power,
    _is_arm,
    _smi_bool,
    _smi_number,
)
from dgx_monitor.vllm import parse_metrics

# ─── 一份贴近真机的 DGX Spark 探测输出 ───────────────────────────────────
# GPU 主查询列序严格对应：
#   temperature.gpu, utilization.gpu, power.draw, power.limit,
#   clocks.current.sm, clocks.max.sm,
#   throttle.hw_thermal, throttle.sw_thermal, throttle.hw_slowdown, throttle.sw_power_cap
SAMPLE_GPU_LINE = "52, 87, 63.2, 100.0, 1800, 2400, Not Active, Not Active, Not Active, Not Active"

SAMPLE_PROBE = f"""===SYS===
fq-spark-01
up 1 day,  7:23
0.06 0.80 0.77 1/234 1234
20
96033.12 385741.98
===GPU===
{SAMPLE_GPU_LINE}
::::
NVIDIA GB10, [N/A], [N/A]
::::
26707, VLLM::Worker_TP0, 98419
8123, VLLM::EngineCore, 512
::::
MemTotal:       131072000 kB
MemAvailable:    36864000 kB
===CPU===
cpu  1234567 890 234567 89012345 1234 0 5678 0 0 0
::::
CPU architecture: 8
::::
68000
===NET===
Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo: 1234 2 0 0 0 0 0 0 1234 2 0 0 0 0 0 0
enp1s0f0np0: 60163369 694004 0 0 0 0 0 0 658750114 899419 0 0 0 0 0 0
docker0: 100 2 0 0 0 0 0 0 100 2 0 0 0 0 0 0
::::
Iface	Destination	Gateway 	Flags	RefCnt	Use	Metric	Mask		MTU	Window	IRTT
docker0	0000A8C0	00000000	0001	0	0	0	00FFFFFF	0	0	0
enp1s0f0np0	00000000	0100A8C0	0003	0	0	100	00000000	0	0	0
::::
1: lo: <LOOPBACK,UP,LOWER_UP> mtu 65536 qdisc noqueue state UNKNOWN group default qlen 1000
    inet 127.0.0.1/8 scope host lo
2: enp1s0f0np0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc mq state UP group default qlen 1000
    inet 192.168.1.101/24 brd 192.168.1.255 scope global dynamic enp1s0f0np0
::::
lo:unknown
enp1s0f0np0:up
docker0:down
::::
lo:
enp1s0f0np0:10000
docker0:
::::
lo:00:00:00:00:00:00
enp1s0f0np0:48:21:0B:1A:2B:3C
docker0:02:42:aa:bb:cc:dd
===DISK===
Filesystem     Type 1B-blocks        Used  Available Use% Mounted on
/dev/nvme0n1p2 ext4 3900000000000 2200000000000 1700000000000  56% /
/dev/nvme0n1p3 ext4 7800000000000 1000000000000 6800000000000  13% /srv
tmpfs          tmpfs 65536000000 1000 65536000000 1% /run
::::
nvme0n1 12345 6789012 3456789
===NVERR===
7
===HARDWARE===
tzone_acpitz:80600
tzone_:104800
hw_acpitz:80600
hw_nvme:Composite:59850
fan:none
===SVC===
active
VLLM_SUDO=ok
dspark-vllm-gx10-vllm-dspark-1\tUp 31 hours\tghcr.io/anemll/dspark-vllm-gx10:0.1.1
===PROC===
26707 root 24.6 3.3 VLLM::Worker_TP0
23924 root 6.8 0.5 VLLM::EngineCore
===END===
"""

SAMPLE_METRICS = """# HELP vllm:num_requests_running ...
# TYPE vllm:num_requests_running gauge
vllm:num_requests_running{engine="0",model_name="deepseek-v4-flash-0731"} 2.0
vllm:num_requests_waiting{engine="0",model_name="deepseek-v4-flash-0731"} 1.0
vllm:num_requests_swapped{engine="0",model_name="deepseek-v4-flash-0731"} 0.0
vllm:prompt_tokens_total{engine="0",model_name="deepseek-v4-flash-0731"} 74295355.0
vllm:generation_tokens_total{engine="0",model_name="deepseek-v4-flash-0731"} 418928.0
vllm:num_preemptions_total{engine="0",model_name="deepseek-v4-flash-0731"} 0.0
vllm:time_to_first_token_seconds_sum{engine="0",model_name="deepseek-v4-flash-0731"} 125.5
vllm:time_to_first_token_seconds_count{engine="0",model_name="deepseek-v4-flash-0731"} 483.0
vllm:e2e_request_latency_seconds_sum{engine="0",model_name="deepseek-v4-flash-0731"} 9000.25
vllm:e2e_request_latency_seconds_count{engine="0",model_name="deepseek-v4-flash-0731"} 483.0
vllm:time_per_output_token_seconds_sum{engine="0",model_name="deepseek-v4-flash-0731"} 12.3
vllm:time_per_output_token_seconds_count{engine="0",model_name="deepseek-v4-flash-0731"} 483.0
vllm:request_queue_time_seconds_sum{engine="0",model_name="deepseek-v4-flash-0731"} 30.25
vllm:request_queue_time_seconds_count{engine="0",model_name="deepseek-v4-flash-0731"} 483.0
vllm:request_inference_time_seconds_sum{engine="0",model_name="deepseek-v4-flash-0731"} 8000.5
vllm:request_inference_time_seconds_count{engine="0",model_name="deepseek-v4-flash-0731"} 483.0
vllm:request_prompt_tokens_sum{engine="0",model_name="deepseek-v4-flash-0731"} 74200000.0
vllm:request_prompt_tokens_count{engine="0",model_name="deepseek-v4-flash-0731"} 483.0
vllm:request_generation_tokens_sum{engine="0",model_name="deepseek-v4-flash-0731"} 410000.0
vllm:request_generation_tokens_count{engine="0",model_name="deepseek-v4-flash-0731"} 483.0
vllm:request_success_total{engine="0",model_name="deepseek-v4-flash-0731"} 481.0
vllm:gpu_cache_usage_perc{engine="0",model_name="deepseek-v4-flash-0731"} 0.42
"""


# ─── SYS ────────────────────────────────────────────────────────────────

def test_parse_probe_sys():
    r = parse_probe(SAMPLE_PROBE)
    assert r["sys"]["hostname"] == "fq-spark-01"
    assert r["sys"]["cores"] == 20
    assert r["sys"]["load"].startswith("0.06")
    assert r["sys"]["uptime"] == "up 1 day,  7:23"
    assert r["sys"]["uptime_s"] == 96033


# ─── GPU（sparkDash 口径）────────────────────────────────────────────────

def test_parse_gpu_basic():
    g = parse_probe(SAMPLE_PROBE)["gpu"]
    assert g["name"] == "NVIDIA GB10"
    assert g["temperature"] == 52
    assert g["usage"] == 87
    assert g["power"]["draw"] == 63.2
    assert g["power"]["limit"] == 100.0
    # 远程路径：GPU + 外设余量（CPU 功耗在 collector 里补）
    assert g["power"]["systemDraw"] == 83
    assert g["throttle"]["active"] is False
    assert g["throttle"]["reason"] == "ok"
    assert g["throttle"]["smClockMHz"] == 1800
    assert g["throttle"]["smClockMaxMHz"] == 2400
    assert g["throttle"]["smClockPct"] == 75.0
    assert g["throttle"]["detail"] == "Clocks not limited"
    assert g["nvErrNoMemory"] == 7


def test_parse_gpu_processes_top5_by_vram():
    g = parse_probe(SAMPLE_PROBE)["gpu"]
    assert len(g["processes"]) == 2
    assert g["processes"][0]["pid"] == 26707
    assert g["processes"][0]["name"] == "VLLM::Worker_TP0"
    assert g["processes"][0]["vramMB"] == 98419
    assert g["processes"][1]["vramMB"] == 512


def test_parse_gpu_vram_falls_back_to_compute_apps():
    """GB10 上 memory.used 是 [N/A]，显存必须落到 compute-apps 求和。"""
    g = parse_probe(SAMPLE_PROBE)["gpu"]
    assert g["vram"]["used"] == 98419 + 512
    # UMA：总量取 MemTotal（131072000 kB = 128000 MB）
    assert g["vram"]["total"] == 128000
    assert g["vram"]["percentage"] == 77
    assert g["vram"]["available"] == 36000


def test_parse_gpu_vram_host_kind_uses_smi_total():
    """kind=host（独显主机）优先用 nvidia-smi 的显存总量。"""
    probe = SAMPLE_PROBE.replace("NVIDIA GB10, [N/A], [N/A]", "RTX 4090, 10240, 24576")
    g = parse_probe(probe, kind="host")["gpu"]
    assert g["vram"]["total"] == 24576
    assert g["vram"]["used"] == 10240
    assert g["vram"]["available"] == 24576 - 10240


def test_parse_gpu_throttle_thermal_wins():
    probe = SAMPLE_PROBE.replace(SAMPLE_GPU_LINE,
                                 "88, 12, 40.0, 100.0, 900, 2400, Active, Not Active, Active, Active")
    g = parse_probe(probe)["gpu"]
    # 优先级 thermal > power > hw
    assert g["throttle"]["active"] is True
    assert g["throttle"]["reason"] == "thermal"
    assert "HW thermal slowdown" in g["throttle"]["detail"]
    assert g["throttle"]["smClockPct"] == 37.5


def test_parse_gpu_throttle_power_cap_hex_mask():
    # 部分驱动返回 0x 位掩码而非 Active 文本
    probe = SAMPLE_PROBE.replace(SAMPLE_GPU_LINE,
                                 "50, 10, 30.0, 100.0, 1200, 2400, 0x0000000000000000, "
                                 "0x0000000000000000, 0x0000000000000000, 0x0000000000000010")
    g = parse_probe(probe)["gpu"]
    assert g["throttle"]["powerCap"] is True
    assert g["throttle"]["reason"] == "power"


def test_parse_gpu_missing_line_is_safe():
    r = parse_probe("===GPU===\n::::\n::::\n::::\n\n===END===\n")
    assert r["gpu"]["temperature"] == 0
    assert r["gpu"]["usage"] == 0
    # power.limit 无值时回退 sparkDash 的 120 默认值
    assert r["gpu"]["power"]["limit"] == 120.0


# ─── CPU ────────────────────────────────────────────────────────────────

def test_parse_cpu_stat_splits_first_8_fields():
    stat = parse_cpu_stat("cpu  100 10 50 800 5 0 20 0 0 0")
    assert stat["total"] == 985
    # used = total - idle - iowait = 985 - 800 - 5（iowait 不算忙碌）
    assert stat["used"] == 100 + 10 + 50 + 0 + 20 + 0
    assert parse_cpu_stat("cpu  garbage") is None
    assert parse_cpu_stat("intr 12345") is None


def test_cpu_usage_needs_two_samples():
    first = parse_cpu_stat("cpu  100 10 50 800 5 0 20 0 0 0")
    second = parse_cpu_stat("cpu  160 10 90 860 5 0 20 0 0 0")
    assert _cpu_usage_from_stat(first, None) == 0              # 首次采样无基线
    usage = _cpu_usage_from_stat(second, first)
    # total 差 160（idle +60、busy +100），used 差 100 → 62.5%
    assert round(usage) == 62
    # 计数器回绕 → 0 而不是负数
    assert _cpu_usage_from_stat(first, second) == 0


def test_cpu_temp_and_arm_tdp():
    r = parse_probe(SAMPLE_PROBE)
    assert r["cpu"]["temperature"] == 68.0
    assert _is_arm("CPU architecture: 8") is True
    assert _is_arm("model name : Intel Xeon") is False
    # ARM → TDP 65；x86 → 185
    assert _estimate_cpu_power(0, True)[1] == 65
    assert _estimate_cpu_power(100, True)[1] == 65
    assert _estimate_cpu_power(0, False)[1] == 185
    # 空载 = TDP 的 8%
    assert _estimate_cpu_power(0, True)[0] == round(65 * 0.08, 1)
    assert _estimate_cpu_power(100, True)[0] == 65.0


# ─── RAM / 统一内存 ─────────────────────────────────────────────────────

def test_parse_ram_from_meminfo():
    r = parse_probe(SAMPLE_PROBE)
    # used = MemTotal - MemAvailable = 131072000-36864000 = 94208000 kB = 92000 MB
    assert r["ram"]["used"] == 92000
    assert r["ram"]["total"] == 128000
    assert r["ram"]["percentage"] == 72


def test_parse_unified_memory_splits_cpu_and_gpu():
    u = parse_probe(SAMPLE_PROBE)["unifiedMemory"]
    assert u["total"] == 128000
    assert u["gpuUsed"] == 98419 + 512
    # CPU 侧 = 系统用量 - GPU 占用
    assert u["cpuUsed"] == max(0, 92000 - 98931)   # GPU 吃超，夹到 0
    assert u["used"] == u["gpuUsed"] + u["cpuUsed"]
    assert u["available"] == 36000
    # 98931/128000 ≈ 77% → 落在 medium 档（>60 且 ≤85）
    assert u["percentage"] == 77
    assert u["oomRisk"] == "medium"
    assert u["bandwidth"] == {"current": 0.0, "peak": 400.0}


def test_parse_unified_memory_oom_bands():
    # 内存几乎空闲 + 只有很小的 GPU 常驻 → low 档
    probe = SAMPLE_PROBE.replace("MemAvailable:    36864000 kB",
                                 "MemAvailable:    131071000 kB")
    probe = probe.replace("26707, VLLM::Worker_TP0, 98419\n8123, VLLM::EngineCore, 512",
                          "26707, VLLM::Worker_TP0, 64")
    u = parse_probe(probe)["unifiedMemory"]
    assert u["percentage"] == 0
    assert u["oomRisk"] == "low"


def test_parse_meminfo_missing():
    assert parse_meminfo("") == {"total_kb": 0, "available_kb": 0}


def test_vram_sum_uses_all_processes_not_just_top5():
    """显存求和必须在 Top5 截断**之前**完成。

    回归背景：进程数 >5 时，旧代码先截断再求和，gpu.vram.used 与
    unifiedMemory.gpuUsed 会系统性偏低（真机常驻 7~10 个 compute 进程）。
    """
    rows = "\n".join(f"{1000 + i}, proc{i}, {1000 * (i + 1)}" for i in range(7))
    probe = SAMPLE_PROBE.replace(
        "26707, VLLM::Worker_TP0, 98419\n8123, VLLM::EngineCore, 512", rows)
    r = parse_probe(probe)
    assert len(r["gpu"]["processes"]) == 5, "展示列表仍只保留 Top5"
    full = sum(1000 * (i + 1) for i in range(7))
    assert r["gpu"]["processVramMB"] == full
    assert r["unifiedMemory"]["gpuUsed"] == full
    # CPU 侧 = 系统用量 - **全量** GPU 占用（不能按 Top5 算）
    assert r["unifiedMemory"]["used"] == r["unifiedMemory"]["gpuUsed"] + \
        r["unifiedMemory"]["cpuUsed"]


# ─── Storage ────────────────────────────────────────────────────────────

def test_parse_storage_discovers_local_mounts():
    disks = parse_probe(SAMPLE_PROBE)["storage"]
    by_label = {d["label"]: d for d in disks}
    assert set(by_label) == {"/", "/srv"}          # tmpfs /run 被排除
    assert by_label["/"]["device"] == "nvme0n1p2"
    assert by_label["/"]["fstype"] == "ext4"
    assert by_label["/"]["percentage"] == 56
    assert by_label["/srv"]["percentage"] == 13


def test_parse_storage_skips_boot_efi_and_snaps():
    df = (
        "Filesystem     Type 1B-blocks        Used  Available Use% Mounted on\n"
        "/dev/nvme0n1p1 vfat     536870912     1024000  535846912   1% /boot/efi\n"
        "/dev/loop0     squashfs  67108864    67108864         0 100% /snap/core/1234\n"
        "/dev/sda1      ext4   100000000000  50000000000 50000000000 50% /data\n"
    )
    disks = parse_storage(df)
    assert [d["label"] for d in disks] == ["/data"]


@pytest.mark.parametrize("device,expected", [
    ("nvme0n1p2", "nvme0n1"),
    ("nvme0n1", "nvme0n1"),
    ("mmcblk0p1", "mmcblk0"),
    ("sdb1", "sdb"),
    ("sdc", "sdc"),
])
def test_parse_disk_parent(device, expected):
    assert parse_disk_parent(device) == expected


def test_parse_storage_io_speed_sector_diff():
    df = ("Filesystem     Type 1B-blocks        Used  Available Use% Mounted on\n"
          "/dev/sda1      ext4   100000000000  50000000000 50000000000 50% /data\n")
    io = "sda 100 1000 2000\n"
    # 首次采样无基线 → 0
    assert parse_storage(df, io, None, 0) [0]["readSpeed"] == 0
    prev = {"sda": (1000, 2000)}
    assert parse_storage(df, io, prev, 1.0)[0]["readSpeed"] == 0   # 无增量
    # 10 秒内读了 1024 个扇区 → 1024*512/10 = 52428.8 → 52429 B/s
    out = parse_storage(df, "sda 100 2024 2000\n", prev, 10.0)[0]
    assert out["readSpeed"] == 52429
    # 写方向同理：相对基线 2000 增加 1024 个扇区
    out2 = parse_storage(df, "sda 100 1000 3024\n", prev, 10.0)[0]
    assert out2["writeSpeed"] == 52429


# ─── Network ────────────────────────────────────────────────────────────

def _net_probe():
    from dgx_monitor.collector import _section, _chunks
    return _chunks(_section(SAMPLE_PROBE, "NET", "DISK"))


def test_parse_network_discovers_physical_ifaces_only():
    net, baseline = parse_network(_net_probe(), {}, 1000.0)
    names = [i["name"] for i in net["interfaces"]]
    assert names == ["enp1s0f0np0"]        # lo / docker0 属于虚拟前缀，被过滤
    assert net["primaryInterface"] == "enp1s0f0np0"
    assert net["linkSpeedMbps"] == 10000
    iface = net["interfaces"][0]
    assert iface["ip"] == "192.168.1.101"
    assert iface["operstate"] == "up"
    assert iface["rxSpeed"] == 0           # 无历史基线
    assert baseline["enp1s0f0np0"]["rx"] == 60163369


def test_parse_network_speed_diff():
    # 基线比当前计数少 1000 字节（当前值见 SAMPLE_PROBE 的 /proc/net/dev）
    prev = {"enp1s0f0np0": {"rx": 60162369, "tx": 658749114, "time": 1000.0}}
    net, _ = parse_network(_net_probe(), prev, 1005.0)
    iface = net["interfaces"][0]
    # 5 秒内各增加 1000 字节 → 200 B/s
    assert iface["rxSpeed"] == 200
    assert iface["txSpeed"] == 200


def test_parse_network_counter_rewind_clamps_to_zero():
    prev = {"enp1s0f0np0": {"rx": 999999999, "tx": 999999999, "time": 1000.0}}
    net, _ = parse_network(_net_probe(), prev, 1005.0)
    assert net["interfaces"][0]["rxSpeed"] == 0
    assert net["interfaces"][0]["txSpeed"] == 0


def test_parse_network_no_default_route():
    chunks = _net_probe()
    chunks[1] = "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT"
    net, _ = parse_network(chunks, {}, 1000.0)
    assert net["primaryInterface"] is None
    assert net["linkSpeedMbps"] is None


# ─── 硬件 / 服务 / 进程 ─────────────────────────────────────────────────

def test_parse_hardware_temps_and_fan():
    hw = parse_probe(SAMPLE_PROBE)["hardware"]
    assert hw["fan"] == "none"
    assert 80.6 in hw["temps"]["acpitz"]
    assert 104.8 not in hw["temps"].get("acpitz", [])   # 空 type 噪声被忽略
    assert hw["temps"]["nvme"] == [59.85]               # label 剥离后归入设备名


def test_parse_services_and_procs():
    r = parse_probe(SAMPLE_PROBE)
    assert r["services"]["vllm_active"] == "active"
    assert r["services"]["sudo_ok"] is True
    assert r["services"]["containers"][0]["name"] == "dspark-vllm-gx10-vllm-dspark-1"
    assert len(r["procs"]) == 2
    assert r["procs"][0]["cmd"] == "VLLM::Worker_TP0"


def test_parse_probe_worker_roll_managed():
    worker_svc = ("===SVC===\nroll-managed\nVLLM_ROLE=worker\nVLLM_SUDO=no\n"
                  "dspark-vllm-gx10-vllm-dspark-1\tUp 31 hours\tghcr.io/x:0.1.1\n")
    text = worker_svc + "===PROC===\n26707 root 24.6 3.3 VLLM::Worker_TP0\n===END===\n"
    r = parse_probe(text)
    assert r["services"]["vllm_active"] is None          # 不误报 inactive
    assert r["services"]["vllm_managed_by"] == "head"
    assert r["services"]["worker"] is True
    assert r["services"]["containers"][0]["name"] == "dspark-vllm-gx10-vllm-dspark-1"


def test_parse_probe_sudo_requires_password():
    r = parse_probe(SAMPLE_PROBE.replace("VLLM_SUDO=ok", "VLLM_SUDO=no"))
    assert r["services"]["sudo_ok"] is False
    assert r["services"]["vllm_active"] == "active"


# ─── probe 脚本构造 ─────────────────────────────────────────────────────

def test_build_probe_head_vs_worker():
    head = build_probe("head")
    # 服务 unit 从配置派生（默认 dspark-*,dsv41*），不能写死 dspark-vllm.service
    assert "systemctl list-units" in head
    assert "dspark-.*" in head and "dsv41.*" in head
    assert "dspark-vllm.service" not in head
    assert "roll-managed" not in head
    worker = build_probe("worker")
    assert "roll-managed" in worker
    assert "VLLM_ROLE=worker" in worker
    assert "systemctl is-active" not in worker


def test_build_probe_uses_configured_unit():
    """换引擎/改名后，探针必须跟着配置走（回归：SGLang 显示 inactive）。"""
    probe = build_probe("head", {"unit_pattern": "dsv41*", "service": "dsv41.service"})
    assert "dsv41.*" in probe
    assert "dsv41\\.service" in probe
    assert "dspark-.*" not in probe

    # 显式 service 与通配都要覆盖（通配可能还没列出来，service 是兜底）
    both = build_probe("head", {"unit_pattern": "dspark-*",
                                "service": "dsv41.service"})
    assert "dspark-.*" in both and "dsv41\\.service" in both


def test_build_probe_contains_sparkdash_queries():
    probe = build_probe("head")
    # GPU 十列查询（含降频原因）
    assert "clocks_throttle_reasons.sw_power_cap" in probe
    # /proc/stat 差分基数
    assert "cat /proc/stat | head -1" in probe
    # 磁盘自动发现 + 排除伪文件系统
    assert "df -l -B1 -T" in probe
    assert "-x tmpfs" in probe
    # 网络自动发现 + 链路状态 + 速率
    assert "cat /proc/net/dev" in probe
    assert "operstate" in probe
    # 内核异常计数（NV_ERR / OOM / Xid）：一次 journalctl 扫描，awk 始终输出 0
    # 值，末尾仍要 `|| true` 兜底（journalctl 无权限时退出码非 0）
    assert "NV_ERR_NO_MEMORY" in probe
    assert "oom-kill" in probe and "NVRM: Xid" in probe
    assert "|| true" in probe


def test_build_probe_escapes_sudo_discovery():
    # sudo 探测失败不能让整次采集挂掉；且不能只认某个具体 unit 名
    assert "grep -q 'systemctl'" in build_probe("head")


def test_build_probe_injects_hwmon_allowlist():
    """hwmon 白名单必须由 HWMON_TEMP_ALLOWLIST 注入，且占位符全部替换干净。

    历史上这份名单在 Python 常量与探测脚本的 shell `case` 分支里各写了一份，
    Python 那份从没被引用（改了一边另一边不生效），属于典型的口径漂移隐患。
    """
    from dgx_monitor.collector import HWMON_TEMP_ALLOWLIST
    probe = build_probe("head")
    assert "__HWMON_CASE__" not in probe, "hwmon 白名单占位符未被替换"
    line = next(ln for ln in probe.splitlines() if 'case "$n"' in ln)
    assert "|".join(HWMON_TEMP_ALLOWLIST) in line
    # 全部占位符都不应在最终脚本里残留
    for ph in ("__SVC_CMD__", "__NVERR_CMD__", "__HWMON_CASE__"):
        assert ph not in probe, f"占位符残留: {ph}"
        assert ph not in build_probe("worker"), f"worker 脚本占位符残留: {ph}"


def test_parse_probe_klog_counts_and_backward_compat():
    """NVERR 段兼容旧格式（裸数字）与新格式（nverr=/oom=/xid=）。"""
    r = parse_probe(SAMPLE_PROBE)
    assert r["gpu"]["nvErrNoMemory"] == 7
    assert r["unifiedMemory"]["oomKills"] == 0
    assert r["hardware"]["xidErrors"] == 0

    probe = SAMPLE_PROBE.replace("===NVERR===\n7\n",
                                 "===NVERR===\nnverr=9 oom=2 xid=3\n")
    r = parse_probe(probe)
    assert r["gpu"]["nvErrNoMemory"] == 9
    assert r["unifiedMemory"]["oomKills"] == 2
    assert r["hardware"]["xidErrors"] == 3


def test_collector_klog_deltas(monkeypatch):
    """累计计数只在 DeviceCollector 里做差分；首次采样不能把开机旧错误当新告警。"""
    import dgx_monitor.collector as collector_mod
    from dgx_monitor.collector import DeviceCollector

    first = SAMPLE_PROBE.replace("===NVERR===\n7\n",
                                 "===NVERR===\nnverr=7 oom=1 xid=0\n")
    second = SAMPLE_PROBE.replace("===NVERR===\n7\n",
                                  "===NVERR===\nnverr=9 oom=3 xid=2\n")
    seq = [first, second]

    class _Res:
        ok = True
        stderr = ""
        returncode = 0
        stdout = ""

    def fake_run(*args, **kwargs):
        r = _Res()
        r.stdout = seq.pop(0)
        return r

    monkeypatch.setattr(collector_mod.ssh, "run", fake_run)
    c = DeviceCollector({"id": "d1", "alias": "a", "role": "head"},
                        {"command_timeout": 5})
    a = c.collect()
    assert a["gpu"]["nvErrNoMemoryDelta"] == 0
    assert a["unifiedMemory"]["oomKillsDelta"] == 0
    assert a["hardware"]["xidErrorsDelta"] == 0

    b = c.collect()
    assert b["gpu"]["nvErrNoMemoryDelta"] == 2
    assert b["unifiedMemory"]["oomKillsDelta"] == 2
    assert b["hardware"]["xidErrorsDelta"] == 2


# ─── nvidia-smi 取值解析 ────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    ("52", 52.0), ("63.2", 63.2), ("[N/A]", None), ("N/A", None), ("", None), ("abc", None),
])
def test_smi_number(raw, expected):
    assert _smi_number(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("Active", True), ("Not Active", False), ("not active", False),
    ("0x0000000000000010", True), ("0x0000000000000000", False), ("", False),
])
def test_smi_bool(raw, expected):
    assert _smi_bool(raw) is expected


# ─── vLLM Prometheus（未改动，保持原有覆盖）──────────────────────────────

def test_parse_metrics():
    m = parse_metrics(SAMPLE_METRICS)
    assert m["running"] == 2.0
    assert m["waiting"] == 1.0
    assert m["swapped"] == 0.0
    assert m["prompt_tokens_total"] == 74295355.0
    assert m["generation_tokens_total"] == 418928.0
    assert m["preemptions_total"] == 0.0
    assert abs(m["ttft_avg"] - 125.5 / 483.0) < 1e-3
    assert abs(m["e2e_avg"] - 9000.25 / 483.0) < 1e-3


def test_parse_metrics_extended():
    m = parse_metrics(SAMPLE_METRICS)
    assert abs(m["tpot_avg"] - 12.3 / 483.0) < 1e-3
    assert abs(m["queue_avg"] - 30.25 / 483.0) < 1e-3
    assert abs(m["infer_avg"] - 8000.5 / 483.0) < 1e-3
    assert abs(m["req_prompt_avg"] - 74200000.0 / 483.0) < 1e-3
    assert abs(m["req_gen_avg"] - 410000.0 / 483.0) < 1e-3
    assert m["success_total"] == 481.0
    assert m["gpu_cache_pct"] == 0.42
    assert "tpot_avg" not in parse_metrics(
        "vllm:time_per_output_token_seconds_sum{a=\"b\"} 1.0\n")


def test_parse_metrics_empty():
    assert parse_metrics("") == {}
    assert parse_metrics("# only comments\n# TYPE x gauge\n") == {}
