#!/usr/bin/env bash
# ============================================================================
#  局域网多节点流媒体分发系统，一键安装脚本
#
#注意，顺序，先装主机，再装从机，从机的播放器页/控制台页面是从主机同步的。
#     已经先安装了从机的话，主机安装完成后，在那台从机上执行一次 sudo edge-sync 即可。
#
#  怎么用，在一台全新的 Ubuntu 服务器上
#      1) 将整个 live-bundle 目录复制到服务器，U 盘或 scp 均可
#      2) 进到那个目录，执行一条命令
#             sudo bash install.sh
#写成 sudo bash install.sh 而不是 ./install.sh，是因为从 Windows
#           复制过去的文件可能丢失"可执行"标记。bash 执行不受影响。
#      3) 回答几个问题，都有默认值，不想改就直接回车
#      4) 最后它会自己执行一次自检，输出系统正常就安装完成
#
#  其它用法
#      sudo bash install.sh --dry-run    只检查环境和问答，打印"打算做什么"，一个文件都不改
#      sudo bash install.sh --yes        全部用默认值，无人值守。密码用默认，密钥随机生成
#      sudo bash install.sh --offline    不联网，只用本地镜像 + 部署包里的离线镜像包
#      sudo bash install.sh --image-tar=/路径   直接导入指定的离线镜像包
#      sudo bash install.sh --help       看这些说明
#
#  它不做什么
#      * 不动这台机器上其它软件和配置，除了装缺的依赖包
#      * 检测到"这套系统已经装过"时，会先问你，不会直接覆盖
#      * 安装目录固定为 /opt/live，部署文件里的路径是固定的
#        换目录需要先把这些路径做成参数，尚未做
#
#  依赖，缺什么装什么，需要这台机器能上外网
#      python3 / python3-venv / python3-pil / curl / ffmpeg / docker-ce + compose 插件
# ============================================================================

set -u

INSTALL_DIR="/opt/live"
BUNDLE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="$BUNDLE_DIR/deploy"
VARS_FILE="$BUNDLE_DIR/vars.conf"
FILEMAP_FILE="$BUNDLE_DIR/filemap"

DRY_RUN=0
ASSUME_YES=0
FORCE_USER=""
OFFLINE_ONLY=0           # --offline，不联网，只用本地镜像 + 离线镜像包
IMAGE_TAR=""             # --image-tar=/路径，直接导入这个离线镜像包
CONSOLE_INSTALL=1        # 官方 SRS 控制台+播放器，默认就装，不再问
RDP_ENABLE=1             # 远程桌面(RDP) + 关息屏/锁屏，默认就做，没有图形桌面的机器会自动跳过

# ---- 颜色，不是终端时自动关掉，免得日志里全是转义符，----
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
# 注意，这里叫 section 不叫 head，叫 head 会把系统的 head 命令盖掉
section() { printf '\n%s%s%s\n%s  %s%s\n%s%s%s\n' \
            "$BLD" "$LINE" "$RST" "$BLD" "$*" "$RST" "$BLD" "$LINE" "$RST"; }
die()  { bad ""; bad "  安装中止，$*"; bad ""; exit 1; }

usage() {
  awk 'NR>1 { if ($0 !~ /^#/) exit; sub(/^# ?/, ""); print }' "$0"
  exit 0
}

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --yes|-y)  ASSUME_YES=1 ;;
    --help|-h) usage ;;
    --user=*)  FORCE_USER="${arg#--user=}" ;;
    --user)    : ;;
    --offline) OFFLINE_ONLY=1 ;;
    --image-tar=*) IMAGE_TAR="${arg#*=}" ;;
    -*)        die "不认识的参数，$arg，用 --help 看用法，" ;;
  esac
done
# --user NAME 这种"分开写"的形式，从上一轮参数里取
prev=""
for arg in "$@"; do
  if [ "$prev" = "--user" ]; then FORCE_USER="$arg"; fi
  prev="$arg"
done

# ============================================================================
#  一些小工具
# ============================================================================
ask() {
  # ask "提示，" "默认值"  -> 把答案打到 stdout，提示本身走 stderr
  local prompt="$1" default="$2" answer=""
  if [ "$ASSUME_YES" = "1" ]; then
    printf '%s%s\n' "$prompt" "$default" >&2
    printf '%s' "$default"
    return 0
  fi
  printf '%s' "$prompt" >&2
  read -r answer || answer=""
  if [ -z "$answer" ]; then answer="$default"; fi
  printf '%s' "$answer"
}

is_port() {
  case "$1" in ''|*[!0-9]*) return 1 ;; esac
  [ "$1" -ge 1 ] && [ "$1" -le 65535 ]
}

has_cmd() { command -v "$1" >/dev/null 2>&1; }

detect_lan_ip() {
  # 问内核"去外网走哪个网卡，用哪个本机地址"。
  #
  #注意，顺序很重要，全新机器上 python3 还没装，它在第 4 步才装
  #    所以这里先用不依赖 python 的办法，python 只当最后的补充。
  #261012在一台干净的 Ubuntu 24.04 上实测，原来第一顺位是 python3
  #      结果全新机器探测不到地址，得手输。
  local ip=""
  if has_cmd ip; then
    ip="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}')"
  fi
  if [ -z "$ip" ] && has_cmd hostname; then
    # hostname -I 会列出所有地址，取第一个"看起来像局域网"的
    ip="$(hostname -I 2>/dev/null | tr ' ' '\n' | grep -v '^$' | head -1)"
  fi
  if [ -z "$ip" ] && has_cmd python3; then
    ip="$(python3 - <<'PY' 2>/dev/null || true
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
try:
    s.connect(("1.1.1.1", 80))
    print(s.getsockname()[0])
except Exception:
    pass
finally:
    s.close()
PY
)"
  fi
  printf '%s' "$ip"
}

detect_run_user() {
  local u=""
  if [ -n "$FORCE_USER" ]; then printf '%s' "$FORCE_USER"; return 0; fi
  if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ]; then u="$SUDO_USER"; fi
  if [ -z "$u" ]; then u="$(logname 2>/dev/null || true)"; fi
  if [ -z "$u" ] || [ "$u" = "root" ]; then
    u="$(awk -F: '$3>=1000 && $3<65534 {print $1; exit}' /etc/passwd)"
  fi
  printf '%s' "$u"
}

random_secret() {
  # 12 位小写字母+数字，给推流密钥和内网令牌用。
  #
  #注意，这个函数会在第 4 步装依赖之前被调用，第 3 步问答时
  #    所以绝不能依赖 python3，全新机器上那时还没有 python3。
  #    261012实测，原来用 python3 生成，全新机器直接"安装中止，推流密钥至少 3 位"
  #    只用 /dev/urandom + coreutils，任何 Ubuntu 都有。
  local s=""
  s="$(LC_ALL=C tr -dc 'a-z0-9' < /dev/urandom 2>/dev/null | head -c 12)"
  if [ "${#s}" -lt 12 ]; then
    # 极端情况的备用方案，urandom 不可用，几乎不可能，用时间+进程号凑
    s="live${RANDOM}${RANDOM}$(date +%s 2>/dev/null | tail -c 5)"
    s="$(printf '%s' "$s" | LC_ALL=C tr -dc 'a-z0-9' | head -c 12)"
  fi
  printf '%s' "$s"
}

