#!/usr/bin/env bash
# ============================================================================
#  局域网多节点流媒体分发系统 —— 从机（边缘节点）一键安装
#
#  ⚠️ 顺序很重要：**先装主机，再装从机**。
#     从机的播放器页、控制台页面是从主机同步过来的（装完自动跑 edge-sync）；
#     主机还没装好/连不上就装从机，结果是"首页能开、点观看 404"。
#     已经先装了从机也不要紧：等主机装好后，在这台从机上跑一次
#         sudo edge-sync
#     然后 sudo edgecheck 确认「/players/index.html」是 200 就行了。
#
#  用法（在一台全新的 Ubuntu 上，把整个 live-edge 目录拷过去）：
#      1) 拷目录（U 盘 / scp 都行）
#      2) 进到那个目录，执行：
#             sudo bash install.sh
#      3) 回答几个问题 —— 都有默认值，不想改直接回车
#      4) 最后自动自检；看到「从机装好了」，再去主机网页「从机」页签看它在不在
#
#  其它用法：
#      sudo bash install.sh --dry-run   只问问题和检查环境，一个文件都不改
#      sudo bash install.sh --yes       全用默认值（无人值守；主机地址仍必须给）
#      sudo bash install.sh --master=192.168.1.6 --token=xxxx --name=区域节点
#      sudo bash install.sh --offline   不联网：只用本地镜像 + 部署包里的离线镜像包
#      sudo bash install.sh --image-tar=/路径   直接导入指定的离线镜像包
#      sudo bash install.sh --help      看这些说明
#
#  它装什么：Docker（缺才装）+ SRS 边缘节点 + 一个 nginx（对外网页口）+
#            一个常驻 agent（让主机网页能测连接/看状态/改名/重启/踢观众）
#  它不改什么：不动这台机器上别的软件和配置；不碰主机
#
#  ⚠️ 线路号**可以不填**（2026-10-17 用户决定）：认机器靠它的 IP，
#     给人看的标签是「名字」，名字以后在主机网页上随时能改。
# ============================================================================

set -u

BASE="/opt/live-edge"
BUNDLE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$BUNDLE_DIR/deploy"

DRY_RUN=0
ASSUME_YES=0
ARG_MASTER=""; ARG_TOKEN=""; ARG_NAME=""; ARG_LINE=""
OFFLINE_ONLY=0           # --offline：不联网，只用本地镜像 + 离线镜像包
IMAGE_TAR=""             # --image-tar=/路径：直接导入这个离线镜像包

if [ -t 1 ]; then
  RED=$'\033[31m'; GRN=$'\033[32m'; YEL=$'\033[33m'; BLD=$'\033[1m'; RST=$'\033[0m'
else
  RED=""; GRN=""; YEL=""; BLD=""; RST=""
fi
LINE="============================================================"
say()  { printf '%s\n' "$*"; }
ok()   { printf '%s%s%s\n' "$GRN" "$*" "$RST"; }
warn() { printf '%s%s%s\n' "$YEL" "$*" "$RST"; }
bad()  { printf '%s%s%s\n' "$RED" "$*" "$RST"; }
section() { printf '\n%s%s%s\n%s  %s%s\n%s%s%s\n' "$BLD" "$LINE" "$RST" "$BLD" "$*" "$RST" "$BLD" "$LINE" "$RST"; }
die()  { bad ""; bad "  安装中止：$*"; bad ""; exit 1; }

usage() { awk 'NR>1 { if ($0 !~ /^#/) exit; sub(/^# ?/, ""); print }' "$0"; exit 0; }

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --yes|-y)  ASSUME_YES=1 ;;
    --help|-h) usage ;;
    --master=*) ARG_MASTER="${arg#*=}" ;;
    --token=*)  ARG_TOKEN="${arg#*=}" ;;
    --name=*)   ARG_NAME="${arg#*=}" ;;
    --line=*)   ARG_LINE="${arg#*=}" ;;
    --offline)  OFFLINE_ONLY=1 ;;
    --image-tar=*) IMAGE_TAR="${arg#*=}" ;;
    *) die "不认识的参数：$arg（用 --help 看用法）" ;;
  esac
done

# ---------------------------------------------------------------- 小工具
ask() {   # ask "问题" "默认值"  → 答案写到 ASK_RESULT
  local q="$1" def="${2:-}"
  if [ "$ASSUME_YES" = "1" ] || [ ! -t 0 ]; then ASK_RESULT="$def"; return 0; fi
  local hint=""
  [ -n "$def" ] && hint=" [默认：$def]"
  printf '  %s%s：' "$q" "$hint"
  local ans=""
  read -r ans || true
  [ -n "$ans" ] && ASK_RESULT="$ans" || ASK_RESULT="$def"
}

my_lan_ip() {
  local ip
  ip="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}')"
  [ -n "$ip" ] || ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
  printf '%s' "$ip"
}

conf_get() {   # 读现有配置（重装时保留）
  local k="$1" f="$BASE/edge.conf"
  [ -f "$f" ] || return 0
  grep -E "^${k}=" "$f" 2>/dev/null | tail -1 | cut -d= -f2-
}

rand_token() { LC_ALL=C tr -dc 'a-z0-9' < /dev/urandom | head -c 24; }

# ---------------------------------------------------------------- 开始
# 注意：**--dry-run 不需要 root**（它只问问题、打印计划，一个文件都不改），
# 方便你在真机上先看一眼。真正的安装（下面第 5 步之前）才要求 root。
if [ "$DRY_RUN" != "1" ] && [ "$(id -u)" != "0" ]; then
  die "这个脚本要用 sudo 跑：sudo bash install.sh（只想看看就问：sudo bash install.sh --dry-run）"
fi

section "直播系统 · 从机（边缘节点）安装"
say "  安装目录：$BASE"
say "  安装包目录：$BUNDLE_DIR"

# 兼容两种运行位置（2026-10-17 加的）：
#   ① 安装包目录（旁边有 deploy/）—— 正常拷过去装
#   ② 已经装过的机器（模板在 $BASE/templates、编排在 $BASE/compose.yaml）
#      —— 有人会直接 sudo bash /opt/live-edge/install.sh 重跑，这样也能用
COMPOSE_SRC="$SRC/compose.yaml"
AGENT_SRC="$BUNDLE_DIR/edge-agent"
if [ ! -f "$SRC/srs.conf" ] && [ -f "$BASE/templates/srs.conf" ]; then
  warn "  没看到安装包的 deploy/，改用这台机器上已有的模板（$BASE/templates）重装"
  SRC="$BASE/templates"
  COMPOSE_SRC="$BASE/compose.yaml"
  AGENT_SRC="$BASE/edge-agent"
fi
[ -f "$SRC/srs.conf" ] || die "安装包不完整：找不到 $SRC/srs.conf（要整个 live-edge 目录一起拷过来）"
[ -f "$SRC/nginx.conf" ] || die "安装包不完整：找不到 $SRC/nginx.conf"
[ -f "$COMPOSE_SRC" ] || die "安装包不完整：找不到 $COMPOSE_SRC"
[ -f "$AGENT_SRC" ] || die "安装包不完整：找不到 $AGENT_SRC"

