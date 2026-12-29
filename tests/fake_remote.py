"""共享的假远端（离线测试用）：复刻 head 机 systemd + 启动链的典型响应。

数据形态取自真实探测（DGX head：3 个 dspark-*.service、wrapper/launcher/env
链中包含 --served-model-name / NAME= / MAX_MODEL_LEN 标记），保证 discover
的解析逻辑在离线用例里与实际部署一致。
"""
from __future__ import annotations

from dgx_monitor.ssh import SSHResult

UNIT_TABLE = """\
UNIT FILE                 STATE    PRESET
dspark-0731-stage.service enabled  enabled
dspark-vision.service     disabled enabled
dspark-vllm.service       disabled enabled

3 unit files listed.
"""

UNIT_CATS: dict[str, str] = {
    "dspark-0731-stage.service": """\
# /etc/systemd/system/dspark-0731-stage.service
[Unit]
Description=DeepSeek-V4-Flash-0731 dual-node vLLM (stage-c runtime, DSpark) service
Documentation=file:///srv/dspark/ds4-vision-recipe/launchers/ds4-0731-tp2-fq.sh
After=network-online.target docker.service
Wants=network-online.target
Requires=docker.service

[Service]
Type=oneshot
TimeoutStartSec=1500
RemainAfterExit=yes
User=fuqiang
Group=fuqiang
WorkingDirectory=/srv/dspark/ds4-vision-recipe
Environment=HOME=/home/fuqiang
ExecStartPre=/usr/local/bin/dspark-wait-worker.sh
ExecStart=/usr/local/bin/dspark-0731-stage-start.sh
ExecStop=/usr/local/bin/dspark-0731-stage-stop.sh
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
""",
    "dspark-vision.service": """\
# /etc/systemd/system/dspark-vision.service
[Unit]
Description=DeepSeek-V4-Flash-Vision-Exp dual-node vLLM (DSpark+Vision) service
Documentation=file:///srv/dspark/ds4-vision-recipe/vision-exp/README.md
After=network-online.target docker.service

[Service]
Type=oneshot
TimeoutStartSec=1500
RemainAfterExit=yes
User=fuqiang
Group=fuqiang
WorkingDirectory=/srv/dspark/ds4-vision-recipe
Environment=HOME=/home/fuqiang
ExecStartPre=/usr/local/bin/dspark-wait-worker.sh
ExecStart=/usr/local/bin/dspark-vision-start.sh
ExecStop=/usr/local/bin/dspark-vision-stop.sh

[Install]
WantedBy=multi-user.target
""",
    "dspark-vllm.service": """\
# /etc/systemd/system/dspark-vllm.service
[Unit]
Description=DeepSeek-V4-Flash-0731 dual-node vLLM (DSpark) service
Documentation=file:///srv/dspark/dspark-vllm-gx10/docs
After=network-online.target docker.service

[Service]
Type=oneshot
TimeoutStartSec=900
RemainAfterExit=yes
User=fuqiang
Group=fuqiang
WorkingDirectory=/srv/dspark/dspark-vllm-gx10
Environment=HOME=/home/fuqiang
ExecStartPre=/usr/local/bin/dspark-wait-worker.sh
ExecStart=/srv/dspark/dspark-vllm-gx10/scripts/start-cluster.sh config/head.env config/worker.env
ExecStop=/usr/local/bin/dspark-stop.sh

[Install]
WantedBy=multi-user.target
""",
}

