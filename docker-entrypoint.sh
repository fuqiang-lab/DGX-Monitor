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
import re

cfg_p = pathlib.Path('/root/.ssh/config')
lines = cfg_p.read_text(encoding='utf-8').splitlines() if cfg_p.exists() else []

# Windows 用户主目录 → 容器内路径。
# ⚠️ 不能写死 C:\Users\fuqia：换一台机器（用户名不同）Include / IdentityFile
# 就全部指向不存在的路径，症状是「容器里所有设备 Host key / key 加载失败」。
# 这里按 `X:\Users\<任意用户名>\...` 泛化匹配，并顺手把反斜杠归一化。
# 注意 NVIDIA Sync 的 key 路径含空格（"NVIDIA Corporation"），必须先单独匹配。
_RE_NVSYNC_KEY = re.compile(
    r'[A-Za-z]:[\\/]Users[\\/][^\\/\s"\']+[\\/]AppData[\\/]Local[\\/]'
    r'NVIDIA Corporation[\\/]Sync[\\/]config[\\/]nvsync\.key', re.I)
_RE_WIN_SSH = re.compile(
    r'[A-Za-z]:[\\/]Users[\\/][^\\/\s"\']+[\\/]\.ssh((?:[\\/][^\s"\']*)?)', re.I)


def _to_container_path(text: str) -> str:
    text = _RE_NVSYNC_KEY.sub('/root/.ssh/nvsync.key', text)

    def repl(m):
        rest = (m.group(1) or '').replace('\\', '/')
        # C:\Users\<u>\.ssh\id_x → /root/.ssh/id_x
        return '/root/.ssh' + rest

    return _RE_WIN_SSH.sub(repl, text)


# 去掉指向 Windows 的 Include 行（容器内不可访问），并重写主目录路径
clean = []
for l in lines:
    if l.strip().startswith('Include'):
        continue
    clean.append(_to_container_path(l))
lines = clean

# 幂等标记：容器 restart 会重跑本脚本，必须先把上一轮追加的段落切掉，
# 否则 NVIDIA Sync 别名块会一次 restart 追加一份、越积越多。
MARKER = '# >>> dgx-monitor entrypoint: managed block'
if MARKER in lines:
    lines = lines[:lines.index(MARKER)]

# Host * 兜底：宿主机 known_hosts 未必挂得进来（Windows 上 $HOME 常为空），
# 没有 known_hosts 时 ssh 会以 "Host key verification failed" 直接失败。
# accept-new = 首次自动记录、已记录的不匹配则拒绝（比 yes 安全，比默认可用）。
# 与 paramiko 通道的 AutoAddPolicy 行为保持一致。
managed = [MARKER, 'Host *', '    StrictHostKeyChecking accept-new',
           '    UserKnownHostsFile /root/.ssh/known_hosts']

nvsync = pathlib.Path('/nvsync/ssh_config')
if nvsync.exists():
    extra = _to_container_path(nvsync.read_text(encoding='utf-8'))
    extra_lines = [l for l in extra.splitlines() if l.strip()
                   and not l.strip().startswith('Include')]
    managed += [''] + extra_lines

lines += [''] + managed
cfg_p.write_text('\n'.join(lines) + '\n', encoding='utf-8')
os.chmod(cfg_p, 0o600)
print('[entrypoint] ssh config 已就绪: /root/.ssh/config')
PY

exec "$@"