LOCAL_IP="$(my_lan_ip)"
[ -n "$LOCAL_IP" ] || warn "  没探测到本机 IP（后面填端口不影响，但注册到主机可能失败）"

# ---------------------------------------------------------------- 二次运行：五个选项
desktop_dir() {
  local u="${SUDO_USER:-}"
  if [ -n "$u" ] && [ -d "/home/$u/桌面" ]; then printf '%s' "/home/$u/桌面"; return 0; fi
  if [ -n "$u" ] && [ -d "/home/$u/Desktop" ]; then printf '%s' "/home/$u/Desktop"; return 0; fi
  if [ -n "$u" ] && [ "$u" != "root" ]; then printf '%s' "/home/$u"; return 0; fi
  printf '%s' "/root"
}

backup_edge() {
  local why="$1" stamp dir u
  stamp="$(date +%Y%m%d-%H%M%S)"
  dir="$(desktop_dir)/直播系统-从机备份-$stamp"
  if ! mkdir -p "$dir" 2>/dev/null; then
    dir="/root/直播系统-从机备份-$stamp"
    mkdir -p "$dir" 2>/dev/null || { warn "  备份目录建不了，跳过导出"; return 1; }
  fi
  say "  正在把旧配置 / 日志导出到：$dir"
  [ -f "$BASE/edge.conf" ] && cp -a "$BASE/edge.conf" "$dir/" 2>/dev/null
  [ -f "$BASE/web/nav.js" ] && cp -a "$BASE/web/nav.js" "$dir/" 2>/dev/null
  journalctl -u live-edge-agent --no-pager -n 2000 >"$dir/日志-最近2000行.txt" 2>/dev/null || true
  cat >"$dir/说明.txt" <<EOF
这是「$why」之前自动导出的：从机配置（edge.conf）、导航文件、最近日志。
录像不在这台从机上（在主机 /opt/live/records），重装/卸载从机都不会动它。
EOF
  u="$(stat -c %u:%g "$(dirname "$dir")" 2>/dev/null)"
  [ -n "$u" ] && chown -R "$u" "$dir" 2>/dev/null
  ok "  导出完成：$dir"
  BACKUP_DIR="$dir"
}

edge_config_only() {
  say ""
  say "  改配置：方括号里是现在的值，**直接回车 = 不改**。"
  say ""
  local mip mport name line watch rtmp agent n_token
  mip="$(conf_get MASTER_IP)";           [ -n "$mip" ]   || mip="192.168.1.6"
  mport="$(conf_get MASTER_WATCH_PORT)"; [ -n "$mport" ] || mport="8888"
  name="$(conf_get NAME)"; line="$(conf_get LINE)"
  watch="$(conf_get WATCH_PORT)";        [ -n "$watch" ] || watch="8888"
  rtmp="$(conf_get RTMP_PORT)";          [ -n "$rtmp" ]  || rtmp="1935"
  agent="$(conf_get AGENT_PORT)";        [ -n "$agent" ] || agent="8890"

  local o_mip="$mip" o_mport="$mport" o_name="$name" o_line="$line" \
        o_watch="$watch" o_rtmp="$rtmp" o_agent="$agent"

  ask "主机地址" "$mip";          mip="$ASK_RESULT"
  ask "主机网页端口" "$mport";     mport="$ASK_RESULT"
  ask "这台的名字" "$name";        name="$ASK_RESULT"
  ask "线路号（可留空）" "$line";   line="$ASK_RESULT"
  say  "  注册密钥：回车 = 不改（现在是设置好的）。"
  ask "注册密钥" "";               n_token="$ASK_RESULT"
  ask "网页端口（观众访问）" "$watch"; watch="$ASK_RESULT"
  ask "推流端口" "$rtmp";          rtmp="$ASK_RESULT"
  ask "agent 端口" "$agent";       agent="$ASK_RESULT"

  local -a ch=()
  [ "$mip"   != "$o_mip"   ] && ch+=("master=$mip")
  [ "$mport" != "$o_mport" ] && ch+=("master_watch_port=$mport")
  [ "$name"  != "$o_name"  ] && ch+=("name=$name")
  [ "$line"  != "$o_line"  ] && ch+=("line=$line")
  [ -n "$n_token" ]          && ch+=("master_token=$n_token")
  [ "$watch" != "$o_watch" ] && ch+=("watch_port=$watch")
  [ "$rtmp"  != "$o_rtmp"  ] && ch+=("rtmp_port=$rtmp")
  [ "$agent" != "$o_agent" ] && ch+=("agent_port=$agent")

  if [ "${#ch[@]}" -eq 0 ]; then
    say ""
    ok "  这次没有改动，和原来一模一样。"
    say ""
    say "  以后想改，直接敲这些命令就行（改完自动生效）："
    say "    sudo edgeconfig set master=$o_mip"
    say "    sudo edgeconfig set name=${o_name:-新名字}"
    say "    sudo edgeconfig set line=${o_line:-2}"
    say "    sudo edgeconfig set master_token=密钥"
    say "    sudo edgeconfig set watch_port=$o_watch"
    say ""
    say "  已退出，什么都没改。想再走一遍就再跑一次：sudo bash install.sh"
    exit 0
  fi

  local bad="" p
  for p in "$watch" "$rtmp" "$agent" "$mport"; do
    case "$p" in ''|*[!0-9]*) bad="$bad $p" ;; esac
  done
  [ -z "$bad" ] || die "端口必须是数字（你填的是：$bad），没有改任何东西"

  say ""
  say "  正在应用：${ch[*]}"
  "$BASE/edgeconfig" set "${ch[@]}" || die "应用失败（看上面的输出）"
  case " ${ch[*]} " in
    *" master="*|*" master_token="*)
      systemctl restart live-edge-agent >/dev/null 2>&1 || true ;;
  esac

  say ""
  ok "  改好了。当前设置："
  "$BASE/edgeconfig" 2>&1 \
    | sed -e 's/^MASTER_TOKEN=.*/MASTER_TOKEN=（已设置）/; s/^AGENT_TOKEN=.*/AGENT_TOKEN=（已设置）/' \
    | sed 's/^/    /'
  say ""
  say "  自检一下：sudo edgecheck"
  exit 0
}

edge_full_reinstall() {
  say ""
  warn "  已选：配置全不要，完整重装。"
  [ -f "$BUNDLE_DIR/deploy/srs.conf" ] || \
    die "完整重装要用安装包目录里的 install.sh（这台机器上只有旧文件，删了就回不来）"
  backup_edge "完整重装"
  systemctl stop live-edge-agent >/dev/null 2>&1 || true
  ( cd "$BASE" 2>/dev/null && docker compose down ) >/dev/null 2>&1 || true
  rm -rf "$BASE"
  ok "  旧配置和程序已清掉。"
  say "  接下来按「全新安装」走，会重新问参数。"
}