FILE_CATS: dict[str, str] = {
    # ---- 0731-stage：ExecStart wrapper（内含 $REPO/launchers/... 引用，需解析）----
    "/usr/local/bin/dspark-0731-stage-start.sh": """\
#!/bin/bash
# 0731 on stage-c runtime 双节点启动（head）
REPO="/srv/dspark/ds4-vision-recipe"
WORKER="fuqiang@10.100.232.2"
[ -d /srv/dspark/models/DeepSeek-V4-Flash-0731 ] || { echo MODEL DIR MISSING; exit 1; }
ssh -o BatchMode=yes -o ConnectTimeout=10 "$WORKER" "bash $REPO/launchers/ds4-0731-tp2-fq.sh 1" || exit 1
bash "$REPO/launchers/ds4-0731-tp2-fq.sh" 0 || exit 1
""",
    # 0731 launcher：unit Documentation= 直接指向本文件（含真实标记）
    "/srv/dspark/ds4-vision-recipe/launchers/ds4-0731-tp2-fq.sh": """\
#!/bin/bash
# served-model-name = deepseek-v4-flash-0731
IMAGE="vllm-dspark-runtime:dspark-nvfp4-stage-c"
NAME="vllm_ds4_0731"
PORT="8888"
docker run -d --name "$NAME" --restart no \\
  "$IMAGE" \\
  exec /opt/env/bin/vllm serve /models/DeepSeek-V4-Flash-0731 \\
  --served-model-name deepseek-v4-flash-0731 \\
  --host 0.0.0.0 --port $PORT \\
  --tensor-parallel-size 2 \\
  --max-model-len 1048576 \\
  --nnodes 2
""",
    # ---- vision：wrapper 内 LAUNCHER="$REPO/launchers/..."，需二次解析引用 ----
    "/usr/local/bin/dspark-vision-start.sh": """\
#!/bin/bash
REPO="/srv/dspark/ds4-vision-recipe"
WORKER_REPO="/srv/dspark/ds4-vision-recipe"
LAUNCHER="$REPO/launchers/ds4-vision-tp2-fq.sh"
[ -d /srv/dspark/models/DeepSeek-V4-Flash-Vision-Exp ] || { echo MODEL DIR MISSING; exit 1; }
ssh -o BatchMode=yes -o ConnectTimeout=10 fuqiang@10.100.232.2 "bash $WORKER_REPO/launchers/ds4-vision-tp2-fq.sh 1" || exit 1
bash "$LAUNCHER" 0 || exit 1
""",
    "/srv/dspark/ds4-vision-recipe/launchers/ds4-vision-tp2-fq.sh": """\
#!/bin/bash
IMAGE="vllm-dspark-runtime:dspark-nvfp4-stage-c"
NAME="vllm_ds4_vision"
PORT="8888"
docker run -d --name "$NAME" --restart no \\
  "$IMAGE" \\
  exec /opt/env/bin/vllm serve /models/DeepSeek-V4-Flash-Vision-Exp \\
  --served-model-name deepseek-v4-flash-vision-exp \\
  --host 0.0.0.0 --port $PORT \\
  --tensor-parallel-size 2 \\
  --max-model-len 1048576 \\
  --nnodes 2
""",
    # ---- anemll：ExecStart 脚本本身无标记，形参 env 相对 WorkingDirectory 解析 ----
    "/srv/dspark/dspark-vllm-gx10/scripts/start-cluster.sh": """\
#!/bin/bash
# start cluster: head + worker via env files
source "$1"
NAME="dspark-vllm-gx10-vllm-dspark-1"
docker run -d --name "$NAME" "$DSPARK_VLLM_IMAGE" ...
""",
    "/srv/dspark/dspark-vllm-gx10/config/head.env": """\
MASTER_PORT=25000
DSPARK_VLLM_IMAGE=ghcr.io/anemll/dspark-vllm-gx10:0.1.1
DSPARK_MODEL_HOST=/srv/dspark/models/DeepSeek-V4-Flash-0731
SERVED_MODEL_NAME=deepseek-v4-flash-0731
MAX_MODEL_LEN=350000
""",
    "/srv/dspark/dspark-vllm-gx10/config/worker.env": """\
MASTER_PORT=25000
DSPARK_VLLM_IMAGE=ghcr.io/anemll/dspark-vllm-gx10:0.1.1
DSPARK_MODEL_HOST=/srv/dspark/models/DeepSeek-V4-Flash-0731
SERVED_MODEL_NAME=deepseek-v4-flash-0731
MAX_MODEL_LEN=350000
""",
}

API_MODELS_JSON = (
    '{"object":"list","data":[{"id":"deepseek-v4-flash-0731","object":"model",'
    '"created":1788794368,"owned_by":"vllm","root":"/models/DeepSeek-V4-Flash-0731",'
    '"parent":null,"max_model_len":1048576,"permission":[]}]}'
)