# ============================================================================
#  第 1 步，开工前的检查
# ============================================================================
preflight() {
  section "第 1 步 / 共 8 步，检查环境"

  if [ "${EUID:-$(id -u)}" != "0" ]; then
    if [ "$DRY_RUN" = "1" ]; then
      warn "  这次是 --dry-run，不用 root，只看不改。真安装时要 sudo。"
    else
      bad "  这个脚本要以管理员身份运行。"
      say "  请这样执行，sudo ./install.sh"
      exit 1
    fi
  else
    ok "  以 root 运行，是"
  fi

  if [ ! -d "$SRC_DIR" ]; then
    die "未找到 $SRC_DIR。
  这个脚本必须和 deploy/ 目录一起复制过来，用 make_bundle.py 打包会带上。
  如果仅复制了 install.sh 一个文件，将无法完成安装。"
  fi
  for f in apply.py liveconfig auth.py nginx.conf srs.conf compose.yaml; do
    [ -f "$SRC_DIR/$f" ] || die "安装包不完整，$SRC_DIR/$f 缺失。
  请重新用 make_bundle.py 打包，再整个目录复制过来。"
  done
  [ -f "$VARS_FILE" ] || die "安装包不完整，找不到 $VARS_FILE"
  [ -f "$FILEMAP_FILE" ] || die "安装包不完整，找不到 $FILEMAP_FILE"
  ok "  安装包完整，共 $(ls -1 "$SRC_DIR" | wc -l) 个模板文件"

  if has_cmd apt-get; then
    ok "  系统，$(. /etc/os-release 2>/dev/null && echo "$PRETTY_NAME")"
  else
    warn "  没有找到 apt-get，这套安装脚本是为 Ubuntu 写的，别的发行版可能装不上。"
    if [ "$ASSUME_YES" != "1" ]; then
      local go
      go="$(ask "  仍然继续吗。输入 yes 继续，其它输入都取消，" "")"
      [ "$go" = "yes" ] || die "已取消。"
    fi
  fi

  say ""
  say "  安装目录固定为 $INSTALL_DIR，部署文件中的路径为固定值，暂不支持更换目录。"
}

# ============================================================================
#  第 2 步，已经装过了吗，二次运行时的五个选项
# ============================================================================
# 备份用的桌面位置，安装时是 sudo，$HOME 会变成 /root，所以按"执行 sudo 的人"找桌面
desktop_dir() {
  local u="${SUDO_USER:-}"
  [ -n "$u" ] && [ "$u" != "root" ] || u="${RUN_USER:-}"
  if [ -n "$u" ] && [ -d "/home/$u/桌面" ]; then printf '%s' "/home/$u/桌面"; return 0; fi
  if [ -n "$u" ] && [ -d "/home/$u/Desktop" ]; then printf '%s' "/home/$u/Desktop"; return 0; fi
  if [ -n "$u" ] && [ "$u" != "root" ]; then printf '%s' "/home/$u"; return 0; fi
  printf '%s' "/root"
}

# 会丢失数据的操作，完整重装 / 卸载，之前，先把配置，观看记录，日志导出到桌面
backup_before_destructive() {
  local why="$1" stamp dir u f
  stamp="$(date +%Y%m%d-%H%M%S)"
  dir="$(desktop_dir)/直播系统-备份-$stamp"
  if ! mkdir -p "$dir" 2>/dev/null; then
    dir="/root/直播系统-备份-$stamp"
    mkdir -p "$dir" 2>/dev/null || { warn "  备份目录也建不了，跳过导出"; return 1; }
  fi
  say "  正在导出旧配置，观看记录与日志至，$dir"
  for f in system.conf secret.txt edges.json channels.json alert.conf alert.log; do
    [ -f "$INSTALL_DIR/$f" ] && cp -a "$INSTALL_DIR/$f" "$dir/" 2>/dev/null
  done
  [ -d "$INSTALL_DIR/stats" ] && cp -a "$INSTALL_DIR/stats" "$dir/" 2>/dev/null
  for f in "$INSTALL_DIR/web/poster.jpg" "$INSTALL_DIR/web/players/poster.jpg"; do
    [ -f "$f" ] && cp -a "$f" "$dir/" 2>/dev/null
  done
  journalctl -u srs-auth --no-pager -n 3000 >"$dir/服务日志-最近3000行.txt" 2>/dev/null || true
  cat >"$dir/说明.txt" <<EOF
这是$why之前自动导出的，配置，含多路流的 channels.json，观看记录与统计，stats/
最近服务日志，自定义封面，如有。
录像没有导出，也不会删除，它在 $INSTALL_DIR/records。
EOF
  u="$(stat -c %u:%g "$(dirname "$dir")" 2>/dev/null)"
  [ -n "$u" ] && chown -R "$u" "$dir" 2>/dev/null
  ok "  导出完成，$dir"
  BACKUP_DIR="$dir"
}

do_config_only() {
  say ""
  if [ -f "$INSTALL_DIR/liveconfig" ]; then
    say "  打开配置菜单，修改完成后按提示退出，不会执行安装。"
    python3 "$INSTALL_DIR/liveconfig" || warn "  配置菜单未能启动，查看上方报错信息，"
  else
    warn "  未找到 $INSTALL_DIR/liveconfig，只能手工修改配置，不推荐，"
  fi
  say ""
  say "  已退出，没有安装任何东西。"
  exit 0
}

full_reinstall() {
  local rec="$INSTALL_DIR/records" keep="" stamp
  stamp="$(date +%Y%m%d-%H%M%S)"
  say ""
  warn "  已选，配置全不要，完整重装。"
  [ -f "$SRC_DIR/apply.py" ] || \
    die "完整重装要用部署包里的 install.sh，这台机器上只有旧文件，删了就回不来，"
  say  "注意，录像不会被删除，先将数据导出到桌面，仅将录像移至其他位置。"
  backup_before_destructive "完整重装"
  ( cd "$INSTALL_DIR" 2>/dev/null && docker compose down ) >/dev/null 2>&1 || true
  systemctl stop srs-auth.service >/dev/null 2>&1 || true
  systemctl stop live-alert.timer >/dev/null 2>&1 || true
  if [ -d "$rec" ] && [ -n "$(ls -A "$rec" 2>/dev/null)" ]; then
    keep="$INSTALL_DIR-records-$stamp"
    mv "$rec" "$keep" && ok "  旧录像没删，已挪到，$keep"
  fi
  rm -rf "$INSTALL_DIR"
  ok "  旧程序及配置文件已清除，录像已保留。"
  say "  将按照全新安装流程进行。"
}

uninstall_system() {
  local rec="$INSTALL_DIR/records" keep="" stamp
  stamp="$(date +%Y%m%d-%H%M%S)"
  say ""
  warn "  已选，卸载，停服务，删程序。"
  say  "注意，录像不会被删除，卸载后录像将移至 $INSTALL_DIR-records-<时间>。"
  backup_before_destructive "卸载"
  ( cd "$INSTALL_DIR" 2>/dev/null && docker compose down ) >/dev/null 2>&1 || true
  docker rm -f srs srs-nginx >/dev/null 2>&1 || true
  systemctl disable --now srs-auth.service >/dev/null 2>&1 || true
  systemctl disable --now live-alert.timer >/dev/null 2>&1 || true
  systemctl disable --now live-alert.service >/dev/null 2>&1 || true
  systemctl disable --now live-record-cleanup.timer >/dev/null 2>&1 || true
  systemctl disable --now live-record-cleanup.service >/dev/null 2>&1 || true
  rm -f /etc/systemd/system/srs-auth.service /etc/systemd/system/live-alert.service \
        /etc/systemd/system/live-alert.timer \
        /etc/systemd/system/live-record-cleanup.service /etc/systemd/system/live-record-cleanup.timer
  systemctl daemon-reload >/dev/null 2>&1 || true
  rm -f /etc/sudoers.d/live-control
  rm -f /usr/local/bin/livecheck /usr/local/bin/livereboot /usr/local/bin/liveconfig
  if [ -d "$rec" ] && [ -n "$(ls -A "$rec" 2>/dev/null)" ]; then
    keep="$INSTALL_DIR-records-$stamp"
    mv "$rec" "$keep"
  fi
  rm -rf "$INSTALL_DIR"
  say ""
  ok "  卸载完成。"
  [ -n "$keep" ] && say "  录像没删，还在，$keep"
  [ -n "${BACKUP_DIR:-}" ] && say "  旧配置/观看记录/日志在桌面，$BACKUP_DIR"
  exit 0
}

