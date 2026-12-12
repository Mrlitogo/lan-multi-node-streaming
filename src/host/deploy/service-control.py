#!/usr/bin/env python3
"""Service control for the live streaming stack.

Usage:
    service-control.py status    -> print JSON service status
    service-control.py restart   -> restart all services, then print JSON

Why a separate script:
    auth.py runs as an unprivileged user. Instead of granting that user
    broad sudo rights, /etc/sudoers.d/ whitelists exactly this command
    (plus the nginx reload used by another endpoint). The action argument
    is validated below.

NOTE: keep this file ASCII-only. It is uploaded over SSH and edited on
Windows; non-ASCII content in config files has been corrupted before.
"""

import datetime
import json
import os
import re
import subprocess
import sys
import time

ACTION = sys.argv[1] if len(sys.argv) > 1 else "status"
VALID = ("status", "restart", "poster-save", "poster-clear",
         "native-on", "native-off", "logs",
         "records-list", "records-delete", "records-toggle", "records-auto",
         "console-install", "rdp-enable")

# 日志：单次读取的行数上限（防止有人一次要一百万行把机器拖垮）
LOG_MAX_LINES = 2000
LOG_SOURCES = ("actions", "nginx", "auth", "srs")

POSTER_DIR = "/opt/live/web/players"
POSTER_FILE = os.path.join(POSTER_DIR, "poster.jpg")
POSTER_DEFAULT = os.path.join(POSTER_DIR, "poster-default.jpg")
POSTER_MAX_BYTES = 8 * 1024 * 1024

# 导航页上「SRS 原生播放器」入口的开关，用一个空标记文件表示。
# 放在 /players/ 下（那一层是免密的），所以导航页自己 HEAD 一下
# 就知道该不该显示按钮 —— 不需要新增任何接口。
NATIVE_FLAG = os.path.join(POSTER_DIR, "native-player.on")

# Magic bytes -> extension, only these formats are accepted
IMAGE_MAGIC = [
    (b"\xff\xd8\xff", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
]


def run(cmd, timeout=60):
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, timeout=timeout)
        return p.returncode, p.stdout.decode("utf-8", "replace").strip(), p.stderr.decode("utf-8", "replace").strip()
    except Exception as e:
        return 1, "", str(e)


def sysd(unit):
    _, active, _ = run("systemctl is-active %s" % unit)
    _, enabled, _ = run("systemctl is-enabled %s" % unit)
    return (active or "unknown"), (enabled or "unknown")


def container(name):
    rc, out, _ = run("docker inspect -f '{{.State.Status}}|{{.RestartCount}}' %s" % name)
    if rc != 0 or "|" not in out:
        return "missing", 0
    parts = out.split("|")
    state = parts[0]
    restarts = 0
    if len(parts) > 1 and parts[1].isdigit():
        restarts = int(parts[1])
    return state, restarts


def collect():
    services = []

    for unit, label in (("docker", "Docker 服务"), ("srs-auth", "鉴权服务")):
        active, enabled = sysd(unit)
        detail = active
        if enabled == "enabled":
            detail += "（已设开机自启）"
        elif enabled == "disabled":
            detail += "（未设开机自启）"
        services.append({
            "key": unit,
            "label": label,
            "active": active == "active",
            "enabled": enabled == "enabled",
            "detail": detail,
        })

    for cname, label in (("srs", "SRS 容器"), ("srs-nginx", "nginx 容器")):
        state, restarts = container(cname)
        if state == "running":
            detail = "运行中"
            if restarts:
                detail += "，已重启 %d 次" % restarts
        elif state == "missing":
            detail = "不存在"
        else:
            detail = state
        services.append({
            "key": "container:%s" % cname,
            "label": label,
            "active": state == "running",
            "enabled": True,
            "detail": detail,
        })

    all_ok = all(s["active"] for s in services)
    return {
        "ok": all_ok,
        "checked_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "services": services,
        "all_ok": all_ok,
    }


def restart_all():
    logs = []

    logs.append("=== docker compose restart ===")
    rc, out, err = run("cd /opt/live && docker compose restart", timeout=180)
    logs.append(out or err or "(no output)")

    logs.append("")
    logs.append("=== systemctl restart srs-auth ===")
    rc, out, err = run("systemctl restart srs-auth.service", timeout=60)
    logs.append(out or err or "(no output)")

    # give services a moment to settle before reporting status
    time.sleep(5)
    rc, out, _ = run("systemctl is-active srs-auth.service")
    logs.append("srs-auth is-active: %s" % (out or "unknown"))

    return "\n".join(logs)


def save_poster():
    """Read an image from stdin and store it as the player poster.

    Reads raw bytes (no multipart parsing needed: the caller sends the file
    body directly), validates the magic bytes, and writes atomically.
    """
    data = sys.stdin.buffer.read(POSTER_MAX_BYTES + 1)

    if not data:
        return {"ok": False, "message": "没有收到图片数据"}
    if len(data) > POSTER_MAX_BYTES:
        return {"ok": False, "message": "图片过大（上限 8 MB）"}

    kind = None
    for magic, ext in IMAGE_MAGIC:
        if data.startswith(magic):
            kind = ext
            break
    if kind is None:
        return {"ok": False, "message": "只支持 JPG / PNG / GIF 格式的图片"}

    # a real GIF/PNG that is too small is likely broken
    if len(data) < 1024:
        return {"ok": False, "message": "图片文件似乎不完整（过小）"}

    os.makedirs(POSTER_DIR, exist_ok=True)
    tmp = POSTER_FILE + ".tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, POSTER_FILE)
        os.chmod(POSTER_FILE, 0o644)
    except Exception as e:
        return {"ok": False, "message": "保存失败：%s" % e}

    return {
        "ok": True,
        "message": "封面已更新",
        "poster": "/players/poster.jpg",
        "size": len(data),
        "format": kind,
    }


def clear_poster():
    """Revert to the default placeholder image."""
    try:
        if os.path.exists(POSTER_FILE):
            os.remove(POSTER_FILE)
    except Exception as e:
        return {"ok": False, "message": "恢复失败：%s" % e}
    return {"ok": True, "message": "已恢复默认封面"}