edge_uninstall() {
  say ""
  warn "  已选：卸载（停服务、删程序）。"
  say  "  录像在主机上（/opt/live/records），卸载这台从机不会动它。"
  backup_edge "卸载"
  systemctl disable --now live-edge-agent >/dev/null 2>&1 || true
  systemctl disable --now live-edge >/dev/null 2>&1 || true
  rm -f /etc/systemd/system/live-edge-agent.service /etc/systemd/system/live-edge.service
  systemctl daemon-reload >/dev/null 2>&1 || true
  ( cd "$BASE" 2>/dev/null && docker compose down ) >/dev/null 2>&1 || true
  docker rm -f srs-edge srs-edge-nginx >/dev/null 2>&1 || true
  rm -f /usr/local/bin/edgeconfig /usr/local/bin/edgecheck /usr/local/bin/edge-sync \
        /usr/local/bin/edge-rdp /usr/local/bin/edgecheck-agent
  rm -rf "$BASE"
  say ""
  ok "  卸载完成。"
  [ -n "${BACKUP_DIR:-}" ] && say "  旧配置/日志在桌面：$BACKUP_DIR"
  say "  录像没被动过，在主机上。"
  exit 0
}

REINSTALL=0
if [ -f "$BASE/edge.conf" ]; then
  REINSTALL=1
  section "这台机器已经装过了"
  say "  当前设置："
  sed -e 's/^MASTER_TOKEN=.*/MASTER_TOKEN=（已设置）/; s/^AGENT_TOKEN=.*/AGENT_TOKEN=（已设置）/' \
      "$BASE/edge.conf" 2>/dev/null | sed 's/^/    /'
  say ""
  say "  你想怎么做？"
  say "    1) 什么都不做，退出（默认）"
  say "    2) 只改配置（进 edgeconfig），不重装"
  say "    3) 只重装程序（修复），配置/名字/密钥都不动"
  say "    4) 配置全不要，完整重装（旧配置先导出到桌面）"
  say "    5) 卸载（先导出到桌面）"
  say ""
  say "  ⚠️ 录像不在这台从机上（在主机 /opt/live/records），选 4 或 5 都不会动它。"
  say ""
  local CH="1"
  if [ "$ASSUME_YES" = "1" ]; then
    CH=3                      # 无人值守重跑 = 只修复，配置不动（和以前行为一致）
  elif [ -t 0 ]; then
    ask "请输入序号后回车（1~5，默认 1）" "1"
    CH="$ASK_RESULT"
  fi
  case "$CH" in
    2) edge_config_only ;;
    3) : ;;                      # 修复：保持原流程（配置由 conf_get 保留）
    4) edge_full_reinstall ;;
    5) edge_uninstall ;;
    *) say ""; say "  已退出，什么都没改。"; exit 0 ;;
  esac
fi

# ---------------------------------------------------------------- 问答
section "几个问题（都有默认值，回车即可）"

DEF_MASTER="${ARG_MASTER:-$(conf_get MASTER_IP)}"
[ -n "$DEF_MASTER" ] || DEF_MASTER="192.168.1.6"
MASTER_IP="$DEF_MASTER"
if [ -z "$ARG_MASTER" ]; then
  ask "主机地址（主机的局域网 IP）" "$DEF_MASTER"
  MASTER_IP="$ASK_RESULT"
fi
[ -n "$MASTER_IP" ] || die "主机地址不能为空"

DEF_WPORT="$(conf_get MASTER_WATCH_PORT)"; DEF_WPORT="${DEF_WPORT:-8888}"
MASTER_WATCH_PORT="$DEF_WPORT"
if [ "$ASSUME_YES" != "1" ] && [ -t 0 ]; then
  ask "主机网页端口" "$DEF_WPORT"; MASTER_WATCH_PORT="$ASK_RESULT"
fi

DEF_NAME="${ARG_NAME:-$(conf_get NAME)}"
[ -n "$DEF_NAME" ] || DEF_NAME="从机-$([ -n "$LOCAL_IP" ] && printf '%s' "${LOCAL_IP##*.}" || printf 'x')"
NAME="$DEF_NAME"
if [ -z "$ARG_NAME" ] && [ "$ASSUME_YES" != "1" ] && [ -t 0 ]; then
  ask "这台从机的名字（以后可在主机网页上改）" "$DEF_NAME"
  NAME="$ASK_RESULT"
fi

LINE_NUM="${ARG_LINE:-$(conf_get LINE)}"
if [ -z "$ARG_LINE" ] && [ "$ASSUME_YES" != "1" ] && [ -t 0 ]; then
  say  "  线路号：现在不是必须的（认机器靠 IP + 名字）。想加就填个数字，不想就回车留空。"
  ask "线路号（可留空）" "${LINE_NUM:-}"
  LINE_NUM="$ASK_RESULT"
fi

DEF_TOKEN="${ARG_TOKEN:-$(conf_get MASTER_TOKEN)}"
TOKEN="$DEF_TOKEN"
if [ -z "$ARG_TOKEN" ] && [ "$ASSUME_YES" != "1" ] && [ -t 0 ]; then
  say  "  注册密钥：在**主机控制台 →「从机」页签**最下面能看到（叫“从机注册密钥”）。"
  say  "  留空也能装，但这台从机就**不会自动出现在主机网页上**（可以装完再补）。"
  ask "注册密钥（可留空）" "$DEF_TOKEN"
  TOKEN="$ASK_RESULT"
fi

DEF_WATCH="$(conf_get WATCH_PORT)"; DEF_WATCH="${DEF_WATCH:-8888}"
DEF_RTMP="$(conf_get RTMP_PORT)"; DEF_RTMP="${DEF_RTMP:-1935}"
DEF_AGENT="$(conf_get AGENT_PORT)"; DEF_AGENT="${DEF_AGENT:-8890}"
WATCH_PORT="$DEF_WATCH"; RTMP_PORT="$DEF_RTMP"; AGENT_PORT="$DEF_AGENT"
if [ "$ASSUME_YES" != "1" ] && [ -t 0 ]; then
  ask "这台从机的网页端口（观众访问用）" "$DEF_WATCH"; WATCH_PORT="$ASK_RESULT"
  ask "推流端口" "$DEF_RTMP"; RTMP_PORT="$ASK_RESULT"
  ask "agent 端口（主机网页调它用）" "$DEF_AGENT"; AGENT_PORT="$ASK_RESULT"
fi

AGENT_TOKEN="$(conf_get AGENT_TOKEN)"
[ -n "$AGENT_TOKEN" ] || AGENT_TOKEN="$(rand_token)"

# 回答汇总
section "将要这样装"
say  "  主机地址      ：$MASTER_IP:$MASTER_WATCH_PORT"
say  "  这台的名字    ：$NAME"
say  "  线路号        ：$([ -n "$LINE_NUM" ] && printf '%s' "$LINE_NUM" || printf '（不填）')"
say  "  注册密钥      ：$([ -n "$TOKEN" ] && printf '已填写（%s…）' "${TOKEN:0:6}" || printf '（空 —— 不会自动注册到主机）')"
say  "  本机地址      ：${LOCAL_IP:-未探测到}"
say  "  观众访问      ：http://${LOCAL_IP:-本机IP}:$WATCH_PORT/"
say  "  推流          ：rtmp://${LOCAL_IP:-本机IP}:$RTMP_PORT/live/"
say  "  安装目录      ：$BASE"
[ -n "$LINE_NUM" ] && case "$LINE_NUM" in *[!0-9]*) warn "  线路号不是数字（会原样保存，不影响识别）" ;; esac