# `sudo -n -l` 的真实输出形态：控制层据此判断 unit 是否免密（见 control.check_systemctl_auth）
SUDOERS_TEXT = """\
User fuqiang may run the following commands on fq-dgx-01:
    (ALL) NOPASSWD: /usr/bin/systemctl reboot, /usr/bin/systemctl poweroff
    (ALL) NOPASSWD: /usr/bin/systemctl start dspark-0731-stage.service, /usr/bin/systemctl stop dspark-0731-stage.service, /usr/bin/systemctl status dspark-0731-stage.service, /usr/bin/systemctl restart dspark-0731-stage.service
    (ALL) NOPASSWD: /usr/bin/systemctl start dspark-vision.service, /usr/bin/systemctl stop dspark-vision.service, /usr/bin/systemctl status dspark-vision.service, /usr/bin/systemctl restart dspark-vision.service
    (ALL) NOPASSWD: /usr/bin/systemctl start dspark-vllm.service, /usr/bin/systemctl stop dspark-vllm.service, /usr/bin/systemctl status dspark-vllm.service, /usr/bin/systemctl restart dspark-vllm.service
"""


class FakeRemote:
    """假 head 机：按命令返回预设响应并记录调用（(host, command, timeout)）。"""

    def __init__(self, active: dict | None = None, api_key: str = "",
                 fail_all: bool = False, empty_units: bool = False,
                 sudo_authorized: bool = True):
        self.calls: list[tuple] = []
        self.active = active or {}     # {unit: "active"|"inactive"|...}
        self.api_key = api_key
        self.fail_all = fail_all       # 全部命令抛错（模拟 head 完全不可达）
        self.empty_units = empty_units  # unit 清单为空（模拟未发现匹配 unit）
        self.fail_start = False        # sudo systemctl start 失败开关
        self.fail_stop = False         # sudo systemctl stop 失败开关
        # unit 是否已配 sudo 免密（False 时模拟 dsv41.service 这类没进 sudoers 的服务）
        self.sudo_authorized = sudo_authorized
        # --- 设备电源控制（sudo systemctl reboot|poweroff）的模拟开关 ---
        self.power_auth = True         # 电源免密是否已配（预检结果）
        self.power_rc = 0              # 电源命令退出码
        self.power_stderr = ""         # 电源命令 stderr
        self.power_fail_names: set[str] = set()  # 指定设备名失败（多设备部分失败用）
        # 服务自带的用户级控制脚本（脚本直控回退路径用）；key 为 unit 同目录
        self.svc_scripts: dict[str, str] = {}
        self.enabled_state = {         # list-unit-files 第二列
            "dspark-0731-stage.service": "enabled",
            "dspark-vision.service": "disabled",
            "dspark-vllm.service": "disabled",
        }
        # 额外的 unit（默认空）：{unit名: (unit片段, 是否列出)}。
        # 用于模拟「unit_pattern 顺带命中的非推理 unit」，如 dsv41-watchdog.service。
        self.extra_units: dict[str, str] = {}

    def run(self, host, command, timeout=60, **kw):
        self.calls.append((host, command, timeout))
        cmd = command if isinstance(command, str) else ""
        if self.fail_all:
            raise RuntimeError("mock: head unreachable")
        # --- 发现 ---
        if cmd.startswith("systemctl list-unit-files"):
            if self.empty_units:
                return SSHResult(0, "", "")
            if "'dspark-*'" in cmd:
                extra = "".join(f"{u} disabled enabled\n" for u in self.extra_units
                                if u.startswith("dspark"))
                return SSHResult(0, UNIT_TABLE + extra, "")
            if "'dsv41*'" in cmd:
                extra = "".join(f"{u} enabled enabled\n" for u in self.extra_units
                                if u.startswith("dsv41"))
                return SSHResult(0, extra, "")
            if "'spark-engine*'" in cmd:
                extra = "".join(f"{u} enabled enabled\n" for u in self.extra_units
                                if u.startswith("spark-engine"))
                return SSHResult(0, extra, "")
            names = [c for c in cmd.split() if c.endswith(".service")]
            src = UNIT_TABLE + "".join(f"{u} disabled enabled\n" for u in self.extra_units)
            rows = [ln for ln in src.splitlines()
                    if any(ln.strip().startswith(n) for n in names)]
            return SSHResult(0, "\n".join(rows) + "\n", "")
        if cmd.startswith("systemctl is-active "):
            units = cmd.split()[2:]
            lines = [self.active.get(u, "inactive") for u in units]
            return SSHResult(0, "\n".join(lines), "")
        if cmd.startswith("systemctl cat "):
            unit = cmd.split()[2]
            text = UNIT_CATS.get(unit) or self.extra_units.get(unit, "")
            return SSHResult(0, text, "")
        if cmd.startswith("cat "):
            texts = []
            for tok in cmd.split()[1:]:
                if tok in ("2>/dev/null", "||", "true"):
                    continue
                texts.append(FILE_CATS.get(tok, ""))
            return SSHResult(0, "\n".join(texts), "")
        # --- 控制授权预检 ---
        # 电源预检：check_power_auth 现在拿 `sudo -n -l` 全量输出，在本地判断
        # （不再远端 grep，否则会滤掉 `(ALL) NOPASSWD: ALL` 而被误判为未授权）。
        # power_auth=False 时返回「需密码的 ALL」，模拟真的没配免密的机器。
        if cmd.startswith("sudo -n -l"):
            if self.power_auth is False and "grep" not in cmd:
                return SSHResult(0, "用户 fuqiang 可以在 host 上运行以下命令：\n"
                                    "    (ALL : ALL) ALL\n", "")
            if "grep" in cmd:
                # 旧命令形态的兼容模拟（仅用于验证不再依赖它）
                return SSHResult(0, SUDOERS_TEXT if self.power_auth else "", "")
            if not self.sudo_authorized:
                return SSHResult(1, "", "sudo: a password is required")
            return SSHResult(0, SUDOERS_TEXT, "")
        # 服务自带控制脚本探测（discover 判断能否脚本直控）
        if cmd.startswith("ls ") and cmd.rstrip().endswith("svc.sh"):
            path = cmd.split()[1]
            return SSHResult(0, path if path in self.svc_scripts else "", "")
        # --- 控制 ---
        if "v1/models" in cmd:
            return SSHResult(0, API_MODELS_JSON, "")
        if cmd.startswith("sudo systemctl start"):
            if self.fail_start:
                return SSHResult(1, "", "start failed")
            return SSHResult(0, "", "")
        if cmd.startswith("sudo systemctl stop"):
            if self.fail_stop:
                return SSHResult(1, "", "stop failed")
            return SSHResult(0, "", "")
        # 设备电源：按 power_rc/power_stderr 返回，可按设备名构造部分失败
        if cmd.startswith(("sudo systemctl reboot", "sudo systemctl poweroff")):
            name = host.get("name") if isinstance(host, dict) else str(host)
            if name in self.power_fail_names:
                return SSHResult(1, "", "sudo: a password is required")
            return SSHResult(self.power_rc, "", self.power_stderr)
        if "docker ps -aq" in cmd:
            return SSHResult(0, "", "")
        return SSHResult(0, "", "")

    def http_json(self, url: str, api_key: str, timeout: int = 6):
        """等价 discover._http_get_json 的桩：命中则返回模型档案 JSON。"""
        if "v1/models" in url:
            import json
            return json.loads(API_MODELS_JSON)
        return None