# ============================================================
#  日志读取（只读，行数有硬上限）
#
#  界限说明：日志是"越滚越大"的东西，所以这里三层设限：
#    1) 容器日志由 Docker 限制（srs 20MB×3、nginx 10MB×2）；
#    2) 系统日志由 journald 限制（100MB，见 deploy.py 写入的 drop-in）；
#    3) 本接口单次最多读 LOG_MAX_LINES 行。
#  操作记录是"从 nginx 日志实时翻译"出来的，不额外落盘，所以不增长。
# ============================================================

# nginx 访问日志 -> 人话。只挑"改动状态"或管理员才会做的动作，
# 其余（尤其控制台每 1 秒一次的轮询）全部丢掉。
# 标签为 None 的表示"按状态码决定文案"（见 _label_for）。
ACTION_RULES = [
    ("POST", "/login", None),                    # 登录（按状态码区分成功/失败）
    ("GET", "/logout", "退出了登录"),
    ("POST", "/control/password", "修改了网页登录密码"),
    ("POST", "/admin/change-secret", "改动了推流密钥"),
    ("POST", "/control/restart", "重启了全部服务"),
    ("POST", "/control/ui", "改动了「原生播放器」入口开关"),
    ("POST", "/control/poster", "上传了播放器封面"),
    ("DELETE", "/control/poster", "恢复了默认封面"),
    # 告警页签（2026-10-09 补登记 —— 此前漏登记，导致这些后台操作在「操作记录」里
    # 静默消失，正是运维文档坑 15 那一类：白名单 + 忘了登记 + 不报错）
    ("POST", "/control/alert/config", "改动了告警配置"),
    ("POST", "/control/alert/test", "发了告警测试通知"),
    ("POST", "/control/alert/check", "运行了告警体检"),
    # 录制（2026-10-10 新增）
    ("GET", "/records/", "下载了录制文件"),
    ("POST", "/control/records/delete", "删除了录制文件"),
    ("POST", "/control/records/toggle", "改了录制开关"),
    ("POST", "/control/records/auto", "改了自动录制"),
    ("DELETE", "/api/v1/clients/", "踢出了一个连接"),
    ("GET", "/check", "运行了系统自检"),
    ("GET", "/console/", "打开了 SRS 官方控制台"),
    ("GET", "/console.html", "打开了控制台"),
# 从机（边缘节点）管理（2026-10-13 新增）。
    # ⚠️ 用户要求"操作台所有的操作都应该进日志" —— 之前这里的从机动作**一条都没登记**，
    #    所以重启/改名从机在「操作记录」里完全看不到。
    # 注意顺序：更具体的 /control/edge/action 必须排在 /control/edge 前面
    # （_label_for 是按 startswith 匹配的，前面那条先命中）。
    ("POST", "/control/edge/action", "操作了从机"),
    # 2026-10-21：从机列表里"离线才能删"，删除动作也要进操作记录（坑 15 的规矩）
    ("DELETE", "/control/edge", "删除了从机"),
    ("GET", "/control/edge", "查看了从机列表"),
]


# 这些路径**永远不进操作记录**：它们是网页自己的轮询，不是人的操作。
# （判断依据：会被定时器反复请求；记进去只会把真正的动作挤没。）
# 这些路径**永远不进操作记录**：单纯是网页轮询、不是人的操作。
# （从机列表不列在这里 —— 它每次都是"查看"动作，靠 _fold_records 把连续重复折叠成
#   「查看了从机列表 ×N」就够了，一条都不记反而看不出"有人一直开着页面"。）
NEVER_LOG = ()

# 从机动作的中文说法：路径里带 action，具体动作在请求体里（nginx 日志看不到），
# 所以这里按"能看出来的"给一个稳妥的通用说明 + 请求体关键词（如果有）。
EDGE_ACTION_WORDS = (
    # host_channels 必须排在 channels 前面（它是 channels 的超集，_label_for 按顺序命中）
    ("host_channels", "改了主机首页显示的频道"),
    ("channels", "改了从机的频道"),
    ("restart", "重启了从机"),
    ("rename", "重命名了从机"),
    ("status", "查看了从机状态"),
    ("test", "测试了从机连接"),
    ("kick", "踢出了从机的观众"),
)


def _edge_action_label(path):
    """从 /control/edge/action?... 里尽量认出具体动作（认不出就给通用说法）。"""
    for word, text in EDGE_ACTION_WORDS:
        if word in path:
            return text
    return "操作了从机"


def _label_for(method, path, code):
    """把一次请求翻译成动作描述；不是值得记录的动作就返回 None。

    ⚠️ NEVER_LOG 里的路径**永远不记**：它们是网页自己高频轮询的接口
    （从机列表每几秒拉一次），记进去会把「操作记录」刷满、把真正的动作挤没。
    这一类"轮询不是操作"的东西，主机侧的 /control/status、/control/records 早就
    没登记（靠"不写进 ACTION_RULES"实现），这里把新加的从机列表也明确列出来。
    """
    if path.split('?')[0] in NEVER_LOG:
        return None
    for want_method, want_path, label in ACTION_RULES:
        if method == want_method and path.startswith(want_path):
            if label is None and want_path == "/login":
                # 登录成功是 302（跳转），失败是 200（回到登录页并提示）
                return "登录成功" if code[:1] == "3" else "登录失败（账号或密码不对）"
            # 从机动作按"具体做了什么"记录（测试连接/查看状态/重命名/重启）
            if label == "操作了从机":
                return _edge_action_label(path)
            return label
    return None

LOG_LINE_RE = re.compile(r'^(\S+) - (\S+) \[([^\]]+)\] "(\S+) (\S+)[^"]*" (\d{3})')
# 日志行最后一个引号字段是 nginx 记的 $auth_user（见 nginx.conf 的 log_format）
AUTH_USER_RE = re.compile(r'"([^"]*)"\s*$')


def _run_text(cmd, timeout=40):
    rc, out, err = run(cmd, timeout=timeout)
    return out if out else err