if [ "$DRY_RUN" = "1" ]; then
  section "这是 --dry-run：只问问题、不改任何文件"
  ok "  问答和检查都通过。真要装就再跑一次：sudo bash install.sh"
  exit 0
fi

# 到这里才真的要动系统 —— 必须有 root
[ "$(id -u)" = "0" ] || die "这个脚本要用 sudo 跑：sudo bash install.sh"

if [ "$ASSUME_YES" != "1" ] && [ -t 0 ]; then
  ask "开始安装？输入 yes 继续" "yes"
  [ "$ASK_RESULT" = "yes" ] || { say "  已取消，什么都没改。"; exit 0; }
fi

# ---------------------------------------------------------------- 依赖
# 官方 Ubuntu 软件源连不上时，换国内镜像（阿里云 → 清华），都不行就还原。
# 只在 apt update / 装包**已经失败**时调用（正常安装绝不会动你的源）。
try_apt_mirror() {
  local stamp f m good=0
  stamp="/var/backups/live-apt-$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$stamp" 2>/dev/null || return 1
  for f in /etc/apt/sources.list /etc/apt/sources.list.d/ubuntu.sources; do
    [ -f "$f" ] || continue
    cp -a "$f" "$stamp/$(basename "$f")" 2>/dev/null || true
  done
  for m in "https://mirrors.aliyun.com/ubuntu" \
           "https://mirrors.tuna.tsinghua.edu.cn/ubuntu"; do
    for f in /etc/apt/sources.list /etc/apt/sources.list.d/ubuntu.sources; do
      [ -f "$f" ] || continue
      [ -f "$stamp/$(basename "$f")" ] && cp -a "$stamp/$(basename "$f")" "$f" 2>/dev/null || true
      sed -i -E "s#https?://[A-Za-z0-9._-]*ubuntu\.com/ubuntu#${m}#g" "$f" 2>/dev/null || true
    done
    say "    试 $m …"
    if apt-get update -qq >/dev/null 2>&1; then
      ok "  已换成 $m（原来的源备份在 $stamp）"
      good=1
      break
    fi
  done
  if [ "$good" != "1" ]; then
    for f in /etc/apt/sources.list /etc/apt/sources.list.d/ubuntu.sources; do
      [ -f "$stamp/$(basename "$f")" ] && cp -a "$stamp/$(basename "$f")" "$f" 2>/dev/null || true
    done
    apt-get update -qq >/dev/null 2>&1 || true
    warn "  国内源也没成功，已经还原原来的源"
    return 1
  fi
  return 0
}

section "1/7 检查依赖"

# 顺序很重要（2026-10-17 在 edge2 上踩到的真 bug）：
#   以前是"先发现没 Docker → 直接 curl get.docker.com | sh"，
#   可**全新的机器上连 curl 都没有** → `curl: 未找到命令`；
#   更坑的是 `curl ... | sh` 这种管道的退出码取的是最后一个命令（sh 读空输入也算成功），
#   所以 `|| die` 根本没触发，脚本还打印了"Docker 已装"，一路错到后面。
# 现在：① 先把基础包装上（含 curl）② 再装 Docker，且**不用管道**、装完必须能见到命令。

# ① 基础包（离线也能用：apt 失败就跳过，后面会逐项判断）
warn "  准备基础工具（curl / python3）…"
DEBIAN_FRONTEND=noninteractive apt-get update -qq >/dev/null 2>&1 || true
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq curl ca-certificates python3 iproute2 >/dev/null 2>&1 || true
if ! command -v curl >/dev/null 2>&1 || ! command -v python3 >/dev/null 2>&1; then
  warn "  基础包装不上（官方源连不上？），试着换国内源（阿里云 → 清华）…"
  try_apt_mirror || true
  DEBIAN_FRONTEND=noninteractive apt-get update -qq >/dev/null 2>&1 || true
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq curl ca-certificates python3 iproute2 >/dev/null 2>&1 || true
fi
for c in curl python3; do
  command -v $c >/dev/null 2>&1 || die "基础命令 $c 装不上（这台机器能上外网吗？或者先手动装：apt install -y $c）"
done
ok "  基础工具就绪（curl / python3）"

# ② Docker
# 国内网络下 get.docker.com 经常拉不动，所以除了官方脚本，还准备了
# 「阿里云的 docker-ce 源」和「系统自带的 docker.io」两条后路（2026-10-21 加）。
install_docker_aliyun() {
  local codename arch
  codename="$( . /etc/os-release 2>/dev/null; printf '%s' "${UBUNTU_CODENAME:-${VERSION_CODENAME:-}}" )"
  [ -n "$codename" ] || { warn "  认不出这台的 Ubuntu 版本号，跳过阿里云源"; return 1; }
  arch="$(dpkg --print-architecture 2>/dev/null || echo amd64)"
  mkdir -p /etc/apt/keyrings
  curl -fsSL --max-time 60 https://mirrors.aliyun.com/docker-ce/linux/ubuntu/gpg \
    -o /etc/apt/keyrings/docker.asc 2>/dev/null || { warn "  下不到阿里云的 Docker 签名文件"; return 1; }
  chmod a+r /etc/apt/keyrings/docker.asc
  printf 'deb [arch=%s signed-by=/etc/apt/keyrings/docker.asc] https://mirrors.aliyun.com/docker-ce/linux/ubuntu %s stable\n' \
    "$arch" "$codename" > /etc/apt/sources.list.d/docker.list
  DEBIAN_FRONTEND=noninteractive apt-get update -qq >/dev/null 2>&1 || true
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
    docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin \
    >/dev/null 2>&1 || return 1
  return 0
}

if command -v docker >/dev/null 2>&1; then
  ok "  Docker 已装（$(docker --version 2>/dev/null | head -c 40)）"