def make_cfg(services: list[dict] | None = None) -> dict:
    """构造配置：默认含三服务可选覆盖层（同 config.example 风格）。"""
    if services is None:
        services = [
            {"id": "0731-stage", "label": "0731 文本(stage-c)",
             "service": "dspark-0731-stage.service", "container_name": "vllm_ds4_0731",
             "model": "deepseek-v4-flash-0731", "default": True},
            {"id": "vision", "label": "Vision-Exp(stage-c)",
             "service": "dspark-vision.service", "container_name": "vllm_ds4_vision",
             "model": "deepseek-v4-flash-vision-exp"},
        ]
    return {
        "vllm": {"head_device": "spark01", "api_base": "http://192.168.1.101:8888",
                 "api_key": "key", "services": services},
        "ssh": {"connect_timeout": 3, "batch_mode": True},
    }


DEVICES = [
    {"id": "spark01", "name": "fq-spark-01", "role": "head",
     "alias": "DGX-Spark01", "host": "192.168.1.101", "user": "fuqiang"},
    {"id": "spark02", "name": "fq-spark-02", "role": "worker",
     "alias": "DGX-Spark02", "host": "192.168.1.102", "user": "fuqiang"},
]
SSH_CFG = {"connect_timeout": 3, "batch_mode": True}


def install(monkeypatch, remote: FakeRemote):
    """把 FakeRemote 挂到 dgx_monitor.ssh.run 与 discover._http_get_json。"""
    monkeypatch.setattr("dgx_monitor.ssh.run", remote.run)
    monkeypatch.setattr("dgx_monitor.discover._http_get_json", remote.http_json)
    return remote