# 月份表：解析 nginx 时间戳用。不用 datetime.strptime 的 %b，
# 因为它依赖系统语言（locale 不是英文时会解析失败，折叠就会悄悄失效）。
MONTHS = {
    'Jan': 1, 'Feb': 2, 'Mar': 3, 'Apr': 4, 'May': 5, 'Jun': 6,
    'Jul': 7, 'Aug': 8, 'Sep': 9, 'Oct': 10, 'Nov': 11, 'Dec': 12,
}


def _parse_nginx_time(ts):
    """解析 07/Oct/2026:20:59:15 -> datetime；解析不了返回 None。"""
    try:
        day, mon, rest = ts.split('/')
        year, hh, mm, ss = rest.split(':')
        return datetime.datetime(int(year), MONTHS[mon], int(day),
                                 int(hh), int(mm), int(ss))
    except Exception:
        return None


# 折叠窗口（秒）：同一动作 + 同一操作人 + 同一来源 IP，连续出现、且与上一条
# 间隔不超过这么长时，合成一条并标次数，例如「改动了「原生播放器」入口开关 ×4」。
# 只影响这一页的显示，nginx 访问日志本身一行都不动。
FOLD_WINDOW_SECONDS = 60


def _fold_records(records):
    """把连续重复的记录折叠起来（records 已按时间先后排列）。

    折叠条件（三个都必须相同）：动作、操作人、来源 IP；并且相邻两条的时间
    间隔不超过 FOLD_WINDOW_SECONDS。中间夹了别的动作就断开，不会跨条折叠
    （顺序因此保持原样）。时间显示这一组的第一条，次数记在 count 上。
    """
    folded = []
    for rec in records:
        if folded:
            prev = folded[-1]
            same = (prev['what'] == rec['what']
                    and prev['who'] == rec['who']
                    and prev['ip'] == rec['ip'])
            if same and prev['_last_dt'] and rec['dt']:
                gap = (rec['dt'] - prev['_last_dt']).total_seconds()
                if 0 <= gap <= FOLD_WINDOW_SECONDS:
                    prev['count'] += 1
                    prev['_last_dt'] = rec['dt']
                    prev['flag'] = rec['flag']
                    continue
        rec = dict(rec)
        rec['count'] = 1
        rec['_last_dt'] = rec['dt']
        folded.append(rec)
    return folded


def _humanize_nginx(raw_lines):
    """把 nginx 访问日志翻译成「谁、什么时候、做了什么」。

    连续重复的同一动作会折叠成一条并标 ×次数（见 _fold_records）。
    """
    records = []
    for line in raw_lines:
        m = LOG_LINE_RE.match(line)
        if not m:
            continue
        ip, user, ts, method, path, code = m.groups()
        what = _label_for(method, path, code)
        if not what:
            continue
        dt = _parse_nginx_time(ts.split(' ')[0])
        t = dt.strftime('%m-%d %H:%M:%S') if dt else ts.split(' ')[0]
        # 操作人：优先用 nginx 记的 $auth_user（会话登录的用户名）；
        # 拿不到再退回 basic auth 的 $remote_user；都没有就是未登录。
        au = AUTH_USER_RE.search(line)
        auth_user = (au.group(1) if au else '').strip()
        if auth_user in ('', '-'):
            auth_user = ''
        who = auth_user or (user if user and user != '-' else '(未登录)')
        flag = '' if code == '200' else '  [HTTP %s]' % code
        records.append({'time': t, 'dt': dt, 'ip': ip, 'who': who,
                        'what': what, 'flag': flag})

    out = []
    for rec in _fold_records(records):
        what = rec['what']
        if rec['count'] > 1:
            what = '%s ×%d' % (what, rec['count'])
        out.append('%s  %-15s  %-10s  %s%s' % (rec['time'], rec['ip'],
                                               rec['who'], what, rec['flag']))
    return out


def _newest_first(rows):
    """把记录按"最新的在最上面"排列。

    用户 2026-10-08 反馈：原来最新的在最下面，想看刚发生的事得往下滚好几页。
    这是**展示顺序**，记录本身没动。
    """
    return list(reversed(rows))


def _limits_text():
    """把「日志不会无限涨」这件事说清楚，并给出当前占用。"""
    parts = [
        "SRS 容器日志上限 20MB×3、nginx 10MB×2（Docker 已限制）",
        "系统日志上限 100MB（journald）",
        "操作记录实时从 nginx 日志筛选，不额外占磁盘",
        "本页单次最多读 %d 行" % LOG_MAX_LINES,
    ]
    _, out, _ = run("du -sh /var/log/journal 2>/dev/null | cut -f1", timeout=20)
    if out.strip():
        parts.append("系统日志当前占用 " + out.strip())
    _, out, _ = run(
        "du -ch $(docker inspect -f '{{.LogPath}}' srs srs-nginx 2>/dev/null) "
        "2>/dev/null | tail -1 | cut -f1", timeout=20)
    if out.strip():
        parts.append("容器日志当前占用 " + out.strip())
    return "；".join(parts)


ALERT_LOG = "/opt/live/alert.log"


def _alert_log_pairs(limit=500):
    """读告警活动日志（/opt/live/alert.log），翻译成与操作记录一致的显示行。

    为什么必须有它：自动触发是 systemd 定时器跑的，**不经过 nginx**，
    只从 nginx 访问日志翻译的「操作记录」根本看不到它；而且用户要求
    区分"系统自动发 / 网页手动发"、并记下"具体发了什么"。这些只有
    alert.py 自己写的 alert.log 里有。返回 [(排序键, 显示行)]。
    """
    import json as _json
    pairs = []
    try:
        if not os.path.exists(ALERT_LOG):
            return pairs
        with open(ALERT_LOG, "r", encoding="utf-8") as fh:
            raw = [ln for ln in fh.read().splitlines() if ln.strip()]
    except Exception:
        return pairs
    for ln in raw[-limit:]:
        try:
            r = _json.loads(ln)
        except Exception:
            continue
        t = str(r.get("t") or "")
        key = t[5:19]                       # "MM-DD HH:MM:SS"
        if r.get("src") == "system":
            tag, who = "[系统]", "自动"
            kind = {"fault": "发现异常", "recover": "恢复正常", "event": ""}.get(
                r.get("kind"), r.get("kind") or "")
        else:
            tag, who = "[手动]", (r.get("operator") or "(未登录)")
            kind = "发出告警测试"
        detail = r.get("detail") or ""
        # 推流开始/结束这类事件（kind=event）直接显示原话，不再加"发现异常："前缀
        what = ("%s：%s" % (kind, detail)) if kind else detail
        result = r.get("result") or ""
        if result:
            what += " → " + result
        pairs.append((key, "%s  %-15s  %-10s  %s" % (key, tag, who, what)))
    return pairs