check_existing() {
  section "第 2 步 / 共 8 步，这台机器上装过没有"

  if [ ! -f "$INSTALL_DIR/system.conf" ]; then
    ok "  未检测到已安装版本，将执行全新安装流程。"
    return 0
  fi

  warn "  这台机器上已经有这套系统了，$INSTALL_DIR/system.conf 存在。"
  say  "  为避免密码，推流密钥，封面及观看统计等数据丢失，不会直接覆盖现有数据。"
  say  ""
  local rec="$INSTALL_DIR/records" sz="，暂无，"
  [ -d "$rec" ] && sz="$(du -sh "$rec" 2>/dev/null | cut -f1)"
  say  "注意，录像不会被删除，当前位于 $rec，$sz。"
  say  ""
  if [ "$DRY_RUN" = "1" ]; then
    warn "，这次是试运行，只讲会怎么做，不真的动。"
    return 0
  fi
  say  "  你想怎么做。"
  say  "    1) 什么都不做，退出，默认，"
  say  "    2) 只改配置，进 liveconfig 菜单，不安装任何东西"
  say  "    3) 只重装程序，修复，配置和密码都不动"
  say  "    4) 不保留配置，执行完整重装，先将旧配置，观看记录与日志导出到桌面。录像仅移动不删除，"
  say  "    5) 卸载，先导出到桌面。录像只挪不删，会告诉你位置，"
  say  ""

  local choice
  choice="$(ask "  请输入序号后按回车，1~5，默认 1，" "1")"
  case "$choice" in
    2) do_config_only ;;
    3) repair_existing ;;
    4) full_reinstall ;;
    5) uninstall_system ;;
    *) say ""; say "  已退出，什么都没做。"; exit 0 ;;
  esac
}

setup_record_cleanup() {
  # 录像容量清理脚本与定时器，使用率达到 80% 时从最旧的录像删起，保留约 20% 冗余
  if [ ! -f "$BUNDLE_DIR/record_cleanup.py" ] && [ ! -f "$INSTALL_DIR/record_cleanup.py" ]; then
    warn "  没找到 record_cleanup.py，录像自动清理不安装，不影响其他功能，"
    return 0
  fi
  if [ -f "$BUNDLE_DIR/record_cleanup.py" ]; then
    cp -f "$BUNDLE_DIR/record_cleanup.py" "$INSTALL_DIR/record_cleanup.py" || warn "  录像清理脚本复制失败，自动清理暂不可用，"
  fi
  chmod 755 "$INSTALL_DIR/record_cleanup.py" 2>/dev/null || true
  cat > /etc/systemd/system/live-record-cleanup.service <<EOF
[Unit]
Description=局域网直播系统 录像容量清理
After=local-fs.target

[Service]
Type=oneshot
ExecStart=$(command -v python3) $INSTALL_DIR/record_cleanup.py --used-threshold 80 --free-target 21
Nice=10
IOSchedulingClass=idle

[Install]
WantedBy=multi-user.target
EOF
  cat > /etc/systemd/system/live-record-cleanup.timer <<EOF
[Unit]
Description=每 10 分钟检查一次录像目录容量

[Timer]
OnBootSec=5min
OnUnitActiveSec=10min
Persistent=true

[Install]
WantedBy=timers.target
EOF
  systemctl daemon-reload >/dev/null 2>&1 || true
  systemctl enable live-record-cleanup.timer >/dev/null 2>&1 || true
  systemctl restart live-record-cleanup.timer >/dev/null 2>&1 || true
}

