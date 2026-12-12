#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
直播系统自检 —— 可执行脚本 + 可复用模块

命令行用法:
    python3 /opt/live/check.py          打印带颜色的报告（给人看）
    python3 /opt/live/check.py --json   输出 JSON（给程序用）

模块用法:
    from check import run_checks
    result = run_checks()   # 返回 dict
"""

import json
import socket
import subprocess
import sys
import time
import urllib.request
import urllib.error
import base64
from datetime import datetime

# ============ 配置 ============
def _detect_server_ip():
    """自己查本机对外的 IP，不再写死。

    做法：向一个外网地址"假连接"一次 —— UDP 不发任何数据包，
    只是让系统告诉我们"从哪个网卡出去"，从而拿到本机地址。
    查不到就退回部署时写入的值（__SERVER_IP__ 作为兜底）。
    """
    try:
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.settimeout(2)
        try:
            sk.connect(("1.1.1.1", 80))
            return sk.getsockname()[0]
        finally:
            sk.close()
    except Exception:
        return ""


SERVER_IP = _detect_server_ip() or "__SERVER_IP__"
SRS_API = "http://127.0.0.1:__API_PORT__"
WATCH_PORT = __WATCH_PORT__
SECRET_FILE = "/opt/live/secret.txt"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """禁止 urllib 自动跟随 302，用来判断"访问被拦截"与"页面能打开"。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# ---------------------------------------------------------------- 工具函数
def _sh(cmd, timeout=15):
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, timeout=timeout)
        return (
            p.returncode,
            p.stdout.decode("utf-8", "replace").strip(),
            p.stderr.decode("utf-8", "replace").strip(),
        )
    except Exception as e:
        return 1, "", str(e)


def _port_open(port, host="127.0.0.1"):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(3)
    try:
        return s.connect_ex((host, port)) == 0
    finally:
        s.close()


def _http_status(url, auth=None, timeout=6, follow=True):
    req = urllib.request.Request(url)
    if auth:
        req.add_header("Authorization", "Basic " + base64.b64encode(auth.encode()).decode())
    if follow:
        opener = urllib.request.build_opener()
    else:
        # 不跟随跳转：这样 302 会以 HTTPError 抛出来，能拿到真实状态码。
        # 判断"受保护页面有没有被拦住"时必须用这个，否则会跟到登录页，
        # 把"被拦截"误判成"能打开"。
        opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, ""
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception as e:
        return 0, str(e)


def _srs_api(path, timeout=6):
    # 不需要凭据：SRS API 只监听回环地址，且已取消 API 密码
    # （唯一到达它的路径是 nginx 的 /api/ 代理，那一层有网页密码）。
    req = urllib.request.Request(SRS_API + path)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except Exception:
        return None


def _is_loopback_only(port):
    """这个内部端口是不是只对本机开放。

    做法：从本机的局域网地址去连一次。
      连得上  -> 说明它监听在 0.0.0.0，等于对整个局域网开放了（危险）；
      连不上  -> 说明只听回环地址（正确）。
    取不到本机地址时返回 True，避免误报。
    """
    if not SERVER_IP:
        return True
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(2)
    try:
        return s.connect_ex((SERVER_IP, port)) != 0
    finally:
        s.close()