else
  warn "  没装 Docker，正在装（要能上外网，可能要几分钟）…"
  DOCKER_OK=0
  # 先试官方脚本：**下载到文件再执行**，不用管道（避免上面的坑）
  if curl -fsSL --max-time 180 https://get.docker.com -o /tmp/get-docker.sh 2>/dev/null; then
    if sh /tmp/get-docker.sh >/dev/null 2>&1 && command -v docker >/dev/null 2>&1; then
      DOCKER_OK=1
      ok "  Docker 装好了（官方脚本）"
    fi
  fi
  # 官方脚本不行 → 阿里云的 docker-ce 源（国内能连）
  if [ "$DOCKER_OK" != "1" ]; then
    warn "  官方脚本没成功，改用阿里云的 Docker 源 …"
    if install_docker_aliyun && command -v docker >/dev/null 2>&1; then
      DOCKER_OK=1
      ok "  Docker 装好了（阿里云 docker-ce 源）"
    fi
  fi
  # 还不行 → 用 Ubuntu 自带的包
  if [ "$DOCKER_OK" != "1" ]; then
    warn "  还是不行，改用系统自带的 docker.io + compose 插件 …"
    if DEBIAN_FRONTEND=noninteractive apt-get install -y -qq docker.io docker-compose-v2 >/dev/null 2>&1 \
       || DEBIAN_FRONTEND=noninteractive apt-get install -y -qq docker.io docker-compose-plugin >/dev/null 2>&1; then
      DOCKER_OK=1
      ok "  Docker 装好了（apt 包）"
    fi
  fi
  [ "$DOCKER_OK" = "1" ] || die "Docker 装失败。没外网的话：先手动装好 docker 和 compose 插件，再重跑这个脚本。"
fi

command -v docker >/dev/null 2>&1 || die "找不到 docker 命令"
systemctl enable --now docker >/dev/null 2>&1 || true
docker compose version >/dev/null 2>&1 || die "缺 docker compose 插件（apt install -y docker-compose-v2 或 docker-compose-plugin）"
ok "  docker compose 可用（$(docker compose version 2>/dev/null | head -c 40)）"

# ---------------------------------------------------------------- 目录与文件
section "2/7 放文件到 $BASE"
mkdir -p "$BASE/templates" "$BASE/web"
# 源和目标可能是同一份（在已装机器上重跑）：cp 自己到自己会报错，先判断再拷
same_file() { [ "$(readlink -f "$1" 2>/dev/null)" = "$(readlink -f "$2" 2>/dev/null)" ]; }
same_file "$SRC/srs.conf"   "$BASE/templates/srs.conf"   || cp -f "$SRC/srs.conf"   "$BASE/templates/srs.conf"
same_file "$SRC/nginx.conf" "$BASE/templates/nginx.conf" || cp -f "$SRC/nginx.conf" "$BASE/templates/nginx.conf"
same_file "$COMPOSE_SRC"    "$BASE/compose.yaml"          || cp -f "$COMPOSE_SRC"   "$BASE/compose.yaml"
for f in edge-agent edgeconfig edge-rdp edgecheck edge-sync edgecheck-agent-restart.sh; do
  [ -f "$BUNDLE_DIR/$f" ] || continue
  same_file "$BUNDLE_DIR/$f" "$BASE/$f" || cp -f "$BUNDLE_DIR/$f" "$BASE/$f"
done
if [ -d "$BUNDLE_DIR/web" ] && ! same_file "$BUNDLE_DIR/web" "$BASE/web"; then
  cp -f "$BUNDLE_DIR/web/"* "$BASE/web/" 2>/dev/null || true
fi
chmod +x "$BASE/edge-agent" "$BASE/edgeconfig" "$BASE/edge-rdp" "$BASE/edgecheck" \
         "$BASE/edge-sync" "$BASE/edgecheck-agent-restart.sh" 2>/dev/null || true
ln -sf "$BASE/edgeconfig" /usr/local/bin/edgeconfig
ln -sf "$BASE/edgecheck"  /usr/local/bin/edgecheck
ln -sf "$BASE/edge-sync"  /usr/local/bin/edge-sync
ln -sf "$BASE/edge-rdp"   /usr/local/bin/edge-rdp
ln -sf "$BASE/edgecheck-agent-restart.sh" /usr/local/bin/edgecheck-agent
ok "  文件就位"

# ---------------------------------------------------------------- 配置
section "3/7 写配置并生成 srs.conf / nginx.conf / nav.js"
# 先写一份完整 edge.conf（保留/生成 AGENT_TOKEN），再交给 edgeconfig 渲染
cat > "$BASE/edge.conf" <<EOF
# 从机（边缘节点）设置 —— 由 edgeconfig 读写，手改也行（改完记得 render）
MASTER_IP=$MASTER_IP
MASTER_RTMP_PORT=1935
MASTER_WATCH_PORT=$MASTER_WATCH_PORT
MASTER_TOKEN=$TOKEN
LINE=$LINE_NUM
NAME=$NAME
RTMP_PORT=$RTMP_PORT
API_PORT=1985
SRS_WEB_PORT=8080
WATCH_PORT=$WATCH_PORT
AGENT_PORT=$AGENT_PORT
AGENT_TOKEN=$AGENT_TOKEN
EOF
chmod 600 "$BASE/edge.conf"
"$BASE/edgeconfig" render 2>&1 | sed 's/^/  /'
ok "  配置写好（$BASE/edge.conf）"

# ---------------------------------------------------------------- agent 服务
section "4/7 装 agent 常驻服务（主机网页靠它管这台从机）"
cat > /etc/systemd/system/live-edge-agent.service <<'UNIT'
[Unit]
Description=直播系统从机 agent（供主机网页调用：测连接/看状态/重命名/重启）
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 /opt/live-edge/edge-agent
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable live-edge-agent >/dev/null 2>&1 || true
systemctl restart live-edge-agent || die "agent 起不来（journalctl -u live-edge-agent 看原因）"
sleep 2
systemctl is-active live-edge-agent >/dev/null 2>&1 || die "agent 没在运行"
ok "  agent 已启动（端口 $AGENT_PORT）"

# ============================================================================
#  镜像准备（2026-10-21 重写；主机 / 从机两份脚本里的这段必须保持一致）
#
#  为什么要这么麻烦：局域网网里 Docker Hub 基本拉不动（卡的就是
#  nginx:stable-alpine），而脚本以前一句 docker compose up -d 拉失败时
#  什么也不说，最后只看到「本机网页打不开」。
#
#  现在按下面的顺序保底，任何一步成功就继续：
#    ① 本地已经有 → 直接用
#    ② 原地址 → 国内加速站（daocloud / 1ms / 轩辕 / 华为云 / rat.dev）
#    ③ 给 Docker 配 registry-mirrors 国内源，重启 Docker，再试一遍
#    ④ 离线镜像包（部署包 镜像/直播系统-镜像.tar.gz）→ docker load
#    ⑤ 还不行 → 在终端里问人：重试 / 用本地镜像 / 跳过 / 退出
#
#  无人值守（--yes、管道、CI）不会停下来问：按 ②→③→④ 自动走完，
#  缺镜像时明确打印「缺哪个、怎么补」。
#
#  参数：
#    --offline            不联网，只用本地镜像 + 离线包
#    --image-tar=/路径     直接导入指定的离线镜像包
#  环境变量 IMAGE_PULL_TIMEOUT 可改单个源的拉取超时（默认 180 秒）。
# ============================================================================
# >>> 镜像准备
IMG_SRS_WANT="registry.cn-hangzhou.aliyuncs.com/ossrs/srs:6"
IMG_NGX_WANT="nginx:stable-alpine"
IMAGES="${IMAGES:-$IMG_SRS_WANT $IMG_NGX_WANT}"
IMAGE_PULL_TIMEOUT="${IMAGE_PULL_TIMEOUT:-120}"
OFFLINE_ONLY="${OFFLINE_ONLY:-0}"
IMAGE_TAR="${IMAGE_TAR:-}"
IMAGE_USER_SKIPPED=0     # 用户在菜单里选了「先不管它」