def get_logs(source="actions", lines="200"):
    source = source if source in LOG_SOURCES else "actions"
    try:
        n = int(lines)
    except Exception:
        n = 200
    n = max(10, min(n, LOG_MAX_LINES))

    if source == "nginx":
        text = _run_text("docker logs --tail %d srs-nginx" % n)
        title = "nginx 访问日志（原始，含每次轮询）"
    elif source == "auth":
        text = _run_text("journalctl -u srs-auth -n %d --no-pager -o short-iso" % n)
        title = "推流鉴权服务日志"
    elif source == "srs":
        text = _run_text("docker logs --tail %d srs" % n)
        # SRS 自己的时间戳是 UTC（容器设了 TZ 也不管用，实测），必须说明，
        # 否则看日志的人会觉得"时间对不上"。
        title = "SRS 容器日志（时间戳为 UTC，比北京时间少 8 小时）"
    else:
        # 访问日志里绝大多数是轮询，所以多取一些原始行再筛。
        # 至少取 2000 行，否则只筛出来"没找到管理动作"，看着像坏了。
        raw_n = min(max(n * 25, 2000), 8000)
        raw = _run_text("docker logs --tail %d srs-nginx" % raw_n).splitlines()
        human = _humanize_nginx(raw)
        # 再并入"告警活动日志"（系统自动触发 / 网页手动发告警）——它们不经过 nginx
        pairs = [(h[:14], h) for h in human] + _alert_log_pairs(500)
        pairs.sort(key=lambda p: p[0])
        rows = [line for _, line in pairs][-n:]
        # 取最近 n 条，然后翻过来 —— 最新的排在最上面
        human = _newest_first(rows)
        text = "\n".join(human) if human else \
            "（最近 %d 行 nginx 日志中没有找到管理动作）" % raw_n
        title = "操作记录（最新在最上面；连续重复的同一动作折叠成一条，标 ×次数；[系统]=自动触发，[手动]=网页点的）"

    return {
        "ok": True,
        "source": source,
        "title": title,
        "lines": n,
        "text": text,
        "limits": _limits_text(),
    }


def set_native_player(enable):
    """开启 / 隐藏导航页上的「SRS 原生播放器」入口。"""
    try:
        if enable:
            with open(NATIVE_FLAG, "w") as f:
                f.write("1\n")
            os.chmod(NATIVE_FLAG, 0o644)
        elif os.path.exists(NATIVE_FLAG):
            os.remove(NATIVE_FLAG)
    except Exception as e:
        return {"ok": False, "message": "设置失败：%s" % e}
    return {
        "ok": True,
        "message": "已显示（访问网站时会多出一个入口）" if enable else "已隐藏",
        "enabled": bool(enable),
    }


# ============================================================
#  录制（DVR）—— 2026-10-10 新增
# ============================================================
# 录制文件由 SRS 以 root 写进 /opt/live/records（宿主机上是 root 属主），
# 所以「改名 / 删除」必须在**这个以 root 运行的脚本**里做，普通用户删不掉。
# 命名：SRS 先落成 <流名>.<毫秒时间戳>.flv（录制中带 .tmp 后缀），
# 结束后由 settle 改成「年-月-日-小时-分钟.flv」——用户要求的命名。
# 实测（SRS 6.0.193）：dvr 支持 SIGHUP 热加载，**开关录制不会中断直播**；
# 推流中途打开也能立刻开始录；关掉时 .tmp 会正常收尾成 .flv。

RECORD_DIR = "/opt/live/records"
SYSTEM_CONF = "/opt/live/system.conf"
APPLY_PY = "/opt/live/apply.py"
RECORD_WARN_PCT = 90
RECORD_VIDEO_EXT = (".flv", ".mp4")


def _read_var(name, default=""):
    """从 system.conf 的 [VARS] 里读一个参数值。"""
    try:
        with open(SYSTEM_CONF, "r", encoding="utf-8") as fh:
            section = ""
            for raw in fh:
                line = raw.strip()
                if line.startswith("[") and line.endswith("]"):
                    section = line[1:-1].strip().upper()
                    continue
                if section != "VARS" or "=" not in line or line.startswith("#"):
                    continue
                k, _, v = line.partition("=")
                if k.strip() == name:
                    return v.strip()
    except Exception:
        pass
    return default


def record_enabled():
    """录制开关是否打开（读 system.conf 的 DVR_ENABLED）。"""
    return _read_var("DVR_ENABLED", "off").lower() == "on"


def record_auto():
    """是否开了「自动录制」（读 system.conf 的 DVR_AUTO）。

    自动录制 = 让 SRS 的 DVR **一直开着**：有流推上来就自动录、流一停自动收尾。
    这是 SRS 自己的行为，**不需要我们轮询去检测有没有流** —— 也就不会漏掉开场那几秒。
    """
    return _read_var("DVR_AUTO", "off").lower() == "on"


def _write_system_conf(text):
    tmp = SYSTEM_CONF + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, SYSTEM_CONF)


def _human(n):
    n = float(n or 0)
    if n < 1024:
        return "%d B" % int(n)
    for unit in ("KB", "MB", "GB"):
        n /= 1024.0
        if n < 1024:
            return "%.1f %s" % (n, unit)
    return "%.2f TB" % (n / 1024.0)


def _disk_stat(path):
    """返回 (总, 已用, 可用) 字节；取不到返回 (0,0,0)。"""
    try:
        st = os.statvfs(path)
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        return total, total - free, free
    except Exception:
        return 0, 0, 0