# ---------------------------------------------------------------- 核心检查
def run_checks(verbose=False):
    """执行全部检查，返回结构化结果 dict。"""
    items = []

    def add(ok, group, name, detail=""):
        items.append({"ok": bool(ok), "group": group, "name": name, "detail": detail})
        if verbose:
            mark = "[OK]  " if ok else "[失败]"
            print(f"  {mark} {name:<22} {detail}")

    # --- 系统服务 ---
    for unit, label in [("docker", "Docker 服务"), ("srs-auth", "鉴权服务")]:
        _, state, _ = _sh(f"systemctl is-active {unit}")
        _, enabled, _ = _sh(f"systemctl is-enabled {unit}")
        state = state or "未知"
        detail = state + ("（已设开机自启）" if enabled == "enabled" else "（未设开机自启）")
        add(state == "active", "系统服务", label, detail)

    # --- 容器 ---
    _, out, _ = _sh("docker ps --format '{{.Names}}|{{.Status}}'")
    containers = {}
    for line in out.splitlines():
        if "|" in line:
            n, s = line.split("|", 1)
            containers[n] = s
    for cname, label in [("srs", "SRS 容器"), ("srs-nginx", "nginx 容器")]:
        status = containers.get(cname)
        if status and status.startswith("Up"):
            add(True, "容器", label, status.replace("Up ", "").strip())
        else:
            add(False, "容器", label, status or "未运行")

    # --- 端口 ---
    # 标签里带上端口号，排查时一眼能看到是哪个端口没起来
    for port, label in [(__RTMP_PORT__, "__RTMP_PORT__（推流）"),
                        (__API_PORT__, "__API_PORT__（API）"),
                        (WATCH_PORT, "__WATCH_PORT__（网页）"),
                        (__AUTH_PORT__, "__AUTH_PORT__（鉴权）")]:
        ok = _port_open(port)
        add(ok, "端口监听", label, "监听中" if ok else "未监听")

    # --- 安全：内部端口是否只对本机开放 ---
    # 取消 SRS API 密码之后，这一项就是它的补偿控制：
    # 一旦有人把监听地址改成 0.0.0.0，自检必须立刻报出来，而不是报"系统正常"。
    for port, label in [(__API_PORT__, "SRS API"),
                        (__SRS_WEB_PORT__, "SRS 网页"),
                        (__AUTH_PORT__, "鉴权服务")]:
        safe = _is_loopback_only(port)
        add(safe, "安全", f"{label} 仅本机",
            "未对外暴露（正常）" if safe
            else f"警告：{SERVER_IP}:{port} 可被局域网访问，已暴露")

    # --- 配置与容器同步（2026-10-10 新增：防"改了配置容器却读不到"）---
    # srs.conf / nginx.conf 是**单个文件**挂载进容器的。如果写文件用了
    # "写临时文件再改名"，inode 就换了，而容器还挂着旧 inode → **配置改了容器
    # 却读不到，而且不报错**（实测踩过：宿主机是 enabled on，容器里还是 off）。
    # 这里直接比 inode，不一样就说明容器没看到最新配置。
    for host_path, cname, inside, label in [
        ("/opt/live/srs.conf", "srs", "/usr/local/srs/conf/srs.conf", "srs.conf"),
        ("/opt/live/nginx.conf", "srs-nginx", "/etc/nginx/conf.d/default.conf", "nginx.conf"),
    ]:
        _, host_out, _ = _sh("stat -c %%i %s 2>/dev/null" % host_path)
        host_ino = (host_out or "").strip().splitlines()[-1].strip() if host_out else ""
        _, box_out, _ = _sh("docker exec %s stat -c %%i %s 2>/dev/null" % (cname, inside))
        box_ino = (box_out or "").strip().splitlines()[-1].strip() if box_out else ""
        same = bool(host_ino) and host_ino == box_ino
        add(same, "配置", "%s 容器已读到最新" % label,
            "一致" if same else
            "不一致（宿主机 inode=%s，容器=%s）—— 配置改了但容器没看到，重启 %s 即可生效"
            % (host_ino or "?", box_ino or "?", cname))

    # --- 网页 ---
    # 登录方式已改成"登录页 + 会话 Cookie"，basic auth 不再使用，
    # 所以自检不再用用户名密码去访问受保护页面，而是确认两件事：
    #   1) 该免密的页面确实能直接打开、登录页存在；
    #   2) 受保护页面在没有会话时确实被拦住。
    for url, label in [
        (f"http://127.0.0.1:{WATCH_PORT}/", "导航页（免密）"),
        (f"http://127.0.0.1:{WATCH_PORT}/players/", "播放器页（免密）"),
        (f"http://127.0.0.1:{WATCH_PORT}/streamstatus", "直播探测（免密）"),
        (f"http://127.0.0.1:{WATCH_PORT}/login", "登录页"),
    ]:
        code, err = _http_status(url)
        add(code == 200, "网页", label, f"HTTP {code}" + (f" {err}" if err else ""))

    code, _ = _http_status(f"http://127.0.0.1:{WATCH_PORT}/console.html", follow=False)
    add(code in (302, 401), "网页", "控制台需要登录",
        "已拦截（正常）" if code in (302, 401) else f"HTTP {code} —— 可能没拦住")

    # --- 推流鉴权 ---
    code, err = _http_status("http://127.0.0.1:__AUTH_PORT__/health")
    add(code == 200, "推流鉴权", "鉴权服务响应", f"HTTP {code}" if code else f"无响应")

    secret = None
    try:
        with open(SECRET_FILE) as f:
            secret = f.read().strip()
        add(True, "推流鉴权", "读取推流密钥", secret)
    except Exception as e:
        add(False, "推流鉴权", "读取推流密钥", str(e))

    # --- 当前状态（信息性，不参与成败判定） ---
    status_lines = []
    streams = _srs_api("/api/v1/streams/")
    if streams is None:
        add(False, "运行状态", "SRS API 可达", f"无法连接 {__API_PORT__}")
    else:
        slist = streams.get("streams") or []
        add(True, "运行状态", "SRS API 可达", f"当前 {len(slist)} 路流")
        for s in slist:
            v = s.get("video") or {}
            status_lines.append(f"{s.get('name')} {v.get('codec','')} {v.get('width','')}x{v.get('height','')}".strip())
    clients = _srs_api("/api/v1/clients/") or {}
    clist = clients.get("clients") or []
    pub = len([c for c in clist if c.get("publish")])
    play = len([c for c in clist if not c.get("publish")])

    failed = [i for i in items if not i["ok"]]
    ok_all = len(failed) == 0

    # 结论文案保持简短：面板上只显示这一行，啰嗦反而看不清
    summary = "系统正常" if ok_all else f"发现 {len(failed)} 个问题"

    info = {}
    if secret:
        info = {
            "push_url": f"rtmp://{SERVER_IP}/live/",
            "stream_key": f"livestream?secret={secret}",
            "watch_url": f"http://{SERVER_IP}:{WATCH_PORT}/",
            "panel_url": f"http://{SERVER_IP}:{WATCH_PORT}/console.html",
        }

    return {
        "ok": ok_all,
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "items": items,
        "failed": len(failed),
        "summary": summary,
        "streams": status_lines,
        "publishers": pub,
        "viewers": play,
        "info": info,
    }


