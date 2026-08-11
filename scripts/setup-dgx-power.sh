#!/bin/bash
# setup-dgx-power.sh — 在两台 DGX Spark 上安装"电源免密 sudo"配置。
#
# 用途：允许监控面板通过 SSH 无密码执行 reboot / poweroff。
# 需要 sudo 密码，仅在首次安装时执行一次：
#
#   ssh DGX-Spark01 'bash -s' < scripts/setup-dgx-power.sh
#   ssh DGX-Spark02 'bash -s' < scripts/setup-dgx-power.sh
#
# 验证：面板「设备卡片」的 重启/关机 按钮将变为可用；
#       或手动执行 `sudo -n systemctl reboot --help` 不再询问密码。
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "==> 需要 root，重新以 sudo 执行..."
  exec sudo bash "$0"
fi

USER="${SUDO_USER:-fuqiang}"
CONF=/etc/sudoers.d/dgx-power

cat > "$CONF" <<EOF
${USER} ALL=(ALL) NOPASSWD: /usr/bin/systemctl reboot, /usr/bin/systemctl poweroff
EOF
chmod 440 "$CONF"

echo "==> 校验语法..."
if ! visudo -c -f "$CONF" >/dev/null 2>&1; then
  echo "!! visudo 校验失败，回滚"
  rm -f "$CONF"
  exit 1
fi

echo "==> 免密验证（不应提示输入密码）:"
if sudo -n -l | grep -qE 'systemctl (reboot|poweroff)'; then
  echo "[OK] 电源免密 sudo 已生效: $CONF"
else
  echo "!! 验证失败，请手动检查 $CONF"
  exit 1
fi
