#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""FanBoard 串口「离线抓帧」探测脚本（spark02 本机运行，纯标准库，零网络依赖）。

用途
----
确认 FanBoard 风扇控制板调速协议的【离线】手段。当板子处于 AP 热点模式、
且有人（笔记本/手机）连上热点使用配网页时，板子会把自己的日志/命令回显到
USB 串口；本脚本在 spark02（板子 USB 所连的机器）上以 root 持续读取
/dev/ttyACM0 并原样落盘（带时间戳），这样即便 spark02 当时不在局域网（或
SSH 断线），抓帧也不会中断。

关键设计
--------
- 纯标准库，不依赖网络 / pyserial / root 之外的东西；
- 非阻塞读取 + CLOCAL|CREAD 防 ESP32-S3 复位（复用已验证模式）；
- 只读，默认【不】向板子发任何指令（保证不带副作用）；
- 可选 --probe-commands：按顺序把 config 里 fanboard.commands 的候选指令
  逐条发送并记录板子回包，用于猜测真实协议（有写入副作用，默认关闭）。

用法（spark02，root）:
    sudo python3 fanboard-serial-capture.py --seconds 600 --out /tmp/fan_cap.log
    # 长时间离线侦听（不随 SSH 断线而停）：
    nohup sudo python3 fanboard-serial-capture.py --out /tmp/fan_cap.log --no-limit &
    # 顺带逐条探测候选调速指令并记录回包：
    sudo python3 fanboard-serial-capture.py --probe-commands --out /tmp/fan_probe.log