repair_existing() {
  section "升级 / 修复"
  if [ "$DRY_RUN" = "1" ]; then
    say "  [试运行] 将把 $SRC_DIR 中的模板更新到 $INSTALL_DIR/templates/，"
    say "  [试运行] 然后执行，python3 $INSTALL_DIR/apply.py --write --restart"
    return 0
  fi

  say "  先将安装包中的模板更新到 $INSTALL_DIR/templates/"
  mkdir -p "$INSTALL_DIR/templates"
  cp -f "$SRC_DIR"/* "$INSTALL_DIR/templates/" || die "复制模板失败"

  say "  再用**当前参数**重新生成配置文件，并重启受影响的服务，"
  # 用 templates 里那份 apply.py，万一 /opt/live/apply.py 本身异常或丢失
  # 这一步还能可正常执行，它会把好的那份重新生成出来。
  python3 "$INSTALL_DIR/templates/apply.py" --write --restart || \
    die "重新生成失败，上面写了原因，没有文件被改动。可以先排查，或看 manual.md 的排查一节。"

  say "  更新录像容量清理脚本与定时器，使用率达到 80% 时删最旧录像，保留约 20% 冗余，"
  setup_record_cleanup

  say ""
  ok "  升级 / 修复完成。密码，推流密钥，封面，观看统计都没有动。"
  say "  建议再次执行自检，livecheck"
  say ""
  exit 0
}

# ============================================================================
#  第 3 步，问答
# ============================================================================
ask_all() {
  section "第 3 步 / 共 8 步，几个问题，都有默认值，直接回车即可，"

  RUN_USER="$(detect_run_user)"
  if [ -z "$RUN_USER" ] || ! id "$RUN_USER" >/dev/null 2>&1; then
    warn "  没能自动认出运行这套系统的用户。"
    RUN_USER="$(ask "  请输入这台机器上的用户名，用来运行鉴权服务，" "")"
    id "$RUN_USER" >/dev/null 2>&1 || die "这台机器上没有用户 $RUN_USER"
  fi
  case "$RUN_USER" in
    root) die "不能把服务以 root 身份运行，请用一个普通用户，例如安装这台机器时创建的那个用户。" ;;
  esac
  say "  1) 运行这套系统的 Linux 用户，$RUN_USER"

  local p
  while :; do
    p="$(ask "  2) 对外网页端口，浏览器地址里那个数字，默认 8081，" "8081")"
    is_port "$p" && break
    bad "     端口要是 1-65535 的数字，请重新输入。"
  done
  WATCH_PORT="$p"

  while :; do
    p="$(ask "  3) OBS 推流端口，默认 1935，" "1935")"
    is_port "$p" && break
    bad "     端口要是 1-65535 的数字，请重新输入。"
  done
  RTMP_PORT="$p"
  [ "$WATCH_PORT" != "$RTMP_PORT" ] || die "网页端口和推流端口不能是同一个。"

  ADMIN_PASS="$(ask "  4) 网页登录密码，默认 admin123，装完请尽快改，" "admin123")"
  [ -n "$ADMIN_PASS" ] || die "密码不能为空。"

  say "  5) 初始推流密钥，直接回车我就随机生成一个"
  local sec
  sec="$(ask "     推流密钥，默认随机生成，" "")"
  if [ -z "$sec" ]; then sec="$(random_secret)"; fi
  case "$sec" in *[[:space:]]*) die "推流密钥里不能有空格。" ;; esac
  [ "${#sec}" -ge 3 ] || die "推流密钥至少 3 位。"
  STREAM_SECRET="$sec"

  # 官方 SRS 控制台与播放器，不再问，装完自动装。
  # 来源就是 SRS 镜像自带的文件，第 8 步拉取完成镜像后复制出来，不需要下载源码包。
  CONSOLE_INSTALL=1

  SERVER_IP="$(detect_lan_ip)"
  if [ -z "$SERVER_IP" ]; then
    SERVER_IP="$(ask "  没能自动探测本机地址，请手输一个，形如 192.168.1.10，" "")"
    [ -n "$SERVER_IP" ] || die "没有地址就无法生成配置。"
  fi
  INTERNAL_TOKEN="$(random_secret)"
  # 从机注册的共享密钥，每台主机生成一次，随包/随安装决定。
  # 从机安装时要填它，这样从机才有权向这台主机注册自己。
  EDGE_REG_KEY="$(random_secret)$(random_secret)"
  RUN_GROUP="$(id -gn "$RUN_USER")"

  say ""
  ok "  都记下了，"
  say "     安装目录     $INSTALL_DIR"
  say "     本机地址     $SERVER_IP"
  say "     网页端口     $WATCH_PORT"
  say "     推流端口     $RTMP_PORT"
  say "     运行用户     $RUN_USER"
  say "     网页账号     admin"
  say "     推流密钥     $STREAM_SECRET"
  say "     从机注册密钥 $EDGE_REG_KEY"
  say "，装从机时要用它。主机控制台从机页签也能看到，"
  if [ -f "$INSTALL_DIR/webpass.txt" ] && [ "$DRY_RUN" = "0" ]; then
    warn "     注意，这台机器上已有网页密码文件，这次不会覆盖它，你刚才输的密码不会生效。"
  fi
}

print_plan() {
  section "试运行，下面这些事我本来会做，这次一个都不做，"
  say "  1) 装缺的依赖包，python3-venv / python3-pil / curl / ffmpeg / docker-ce + compose 插件"
  say "  2) 创建目录 $INSTALL_DIR，将安装包中的模板复制到 $INSTALL_DIR/templates/"
  say "  3) 生成参数文件 $INSTALL_DIR/system.conf"
  say "     网页端口=$WATCH_PORT  推流端口=$RTMP_PORT  本机地址=$SERVER_IP  运行用户=$RUN_USER"
  say "  4) 用 apply.py 渲染出全部配置文件，nginx.conf / srs.conf / auth.py / check.py ...，"
  say "  5) 建 Python 虚拟环境并装 Flask。写推流密钥。按需设置网页密码"
  say "  6) 建 systemd 服务 srs-auth，开机自启，配 sudo 白名单，装 livecheck / livereboot / liveconfig"
  say "  6b) 创建告警自动检查定时器 live-alert.timer，每分钟检查一次，状态变化时才发送通知，"
  say "  6c) 创建录像容量清理定时器 live-record-cleanup.timer，每 10 分钟检查一次，使用率达到 80% 时删最旧录像，保留约 20% 冗余，"
  say "  7) 限制容器与系统日志大小。生成默认封面。拉镜像"
  say "  8) 使用 docker compose up -d 启动容器。将 SRS 镜像自带的官方控制台与播放器复制到网页目录。最后执行一次 livecheck"
  say "，官方控制台与播放器无需联网下载，也不再询问，直接从镜像中复制，"
  say ""
  ok "  试运行结束，没有改动任何东西。真装就去掉 --dry-run。"
}

# ============================================================================
#  第 4 步，装依赖
# ============================================================================
# 官方 Ubuntu 软件源连不上时，换国内镜像，阿里云，清华，都不行就还原。
# 只在 apt update / 装包已经失败时调用，正常安装绝不会动你的源。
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
    say "    试 $m "
    if apt-get update -qq >/dev/null 2>&1; then
      ok "  已换成 $m，原来的源备份在 $stamp，"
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

install_packages() {
  section "第 4 步 / 共 8 步，装缺的依赖"

  local need=()
  has_cmd python3   || need+=(python3)
  has_cmd curl      || need+=(curl)
  has_cmd ffmpeg    || need+=(ffmpeg)
  dpkg -s python3-venv >/dev/null 2>&1 || need+=(python3-venv)
  dpkg -s python3-pil  >/dev/null 2>&1 || need+=(python3-pil)

  if [ "${#need[@]}" -eq 0 ]; then
    ok "  系统包都齐了，跳过。"
  else
    say "  要装，${need[*]}"
    say "  正在更新软件源，要能上外网，可能要等一会儿，..."
    if ! apt-get update -qq; then
      warn "  官方软件源更新失败，试着换国内源，阿里云，清华，"
      try_apt_mirror || die "apt update 失败，这台机器能上外网吗。国内源也试过了，"
    fi
    DEBIAN_FRONTEND=noninteractive apt-get install -y "${need[@]}" \
      || die "装 ${need[*]} 失败。请先手动安装完成这几个包再重新执行本脚本。"
    ok "  系统软件包安装完成。"
  fi

  if has_cmd docker && docker compose version >/dev/null 2>&1; then
    ok "  Docker 与 compose 插件都齐了，$(docker --version)"
  else
    install_docker
  fi
}

install_docker() {
  say ""
  say "  这台机器还没有 Docker，或没有 compose 插件，现在装。"
  say "  走的是阿里云的 Docker 源，Docker 官网源在国内经常连不上。"

  if [ "$DRY_RUN" = "1" ]; then
    say "  [试运行] 加阿里云 docker 源并 apt install docker-ce docker-compose-plugin"
    return 0
  fi

  install -m 0755 -d /etc/apt/keyrings
  if ! curl -fsSL "https://mirrors.aliyun.com/docker-ce/linux/ubuntu/gpg" \
       -o /etc/apt/keyrings/docker.asc; then
    die "下载 Docker 签名密钥失败。
  这台机器可能上不了 mirrors.aliyun.com。
  可以手动安装完成 Docker 之后再重新执行本脚本，手动步骤见 manual.md。"
  fi
  chmod a+r /etc/apt/keyrings/docker.asc

  local codename
  codename="$(. /etc/os-release && echo "${UBUNTU_CODENAME:-${VERSION_CODENAME:-}}")"
  [ -n "$codename" ] || die "认不出这个 Ubuntu 的版本代号，无法配 Docker 源。"
  printf 'deb [arch=%s signed-by=/etc/apt/keyrings/docker.asc] https://mirrors.aliyun.com/docker-ce/linux/ubuntu %s stable\n' \
    "$(dpkg --print-architecture)" "$codename" > /etc/apt/sources.list.d/docker.list

  apt-get update -qq || die "加了 Docker 源之后 apt update 失败。"
  DEBIAN_FRONTEND=noninteractive apt-get install -y \
    docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin \
    || die "装 Docker 失败。手动步骤见 manual.md。"
  systemctl enable --now docker >/dev/null 2>&1 || true
  ok "  Docker 安装完成，$(docker --version)"
}

# ============================================================================
#  第 5 步，生成配置文件
# ============================================================================
deploy_files() {
  section "第 5 步 / 共 8 步，生成配置文件"

  if [ "$DRY_RUN" = "1" ]; then
    say "  [试运行] 跳过"
    return 0
  fi

  mkdir -p "$INSTALL_DIR/templates" "$INSTALL_DIR/web/players" "$INSTALL_DIR/records"
  cp -f "$SRC_DIR"/* "$INSTALL_DIR/templates/" || die "复制模板失败"

  say "  生成参数文件 $INSTALL_DIR/system.conf"
  # 261022修，这里原来漏了 RUN_USER，system.conf 会沿用 vars.conf 里的默认用户名
  #lces3，和实际运行用户，systemd 里的 User=，对不上。排查时很容易被误导。
  python3 "$INSTALL_DIR/templates/apply.py" --init --root "$INSTALL_DIR" \
    --init-vars "$VARS_FILE" --init-files "$FILEMAP_FILE" \
    --set "SERVER_IP=$SERVER_IP" \
    --set "RUN_USER=$RUN_USER" \
    --set "WATCH_PORT=$WATCH_PORT" \
    --set "RTMP_PORT=$RTMP_PORT" \
    --set "STREAM_SECRET=$STREAM_SECRET" \
    --set "INTERNAL_TOKEN=$INTERNAL_TOKEN" \
    --set "EDGE_REG_KEY=$EDGE_REG_KEY" \
    || die "生成参数文件失败。"

  say "  按参数渲染全部配置文件"
  # 用 templates 里那份 apply.py，此刻 /opt/live/apply.py 还不存在
  #它本身就是这次要生成的文件之一。
  python3 "$INSTALL_DIR/templates/apply.py" --write --root "$INSTALL_DIR" \
    || die "渲染配置文件失败。"

  # 多路流，先建好频道表，默认只有一个 livestream，用刚生成的推流密钥。
  # 已经存在就不动，重装时频道不会被冲掉。
  python3 - "$INSTALL_DIR" <<'PY'
import json
import os
import sys
import time

d = sys.argv[1]
p = os.path.join(d, 'channels.json')
if not os.path.exists(p):
    with open(os.path.join(d, 'secret.txt'), encoding='utf-8') as fh:
        sec = fh.read().strip()
    with open(p, 'w', encoding='utf-8') as fh:
        json.dump({'channels': [{'name': 'livestream', 'secret': sec,
                                 'public': True, 'enabled': True,
                                 'created': time.strftime('%Y-%m-%d %H:%M:%S')}]},
                  fh, ensure_ascii=False, indent=2)
        fh.write('\n')
    os.chmod(p, 0o600)
PY

  chown -R "$RUN_USER:$RUN_GROUP" "$INSTALL_DIR"
  ok "  配置文件生成完毕，$(ls -1 "$INSTALL_DIR/templates" | wc -l) 个模板 -> $INSTALL_DIR。"
}

# ============================================================================
#  第 6 步，Python 环境，密钥，密码
# ============================================================================
setup_python_env() {
  section "第 6 步 / 共 8 步，Python 环境与密钥"

  if [ "$DRY_RUN" = "1" ]; then say "  [试运行] 跳过"; return 0; fi

  if [ ! -x "$INSTALL_DIR/venv/bin/python" ]; then
    say "  建虚拟环境，鉴权服务要用 Flask，..."
    python3 -m venv "$INSTALL_DIR/venv" || die "建虚拟环境失败，python3-venv 装了吗。"
  fi
  if ! "$INSTALL_DIR/venv/bin/python" -c "import flask" >/dev/null 2>&1; then
    say "  装 Flask ..."
    if ! "$INSTALL_DIR/venv/bin/pip" install --quiet flask; then
      warn "  默认的 Python 源装不上，换成清华镜像再试一次 ..."
      "$INSTALL_DIR/venv/bin/pip" install --quiet \
        -i https://pypi.tuna.tsinghua.edu.cn/simple flask \
        || die "装 Flask 失败。请检查这台机器能不能上外网。"
    fi
  fi
  ok "  Python 环境就绪，$("$INSTALL_DIR/venv/bin/python" -c 'import flask,sys;print("Flask",flask.__version__)')"

  printf '%s\n' "$STREAM_SECRET" > "$INSTALL_DIR/secret.txt"
  chmod 644 "$INSTALL_DIR/secret.txt"
  ok "  推流密钥已写入 $INSTALL_DIR/secret.txt"

  if [ ! -f "$INSTALL_DIR/webpass.txt" ]; then
    if [ "$ADMIN_PASS" = "admin123" ]; then
      say "  网页密码用默认的 admin/admin123，首次不预生成密码文件，需要时再改。"
    else
      # 密码用环境变量传进去，避免引号或特殊字符在脚本中被错误拆分
      if LC_NEW_PASS="$ADMIN_PASS" "$INSTALL_DIR/venv/bin/python" - <<'PY'
import os, sys
sys.path.insert(0, "/opt/live")
import passwd_util
passwd_util.set_password(os.environ["LC_NEW_PASS"])
print("  网页密码已按你输入的值设置好。")
PY
      then
        :
      else
        die "写网页密码失败。"
      fi
    fi
  else
    warn "  这台机器上已有网页密码文件，保留原密码不动。"
  fi

  #已移除，以前这里要生成 .htpasswd，nginx 从 261007改用登录页+会话
  # Cookie，compose.yaml 里对它的挂载也已在 261009一并删掉，不再需要这个文件。

  chown -R "$RUN_USER:$RUN_GROUP" "$INSTALL_DIR"
}

# ============================================================================
#  第 7 步，服务，快捷命令，日志上限，封面
# ============================================================================
setup_services() {
  section "第 7 步 / 共 8 步，服务与快捷命令"

  if [ "$DRY_RUN" = "1" ]; then say "  [试运行] 跳过"; return 0; fi

  say "  创建鉴权服务的 systemd 单元，开机自启，异常退出后自动重启，"
  cat > /etc/systemd/system/srs-auth.service <<EOF
[Unit]
Description=SRS 推流鉴权服务
After=network.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$INSTALL_DIR
ExecStart=$INSTALL_DIR/venv/bin/python $INSTALL_DIR/auth.py
Restart=always
RestartSec=3
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

  chmod +x "$INSTALL_DIR/check.py" "$INSTALL_DIR/safe-reboot.sh" \
           "$INSTALL_DIR/service-control.py" "$INSTALL_DIR/liveconfig" \
           "$INSTALL_DIR/apply.py"

  # livecheck，自己会判断"读不读得到 Docker"
  #
  # 261012，普通用户运行 livecheck 时读不到 /var/run/docker.sock，check.py 会把
  # 两个容器误报成"未运行"，用户实测，不加 sudo 报 4 个问题，加 sudo 报"系统正常"。
  # 与其要求每个人记得加 sudo，不如让这条命令自己判断，需要就自己提权重执行一次。
  #不想输密码可以用 sudo -v 先缓存，或者直接用 sudo livecheck。
  #
  #注意，这里不能写 __名字__ 这种字样，apply.py 会把它当成"没替换的占位符"并拒绝渲染
  #    261012遇到，第 5 步直接报"渲染配置文件失败"。所以用 $INSTALL_DIR 直接展开。
  cat > /usr/local/bin/livecheck <<LIVECHECK_EOF
#!/bin/bash
# 直播系统自检。这个脚本在安装时生成。
#
# 为什么要自己提权，读容器状态需要访问 /var/run/docker.sock，普通用户没有权限
# 那样检查会把两个容器误报成"未运行"。所以这里先检查权限，不够就自己用 sudo 重新执行。
REAL=/usr/bin/python3
CHECK="$INSTALL_DIR/check.py"
if [ -x "\$REAL" ] && ! "\$REAL" -c 'import os,sys; sys.exit(0 if os.access("/var/run/docker.sock", os.R_OK) else 1)' 2>/dev/null; then
  exec sudo -n "\$REAL" "\$CHECK" "\$@" || exec sudo "\$REAL" "\$CHECK" "\$@"
fi
exec "\$REAL" "\$CHECK" "\$@"
LIVECHECK_EOF
  printf '#!/bin/bash\nexec %s/safe-reboot.sh\n' "$INSTALL_DIR" > /usr/local/bin/livereboot
  chmod +x /usr/local/bin/livecheck /usr/local/bin/livereboot
  ln -sf "$INSTALL_DIR/liveconfig" /usr/local/bin/liveconfig

  say "  配置 sudo 白名单，仅放行该控制脚本，不授予通配权限，"
  # 极简系统上这个目录可能不存在，正常的桌面/服务器版 Ubuntu 装了 sudo 就有
  mkdir -p /etc/sudoers.d
  cat > /etc/sudoers.d/live-control <<EOF
$RUN_USER ALL=(root) NOPASSWD: /usr/bin/python3 $INSTALL_DIR/service-control.py
$RUN_USER ALL=(root) NOPASSWD: /usr/bin/python3 $INSTALL_DIR/service-control.py *
$RUN_USER ALL=(root) NOPASSWD: /usr/sbin/nginx -s reload
$RUN_USER ALL=(root) NOPASSWD: /usr/bin/systemctl restart srs-auth.service
EOF
  chmod 440 /etc/sudoers.d/live-control
  if has_cmd visudo; then
    visudo -c -f /etc/sudoers.d/live-control >/dev/null || {
      rm -f /etc/sudoers.d/live-control
      die "sudoers 文件语法有问题，已经把刚写的那个文件删掉了，系统没有被误改。"
    }
  fi

  # 把运行用户加进 docker 组 261013修一个"控制台误报"
  #
  # 为什么需要，网页控制台的服务器状态是后端，以 $RUN_USER 身份运行的 auth.py
  # 去执行 service-control.py 读容器的。sudoers 白名单只放行了那一个脚本，没放行 docker
  # 所以不加这个组时，网页会读到"容器不存在"，显示存在未运行的服务
  # 而命令行 livecheck，root 身份，却报"系统正常"，两边说法不一致，用户会以为系统异常。
  # 加进 docker 组后，后端自己就能读容器状态。
  #注意，docker 组等价于 root 权限。本机的运行用户本来就在 sudo 组里，没有多给权限。
  if ! id -nG "$RUN_USER" 2>/dev/null | tr ' ' '\n' | grep -qx docker; then
    say "  将 $RUN_USER 加入 docker 组，使网页控制台可读取容器状态，"
    usermod -aG docker "$RUN_USER" >/dev/null 2>&1 || warn "    加组失败，网页控制台可能显示容器"不存在""
  fi

  say "  限制系统日志大小，否则会持续增长，"
  mkdir -p /etc/systemd/journald.conf.d
  printf '[Journal]\nSystemMaxUse=100M\nSystemMaxFileSize=20M\n' \
    > /etc/systemd/journald.conf.d/live.conf
  systemctl restart systemd-journald >/dev/null 2>&1 || true

  say "  屏蔽休眠，服务器自己睡过去就没人能看直播了，"
  systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target \
    >/dev/null 2>&1 || true

  say "  生成默认封面，只在文件不存在时生成，绝不覆盖你自己设计的，"
  if [ ! -f "$INSTALL_DIR/web/players/poster-default.jpg" ]; then
    python3 "$INSTALL_DIR/make_poster.py" \
      "$INSTALL_DIR/web/players/poster-default.jpg" >/dev/null 2>&1 \
      || warn "    默认封面没生成出来，不影响使用。装了 python3-pil 之后可以重新执行本脚本，"
  fi

  systemctl daemon-reload
  systemctl enable srs-auth.service >/dev/null 2>&1 || true

  say "  创建告警自动检查定时器，每分钟检查一次。状态变化时发送通知，含冷却时间与每日上限，"
  cat > /etc/systemd/system/live-alert.service <<EOF
[Unit]
Description=直播系统告警自动检查
After=network.target

[Service]
Type=oneshot
ExecStart=$(command -v python3) $INSTALL_DIR/alert.py watch

[Install]
WantedBy=multi-user.target
EOF
  cat > /etc/systemd/system/live-alert.timer <<EOF
[Unit]
Description=每分钟触发一次直播系统告警自动检查

[Timer]
OnBootSec=1min
OnUnitActiveSec=1min

[Install]
WantedBy=timers.target
EOF
  systemctl daemon-reload
  systemctl enable live-alert.timer >/dev/null 2>&1 || true
  systemctl restart live-alert.timer >/dev/null 2>&1 || true

  setup_record_cleanup

  ok "  服务与快捷命令就绪，livecheck / livereboot / liveconfig / 告警定时器 / 录像清理定时器"
}

# ============================================================================
#  镜像准备 261021主机 / 从机两份脚本里的这段必须保持一致
#
#  为什么要这么麻烦，局域网网里 Docker Hub 基本无法拉取，卡的就是
#  nginx:stable-alpine，而脚本以前一句 docker compose up -d 拉取失败时
#  没有任何输出，最后仅显示本机网页无法访问。
#
#  现在按下面的顺序备用方案，任何一步成功就继续
#    ① 本地已经有，直接用
#    ② 原地址，国内加速站，daocloud / 1ms / 轩辕 / 华为云 / rat.dev
#    ③ 给 Docker 配 registry-mirrors 国内源，重启 Docker，再试一遍
#    ④ 离线镜像包，部署包 镜像/直播系统-镜像.tar.gz，docker load
#    ⑤ 还不行，在终端里询问用户，重试 / 用本地镜像 / 跳过 / 退出
#
#  无人值守，--yes，管道，CI，不会停下来问，按 ②，③，④ 自动走完
#  缺镜像时明确打印缺哪个，怎么补。
#
#  参数
#    --offline            不联网，只用本地镜像 + 离线包
#    --image-tar=/路径     直接导入指定的离线镜像包
#  环境变量 IMAGE_PULL_TIMEOUT 可改单个源的拉取超时，默认 180 秒。
# ============================================================================
# >>> 镜像准备
IMG_SRS_WANT="registry.cn-hangzhou.aliyuncs.com/ossrs/srs:6"
IMG_NGX_WANT="nginx:stable-alpine"
IMAGES="${IMAGES:-$IMG_SRS_WANT $IMG_NGX_WANT}"
IMAGE_PULL_TIMEOUT="${IMAGE_PULL_TIMEOUT:-120}"
OFFLINE_ONLY="${OFFLINE_ONLY:-0}"
IMAGE_TAR="${IMAGE_TAR:-}"
IMAGE_USER_SKIPPED=0     # 用户在菜单里选了暂时忽略

img_present() { docker image inspect "$1" >/dev/null 2>&1; }

missing_images() {
  local img
  for img in $IMAGES; do
    img_present "$img" || printf '%s\n' "$img"
  done
}

images_ready() { [ -z "$(missing_images)" ]; }

# 每个镜像的候选来源，按顺序试。最后一定会试它本来的名字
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

# 从一个来源拉。成功就 retag 成要的名字
pull_one() {
  local src="$1" want="$2" out rc
  say "    正在试，$src"
  out="$(timeout "$IMAGE_PULL_TIMEOUT" docker pull -q "$src" 2>&1)"; rc=$?
  if [ "$rc" != "0" ]; then
    printf '%s\n' "$out" | tail -2 | sed 's/^/      /'
    [ "$rc" = "124" ] && say "，超时 ${IMAGE_PULL_TIMEOUT} 秒，换下一个源，"
    return 1
  fi
  img_present "$src" || return 1
  if [ "$src" != "$want" ]; then
    docker tag "$src" "$want" >/dev/null 2>&1 || true
  fi
  img_present "$want" || return 1
  ok "    备好了，$want，从 $src 拿的，"
  return 0
}

pull_list() {   # $1=想要的镜像名。来源列表从标准输入读，一行一个
  local want="$1" src
  while IFS= read -r src; do
    [ -n "$src" ] || continue
    pull_one "$src" "$want" && return 0
  done
  return 1
}

# 只试它本来的名字，官方 / 原地址
pull_direct() { printf '%s\n' "$1" | pull_list "$1"; }

# 只试国内加速站，不含原名字
pull_mirrors() {
  local want="$1" list
  list="$(img_candidates "$want" | grep -vxF "$want" || true)"
  [ -n "$list" ] || return 1
  printf '%s\n' "$list" | pull_list "$want"
}

# 所有来源都试一遍，原地址，加速站
pull_with_fallback() {
  local want="$1"
  img_present "$want" && { ok "  镜像已有，$want"; return 0; }
  pull_direct "$want" || pull_mirrors "$want"
}

# 给 Docker 配国内 registry 源，会重启 Docker，容器会中断几秒再回来
try_docker_mirrors() {
  local f=/etc/docker/daemon.json i
  if [ "$(id -u)" != "0" ]; then
    warn "  给 Docker 配国内源需要 root，正常安装是 sudo，不会到这一步，"
    return 1
  fi
  command -v python3 >/dev/null 2>&1 || {
    warn "  这台机器没装 python3，跳过给 Docker 配国内源这一步"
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
    sys.stderr.write("写不了 %s，%s\n" % (path, exc))
    raise SystemExit(1)
PYEOF
  say "  已写入 $f，为 Docker 配置国内加速源，"
  say "  重启 Docker 使配置生效，运行中的容器将短暂中断，随后自动恢复。"
  systemctl restart docker >/dev/null 2>&1 || {
    warn "  重启 Docker 失败，看，systemctl status docker，"
    return 1
  }
  for i in $(seq 1 30); do
    docker info >/dev/null 2>&1 && { ok "  Docker 已恢复"; return 0; }
    sleep 1
  done
  warn "  Docker 重启后 30 秒仍未启动"
  return 1
}

# 在常见位置找离线镜像包，部署包的 镜像/，安装目录，家目录桌面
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
  say "  正在导入离线镜像，$f"
  say "，约 82MB，可能要几十秒，别急，"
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
  warn "  导入命令成功了，但镜像还是不齐，包可能是旧的/不完整，"
  return 1
}

use_offline_images() {
  local f ans
  if f="$(offline_find)"; then
    docker_load_file "$f" && return 0
    warn "  这个包不行，再找别的位置 "
  else
    say "  部署包中未找到离线镜像包，直播系统-镜像.tar.gz。"
  fi
  while :; do
    printf '  请输入镜像包的完整路径，直接回车放弃，'
    read -r ans || { say ""; say "  没有输入，按放弃处理。"; return 1; }
    ans="$(printf '%s' "$ans" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')"
    ans="${ans%\"}"; ans="${ans#\"}"; ans="${ans%\'}"; ans="${ans#\'}"
    case "$ans" in
      "~/"*) ans="$HOME/${ans#\~/}" ;;
    esac
    [ -n "$ans" ] || return 1
    if [ -f "$ans" ]; then
      docker_load_file "$ans" && return 0
      warn "  该文件导入后仍缺少镜像，请更换文件后重试。"
    else
      warn "  未找到该文件，$ans"
      say  "  提示，把 直播系统-镜像.tar.gz 放到部署包的 镜像/ 目录，或者直接输入 U 盘里的路径。"
    fi
  done
}

# 只重试拉取，本地，官方，国内加速站，配国内源再试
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

# 缺镜像时的人工选择，只在这个终端是人机交互时才问
ask_missing_images() {
  local ans
  [ -t 0 ] || return 1
  [ "${ASSUME_YES:-0}" = "1" ] && return 1
  while :; do
    say ""
    bad "  这些镜像还没备齐，$(missing_images | tr '\n' ' ')"
    say "  这台机器现在拉不到它们，常见，局域网网连不上 Docker Hub，镜像站也超时。"
    say ""
    say "  怎么办。"
    say "    1) 再试一次，本地，官方，国内加速站，挨个重试，直接回车"
    say "    2) 使用离线镜像包，自动查找。未找到时将提示输入路径，"
    say "    3) 跳过镜像，继续装，缺镜像的容器无法启动，最后自检会报错，"
    say "    4) 退出安装，已生成的文件不会自动删除，"
    printf '  输入 1/2/3/4，'
    read -r ans || { say ""; say "  没有输入，按跳过处理。"; return 1; }
    case "${ans:-1}" in
      1) retry_all_sources && return 0 ;;
      2) use_offline_images && return 0 ;;
      3) return 1 ;;
      4) bad "  已退出。请修复网络或准备离线镜像包后重新运行本脚本。"; exit 1 ;;
      *) say "  没看懂输入，按再试一次处理。"; retry_all_sources && return 0 ;;
    esac
  done
}

# 单个镜像无法拉取时，立刻询问用户，不等所有源都超时，那样要长时间等待十几分钟
ask_image_menu() {
  local img="$1" ans
  [ -t 0 ] || return 1
  [ "${ASSUME_YES:-0}" = "1" ] && return 1
  while :; do
    say ""
    bad "  这个镜像没拉下来，$img"
    say "  怎么办。"
    say "    1) 自动切换国内加速源继续尝试，daocloud / 1ms / 轩辕 / 华为云，可能需要数分钟，直接回车"
    say "    2) 用离线镜像包，部署包里的 直播系统-镜像.tar.gz，最快，"
    say "    3) 暂时跳过，继续安装，缺少镜像时将在最后明确提示，"
    say "    4) 退出安装，已生成的文件不会自动删除，"
    printf '  输入 1/2/3/4，'
    read -r ans || { say ""; return 1; }
    case "${ans:-1}" in
      1) pull_mirrors "$img" && return 0 ;;
      2) use_offline_images && return 0 ;;
      3) IMAGE_USER_SKIPPED=1; return 1 ;;
      4) bad "  已退出。请修复网络或准备离线镜像包后重新运行本脚本。"; exit 1 ;;
      *) say "  没看懂输入，按换国内源继续试处理。"; pull_mirrors "$img" && return 0 ;;
    esac
  done
}

# 总入口，主流程在起容器前调用它
prepare_images() {
  local img f

  if [ -n "$IMAGE_TAR" ]; then
    say "  先导入 --image-tar 指定的离线包，$IMAGE_TAR"
    docker_load_file "$IMAGE_TAR" || true
  fi
  if images_ready; then
    ok "  镜像都齐了，$IMAGES"
    return 0
  fi

  if [ "$OFFLINE_ONLY" = "1" ]; then
    say "  按 --offline，不联网，只用本地镜像 + 离线包"
  else
    for img in $IMAGES; do
      img_present "$img" && { ok "  镜像已有，$img"; continue; }
      # 先试原地址。不行就当场询问用户，不长时间等待所有源超时
      pull_direct "$img" || ask_image_menu "$img" || true
    done
    images_ready && return 0

    if [ "$IMAGE_USER_SKIPPED" = "0" ]; then
      warn "  还缺镜像，$(missing_images | tr '\n' ' ')"
      warn "  再试一轮，给 Docker 配国内源，重启 Docker，把加速站重试一遍 "
      retry_all_sources || true
      images_ready && return 0
    fi
  fi

  if [ "$IMAGE_USER_SKIPPED" = "0" ] && f="$(offline_find)"; then
    docker_load_file "$f" || true
    images_ready && return 0
  fi

  [ "$IMAGE_USER_SKIPPED" = "0" ] && ask_missing_images && return 0

  bad "  还缺镜像，$(missing_images | tr '\n' ' ')"
  say "  补充镜像的三种方式，任选其一，完成后重新运行本脚本，"
  say "    ① 有网，sudo docker pull docker.m.daocloud.io/library/nginx:stable-alpine"
  say "           sudo docker tag  docker.m.daocloud.io/library/nginx:stable-alpine nginx:stable-alpine"
  say "    ② 离线，gzip -dc 直播系统-镜像.tar.gz | sudo docker load"
  say "    ③ 再次运行本脚本，将重试所有镜像源，"
  return 1
}
# <<< 镜像准备

# ============================================================================
#  第 8 步，拉镜像，起容器，自检
# ============================================================================
start_services() {
  section "第 8 步 / 共 8 步，起服务"

  if [ "$DRY_RUN" = "1" ]; then say "  [试运行] 跳过"; return 0; fi

  # 镜像，本地，官方，国内加速站，配国内源，离线包，询问用户
  # 261021以前这里拉取失败直接 die，现在有完整的备用方案和交互
  IMG_BASE="$INSTALL_DIR"
  prepare_images || true

  say "  启动容器 ..."
  compose_up() { ( cd "$INSTALL_DIR" && docker compose up -d ) 2>&1; }
  up_out="$(compose_up)"; up_rc=$?
  printf '%s\n' "$up_out" | sed 's/^/  /'
  if [ "$up_rc" != "0" ]; then
    bad "  docker compose 起容器失败，退出码 $up_rc，下面看状态和日志。"
  fi

  # 容器是否已启动，261020在从机上遇到，镜像未拉取到，容器未启动
  # 最后仅显示本机网页无法访问，无法判断原因，这里将详情与日志直接输出。
  sleep 5
  RUNNING=0
  for c in srs srs-nginx; do
    docker ps --filter "name=^${c}$" --filter status=running --format '{{.Names}}' | grep -q . \
      && RUNNING=$((RUNNING + 1))
  done
  if [ "$RUNNING" -lt 2 ]; then
    bad "  容器未全部启动，running=$RUNNING/2，详情，"
    docker compose -f "$INSTALL_DIR/compose.yaml" ps 2>&1 | sed 's/^/    /'
    for c in srs srs-nginx; do
      echo "  --- $c 最近日志 ---"
      docker logs --tail 15 "$c" 2>&1 | sed 's/^/    /'
    done
    if [ -n "$(missing_images)" ]; then
      warn "  缺镜像，最常见的就是 nginx:stable-alpine 拉不到，容器无法启动就是它。"
      if ask_missing_images; then
        up_out="$(compose_up)"; printf '%s\n' "$up_out" | sed 's/^/  /'
        sleep 5
        RUNNING=0
        for c in srs srs-nginx; do
          docker ps --filter "name=^${c}$" --filter status=running --format '{{.Names}}' | grep -q . \
            && RUNNING=$((RUNNING + 1))
        done
      fi
    fi
    if [ "$RUNNING" -lt 2 ]; then
      warn "  容器还是没齐。看，docker logs srs / docker logs srs-nginx"
    else
      ok "  补全镜像后两个容器均已启动，srs，srs-nginx，"
    fi
  else
    ok "  两个容器均运行正常，srs，srs-nginx，"
  fi

  systemctl restart srs-auth.service
  say "  等 8 秒，让服务稳定下来 ..."
  sleep 8

  # 官方 SRS 控制台与播放器 261012默认就装，不再问
  # 来源，SRS 镜像自带 /usr/local/srs/objs/nginx/html/{console,players}。
  # 程序自己的 console.html / index.html / players/index.html 不会被覆盖。
  if [ "$CONSOLE_INSTALL" = "1" ]; then
    say ""
    say "  安装官方 SRS 控制台与播放器，从 SRS 镜像复制，无需联网下载，..."
    if python3 "$INSTALL_DIR/service-control.py" console-install >/tmp/console-install.out 2>&1; then
      python3 - <<'PY'
import json
try:
    d = json.load(open("/tmp/console-install.out"))
    print("  " + d.get("message", "安装完成"))
except Exception:
    print("，输出看不懂，但命令成功了，")
PY
    else
      warn "  官方控制台没装上，不影响推流和观看。可以稍后重试，"
      warn "    sudo python3 /opt/live/service-control.py console-install"
      tail -3 /tmp/console-install.out 2>/dev/null | sed 's/^/    /'
    fi
    rm -f /tmp/console-install.out
  fi

  # 播放器要的 flv 库，flv.js。这个文件不属于"模板"，是第三方二进制式产物
  # 但内网没有外网，必须随机器带上，所以这里按需取一次。
  # 261012移植时遇到，新机器上少了它，播放器 /players/flv.min.js 报 404，出不来画面。
  if [ ! -s "$INSTALL_DIR/web/players/flv.min.js" ]; then
    say "  取播放器用的 flv 库，约 150 KB，..."
    if curl -sL --max-time 60 -o /tmp/flv.tgz \
         "https://registry.npmmirror.com/flv.js/-/flv.js-1.6.2.tgz" 2>/dev/null && \
       tar -xzf /tmp/flv.tgz -C /tmp package/dist/flv.min.js 2>/dev/null && \
       [ -s /tmp/package/dist/flv.min.js ]; then
      cp -f /tmp/package/dist/flv.min.js "$INSTALL_DIR/web/players/flv.min.js"
      ok "  flv.min.js 就位，$(stat -c%s "$INSTALL_DIR/web/players/flv.min.js") 字节，"
    else
      warn "  没取到 flv.min.js，不影响推流。观看页要靠它播放，稍后可以手动补，"
      warn "  手动补法，把 flv.min.js 放到 $INSTALL_DIR/web/players/ 下即可"
    fi
    rm -rf /tmp/flv.tgz /tmp/package
  else
    ok "  flv.min.js 已经有了，$(stat -c%s "$INSTALL_DIR/web/players/flv.min.js") 字节，"
  fi
  chown "$RUN_USER:$RUN_GROUP" "$INSTALL_DIR/web/players/flv.min.js" 2>/dev/null || true

  # 远程桌面，RDP，+ 关息屏/锁屏 261012写进脚本
  #
  # 为什么这两个必须一起做，这台机器用的是 Ubuntu 自带的"共享本机桌面"模式
  # 本机一息屏/锁屏，远程会话就无法启动，261008实测，mstsc 连上，窗口黑的，马上断开
  # 日志 `Session creation inhibited`。所以"不让它息屏"就是远程桌面能用的前提。
  # 不需要装任何第三方软件，Ubuntu 自带 gnome-remote-desktop。
  if [ "$RDP_ENABLE" = "1" ]; then
    say ""
    say "  打开远程桌面，RDP，并关掉息屏/锁屏 ..."
    if python3 "$INSTALL_DIR/service-control.py" rdp-enable >/tmp/rdp-enable.out 2>&1; then
      RDP_TEXT="$(python3 - <<'PY'
import json
try:
    d = json.load(open("/tmp/rdp-enable.out"))
    print(d.get("message", ""))
    print("RDPUSER=" + str(d.get("user", "")))
    print("RDPPASS=" + str(d.get("password", "")))
except Exception:
    print("，输出看不懂，但命令成功了，")
PY
)"
      say "$RDP_TEXT" | grep -v '^RDP' | sed 's/^/  /'
      RDP_USER="$(printf '%s\n' "$RDP_TEXT" | sed -n 's/^RDPUSER=//p')"
      RDP_PASS="$(printf '%s\n' "$RDP_TEXT" | sed -n 's/^RDPPASS=//p')"
    else
      warn "  远程桌面没打开，不影响直播和观看。这台机器如果没有图形桌面，这是正常的。"
      tail -3 /tmp/rdp-enable.out 2>/dev/null | sed 's/^/    /'
      warn "  想重试，sudo python3 /opt/live/service-control.py rdp-enable"
    fi
    rm -f /tmp/rdp-enable.out
  fi

  say ""
  livecheck || warn "  自检报了问题，上面有具体是哪一项，也可以看 manual.md 的排查一节。"
}

summary() {
  section "安装完成"
  say "  观看地址    http://$SERVER_IP:$WATCH_PORT/"
  say "  控制台      http://$SERVER_IP:$WATCH_PORT/console.html"
  say "  登录账号    admin"
  say "  登录密码    您刚才设置的密码，如忘记，可在服务器上执行 liveconfig 并选择 3 重置，"
  say ""
  say "  推流地址    rtmp://$SERVER_IP:$RTMP_PORT/live/"
  say "  推流密钥    livestream?secret=$STREAM_SECRET"
  say "，填入 OBS，设置 -> 直播 -> 服务选自定义，"
  say ""
  say "  自检        livecheck"
  say "  改配置      sudo liveconfig，8 项菜单，密码/密钥/端口/地址/备份恢复，"
  say "  安全重启    sudo livereboot"
  if [ -n "${RDP_USER:-}" ]; then
    say ""
    say "  远程桌面    Windows 上 Win+R 输 mstsc，计算机填 $SERVER_IP:3389"
    say "              账号 $RDP_USER    密码 ${RDP_PASS:-，见上面的输出，}"
    say "，已关闭息屏与锁屏。首次连接提示证书不受信任，选"是"即可，"
  fi
  say ""
  warn "  两件请尽快做的事，"
  say  "    1) 用 liveconfig 把网页密码改成只有自己知道的，现在是 admin/admin123 的话，"
  say  "    2) 记下推流密钥，并在 OBS 里试推一次，确认能出画面"
  say ""
  say "  遇到问题请先看 manual.md 的排查一节，或者照 wall-card.html 那张纸做。"
}

# ============================================================================
main() {
  say ""
  say "$BLD 局域网多节点流媒体分发系统   一键安装 $RST"
  say "  安装包，$BUNDLE_DIR"

  preflight
  check_existing
  ask_all

  if [ "$DRY_RUN" = "1" ]; then
    print_plan
    exit 0
  fi

  install_packages
  deploy_files
  setup_python_env
  setup_services
  start_services
  summary
}

main "$@"
