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


class FakeRemote:
    """假 head 机：按命令返回预设响应并记录调用（(host, command, timeout)）。"""

    def __init__(self, active: dict | None = None, api_key: str = "",
                 fail_all: bool = False, empty_units: bool = False):
        self.calls: list[tuple] = []
        self.active = active or {}     # {unit: "active"|"inactive"|...}
        self.api_key = api_key
        self.fail_all = fail_all       # 全部命令抛错（模拟 head 完全不可达）
        self.empty_units = empty_units  # unit 清单为空（模拟未发现匹配 unit）
        self.fail_start = False        # sudo systemctl start 失败开关
        self.enabled_state = {         # list-unit-files 第二列
            "dspark-0731-stage.service": "enabled",
            "dspark-vision.service": "disabled",
            "dspark-vllm.service": "disabled",
        }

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
                return SSHResult(0, UNIT_TABLE, "")
            names = [c for c in cmd.split() if c.endswith(".service")]
            rows = [ln for ln in UNIT_TABLE.splitlines()
                    if any(ln.strip().startswith(n) for n in names)]
            return SSHResult(0, "\n".join(rows) + "\n", "")
        if cmd.startswith("systemctl is-active "):
            units = cmd.split()[2:]
            lines = [self.active.get(u, "inactive") for u in units]
            return SSHResult(0, "\n".join(lines), "")
        if cmd.startswith("systemctl cat "):
            unit = cmd.split()[2]
            return SSHResult(0, UNIT_CATS.get(unit, ""), "")
        if cmd.startswith("cat "):
            texts = []
            for tok in cmd.split()[1:]:
                if tok in ("2>/dev/null", "||", "true"):
                    continue
                texts.append(FILE_CATS.get(tok, ""))
            return SSHResult(0, "\n".join(texts), "")
        # --- 控制 ---
        if "v1/models" in cmd:
            return SSHResult(0, API_MODELS_JSON, "")
        if cmd.startswith("sudo systemctl start"):
            if self.fail_start:
                return SSHResult(1, "", "start failed")
            return SSHResult(0, "", "")
        if cmd.startswith("sudo systemctl stop"):
            return SSHResult(0, "", "")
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