def _record_files():
    """列出录制文件，返回 (已录完, 正在录)。正在录的是带 .tmp 的。"""
    finished, pending = [], []
    if not os.path.isdir(RECORD_DIR):
        return finished, pending
    for name in sorted(os.listdir(RECORD_DIR)):
        path = os.path.join(RECORD_DIR, name)
        if not os.path.isfile(path):
            continue
        try:
            st = os.stat(path)
        except Exception:
            continue
        item = {"name": name, "size": st.st_size, "size_h": _human(st.st_size),
                "mtime": datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")}
        if name.endswith(".tmp"):
            pending.append(item)
        elif name.lower().endswith(RECORD_VIDEO_EXT):
            finished.append(item)
    finished.sort(key=lambda x: x["mtime"], reverse=True)
    return finished, pending


def settle_records():
    """把录完的文件改名成「年-月-日-小时-分钟.flv」。返回改了几个。

    时间取**原文件名里的毫秒时间戳**（那是开录时刻，SRS 起的名字里就带着）；
    取不到才退回用文件修改时间。正在写的（有同名 .tmp、或 5 秒内还在长）不动。
    同名时依次加 -2、-3。
    """
    if not os.path.isdir(RECORD_DIR):
        return 0
    try:
        names = os.listdir(RECORD_DIR)
    except Exception:
        return 0
    pending_bases = set()
    for n in names:
        if n.endswith(".tmp"):
            # X.flv.tmp -> 去掉 .tmp -> 去掉 .flv -> X（和视频文件的 base 对齐）
            b, _ = os.path.splitext(n[:-4])
            pending_bases.add(b)
    changed = 0
    for name in names:
        if name.endswith(".tmp") or not name.lower().endswith(RECORD_VIDEO_EXT):
            continue
        base, ext = os.path.splitext(name)
        if re.match(r"^\d{4}-\d{2}-\d{2}-\d{2}-\d{2}(-\d+)?$", base):
            continue                      # 已经是目标格式
        if base in pending_bases:
            continue                      # 还在录
        path = os.path.join(RECORD_DIR, name)
        try:
            st = os.stat(path)
            if time.time() - st.st_mtime < 5:
                continue                  # 刚写过，可能还在录
            when = None
            parts = base.rsplit(".", 1)
            if len(parts) == 2 and parts[1].isdigit():
                try:
                    when = datetime.datetime.fromtimestamp(int(parts[1]) / 1000.0)
                except Exception:
                    when = None
            if when is None:
                when = datetime.datetime.fromtimestamp(st.st_mtime)
            stamp = when.strftime("%Y-%m-%d-%H-%M")
            target = stamp + ext
            n = 2
            while os.path.exists(os.path.join(RECORD_DIR, target)):
                target = "%s-%d%s" % (stamp, n, ext)
                n += 1
            os.rename(path, os.path.join(RECORD_DIR, target))
            changed += 1
        except Exception:
            continue
    return changed


def records_list():
    """给网页用：开关状态 + 文件清单 + 磁盘占用（会把录完的文件顺手改名）。"""
    settle_records()
    finished, pending = _record_files()
    base = RECORD_DIR if os.path.isdir(RECORD_DIR) else "/opt/live"
    total, used, free = _disk_stat(base)
    pct = int(round(used * 100.0 / total)) if total else 0
    total_size = sum(f["size"] for f in finished)
    return {
        "ok": True,
        "enabled": record_enabled(),
        "auto": record_auto(),
        # "真的正在往盘里写"= 有 .tmp 文件。开关开着不等于在录：
        # 自动录制开着但没人推流时，SRS 是待命状态，**不该显示成"正在录制"**。
        "recording": len(pending) > 0,
        "dir": RECORD_DIR,
        "files": finished,
        "pending": pending,
        "count": len(finished),
        "total_size": total_size,
        "total_size_h": _human(total_size),
        "disk": {"total": total, "used": used, "free": free, "pct": pct,
                 "total_h": _human(total), "used_h": _human(used), "free_h": _human(free)},
        "warn_pct": RECORD_WARN_PCT,
        "warn": pct >= RECORD_WARN_PCT,
    }


def records_delete(name):
    """删除一个录制文件（只允许 RECORD_DIR 下的视频文件）。"""
    name = os.path.basename(str(name or "").strip())
    if not name or "/" in name or "\\" in name:
        return {"ok": False, "message": "文件名不合法"}
    if not (name.endswith(".tmp") or name.lower().endswith(RECORD_VIDEO_EXT)):
        return {"ok": False, "message": "只能删除录制文件"}
    path = os.path.join(RECORD_DIR, name)
    if os.path.dirname(os.path.abspath(path)) != os.path.abspath(RECORD_DIR):
        return {"ok": False, "message": "不允许的路径"}
    if not os.path.isfile(path):
        return {"ok": False, "message": "文件不存在（可能已被删除）"}
    try:
        os.remove(path)
    except Exception as e:
        return {"ok": False, "message": "删除失败：%s" % e}
    return {"ok": True, "message": "已删除 %s" % name}


def _set_dvr(enabled, auto=None):
    """把 DVR_ENABLED（必要时还有 DVR_AUTO）写进 system.conf → 重生成 srs.conf → SRS 热加载。

    全程**不重启 SRS、不断直播**（实测 "reload dvr success"）。失败会**回滚**。
    返回 (ok, 说明)。
    """
    try:
        with open(SYSTEM_CONF, "r", encoding="utf-8") as fh:
            text = fh.read()
    except Exception as e:
        return False, "读不到参数文件：%s" % e
    if "DVR_ENABLED=" not in text:
        return False, "参数文件里没有 DVR_ENABLED，请先在开发机上重新部署一次"

    new = re.sub(r"(?m)^DVR_ENABLED=.*$", "DVR_ENABLED=%s" % ("on" if enabled else "off"), text)
    if auto is not None:
        want_auto = "on" if auto else "off"
        if "DVR_AUTO=" in new:
            new = re.sub(r"(?m)^DVR_AUTO=.*$", "DVR_AUTO=%s" % want_auto, new)
        else:
            # 老参数文件没有这一项：插到 [VARS] 段的末尾（不能append到文件尾，
            # 那样会落到 [FILES] 后面，读参数的函数就看不到它了）
            lines = new.splitlines()
            out, done = [], False
            for i, ln in enumerate(lines):
                if not done and ln.strip().upper() == "[FILES]":
                    out.append("DVR_AUTO=%s" % want_auto)
                    done = True
                out.append(ln)
            if not done:
                out.append("DVR_AUTO=%s" % want_auto)
            new = "\n".join(out) + "\n"

    if new != text:
        try:
            _write_system_conf(new)
        except Exception as e:
            return False, "写参数文件失败：%s" % e

    # 必须用 --inplace：srs.conf 是"单个文件"挂载进容器的，用默认的
    # "写临时文件再改名"会换掉 inode，容器里还读旧内容（实测踩过）。
    rc, out, err = run("python3 %s --write --inplace" % APPLY_PY, timeout=120)
    if rc != 0:
        try:
            _write_system_conf(text)
            run("python3 %s --write" % APPLY_PY, timeout=120)
        except Exception:
            pass
        return False, "重新生成配置失败（已回滚）：%s" % ((out or err or "")[-300:])

    try:
        os.makedirs(RECORD_DIR, exist_ok=True)
    except Exception:
        pass

    rc2, out2, err2 = run("docker exec srs kill -HUP 1", timeout=30)
    if rc2 != 0:
        try:
            _write_system_conf(text)
            run("python3 %s --write" % APPLY_PY, timeout=120)
            run("docker exec srs kill -HUP 1", timeout=30)
        except Exception:
            pass
        return False, "SRS 热加载失败（已回滚）：%s" % ((out2 or err2 or "")[-200:])
    return True, ""


def records_toggle(on):
    """手动开 / 关录制。自动录制开着的时候不接受手动控制（先在界面上关掉自动）。"""
    on = bool(on)
    if record_auto():
        return {"ok": False,
                "message": "当前是【自动录制】（有流就录、流停就停）。要手动控制，请先取消勾选自动录制。"}
    ok, msg = _set_dvr(on, None)
    if not ok:
        return {"ok": False, "message": msg}
    return {"ok": True, "enabled": on, "auto": False,
            "message": "已开始录制（SRS 已热加载，未中断直播）" if on
                       else "已停止录制（SRS 已热加载，未中断直播）"}


def records_auto(on):
    """开 / 关【自动录制】。

    打开 = 让 SRS 的 DVR **一直开着**：有流推上来就自动录，推流一停 SRS 自动收尾，
    **不需要我们轮询检测**（也就不会漏掉开场那几秒）。关掉时顺带停止录制。
    """
    on = bool(on)
    ok, msg = _set_dvr(on, on)
    if not ok:
        return {"ok": False, "message": msg}
    return {"ok": True, "enabled": on, "auto": on,
            "message": "已开启自动录制：有流就自动录、流停自动收尾" if on
                       else "已关闭自动录制（录制也停了）"}


# The SRS image our compose file uses. The official console and players live
# inside it (see console_install), so this is the only source we need.
SRS_IMAGE = "registry.cn-hangzhou.aliyuncs.com/ossrs/srs:6"

# Who should own /opt/live. The normal install creates it as the run user, so
# reading the directory owner is right for both old and new machines -- and it
# avoids hardcoding a username that changed between deployments (lces3 -> ces7).
_RUN_OWNER = []


def run_owner():
    """(user, group) that owns /opt/live, cached. Falls back to root."""
    if len(_RUN_OWNER) == 2:
        return _RUN_OWNER[0], _RUN_OWNER[1]
    import grp
    import pwd
    user = group = "root"
    try:
        st = os.stat("/opt/live")
        user = pwd.getpwuid(st.st_uid).pw_name
        group = grp.getgrgid(st.st_gid).gr_name
    except Exception:
        try:
            user = pwd.getpwuid(os.getuid()).pw_name
            group = grp.getgrgid(os.getgid()).gr_name
        except Exception:
            pass
    _RUN_OWNER.append((user, group))
    return user, group


def console_install():
    """Install the official SRS console and players from the SRS image.

    Why copy from the image instead of downloading the source tarball:
    the srs:6 image ALREADY ships the official console and players under
    /usr/local/srs/objs/nginx/html/ . Our compose file mounts /opt/live/web
    over that directory, which hides them - so they were mistaken for
    "not packaged in the image". Copying them out of a throwaway container
    needs no internet and no source tarball.

    Never overwrites our own pages:
      - /opt/live/web/console.html  (our console, 8 tabs)
      - /opt/live/web/index.html    (our navigation page)
      - /opt/live/web/players/index.html (our player)
    The official player lives at /players/srs_player.html instead.
    """
    import shutil
    import tempfile

    web = "/opt/live/web"
    keep = ("index.html",)          # never let the official copies win these
    result = {"ok": False, "message": "", "console": 0, "players": 0, "kept": []}

    if not os.path.isdir(web):
        result["message"] = "找不到网页目录 %s" % web
        return result

    tmp = tempfile.mkdtemp(prefix="console-install-")
    name = "live-console-src"
    try:
        # 1) a throwaway container straight from the image (no mounts -> the
        #    built-in console and players are visible again)
        run("docker rm -f %s" % name, timeout=60)
        rc, out, err = run(
            "docker run -d --name %s --entrypoint sleep %s infinity"
            % (name, SRS_IMAGE), timeout=180)
        if rc != 0:
            result["message"] = "起临时容器失败：%s" % (err.strip() or out.strip())
            return result

        # 2) save our own pages, then copy the official tree in
        backup = os.path.join(tmp, "keep")
        os.makedirs(backup)
        saved = []
        for rel in ("players/index.html", "console/index.html", "index.html"):
            src = os.path.join(web, rel)
            if os.path.isfile(src):
                dst = os.path.join(backup, rel.replace("/", "__"))
                shutil.copy2(src, dst)
                saved.append(rel)

        for sub in ("console", "players"):
            dst = os.path.join(web, sub)
            if not os.path.isdir(dst):
                os.makedirs(dst)
            rc, out, err = run(
                "docker cp %s:/usr/local/srs/objs/nginx/html/%s/. %s/"
                % (name, sub, dst), timeout=300)
            if rc != 0:
                result["message"] = "拷贝 %s 失败：%s" % (sub, err.strip() or out.strip())
                return result

        # 3) put our own pages back
        for rel in saved:
            dst = os.path.join(web, rel)
            shutil.copy2(os.path.join(backup, rel.replace("/", "__")), dst)
            result["kept"].append(rel)

        run("chown -R %s:%s %s" % (run_owner()[0], run_owner()[1], web), timeout=120)
    finally:
        run("docker rm -f %s" % name, timeout=60)
        shutil.rmtree(tmp, ignore_errors=True)

    for sub, key in (("console", "console"), ("players", "players")):
        total = 0
        for root, _dirs, files in os.walk(os.path.join(web, sub)):
            total += len(files)
        result[key] = total

    result["ok"] = result["console"] > 0 and result["players"] > 0
    if result["ok"]:
        result["message"] = ("官方控制台与播放器已装好：console %d 个文件、players %d 个文件%s"
                             % (result["console"], result["players"],
                                ("（保留了我们自己的 %s）" % "、".join(result["kept"]))
                                if result["kept"] else ""))
    else:
        result["message"] = result["message"] or "拷贝完了但没看到文件，请检查容器"
    return result


def _uid_of(user):
    try:
        import pwd
        return pwd.getpwnam(user).pw_uid
    except Exception:
        return None


def user_session_env(user):
    """(env 前缀, 是否本机桌面已登录) —— 给 gsettings / grdctl 用。

    为什么需要：RDP 共享的是"本机那个已登录的桌面"，锁屏或息屏会让会话起不来
    （2026-10-08 实测：黑屏后自己断开，日志 `Session creation inhibited`）。
    所以要把设置写进那个桌面用户的 dconf —— 必须带上它自己的 D-Bus 地址。
    """
    uid = _uid_of(user)
    if uid is None:
        return "", False
    env = ("env XDG_RUNTIME_DIR=/run/user/%d DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/%d/bus"
           % (uid, uid))
    # 有一个"图形会话 + 已登录"才算有桌面
    rc, out, _ = run("loginctl show-user %s -p Sessions --value 2>/dev/null" % user)
    logged_in = False
    if rc == 0:
        for sid in out.split():
            rc2, out2, _ = run(
                "loginctl show-session %s -p Type -p State --value 2>/dev/null" % sid)
            vals = [v.strip() for v in out2.splitlines() if v.strip()]
            if "x11" in vals or "wayland" in vals:
                if "active" in vals:
                    logged_in = True
    return env, logged_in


def _rdp_gsettings(user, env):
    """把"永不息屏、永不锁屏"写进那个桌面用户的设置。

    用户要的就是这个：**不让它息屏**，于是随时能 RDP 连进来（2026-10-12 明确要求）。
    三条设置对应的就是 2026-10-08 实测出来的修法。
    """
    done = []
    for schema, key, val in (("org.gnome.desktop.session", "idle-delay", "0"),
                             ("org.gnome.desktop.screensaver", "lock-enabled", "false"),
                             ("org.gnome.desktop.screensaver", "idle-activation-enabled", "false")):
        rc, _out, _err = run("runuser -u %s -- %s gsettings set %s %s %s"
                             % (user, env, schema, key, val), timeout=30)
        if rc == 0:
            done.append("%s %s" % (key, val))
    # 顺便把已经锁上的会话解开（锁着的话 RDP 一样起不来）
    run("loginctl unlock-sessions", timeout=30)
    return done


def rdp_enable(password=None):
    """打开 Ubuntu 自带远程桌面（RDP），并关掉息屏/锁屏。

    为什么关息屏：这台机器用的是"共享本机桌面"模式，**本机一锁屏/息屏，远程会话就起不来**
    （2026-10-08 实测：mstsc 能连、窗口黑的、马上断开，日志 `Session creation inhibited`）。
    所以"不让它息屏"就是让 RDP 随时可用的前提 —— 用户 2026-10-12 明确要求把这条写进脚本。

    不需要装任何第三方软件：Ubuntu 自带 gnome-remote-desktop（grdctl）。
    """
    result = {"ok": False, "message": "", "steps": [], "port": 3389,
              "port_listening": False, "user": "", "password": ""}

    if not shutil_which("grdctl"):
        result["message"] = ("这台机器没有 grdctl（没装 gnome-remote-desktop，通常是没有图形桌面）。"
                             "远程桌面跳过 —— 不影响直播。")
        return result

    user, _group = run_owner()
    env, logged_in = user_session_env(user)
    result["user"] = user
    if not env:
        result["message"] = "取不到用户 %s 的运行时目录，无法配置远程桌面。" % user
        return result

    # 1) TLS 证书：命令行开的 grdctl **不会**自己生成，缺证书它会拒绝监听端口
    #    （日志："RDP TLS certificate and key not yet configured properly"）
    #
    # ⚠️ 两个 2026-10-12 实测出来的细节，都不能省：
    #    a) 私钥必须是**传统 RSA 格式**（`-----BEGIN RSA PRIVATE KEY-----`）。
    #       openssl 3 默认给的是 PKCS#8（`BEGIN PRIVATE KEY`），FreeRDP 直接判
    #       "certificate is invalid"（BIO_new failed），于是端口死活不监听。
    #    b) 生成完还必须 `grdctl rdp set-tls-cert / set-tls-key` 把路径告诉它，
    #       光把文件放对目录是不够的（dconf 里 tls-cert/tls-key 默认是空串）。
    home = os.path.expanduser("~%s" % user) if user != "root" else "/root"
    certdir = os.path.join(home, ".local", "share", "gnome-remote-desktop")
    cert = os.path.join(certdir, "rdp-tls.crt")
    key = os.path.join(certdir, "rdp-tls.key")

    need_cert = True
    if os.path.isfile(cert) and os.path.isfile(key):
        with open(key, "r", errors="replace") as fh:
            head = fh.read(64)
        need_cert = "BEGIN RSA PRIVATE KEY" not in head      # 不是传统格式就重做

    if need_cert:
        run("install -d -o %s -g %s -m 700 %s" % (user, user, certdir), timeout=30)
        run("rm -f %s %s" % (cert, key), timeout=30)
        rc, _out, err = run("openssl genrsa -traditional -out %s 2048" % key, timeout=120)
        if rc != 0:
            result["message"] = "生成私钥失败：%s" % (err.strip() or "openssl 报错")
            return result
        rc, _out, err = run("openssl req -x509 -new -key %s -days 3650 -out %s -subj /CN=%s"
                            % (key, cert, user), timeout=120)
        if rc != 0:
            result["message"] = "生成证书失败：%s" % (err.strip() or "openssl 报错")
            return result
        run("chown %s:%s %s %s" % (user, user, cert, key), timeout=30)
        run("chmod 600 %s" % key, timeout=30)
        run("chmod 644 %s" % cert, timeout=30)
        result["steps"].append("生成了自签名证书（传统 RSA 格式）")
    else:
        result["steps"].append("证书已存在且格式正确")

    # 把证书/私钥路径告诉 GRD（这一步不做，它就不监听端口）
    for sub, path in (("set-tls-cert", cert), ("set-tls-key", key)):
        rc, _out, err = run("runuser -u %s -- %s grdctl rdp %s %s"
                            % (user, env, sub, path), timeout=60)
        if rc != 0:
            result["message"] = "%s 失败：%s" % (sub, err.strip() or "grdctl 报错")
            return result

    # 2) 关息屏 / 关锁屏（这是用户要的重点）
    done = _rdp_gsettings(user, env)
    if done:
        result["steps"].append("已设置：" + "、".join(done))
    else:
        result["steps"].append("息屏/锁屏设置没写进去（桌面没登录或不是 GNOME）")

    # 3) 设凭据 + 打开 RDP
    pwd = password or _random_password()
    rc, _out, err = run("runuser -u %s -- %s grdctl rdp set-credentials '%s' '%s'"
                        % (user, env, user, pwd.replace("'", "")), timeout=60)
    if rc != 0:
        result["message"] = "设置远程桌面账号失败：%s" % (err.strip() or "grdctl 报错")
        return result
    result["password"] = pwd
    result["steps"].append("账号 %s 的密码已设置" % user)

    rc, _out, err = run("runuser -u %s -- %s grdctl rdp enable" % (user, env), timeout=60)
    if rc != 0:
        result["message"] = "打开远程桌面失败：%s" % (err.strip() or "grdctl 报错")
        return result
    result["steps"].append("RDP 已打开")

    # 改完证书/凭据要让服务重新起一次才会监听（实测：只 enable 不重启，端口不会起来）
    run("runuser -u %s -- %s systemctl --user restart gnome-remote-desktop.service"
        % (user, env), timeout=90)

    # 4) 确认端口真在听（"打开了"不等于"在听" —— 缺证书/格式不对那次就是打开了但没在听）
    for _ in range(10):
        time.sleep(1)
        rc, out, _err = run("ss -lntH 2>/dev/null | grep -c ':3389'", timeout=20)
        if rc == 0 and out.strip() not in ("", "0"):
            result["port_listening"] = True
            break
    result["ok"] = True
    if result["port_listening"]:
        result["message"] = ("远程桌面已打开（3389 在听）、息屏与锁屏已关闭。"
                             "Windows 上用 mstsc 连 %s:3389，账号 %s，密码 %s"
                             % (run("hostname -I 2>/dev/null | awk '{print $1}'")[1].strip()
                                or "本机IP", user, pwd))
    else:
        result["message"] = ("远程桌面已打开，但 3389 还没在听 —— 看日志："
                             "journalctl --user -u gnome-remote-desktop -n 30")
    return result


def _random_password():
    """给 RDP 生成一个不难念的密码（有大小写和数字，避开易混字符）。"""
    import secrets
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(12))