img_present() { docker image inspect "$1" >/dev/null 2>&1; }

missing_images() {
  local img
  for img in $IMAGES; do
    img_present "$img" || printf '%s\n' "$img"
  done
}

images_ready() { [ -z "$(missing_images)" ]; }

# 每个镜像的候选来源（按顺序试；最后一定会试它本来的名字）
img_candidates() {
  local srcs=""
  case "$1" in
    nginx:stable-alpine)
      srcs=$'docker.m.daocloud.io/library/nginx:stable-alpine\ndocker.1ms.run/library/nginx:stable-alpine\ndocker.xuanyuan.me/library/nginx:stable-alpine\nswr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/library/nginx:stable-alpine\nhub.rat.dev/library/nginx:stable-alpine'
      ;;
    registry.cn-hangzhou.aliyuncs.com/ossrs/srs:6)
      srcs=$'registry.cn-beijing.aliyuncs.com/ossrs/srs:6\ndocker.m.daocloud.io/ossrs/srs:6\ndocker.1ms.run/ossrs/srs:6'
      ;;
  esac
  printf '%s\n%s\n' "$srcs" "$1" | awk 'NF && !seen[$0]++'
}

# 从一个来源拉；成功就 retag 成要的名字
pull_one() {
  local src="$1" want="$2" out rc
  say "    正在试：$src"
  out="$(timeout "$IMAGE_PULL_TIMEOUT" docker pull -q "$src" 2>&1)"; rc=$?
  if [ "$rc" != "0" ]; then
    printf '%s\n' "$out" | tail -2 | sed 's/^/      /'
    [ "$rc" = "124" ] && say "      （超时 ${IMAGE_PULL_TIMEOUT} 秒，换下一个源）"
    return 1
  fi
  img_present "$src" || return 1
  if [ "$src" != "$want" ]; then
    docker tag "$src" "$want" >/dev/null 2>&1 || true
  fi
  img_present "$want" || return 1
  ok "    备好了：$want（从 $src 拿的）"
  return 0
}

pull_list() {   # $1=想要的镜像名；来源列表从标准输入读（一行一个）
  local want="$1" src
  while IFS= read -r src; do
    [ -n "$src" ] || continue
    pull_one "$src" "$want" && return 0
  done
  return 1
}

# 只试它本来的名字（官方 / 原地址）
pull_direct() { printf '%s\n' "$1" | pull_list "$1"; }

# 只试国内加速站（不含原名字）
pull_mirrors() {
  local want="$1" list
  list="$(img_candidates "$want" | grep -vxF "$want" || true)"
  [ -n "$list" ] || return 1
  printf '%s\n' "$list" | pull_list "$want"
}

# 所有来源都试一遍（原地址 → 加速站）
pull_with_fallback() {
  local want="$1"
  img_present "$want" && { ok "  镜像已有：$want"; return 0; }
  pull_direct "$want" || pull_mirrors "$want"
}

# 给 Docker 配国内 registry 源（会重启 Docker，容器会中断几秒再回来）
try_docker_mirrors() {
  local f=/etc/docker/daemon.json i
  if [ "$(id -u)" != "0" ]; then
    warn "  「给 Docker 配国内源」需要 root（正常安装是 sudo，不会到这一步）"
    return 1
  fi
  command -v python3 >/dev/null 2>&1 || {
    warn "  这台机器没装 python3，跳过「给 Docker 配国内源」这一步"
    return 1
  }
  mkdir -p /etc/docker
  if [ -f "$f" ]; then
    cp -a "$f" "$f.bak-$(date +%Y%m%d-%H%M%S)" 2>/dev/null || true
  fi
  python3 - "$f" <<'PYEOF' || return 1
import json
import sys

path = sys.argv[1]
try:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
except Exception:
    data = {}
if not isinstance(data, dict):
    data = {}
mirrors = [x for x in (data.get("registry-mirrors") or []) if isinstance(x, str)]
for url in ("https://docker.m.daocloud.io",
            "https://docker.1ms.run",
            "https://docker.xuanyuan.me"):
    if url not in mirrors:
        mirrors.append(url)
data["registry-mirrors"] = mirrors
try:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
except OSError as exc:
    sys.stderr.write("写不了 %s：%s\n" % (path, exc))
    raise SystemExit(1)
PYEOF
  say "  已写好 $f（给 Docker 配了国内加速源）"
  say "  重启 Docker 让它生效 —— 正在跑的容器会中断几秒，然后自己回来。"
  systemctl restart docker >/dev/null 2>&1 || {
    warn "  重启 Docker 失败（看：systemctl status docker）"
    return 1
  }
  for i in $(seq 1 30); do
    docker info >/dev/null 2>&1 && { ok "  Docker 已恢复"; return 0; }
    sleep 1
  done
  warn "  Docker 重启后 30 秒还没起来"
  return 1
}

