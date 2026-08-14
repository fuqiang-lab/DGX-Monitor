#!/bin/sh
# dgx-monitor 容器入口：
# 1) 从只读挂载 /host-ssh（宿主机 ~/.ssh）与 /nvsync（NVIDIA Sync 配置）复制
#    SSH 材料到容器可写层 /root/.ssh 并修正权限（Windows 挂载默认 777，
#    OpenSSH 要求目录 700、私钥/配置 600）
# 2) 将 NVIDIA Sync 生成的 SSH 别名（DGX-Spark0x）合并进容器 ssh config，
#    并把 Windows 绝对路径替换为容器内路径
set -e

if [ -d /host-ssh ]; then
  mkdir -p /root/.ssh
  cp -a /host-ssh/. /root/.ssh/ 2>/dev/null || cp -r /host-ssh/. /root/.ssh/
fi
if [ -f /nvsync/nvsync.key ]; then
  cp /nvsync/nvsync.key /root/.ssh/nvsync.key
fi

chmod 700 /root/.ssh
chmod 600 /root/.ssh/config 2>/dev/null || true
chmod 600 /root/.ssh/id_* 2>/dev/null || true
chmod 600 /root/.ssh/nvsync.key 2>/dev/null || true
chmod 644 /root/.ssh/*.pub 2>/dev/null || true
chmod 644 /root/.ssh/known_hosts 2>/dev/null || true

python - <<'PY'
import os
import pathlib

cfg_p = pathlib.Path('/root/.ssh/config')
lines = cfg_p.read_text(encoding='utf-8').splitlines() if cfg_p.exists() else []

# 去掉指向 Windows 的 Include 行（容器内不可访问），并重写 Windows 主目录路径
clean = []
for l in lines:
    if l.strip().startswith('Include'):
        continue
    clean.append(l.replace(r'C:\Users\fuqia\.ssh', '/root/.ssh')
                  .replace('C:/Users/fuqia/.ssh', '/root/.ssh'))
lines = clean

nvsync = pathlib.Path('/nvsync/ssh_config')
if nvsync.exists():
    extra = nvsync.read_text(encoding='utf-8')
    extra = extra.replace(r'C:\Users\fuqia\AppData\Local\NVIDIA Corporation\Sync\config\nvsync.key',
                          '/root/.ssh/nvsync.key')
    extra = extra.replace('C:/Users/fuqia/AppData/Local/NVIDIA Corporation/Sync/config/nvsync.key',
                          '/root/.ssh/nvsync.key')
    extra_lines = [l for l in extra.splitlines() if l.strip()
                   and not l.strip().startswith('Include')]
    lines += [''] + extra_lines

cfg_p.write_text('\n'.join(lines) + '\n', encoding='utf-8')
os.chmod(cfg_p, 0o600)
print('[entrypoint] ssh config 已就绪: /root/.ssh/config')
PY

exec "$@"