def shutil_which(name):
    for p in os.environ.get("PATH", "/usr/sbin:/usr/bin:/sbin:/bin").split(os.pathsep):
        cand = os.path.join(p, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def main():
    if ACTION not in VALID:
        print(json.dumps({"ok": False, "message": "invalid action: %s" % ACTION}, ensure_ascii=False))
        return 2

    if ACTION == "restart":
        output = restart_all()
        status = collect()
        print(json.dumps({
            "ok": True,
            "message": "已重启全部服务",
            "output": output[-1500:],
            "status": status,
        }, ensure_ascii=False))
        return 0

    if ACTION == "poster-save":
        result = save_poster()
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1

    if ACTION == "poster-clear":
        result = clear_poster()
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1

    if ACTION in ("native-on", "native-off"):
        result = set_native_player(ACTION == "native-on")
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1

    if ACTION == "logs":
        src = sys.argv[2] if len(sys.argv) > 2 else "actions"
        cnt = sys.argv[3] if len(sys.argv) > 3 else "200"
        print(json.dumps(get_logs(src, cnt), ensure_ascii=False))
        return 0

    if ACTION == "records-list":
        print(json.dumps(records_list(), ensure_ascii=False))
        return 0

    if ACTION == "records-delete":
        result = records_delete(sys.argv[2] if len(sys.argv) > 2 else "")
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1

    if ACTION == "records-toggle":
        arg = (sys.argv[2] if len(sys.argv) > 2 else "on").strip().lower()
        result = records_toggle(arg in ("on", "1", "true", "yes"))
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1

    if ACTION == "records-auto":
        arg = (sys.argv[2] if len(sys.argv) > 2 else "on").strip().lower()
        result = records_auto(arg in ("on", "1", "true", "yes"))
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1

    if ACTION == "console-install":
        result = console_install()
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1

    if ACTION == "rdp-enable":
        # 可选参数：service-control.py rdp-enable [密码]
        result = rdp_enable(sys.argv[2] if len(sys.argv) > 2 else None)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1

    print(json.dumps(collect(), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