# 在常见位置找离线镜像包（部署包的 镜像/、安装目录、家目录桌面）
offline_find() {
  local f
  for f in \
    "${IMG_BASE:-}/../镜像"/*.tar.gz "${IMG_BASE:-}/../镜像"/*.tar \
    "${IMG_BASE:-}/镜像"/*.tar.gz \
    "$BUNDLE_DIR/../镜像"/*.tar.gz "$BUNDLE_DIR/../镜像"/*.tar \
    "$BUNDLE_DIR"/直播系统-*.tar.gz "$BUNDLE_DIR"/直播系统-*.tar \
    "${IMG_BASE:-}"/直播系统-*.tar.gz "${IMG_BASE:-}"/直播系统-*.tar \
    /home/*/直播系统-镜像.tar.gz /home/*/桌面/直播系统-镜像.tar.gz \
    /root/直播系统-镜像.tar.gz; do
    [ -f "$f" ] && { printf '%s\n' "$f"; return 0; }
  done
  return 1
}

docker_load_file() {
  local f="$1" out rc i
  [ -f "$f" ] || return 1
  say "  正在导入离线镜像：$f"
  say "  （约 82MB，可能要几十秒，别急）…"
  case "$f" in
    *.gz)
      out="$(set -o pipefail; gzip -dc "$f" | docker load 2>&1)"; rc=$? ;;
    *)
      out="$(docker load -i "$f" 2>&1)"; rc=$? ;;
  esac
  printf '%s\n' "$out" | tail -3 | sed 's/^/    /'
  if [ "$rc" != "0" ]; then
    warn "  这个包导入失败"
    return 1
  fi
  for i in 1 2 3 4 5; do
    images_ready && { ok "  离线镜像导入成功"; return 0; }
    sleep 1
  done
  warn "  导入命令成功了，但镜像还是不齐（包可能是旧的/不完整）"
  return 1
}

use_offline_images() {
  local f ans
  if f="$(offline_find)"; then
    docker_load_file "$f" && return 0
    warn "  这个包不行，再找别的位置 …"
  else
    say "  部署包里没找到离线镜像包（直播系统-镜像.tar.gz）。"
  fi
  while :; do
    printf '  请输入镜像包的完整路径（直接回车 = 放弃）：'
    read -r ans || { say ""; say "  没有输入，按放弃处理。"; return 1; }
    ans="$(printf '%s' "$ans" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')"
    ans="${ans%\"}"; ans="${ans#\"}"; ans="${ans%\'}"; ans="${ans#\'}"
    case "$ans" in
      "~/"*) ans="$HOME/${ans#\~/}" ;;
    esac
    [ -n "$ans" ] || return 1
    if [ -f "$ans" ]; then
      docker_load_file "$ans" && return 0
      warn "  这个文件导入后还是缺镜像，换个文件试试？"
    else
      warn "  找不到这个文件：$ans"
      say  "  提示：把 直播系统-镜像.tar.gz 放到部署包的 镜像/ 目录，或者直接输入 U 盘里的路径。"
    fi
  done
}

# 只重试「拉取」：本地 → 官方 → 国内加速站 → 配国内源再试
retry_all_sources() {
  local img
  for img in $IMAGES; do
    img_present "$img" || pull_with_fallback "$img" || true
  done
  images_ready && return 0
  if try_docker_mirrors; then
    for img in $IMAGES; do
      img_present "$img" || pull_with_fallback "$img" || true
    done
  fi
  images_ready
}

# 缺镜像时的人工选择：只在这个终端是人机交互时才问
ask_missing_images() {
  local ans
  [ -t 0 ] || return 1
  [ "${ASSUME_YES:-0}" = "1" ] && return 1
  while :; do
    say ""
    bad "  这些镜像还没备齐：$(missing_images | tr '\n' ' ')"
    say "  这台机器现在拉不到它们（常见：局域网网连不上 Docker Hub，镜像站也超时）。"
    say ""
    say "  怎么办？"
    say "    1) 再试一次（本地 → 官方 → 国内加速站，挨个重试）   ← 直接回车"
    say "    2) 用离线镜像包（自动找；找不到会问你要路径）"
    say "    3) 跳过镜像，继续装（缺镜像的容器起不来，最后自检会报错）"
    say "    4) 退出安装（已经放好的文件不会自动删掉）"
    printf '  输入 1/2/3/4：'
    read -r ans || { say ""; say "  没有输入，按「跳过」处理。"; return 1; }
    case "${ans:-1}" in
      1) retry_all_sources && return 0 ;;
      2) use_offline_images && return 0 ;;
      3) return 1 ;;
      4) bad "  已退出。把网络修好或把离线包放好，再重跑本脚本即可。"; exit 1 ;;
      *) say "  没看懂输入，按「再试一次」处理。"; retry_all_sources && return 0 ;;
    esac
  done
}

# 单个镜像拉不动时，立刻问人（不等所有源都超时，那样要干等十几分钟）
ask_image_menu() {
  local img="$1" ans
  [ -t 0 ] || return 1
  [ "${ASSUME_YES:-0}" = "1" ] && return 1
  while :; do
    say ""
    bad "  这个镜像没拉下来：$img"
    say "  怎么办？"
    say "    1) 自动换国内加速源接着试（daocloud / 1ms / 轩辕 / 华为云，可能要几分钟）  ← 直接回车"
    say "    2) 用离线镜像包（部署包里的 直播系统-镜像.tar.gz，最快）"
    say "    3) 先不管它，继续装（最后缺镜像会明确报出来）"
    say "    4) 退出安装（已经放好的文件不会自动删掉）"
    printf '  输入 1/2/3/4：'
    read -r ans || { say ""; return 1; }
    case "${ans:-1}" in
      1) pull_mirrors "$img" && return 0 ;;
      2) use_offline_images && return 0 ;;
      3) IMAGE_USER_SKIPPED=1; return 1 ;;
      4) bad "  已退出。把网络修好或把离线包放好，再重跑本脚本即可。"; exit 1 ;;
      *) say "  没看懂输入，按「换国内源继续试」处理。"; pull_mirrors "$img" && return 0 ;;
    esac
  done
}

# 总入口：主流程在起容器前调用它
prepare_images() {
  local img f

  if [ -n "$IMAGE_TAR" ]; then
    say "  先导入 --image-tar 指定的离线包：$IMAGE_TAR"
    docker_load_file "$IMAGE_TAR" || true
  fi
  if images_ready; then
    ok "  镜像都齐了：$IMAGES"
    return 0
  fi

  if [ "$OFFLINE_ONLY" = "1" ]; then
    say "  按 --offline：不联网，只用本地镜像 + 离线包"
  else
    for img in $IMAGES; do
      img_present "$img" && { ok "  镜像已有：$img"; continue; }
      # 先试原地址；不行就**当场**问人（不干等所有源超时）
      pull_direct "$img" || ask_image_menu "$img" || true
    done
    images_ready && return 0

    if [ "$IMAGE_USER_SKIPPED" = "0" ]; then
      warn "  还缺镜像：$(missing_images | tr '\n' ' ')"
      warn "  再试一轮：给 Docker 配国内源 → 重启 Docker → 把加速站重试一遍 …"
      retry_all_sources || true
      images_ready && return 0
    fi
  fi

  if [ "$IMAGE_USER_SKIPPED" = "0" ] && f="$(offline_find)"; then
    docker_load_file "$f" || true
    images_ready && return 0
  fi

  [ "$IMAGE_USER_SKIPPED" = "0" ] && ask_missing_images && return 0

  bad "  还缺镜像：$(missing_images | tr '\n' ' ')"
  say "  补镜像的三种办法（任选一个，补完重跑本脚本）："
  say "    ① 有网：sudo docker pull docker.m.daocloud.io/library/nginx:stable-alpine"
  say "           sudo docker tag  docker.m.daocloud.io/library/nginx:stable-alpine nginx:stable-alpine"
  say "    ② 离线：gzip -dc 直播系统-镜像.tar.gz | sudo docker load"
  say "    ③ 再跑一次本脚本（会把所有源重试一遍）"
  return 1
}
# <<< 镜像准备

# SRS 原生控制台页面（/console/ng_index.html）：从 SRS 镜像里拷。
# 不能从主机同步 —— 主机的 /console/ 是要登录的，curl 下来只会得到 302 登录页
# （2026-10-21 实测：1.5 上存成了 145 字节的「302 Found」，1.7 上干脆没有）。
install_edge_console() {
  local img="registry.cn-hangzhou.aliyuncs.com/ossrs/srs:6" cid size
  docker image inspect "$img" >/dev/null 2>&1 || return 1
  cid="$(docker create "$img" 2>/dev/null)" || return 1
  rm -rf "$BASE/web/console"
  if docker cp "$cid:/usr/local/srs/objs/nginx/html/console" "$BASE/web/console" >/dev/null 2>&1; then
    docker rm -f "$cid" >/dev/null 2>&1
    size="$(stat -c%s "$BASE/web/console/ng_index.html" 2>/dev/null || echo 0)"
    [ "$size" -gt 1000 ] && return 0
  fi
  docker rm -f "$cid" >/dev/null 2>&1
  return 1
}

# ---------------------------------------------------------------- 启动容器
section "5/7 准备镜像并启动 SRS 与 nginx"
FAIL=0
IMG_BASE="$BASE"

prepare_images || true

say "  启动容器 …"
compose_up() { ( cd "$BASE" && docker compose up -d ) 2>&1; }
up_out="$(compose_up)"; up_rc=$?
printf '%s\n' "$up_out" | sed 's/^/  /'
if [ "$up_rc" != "0" ]; then
  bad "  docker compose 起容器失败（退出码 $up_rc），下面看状态和日志。"
fi
sleep 4

# 容器起来了吗（2026-10-20 就是这步：nginx 镜像没拉到，容器根本没起来，
# 最后只看到「本机网页打不开（000）」，看不出原因）——这里把实情和日志打出来。
RUNNING=0
for c in srs-edge srs-edge-nginx; do
  docker ps --filter "name=^${c}$" --filter status=running --format '{{.Names}}' | grep -q . \
    && RUNNING=$((RUNNING + 1))
done
if [ "$RUNNING" -lt 2 ]; then
  bad "  容器没都起来（running=$RUNNING/2），实情："
  docker compose -f "$BASE/compose.yaml" ps 2>&1 | sed 's/^/    /'
  for c in srs-edge srs-edge-nginx; do
    echo "  --- $c 最近日志 ---"
    docker logs --tail 15 "$c" 2>&1 | sed 's/^/    /'
  done
  if [ -n "$(missing_images)" ]; then
    warn "  缺镜像（最常见的就是 nginx:stable-alpine 拉不到）—— 容器起不来就是它。"
    if ask_missing_images; then
      up_out="$(compose_up)"; printf '%s\n' "$up_out" | sed 's/^/  /'
      sleep 4
      RUNNING=0
      for c in srs-edge srs-edge-nginx; do
        docker ps --filter "name=^${c}$" --filter status=running --format '{{.Names}}' | grep -q . \
          && RUNNING=$((RUNNING + 1))
      done
    fi
  fi
  [ "$RUNNING" -lt 2 ] && FAIL=1
fi
if [ "$RUNNING" -ge 2 ]; then
  ok "  两个容器都在跑（srs-edge、srs-edge-nginx）"
fi

# 原生控制台页面（主机网页「高级操作」页签会列出这个地址）
if install_edge_console; then
  ok "  SRS 原生控制台页面就绪（http://本机:8888/console/ng_index.html）"
else
  warn "  没拷到 SRS 原生控制台页面（不影响观看；以后可 sudo edge-sync 补）"
fi

# 播放器文件（我们的播放器页 + flv 库 + 默认封面）：从主机同步。
# 2026-10-21 的 bug：新装从机只装了系统、没同步这些文件，点「观看」就 not found。
if [ -x "$BASE/edge-sync" ]; then
  say "  同步播放器文件（从主机 $MASTER_IP:$MASTER_WATCH_PORT）…"
  if "$BASE/edge-sync" >/tmp/edge-sync-install.log 2>&1; then
    ok "  播放器文件已同步"
  else
    warn "  播放器文件没同步成功（主机暂时连不上？）观看页可能打不开；稍后重跑：sudo edge-sync"
    tail -3 /tmp/edge-sync-install.log | sed 's/^/    /'
  fi
fi

# ---------------------------------------------------------------- 自检
section "6/7 自检"
for i in $(seq 1 40); do
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "http://127.0.0.1:$WATCH_PORT/" 2>/dev/null || true)"
  [ "$code" = "200" ] && break
  sleep 2
done
if [ "$code" = "200" ]; then ok "  本机网页：http://127.0.0.1:$WATCH_PORT/ → 200"; else bad "  本机网页打不开（$code）"; FAIL=1; fi

# 观看页要用到的两个页面（缺了就是「点观看 not found」）
for p in /players/index.html /console/ng_index.html; do
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "http://127.0.0.1:$WATCH_PORT$p" 2>/dev/null || true)"
  if [ "$code" = "200" ]; then
    ok "  $p → 200"
  else
    bad "  $p 打不开（$code）—— 观看页会 not found；补：sudo edge-sync"
    # 最常见的原因：装从机的时候主机还没装好/连不上，播放器页没同步过来
    bad "    （如果是「先装的从机」：等主机装好后在本机跑一次 sudo edge-sync 就好）"
    FAIL=1
  fi
done

ping_out="$(curl -s --max-time 3 "http://127.0.0.1:$AGENT_PORT/ping" 2>/dev/null || true)"
case "$ping_out" in
  *'"ok": true'*|*'"ok":true'*) ok "  agent 正常：$ping_out" ;;
  *) bad "  agent 没回应：$ping_out"; FAIL=1 ;;
esac

if [ -n "$TOKEN" ]; then
  say  "  正在等它注册到主机（最多 40 秒）…"
  reg=0
  for i in $(seq 1 40); do
    if journalctl -u live-edge-agent --since '-2min' --no-pager 2>/dev/null | grep -q '已向主机注册'; then reg=1; break; fi
    sleep 1
  done
  if [ "$reg" = "1" ]; then ok "  已注册到主机（打开 http://$MASTER_IP:$MASTER_WATCH_PORT/console.html →「从机」页签能看到这台）"
  else warn "  还没注册成功。常见原因：注册密钥不对 / 主机防火墙 / 主机没开。装完可再试：sudo systemctl restart live-edge-agent"; fi
else
  warn "  没填注册密钥 —— 这台不会自动出现在主机网页上（补：sudo edgeconfig set master_token=密钥，然后 sudo systemctl restart live-edge-agent）"
fi

# ---------------------------------------------------------------- 收尾
section "7/7 完成"
if [ "$FAIL" = "1" ]; then
  bad "  有检查没通过，先别用。排查：sudo edgecheck  和  journalctl -u live-edge-agent -n 50"
  exit 1
fi
ok   "  从机装好了"
say  ""
say  "  观众访问：http://${LOCAL_IP:-本机IP}:$WATCH_PORT/"
say  "  名字    ：$NAME$([ -n "$LINE_NUM" ] && printf '（线路 %s）' "$LINE_NUM")"
say  "  改名/改线路：在主机网页「从机」页签点「重命名」（改完从机页面会自动跟着变）"
say  "  日常自检：sudo edgecheck        （agent 有问题：sudo edgecheck-agent）"
say  "  同步播放器/控制台文件：sudo edge-sync"
say  ""
say  "  下一步：打开主机控制台 http://$MASTER_IP:$MASTER_WATCH_PORT/console.html"
say  "          「从机」页签里应该能看到这台（在线），点「测试连接」确认。"