"""
from __future__ import annotations

import argparse
import datetime as _dt
import fcntl
import os
import select
import signal
import sys
import termios
import time

SHUTDOWN = False


def _sig(*_a, **_k):
    global SHUTDOWN
    SHUTDOWN = True


def _port_usb_product(name):
    try:
        real = os.path.realpath(f"/sys/class/tty/{name}/device")
    except Exception:
        return None
    for _ in range(6):
        try:
            with open(os.path.join(real, "uevent")) as f:
                for line in f:
                    if line.startswith("PRODUCT="):
                        parts = line.split("=", 1)[1].strip().lower().split("/")
                        if len(parts) >= 2:
                            return (parts[0], parts[1])
        except Exception:
            pass
        parent = os.path.dirname(real)
        if parent == real:
            break
        real = parent
    return None


def detect_fanboard_port():
    cands = []
    try:
        for n in sorted(os.listdir("/dev")):
            if not (n.startswith("ttyACM") or n.startswith("ttyUSB")):
                continue
            if _port_usb_product(n) == ("303a", "1001"):
                cands.append("/dev/" + n)
    except Exception:
        pass
    return cands[0] if len(cands) == 1 else (cands[0] if cands else "")


def _neutralize(fd):
    try:
        attrs = termios.tcgetattr(fd)
        attrs[3] = attrs[3] | termios.CLOCAL | termios.CREAD
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
    except Exception as e:
        print(f"[cap] tcsetattr failed: {e}", flush=True)
    try:
        bits = 0
        if hasattr(termios, "TIOCM_DTR"):
            bits |= termios.TIOCM_DTR
        if hasattr(termios, "TIOCM_RTS"):
            bits |= termios.TIOCM_RTS
        if bits:
            fcntl.ioctl(fd, termios.TIOCMBIC, bits)
    except Exception:
        pass


def open_port(dev):
    try:
        fd = os.open(dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    except Exception as e:
        print(f"[cap] open {dev} failed: {e}", flush=True)
        return None
    _neutralize(fd)
    return fd


def _now_ts():
    return _dt.datetime.now().strftime("%H:%M:%S.%f")[:-3]


def read_loop(dev, out, duration, quiet):
    """阻塞读串口直到 --seconds 到期或被 Ctrl-C/SIGTERM。"""
    end_t = time.time() + duration if duration else None
    fd = open_port(dev)
    if fd is None:
        return 2
    if not quiet:
        print(f"[cap] capturing {dev} -> {out}"
              f"{'' if not duration else ' for %.0fs' % duration}", flush=True)
        print("[cap] Ctrl-C / SIGTERM to stop", flush=True)

    buf = b""
    total = 0
    while not SHUTDOWN:
        if end_t is not None and time.time() >= end_t:
            break
        r, _, _ = select.select([fd], [], [], 0.3)
        if not r:
            continue
        try:
            chunk = os.read(fd, 2048)
        except (BlockingIOError, InterruptedError):
            continue
        except OSError as e:
            if not quiet:
                print(f"[cap] read error: {e}; device gone?", flush=True)
            break
        if not chunk:
            continue
        buf += chunk
        total += len(chunk)
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            line = line.rstrip(b"\r").decode("utf-8", "replace")
            stamp = _now_ts()
            out.write(f"{stamp} | {line}\n")
            out.flush()
            if not quiet:
                print(f"{stamp} | {line}", flush=True)
    try:
        os.close(fd)
    except Exception:
        pass
    if not quiet:
        print(f"[cap] stopped. total={total} bytes, log={out.name}", flush=True)
    return 0


# ---------------------------------------------------------------------------
# 可选：逐条探测候选调速指令
# ---------------------------------------------------------------------------
DEFAULT_COMMANDS = [
    ("fan_mode_auto",   '{"type":"fan_mode","mode":"auto"}'),
    ("fan_mode_manual", '{"type":"fan_mode","mode":"manual"}'),
    ("fan_speed_60",    '{"type":"fan_speed","value":60}'),
    ("fan_speed_30",    '{"type":"fan_speed","value":30}'),
]


def probe_commands(dev, out, quiet):
    """按候选指令写入 USB 并读取板子回包；带 1s 间隔与 2s 观察窗。"""
    fd = open_port(dev)
    if fd is None:
        return 2
    if not quiet:
        print(f"[cap] probe mode: sending {len(DEFAULT_COMMANDS)} candidate cmds to {dev}",
              flush=True)
    buf = b""

    def drain(wait):
        nonlocal buf
        end = time.time() + wait
        while time.time() < end:
            r, _, _ = select.select([fd], [], [], 0.3)
            if not r:
                continue
            try:
                chunk = os.read(fd, 1024)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError:
                break
            if chunk:
                buf += chunk

    # 先清空排空既有输出
    drain(1.0)
    buf = b""

    import json as _json
    for name, cmd in DEFAULT_COMMANDS:
        out.write(f"\n--- SEND {name}: {cmd} ---\n")
        out.flush()
        if not quiet:
            print(f"[cap] >> {name}: {cmd}", flush=True)
        try:
            os.write(fd, (cmd + "\n").encode("utf-8"))
        except Exception as e:
            print(f"[cap] write {name} failed: {e}", flush=True)
            continue
        drain(2.0)  # 观察 2s 直到下一个候选
        # 把排空到的内容落盘
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            line = line.rstrip(b"\r").decode("utf-8", "replace")
            out.write(f"{_now_ts()} | {line}\n")
            out.flush()
            if not quiet:
                print(f"{_now_ts()} | {line}", flush=True)
        time.sleep(0.5)
    rest = buf.decode("utf-8", "replace")
    if rest.strip():
        out.write(f"{_now_ts()} | {rest}\n")
        out.flush()
    try:
        os.close(fd)
    except Exception:
        pass
    if not quiet:
        print("[cap] probe done.", flush=True)
    return 0


def main():
    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    ap = argparse.ArgumentParser(description="FanBoard 串口离线抓帧探测")
    ap.add_argument("--device", default="", help="串口设备；留空自动扫描 303a:1001")
    ap.add_argument("--out", default="/tmp/fan_cap.log", help="输出日志路径")
    ap.add_argument("--seconds", type=float, default=0, help="抓取时长(秒)；0=无限直到 Ctrl-C")
    ap.add_argument("--probe-commands", action="store_true",
                    help="逐条发送候选调速指令并记录回包（有写入副作用）")
    ap.add_argument("--quiet", action="store_true", help="不打印到终端，只写文件")
    args = ap.parse_args()

    dev = args.device
    if not dev:
        dev = detect_fanboard_port()
    if not dev:
        print("[cap] 未找到 FanBoard 串口(303a:1001)，--device 指定或检查 USB", file=sys.stderr)
        return 2

    try:
        out = open(args.out, "a", buffering=1)  # 行缓冲，断电/断网也不丢
    except Exception as e:
        print(f"[cap] 无法打开输出 {args.out}: {e}", file=sys.stderr)
        return 1

    out.write(f"\n===== FanBoard capture start {_dt.datetime.now().isoformat()} "
              f"dev={dev} mode={'probe' if args.probe_commands else 'passive'} =====\n")
    out.flush()

    if args.probe_commands:
        rc = probe_commands(dev, out, args.quiet)
    else:
        rc = read_loop(dev, out, args.seconds, args.quiet)
    out.write(f"===== capture end {_dt.datetime.now().isoformat()} rc={rc} =====\n")
    out.close()
    return rc


if __name__ == "__main__":
    sys.exit(main())