# ---------------------------------------------------------------- 终端报告
def print_report(result):
    use_color = sys.stdout.isatty()
    G = "\033[32m" if use_color else ""
    R = "\033[31m" if use_color else ""
    B = "\033[1m" if use_color else ""
    N = "\033[0m" if use_color else ""

    print()
    print(f"{B}════════ 直播系统自检 · {result['checked_at']} ════════{N}")
    print()

    last_group = None
    for it in result["items"]:
        if it["group"] != last_group:
            print(f"{B}【{it['group']}】{N}")
            last_group = it["group"]
        mark = f"{G}OK  {N}" if it["ok"] else f"{R}失败{N}"
        print(f"  [{mark}] {it['name']:<22} {it['detail']}")

    if result.get("streams"):
        print()
        print(f"{B}【当前直播】{N}")
        for s in result["streams"]:
            print(f"        · {s}")
    print(f"        推流 {result.get('publishers', 0)} 个，观看 {result.get('viewers', 0)} 个")

    print()
    print(f"{B}════════════════════════════════════════════{N}")
    if result["ok"]:
        print(f"  {G}{B}结论：{result['summary']}{N}")
    else:
        print(f"  {R}{B}结论：{result['summary']}{N}")
        for it in result["items"]:
            if not it["ok"]:
                print(f"        {R}·{N} {it['name']} —— {it['detail']}")
    print(f"{B}════════════════════════════════════════════{N}")
    print()

    info = result.get("info") or {}
    if info:
        # 不用 emoji：终端对齐更整齐，也符合"简约"的界面约定
        print(f"{B}推流地址{N}   {info.get('push_url','')}")
        print(f"{B}串流密钥{N}   {info.get('stream_key','')}")
        print(f"{B}观看地址{N}   {info.get('watch_url','')}")
        print(f"{B}控制台{N}     {info.get('panel_url','')}")
        print()


if __name__ == "__main__":
    res = run_checks()
    if "--json" in sys.argv:
        print(json.dumps(res, ensure_ascii=False))
    else:
        print_report(res)
    sys.exit(0 if res["ok"] else 1)
