#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""FanBoard USB 写手代理（DGX 侧极简版，配合 dgx-monitor 使用）。

dgx-monitor（Windows 管理机）通过 TCP 把主板协议 JSON 行推送到本代理监听端口，
本代理把收到的每一行写入 FanBoard 的 ESP32-S3 原生 CDC 串口（/dev/ttyACM*）。

与 dgx-monitor 的职责分工：
  - 数据聚合 / 采集 / 组包： 全部在 dgx-monitor（单一数据源）。
  - 本代理只做「把收到的行写到 USB 口」，不做任何采集与聚合。

纯 Python 标准库，零第三方依赖。systemd 托管（见 fanboard-usb-agent.service）。

用法:
    python3 fanboard-usb-agent.py [--bind 0.0.0.0] [--port 8097]
                                  [--device /dev/ttyACM0] [--baudrate 115200]

包含（复用部署文档的关键修复）：
  - ESP32-S3 原生 CDC 打开瞬间清 DTR/RTS + CLOCAL|CREAD，防止触发芯片复位。
  - 非阻塞写循环补全短写（避免行尾 \\n 被丢）＋ O_NONBLOCK 输出缓冲处理。
  - 启动自动扫描绑定唯一 FanBoard 口（303a:1001），断开每 3s 重连。
"""
from __future__ import annotations

import argparse
import os
import signal
import socket
import socketserver
import sys
import termios
import threading
import time
import fcntl

SHUTDOWN = threading.Event()

PID_FILE = "/run/fanboard-usb-agent.pid"

# ---------------------------------------------------------------------------
# 串口层（复用部署文档的 ESP32-S3 CDC 处理）
# ---------------------------------------------------------------------------
class SerialWriter:
    def __init__(self, device: str, baudrate: int):
        self.device = device
        self.baudrate = baudrate
        self.handle = None
        self.lock = threading.Lock()

    @staticmethod
    def _neutralize(fd):
        """打开瞬间清 DTR/RTS 并设 CLOCAL|CREAD，防止 ESP32-S3 原生 CDC 复位。"""
        try:
            attrs = termios.tcgetattr(fd)
            attrs[3] = attrs[3] | termios.CLOCAL | termios.CREAD
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
        except Exception:
            pass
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

    @staticmethod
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

    def detect(self) -> str:
        """扫描 /dev/ttyACM* /dev/ttyUSB* 中唯一的 ESP32-S3 原生 CDC（303a:1001）。"""
        cands = []
        try:
            for n in sorted(os.listdir("/dev")):
                if not (n.startswith("ttyACM") or n.startswith("ttyUSB")):
                    continue
                if self._port_usb_product(n) == ("303a", "1001"):
                    cands.append("/dev/" + n)
        except Exception:
            pass
        if len(cands) == 1:
            return cands[0]
        if len(cands) > 1:
            print(f"[fanboard-usb] multiple FanBoard ports: {cands}; use --device", flush=True)
        return ""

    def open_device(self):
        """在独立线程中 open，避免 ESP32 重启窗口内 os.open 阻塞主循环。"""
        result = {}

        def _worker():
            try:
                fd = os.open(self.device, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
                self._neutralize(fd)
                result["h"] = os.fdopen(fd, "wb", buffering=0)
            except Exception as e:
                result["err"] = repr(e)

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        t.join(3.0)
        if t.is_alive():
            return False
        h = result.get("h")
        with self.lock:
            if self.handle is not None:
                try:
                    self.handle.close()
                except Exception:
                    pass
            if h is not None:
                self.handle = h
                print(f"[fanboard-usb] opened {self.device}", flush=True)
                return True
            self.handle = None
            return False

    def write_line(self, msg: str) -> bool:
        data = (msg + "\n").encode("utf-8")
        with self.lock:
            if self.handle is None:
                return False
            try:
                off = 0
                while off < len(data):
                    try:
                        n = self.handle.write(data[off:])
                    except (BlockingIOError, InterruptedError):
                        time.sleep(0.01)
                        continue
                    if n is None:
                        n = len(data) - off
                    if n <= 0:
                        time.sleep(0.01)
                        continue
                    off += n
                return True
            except (OSError, ValueError) as e:
                print(f"[fanboard-usb] write error: {e} -> reconnect", flush=True)
                try:
                    self.handle.close()
                except Exception:
                    pass
                self.handle = None
                return False
            except Exception as e:
                print(f"[fanboard-usb] write error: {e} -> reconnect", flush=True)
                try:
                    self.handle.close()
                except Exception:
                    pass
                self.handle = None
                return False

    def close(self):
        with self.lock:
            if self.handle is not None:
                try:
                    self.handle.close()
                except Exception:
                    pass
                self.handle = None


# ---------------------------------------------------------------------------
# TCP 服务层
# ---------------------------------------------------------------------------
class TCPHandler(socketserver.StreamRequestHandler):
    """按行接收 dgx-monitor 推送的 JSON 消息并写入 USB。"""

    def handle(self):
        writer: SerialWriter = self.server.writer
        peer = self.client_address[0]
        print(f"[fanboard-usb] client connected: {peer}", flush=True)
        buf = ""
        while not SHUTDOWN.is_set():
            try:
                chunk = self.rfile.readline()
            except Exception:
                break
            if not chunk:
                break  # 对端关闭
            line = chunk.decode("utf-8", "replace").strip()
            if not line:
                continue
            # 透传任何带 type 字段的主板协议 JSON（hosts 上报 / fan 调速 / 其它指令），
            # 拒绝非 JSON 或缺少 type 的任意字节，避免误写污染串口。
            if '"type"' in line:
                writer.write_line(line)
            else:
                print(f"[fanboard-usb] ignored message without type from {peer}: {line[:80]}", flush=True)
        print(f"[fanboard-usb] client disconnected: {peer}", flush=True)


class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr, handler, writer: SerialWriter):
        self.writer = writer
        super().__init__(addr, handler)


# ---------------------------------------------------------------------------
# 单实例 + 主流程
# ---------------------------------------------------------------------------
def _acquire_singleton():
    import atexit
    old = None
    try:
        with open(PID_FILE) as f:
            old = int((f.read().strip() or "0"))
    except Exception:
        old = None
    if old and old != os.getpid():
        try:
            os.kill(old, signal.SIGTERM)
        except OSError:
            pass
    try:
        with open(PID_FILE, "w") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass

    def _rem():
        try:
            with open(PID_FILE) as f:
                if f.read().strip() == str(os.getpid()):
                    os.remove(PID_FILE)
        except Exception:
            pass

    atexit.register(_rem)


def main() -> int:
    signal.signal(signal.SIGTERM, lambda *a: (SHUTDOWN.set(), sys.exit(0)))
    signal.signal(signal.SIGINT, lambda *a: (SHUTDOWN.set(), sys.exit(0)))
    _acquire_singleton()

    ap = argparse.ArgumentParser(description="FanBoard USB 写手代理")
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8097)
    ap.add_argument("--device", default="", help="USB 串口设备；留空自动检测")
    ap.add_argument("--baudrate", type=int, default=115200)
    args = ap.parse_args()

    writer = SerialWriter(args.device, args.baudrate)
    writer.device = args.device
    last_attempt = 0.0
    server = ThreadedTCPServer((args.bind, args.port), TCPHandler, writer)
    print(f"[fanboard-usb] TCP listening on {args.bind}:{args.port} (USB={writer.device or 'auto'})",
          flush=True)

    # 主线程负责维护串口连接；TCP 服务在子线程运行
    def _serve():
        server.serve_forever()

    threading.Thread(target=_serve, daemon=True).start()
    try:
        while not SHUTDOWN.is_set():
            now = time.time()
            if writer.handle is None and now - last_attempt >= 3.0:
                last_attempt = now
                if not writer.device:
                    dev = writer.detect()
                    if dev:
                        writer.device = dev
                        print(f"[fanboard-usb] auto-detected FanBoard port: {dev}", flush=True)
                if writer.device:
                    writer.open_device()
            SHUTDOWN.wait(1.0)
    finally:
        server.shutdown()
        server.server_close()
        writer.close()
    print("[fanboard-usb] exited cleanly", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
