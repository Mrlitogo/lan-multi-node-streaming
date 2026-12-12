#!/bin/bash
# ============================================================
#  直播系统 —— 安全重启
#
#  为什么需要这个脚本：
#    Ubuntu 桌面（GNOME）在有人登录时会注册 "block 抑制剂"，
#    直接执行 reboot / shutdown 会被拒绝（Operation denied due to
#    active block inhibitor），看起来就像"重启命令没反应"。
#    本脚本会先注销图形会话，再执行重启。
#
#  用法：sudo /opt/live/safe-reboot.sh
#        或双击桌面「安全重启」图标
# ============================================================

set -u

RED=$'\033[31m'; GRN=$'\033[32m'; YEL=$'\033[33m'; BLD=$'\033[1m'; RST=$'\033[0m'
[ -t 1 ] || { RED=""; GRN=""; YEL=""; BLD=""; RST=""; }

if [ "$(id -u)" -ne 0 ]; then
    echo "${RED}需要 root 权限。请用：sudo $0${RST}"
    exit 1
fi

echo
echo "${BLD}════════ 直播系统 · 安全重启 ════════${RST}"
echo
echo "  当前状态："
echo "    开机于:   $(uptime -s)"
echo "    已运行:   $(uptime -p)"
echo "    时间:     $(date '+%Y-%m-%d %H:%M:%S')"
echo

# 显示当前是否有流
STREAMS=$(curl -s --max-time 3 \
    http://127.0.0.1:__API_PORT__/api/v1/streams/ 2>/dev/null \
    | grep -o '"name":"[^"]*"' | head -3 | sed 's/"name":"//;s/"//' | paste -sd', ' -)
if [ -n "$STREAMS" ]; then
    echo "  ${YEL}注意：当前有直播流正在推：${STREAMS}${RST}"
    echo "       重启会中断它们（推流端通常会自动重连）"
    echo
fi

printf "  确认要重启吗？输入 ${BLD}yes${RST} 继续： "
read -r ans
if [ "$ans" != "yes" ]; then
    echo "  已取消。"
    exit 0
fi

echo
echo "  1) 注销图形会话（释放重启抑制剂）…"
for sid in $(loginctl list-sessions --no-legend 2>/dev/null | awk '$3!="root" {print $1}'); do
    loginctl terminate-session "$sid" 2>/dev/null && echo "     已注销会话 $sid"
done
sleep 3

echo "  2) 检查抑制剂…"
REMAIN=$(systemd-inhibit --list 2>/dev/null | grep -c "block" || true)
echo "     剩余 block 抑制剂：$REMAIN"

echo "  3) 执行重启…"
systemctl reboot 2>&1 | head -3
if [ $? -ne 0 ]; then
    echo "     ${YEL}普通重启被拒，改用强制方式${RST}"
    systemctl --force reboot
fi

echo
echo "  ${GRN}重启命令已发出。约 70 秒后服务会自动恢复。${RST}"
echo "  恢复后可以运行：${BLD}livecheck${RST} 确认状态"
echo
