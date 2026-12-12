#!/bin/bash
# ============================================================================
#  重启从机 agent 并自检（2026-10-15）
#
#  为什么需要这一步：从机上 /opt/live-edge/edge-agent 已经是**新代码**了
#  （md5 ba646c21…，含 /viewers 接口 + 场次收尾），但 systemd 里那个进程
#  还是 **2026-10-13 14:45 启动的旧进程** —— 旧代码在内存里，所以 8890 上
#  的 /viewers 一直返回 404。重启一次就生效。
#
#  用法（在从机上，需要 sudo）：
#      sudo systemctl restart live-edge-agent
#      sudo bash /opt/live-edge/edgecheck-agent-restart.sh      # ← 这个自检脚本
#
#  文件位置：从机 /opt/live-edge/edgecheck-agent-restart.sh
# ============================================================================
set -u

TOK="$(grep -E '^AGENT_TOKEN=' /opt/live-edge/edge.conf 2>/dev/null | cut -d= -f2)"
OLD_PID="$(systemctl show -p MainPID --value live-edge-agent 2>/dev/null)"

echo "=============================================================="
echo " 从机 agent 自检（$(date '+%Y-%m-%d %H:%M:%S')）"
echo "=============================================================="
echo
echo "【1】服务状态"
printf "  运行中：%s\n" "$(systemctl is-active live-edge-agent 2>&1)"
printf "  已启用：%s\n" "$(systemctl is-enabled live-edge-agent 2>&1)"
printf "  主进程：%s（重启前是 %s）\n" "$(systemctl show -p MainPID --value live-edge-agent)" "${OLD_PID:-未知}"
printf "  启动于：%s\n" "$(systemctl show -p ActiveEnterTimestamp --value live-edge-agent)"
printf "  代码 MD5：%s（应是 ba646c21c83f05206c8a8e7964771d34）\n" "$(md5sum /opt/live-edge/edge-agent | cut -d' ' -f1)"

echo
echo "【2】老接口（必须都正常）"
printf "  /ping   -> %s\n" "$(curl -s --max-time 5 http://127.0.0.1:8890/ping | head -c 160)"
printf "  /status -> %s\n" "$(curl -s --max-time 5 -H "X-Edge-Token: $TOK" http://127.0.0.1:8890/status | head -c 320)"

echo
echo "【3】新接口 /viewers（重启后应该不再是「没有这个接口」）"
OUT="$(curl -s --max-time 6 -H "X-Edge-Token: $TOK" http://127.0.0.1:8890/viewers)"
echo "  $OUT" | head -c 700
echo
if echo "$OUT" | grep -q '没有这个接口'; then
  echo "  ✗ 还是旧代码 —— 确认重启真的执行了（systemctl restart live-edge-agent）"
else
  echo "  ✓ 新接口已经生效"
fi

echo
echo "【4】场次是否已经复位（那条卡在 2026-10-13 的老场次应该没了）"
python3 - <<'PY' 2>/dev/null || echo "  （解析失败，忽略）"
import json, urllib.request, subprocess
tok = subprocess.run("grep -E '^AGENT_TOKEN=' /opt/live-edge/edge.conf | cut -d= -f2",
                     shell=True, capture_output=True, text=True).stdout.strip()
req = urllib.request.Request("http://127.0.0.1:8890/status", headers={"X-Edge-Token": tok})
d = json.loads(urllib.request.urlopen(req, timeout=5).read().decode())
print("  当前场次开始时间：%r（旧值 '2026-10-13 14:45:53' 不该再出现）" % d.get("session_start"))
print("  这一场样本数：%s   峰值：%s" % (d.get("session_samples"), d.get("session_peak")))
PY

echo
echo "【5】最近日志（有没有 traceback）"
journalctl -u live-edge-agent --since '-3min' --no-pager 2>/dev/null | tail -12
printf "  含 traceback 的行数：%s\n" "$(journalctl -u live-edge-agent --since '-3min' --no-pager 2>/dev/null | grep -ci traceback)"

echo
echo "=============================================================="
echo " 自检结束。把上面【1】~【5】整段贴回给开发机那边即可。"
echo "=============================================================="
