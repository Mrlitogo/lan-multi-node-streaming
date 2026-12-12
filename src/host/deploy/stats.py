# -*- coding: utf-8 -*-
"""校园内网直播统计模块。

职责：按固定间隔采样 SRS 的本机 HTTP API，把"连续有推流"的一段时间
统计成一场直播；场次结束时追加写入一行 JSON，便于长期留存与查询。

数据来源（SRS 自带 HTTP API，只监听 127.0.0.1，无需任何认证）：
  - GET http://127.0.0.1:__API_PORT__/api/v1/streams/
      存在某个 stream 的 publish.active 为真，即认为"正在推流"。
  - GET http://127.0.0.1:__API_PORT__/api/v1/clients/?count=99999
      观看人数 = "type 里带 play 的客户端"（SRS 报的是 flv-play）。
      ⚠️ 不能按"publish 为假"来数：那会把从机回源那条 rtmp-play 也算成观众
      （2026-10-13 实测修正，见 _is_viewer_client）。

对外主要接口：
  - sample_once(fetch=None, now=None)  采样一次；fetch / now 可注入，便于离线自测
  - start_recorder(interval=30)        启动后台守护线程，同进程内重复调用只起一个
  - get_stats(limit=50)                读取当前场次、历史场次与汇总信息
  - ensure_stats_dir()                 确保统计目录存在

落盘文件：
  - /opt/live/stats/sessions.jsonl     已结束的场次，一行一场，追加写入
  - /opt/live/stats/current.json       正在进行的那一场的中间状态，用于重启后接着算

安全约定：
  - 本模块只读 SRS 的查询接口，绝不改动任何直播状态；
  - 所有异常都在内部吞掉，统计模块不能把鉴权服务 / 控制服务搞挂；
  - 单次 HTTP 请求超时 5 秒，不做任何重试风暴。
"""

import json
import os
import threading
import time
import urllib.request
from datetime import datetime

# ---------------------------------------------------------------- 顶层常量

# SRS 本机 HTTP API 地址（只监听 127.0.0.1）
SRS_API_BASE = "http://127.0.0.1:__API_PORT__/api/v1"
STREAMS_URL = SRS_API_BASE + "/streams/"
CLIENTS_URL = SRS_API_BASE + "/clients/?count=99999"

# 单次请求超时（秒）；不重试
HTTP_TIMEOUT = 5

# 统计文件位置（Linux 路径；这里用字符串拼接，避免 Windows 上 os.path.join 混入反斜杠）
STATS_DIR = "/opt/live/stats"
SESSIONS_FILE = STATS_DIR.rstrip("/") + "/sessions.jsonl"
CURRENT_FILE = STATS_DIR.rstrip("/") + "/current.json"

# ---- 从机（边缘节点）上报的观众统计（2026-10-13 新增）----
# 从机每 60 秒把它那边的"这一场有多少人看、都是哪些设备"推过来（见 auth.py 的 /edge/stats）。
# 为什么单独存：主机的场次边界是主机自己采样定的，从机的采样时刻和它不完全一致，
# 硬塞进 sessions.jsonl 会让"一场直播"变成两条。所以这里存原始样本，
# 展示/导出时再和主机的场次**对齐合并**（_merge_edge_sessions）。
EDGES_STATS_FILE = STATS_DIR.rstrip("/") + "/edges.jsonl"
EDGE_STATS_MAX = 2000          # 最多保留多少条从机样本（超出只留最新的）
EDGE_MERGE_TOLERANCE = 10 * 60  # 场次对齐容差：开始时间相差 10 分钟以内算同一场
# 从机样本的"新鲜度"上限：超过这么久没再上报，就认为那台从机已经不推了，
# 不再拿它去和主机场次对齐（见 read_edge_samples 的说明）
EDGE_SAMPLE_MAX_AGE = 10 * 60

# 采样间隔与文件保留上限
SAMPLE_INTERVAL = 30
MAX_SESSIONS = 500
KEEP_SESSIONS = 400

# ---- 观看设备（2026-10-08 新增，"这一场都有哪些设备在看、各看了多久"）----
# 怎么认出一台设备：**按访问地址**（一个教室一块黑板就是一个地址）。
# 怎么知道它还在看：播放器每 3 秒会探一次"有没有在播"，那一下顺带记一笔。
# 所以算出来的是"观看页开着多久"，不是"TCP 连接一刻不断多久"（页面上有说明）。
DEVICE_POLL_SECONDS = 3
DEVICE_MEMORY_MAX = 500     # 内存里最多同时跟这么多台（超出就不记新的，防被刷爆）
DEVICE_REPORT_MAX = 200     # 每场最多留这么多台（按"最近还在看"排序取前面这些）

# 上限的中文说明（会原样出现在 get_stats() 返回值的 limits 字段里）
LIMITS = (
    "已结束场次文件 sessions.jsonl 最多保留 500 场，超过后重写文件只留最新 400 场；"
    "采样间隔固定 30 秒；同一时刻只保留 1 场进行中的直播（写入 current.json）。"
)

# 内存状态与线程安全
_LOCK = threading.RLock()          # 保护内存状态（Flask 是多线程的）
_START_LOCK = threading.Lock()     # 保护 recorder 只能启动一次
_current = None                    # 当前进行中的场次（内部字段以下划线开头）
_restored = False                  # 是否已尝试从 current.json 恢复过
_recorder_started = False          # 后台线程是否已启动
_recorder_thread = None            # 后台线程对象


# ---------------------------------------------------------------- 路径与文件工具

def _resolve_paths():
    """按当前的 STATS_DIR 解析运行时路径。

    返回 (目录, sessions.jsonl 路径, current.json 路径)。
    只要把模块级 STATS_DIR 指到别处（例如自测用的临时目录），
    内部读写就会跟着走，无需修改其它常量。
    """
    base = STATS_DIR
    if os.path.dirname(SESSIONS_FILE) == base:
        sessions_path = SESSIONS_FILE
    else:
        sessions_path = os.path.join(base, "sessions.jsonl")
    if os.path.dirname(CURRENT_FILE) == base:
        current_path = CURRENT_FILE
    else:
        current_path = os.path.join(base, "current.json")
    return base, sessions_path, current_path


def ensure_stats_dir():
    """确保统计目录存在；成功返回 True，失败返回 False（不抛异常）。"""
    base, _sessions_path, _current_path = _resolve_paths()
    try:
        os.makedirs(base, exist_ok=True)
        return True
    except OSError:
        return False


def _read_json(path):
    """读取一个 JSON 文件；任何异常都返回 None。"""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except Exception:
        return None


def _write_json_atomic(path, payload):
    """原子地写 JSON 文件（先写 .tmp 再替换）；失败返回 False。"""
    tmp_path = path + ".tmp"
    try:
        ensure_stats_dir()
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        os.replace(tmp_path, path)
        return True
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        return False


def _fmt_time(ts):
    """把 Unix 时间戳格式化为 YYYY-MM-DD HH:MM:SS（本地时间）。"""
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def _now_seconds(now=None):
    """把 now 参数归一化成 Unix 时间戳；now 可以是数字、可调用对象或 None。"""
    if now is None:
        return time.time()
    if callable(now):
        try:
            return float(now())
        except Exception:
            return time.time()
    try:
        return float(now)
    except (TypeError, ValueError):
        return time.time()


# ---------------------------------------------------------------- 取数

def _fetch_json(url, timeout=HTTP_TIMEOUT):
    """取一个 JSON 接口并解析；失败返回 None（不抛异常、不重试）。"""
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "live-stats/1.0"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return None


def _safe_fetch(fetch, url):
    """调用注入的取数函数；任何异常都转成 None。"""
    try:
        return fetch(url)
    except Exception:
        return None


def _active_stream_name(streams_payload):
    """从 streams 接口的返回里找出正在推流的流名；没有推流返回 None。"""
    if not isinstance(streams_payload, dict):
        return None
    streams = streams_payload.get("streams")
    if not isinstance(streams, list):
        return None
    for stream in streams:
        if not isinstance(stream, dict):
            continue
        publish = stream.get("publish")
        active = False
        if isinstance(publish, dict):
            active = bool(publish.get("active"))
        elif publish is not None:
            active = bool(publish)
        if active:
            name = stream.get("name")
            return str(name) if name else "unknown"
    return None


def _is_viewer_client(client):
    """这个客户端算不算"一个观众"。

    ⚠️ 2026-10-13 实测修正：原来写的是"`publish` 为假的都算观众" —— 那会把
    **从机回源那条连接（`rtmp-play`）也算成一个观众**（从机一接入就凭空多 1 人）。
    而且 `publish` 字段在观看客户端上通常是**不存在**的（不是 False）。
    正确口径与 edge agent 保持一致：
        * type 里带 `play` 的才算观看（SRS 报的是 `flv-play`）；
        * `rtmp-play` 排除 —— 那是从机来拉流，不是人。
    """
    if not isinstance(client, dict):
        return False
    ctype = str(client.get("type") or "")
    return ("play" in ctype) and (ctype != "rtmp-play")


def _viewer_count(clients_payload):
    """从 clients 接口的返回里统计观看人数（口径见 _is_viewer_client）。"""
    if not isinstance(clients_payload, dict):
        return 0
    clients = clients_payload.get("clients")
    if not isinstance(clients, list):
        return 0
    return sum(1 for c in clients if _is_viewer_client(c))


# ---------------------------------------------------------------- 内存状态

def _new_session(stream_name, ts):
    """构造一个新的场次内部状态。"""
    return {
        "start_unix": float(ts),
        "start": _fmt_time(ts),
        "stream": stream_name or "unknown",
        "peak_viewers": 0,
        "avg_viewers": 0.0,
        "samples": 0,
        "_viewers_sum": 0,
        "_last_ts": float(ts),
        # 这一场见过的设备：地址 -> {"first": 首次时间, "last": 最后一次时间, "hits": 探测次数}
        "_devices": {},
    }


def _device_rows(devices):
    """把内存里的设备表转成对外格式（按"最近还在看"排序，最新的在前）。"""
    rows = []
    for ip, entry in (devices or {}).items():
        if not isinstance(entry, dict):
            continue
        try:
            first = float(entry.get("first") or 0.0)
            last = float(entry.get("last") or first)
        except (TypeError, ValueError):
            continue
        rows.append({
            "ip": ip,
            "seconds": max(0, int(round(last - first))),
            "first": _fmt_time(first),
            "last": _fmt_time(last),
            "hits": int(entry.get("hits") or 0),
            "_last": last,
        })
    rows.sort(key=lambda row: row["_last"], reverse=True)
    dropped = 0
    if len(rows) > DEVICE_REPORT_MAX:
        dropped = len(rows) - DEVICE_REPORT_MAX
        rows = rows[:DEVICE_REPORT_MAX]
    for row in rows:
        row.pop("_last", None)
    return rows, dropped


def touch_device(ip, stream=None, now=None):
    """记一笔"这台设备还在看"。

    由 auth.py 的 /streamstatus 每次被探测时调用（播放器每 3 秒一次）。
    返回 True 表示记上了。

    这里有个细节：采样器每 30 秒才跑一次，所以"刚开播的前 30 秒"它还没发现。
    如果这期间已经有人在看了，就**由这次探测顺手把这一场开起来** ——
    否则会把最早那批观众漏掉（他们看的正是开头那一段）。
    探测能走到这里，说明 auth.py 已经确认"这个流真的在播"。
    """
    if not ip:
        return False
    global _current
    ts = _now_seconds(now)
    with _LOCK:
        _restore_current_locked(ts)
        if _current is None:
            _current = _new_session(stream or "unknown", ts)
            _write_current_locked()
        # 有人看的流和场上正在推的流对不上就不算（正常情况下只有一个流）
        if stream and _current.get("stream") and stream != _current.get("stream"):
            return False
        devices = _current.setdefault("_devices", {})
        entry = devices.get(ip)
        if entry is None:
            if len(devices) >= DEVICE_MEMORY_MAX:
                return False
            devices[ip] = {"first": ts, "last": ts, "hits": 1}
        else:
            entry["last"] = ts
            entry["hits"] = int(entry.get("hits") or 0) + 1
    return True


def _public_session(session, now_ts=None):
    """把内部场次状态转成对外字段（去掉下划线开头的内部字段）。"""
    if not session:
        return None
    start_unix = float(session.get("start_unix") or 0.0)
    end_unix = session.get("end_unix")
    samples = int(session.get("samples") or 0)
    if end_unix is None:
        seconds = max(0, int(round((now_ts if now_ts is not None else time.time()) - start_unix)))
        end_text = None
    else:
        seconds = int(session.get("seconds") or 0)
        end_text = session.get("end")
    return {
        "start": session.get("start"),
        "end": end_text,
        "seconds": seconds,
        "stream": session.get("stream"),
        "peak_viewers": int(session.get("peak_viewers") or 0),
        "avg_viewers": round(float(session.get("avg_viewers") or 0.0), 1),
        "samples": samples,
        "device_count": len(session.get("_devices") or {}),
    }


def _write_current_locked():
    """把当前场次（或 null）写入 current.json，供服务重启后接着算。"""
    _base, _sessions_path, current_path = _resolve_paths()
    _write_json_atomic(current_path, _current)


def _restore_current_locked(ts):
    """首次采样时尝试从 current.json 恢复未结束的场次（只做一次）。"""
    global _current, _restored
    if _restored:
        return
    _restored = True
    if _current is not None:
        return
    _base, _sessions_path, current_path = _resolve_paths()
    data = _read_json(current_path)
    if isinstance(data, dict) and "current" in data:
        data = data.get("current")
    if not isinstance(data, dict):
        return
    try:
        start_unix = float(data.get("start_unix") or 0.0)
    except (TypeError, ValueError):
        return
    # 开始时间必须存在、且在合理范围内（不能是未来很久的时间点）
    if start_unix <= 0 or start_unix > float(ts) + 60:
        return
    samples = int(data.get("samples") or 0)
    avg = float(data.get("avg_viewers") or 0.0)
    # 设备表也要接着算：服务重启后不该把"谁在看"整段丢掉
    devices = data.get("_devices")
    if not isinstance(devices, dict):
        devices = {}
    restored_devices = {}
    for ip, entry in devices.items():
        if not isinstance(entry, dict):
            continue
        try:
            first = float(entry.get("first") or 0.0)
            last = float(entry.get("last") or first)
        except (TypeError, ValueError):
            continue
        restored_devices[ip] = {"first": first, "last": last,
                                "hits": int(entry.get("hits") or 0)}
    _current = {
        "start_unix": start_unix,
        "start": data.get("start") or _fmt_time(start_unix),
        "stream": data.get("stream") or "unknown",
        "peak_viewers": int(data.get("peak_viewers") or 0),
        "avg_viewers": round(avg, 1),
        "samples": samples,
        "_viewers_sum": int(round(avg * samples)),
        "_last_ts": float(data.get("_last_ts") or start_unix),
        "_devices": restored_devices,
    }


def _update_session_locked(stream_name, viewers, ts):
    """用一次采样结果更新当前场次。"""
    if _current is None:
        return
    try:
        viewers = max(0, int(viewers or 0))
    except (TypeError, ValueError):
        viewers = 0
    samples = int(_current.get("samples") or 0) + 1
    viewers_sum = int(_current.get("_viewers_sum") or 0) + viewers
    _current["samples"] = samples
    _current["_viewers_sum"] = viewers_sum
    _current["peak_viewers"] = max(int(_current.get("peak_viewers") or 0), viewers)
    _current["avg_viewers"] = round(float(viewers_sum) / samples, 1)
    _current["stream"] = stream_name or _current.get("stream") or "unknown"
    _current["_last_ts"] = float(ts)


def _read_sessions():
    """读取 sessions.jsonl，返回按写入顺序排列的场次列表（坏行直接跳过）。"""
    _base, sessions_path, _current_path = _resolve_paths()
    try:
        with open(sessions_path, "r", encoding="utf-8") as handle:
            content = handle.read()
    except OSError:
        return []
    sessions = []
    for line in content.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except Exception:
            continue
        if isinstance(item, dict):
            sessions.append(item)
    return sessions


def _enforce_limits():
    """把 sessions.jsonl 限制在 MAX_SESSIONS 行以内；超限时只留最新 KEEP_SESSIONS 场。

    返回重写后文件里的场次数（无文件时返回 0）。
    """
    _base, sessions_path, _current_path = _resolve_paths()
    try:
        with open(sessions_path, "r", encoding="utf-8") as handle:
            lines = [line for line in handle.read().splitlines() if line.strip()]
    except OSError:
        return 0
    if len(lines) <= MAX_SESSIONS:
        return len(lines)
    kept = lines[-KEEP_SESSIONS:]
    tmp_path = sessions_path + ".tmp"
    try:
        ensure_stats_dir()
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as handle:
            for line in kept:
                handle.write(line + "\n")
        os.replace(tmp_path, sessions_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        return len(lines)
    return len(kept)


def _append_session(record):
    """追加一场已结束的场次，并执行上限清理。"""
    _base, sessions_path, _current_path = _resolve_paths()
    try:
        ensure_stats_dir()
        with open(sessions_path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        return False
    _enforce_limits()
    return True


def _close_session_locked(ts):
    """结束当前场次：计算汇总字段、落盘、清空当前状态。返回场次字典或 None。"""
    global _current
    session = _current
    _current = None
    if not session:
        _write_current_locked()
        return None
    start_unix = float(session.get("start_unix") or ts)
    end_unix = max(float(ts), start_unix)
    samples = int(session.get("samples") or 0)
    viewers_sum = int(session.get("_viewers_sum") or 0)
    avg = round(float(viewers_sum) / samples, 1) if samples > 0 else 0.0
    record = {
        "start": session.get("start") or _fmt_time(start_unix),
        "end": _fmt_time(end_unix),
        "seconds": int(round(end_unix - start_unix)),
        "stream": session.get("stream") or "unknown",
        "peak_viewers": int(session.get("peak_viewers") or 0),
        "avg_viewers": avg,
        "samples": samples,
    }
    # 这一场的设备清单（谁在看、各看了多久）一并落盘，供以后按场导出
    rows, dropped = _device_rows(session.get("_devices"))
    record["devices"] = rows
    if dropped:
        record["devices_dropped"] = dropped
    _write_current_locked()
    _append_session(record)
    return record


# ---------------------------------------------------------------- 对外接口

def sample_once(fetch=None, now=None):
    """采样一次：读取推流状态与观看人数，维护"场次"状态机。

    参数：
      fetch  取数函数，签名 fetch(url) -> dict 或 None；默认内部 _fetch_json。
             便于离线自测时注入假数据。
      now    当前时间，可以是 Unix 时间戳或返回时间戳的可调用对象；
             默认 time.time()。

    返回：
      {"ok": 是否成功取到数据, "active": 推流名或 None, "viewers": 观看人数,
       "opened": 是否新开一场, "closed": 刚结束的场次字典或 None}

    任何接口拿不到数据时安全返回（ok 为 False），不抛异常、不改动已有状态。
    """
    global _current
    fetch_fn = fetch if fetch is not None else _fetch_json
    ts = _now_seconds(now)

    streams_payload = _safe_fetch(fetch_fn, STREAMS_URL)
    clients_payload = _safe_fetch(fetch_fn, CLIENTS_URL)
    if not isinstance(streams_payload, dict) or not isinstance(clients_payload, dict):
        # SRS 不可达或返回异常：直接返回，保持已有场次状态不变
        return {"ok": False, "active": None, "viewers": 0, "opened": False, "closed": None}

    active_stream = _active_stream_name(streams_payload)
    viewers = _viewer_count(clients_payload)

    with _LOCK:
        _restore_current_locked(ts)
        closed = None
        opened = False
        if active_stream is None:
            # 没有推流但当前有场次：结束这一场
            if _current is not None:
                closed = _close_session_locked(ts)
        else:
            # 有推流但没有当前场次：开一场
            if _current is None:
                _current = _new_session(active_stream, ts)
                opened = True
            _update_session_locked(active_stream, viewers, ts)
            _write_current_locked()

    return {
        "ok": True,
        "active": active_stream,
        "viewers": int(viewers),
        "opened": bool(opened),
        "closed": closed,
    }


def _recorder_loop(interval):
    """后台采样循环：任何异常都吞掉并继续，绝不让统计影响其它服务。"""
    while True:
        try:
            ensure_stats_dir()
            sample_once()
        except Exception:
            pass
        try:
            time.sleep(interval)
        except Exception:
            pass


def start_recorder(interval=SAMPLE_INTERVAL):
    """启动后台守护线程循环采样。

    同一个进程里重复调用只会起一个线程（用模块级标志 + 锁保护）。
    返回 True 表示本次真的启动了线程，False 表示之前已经启动过。
    """
    global _recorder_started, _recorder_thread
    with _START_LOCK:
        if _recorder_started:
            return False
        _recorder_started = True
    try:
        value = float(interval)
        if value <= 0:
            value = float(SAMPLE_INTERVAL)
    except (TypeError, ValueError):
        value = float(SAMPLE_INTERVAL)
    thread = threading.Thread(
        target=_recorder_loop,
        args=(value,),
        name="live-stats-recorder",
        daemon=True,
    )
    _recorder_thread = thread
    thread.start()
    return True


def record_edge_sample(line, ip, payload):
    """记一条从机上报的观众统计（auth.py 的 /edge/stats 调它）。

    同一条"场次"反复上报时**只更新不追加**（按 从机IP + 流名 + 场次开始时间 去重），
    否则从机每 60 秒一条，文件很快就爆了。
    """
    # 2026-10-25：line 允许为空（线路号是可选的，认机器靠 ip）。只要求 ip。
    if not ip or not isinstance(payload, dict):
        return False
    if not line:
        line = payload.get("name") or ip
    ensure_stats_dir()
    rec = {
        "line": str(line),
        "ip": str(ip),
        "name": payload.get("name") or "",
        "stream": payload.get("stream") or "",
        "start": payload.get("start") or "",
        "start_unix": payload.get("start_unix") or 0,
        "peak_viewers": int(payload.get("peak_viewers") or 0),
        "avg_viewers": payload.get("avg_viewers") or 0,
        "samples": int(payload.get("samples") or 0),
        "devices": payload.get("devices") or [],
        "reported_at": payload.get("reported_at") or "",
    }
    key = (rec["ip"], rec["stream"], str(rec["start"]))
    lines = []
    if os.path.isfile(EDGES_STATS_FILE):
        try:
            with open(EDGES_STATS_FILE, "r", encoding="utf-8") as fh:
                lines = [ln for ln in fh.read().splitlines() if ln.strip()]
        except Exception:
            lines = []
    kept = []
    for ln in lines:
        try:
            old = json.loads(ln)
        except Exception:
            continue
        if (str(old.get("ip")), str(old.get("stream")), str(old.get("start"))) == key:
            continue
        kept.append(ln)
    kept.append(json.dumps(rec, ensure_ascii=False))
    if len(kept) > EDGE_STATS_MAX:
        kept = kept[-EDGE_STATS_MAX:]
    try:
        tmp = EDGES_STATS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(kept) + "\n")
        os.replace(tmp, EDGES_STATS_FILE)
        return True
    except Exception:
        return False


def read_edge_samples(max_age=None):
    """读全部从机样本（按场次开始时间排序）。

    max_age：只保留"最近这么多秒内还上报过"的样本（None = 全都要）。
    为什么要这个（2026-10-15 实测）：从机的 agent 曾经**不会给场次收尾** ——
    没人看了它也不复位，于是每 60 秒都在覆盖同一条记录，start 永远停在几天前那次。
    这样的样本拿到主机来对齐（容差 10 分钟）永远对不上，从机的观众就永远不显示。
    所以这里按 reported_at 过滤掉**早已停止上报**的样本：只认真实还在推的那一份。
    """
    out = []
    if not os.path.isfile(EDGES_STATS_FILE):
        return out
    try:
        with open(EDGES_STATS_FILE, "r", encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    out.append(json.loads(ln))
                except Exception:
                    continue
    except Exception:
        return []
    if max_age:
        try:
            cutoff = time.time() - float(max_age)
        except (TypeError, ValueError):
            cutoff = None
        if cutoff is not None:
            fresh = []
            for rec in out:
                ts = _report_unix(rec)
                # 解析不出上报时间的，保守留着（老数据可能没这个字段）
                if ts and ts < cutoff:
                    continue
                fresh.append(rec)
            out = fresh
    out.sort(key=lambda r: (str(r.get("start") or ""), str(r.get("line") or "")))
    return out


def _report_unix(rec):
    """取一条从机样本的"上报时间"（unix 秒）；解析不出来返回 0。"""
    if not isinstance(rec, dict):
        return 0.0
    text = str(rec.get("reported_at") or "").strip()
    if not text:
        return 0.0
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return time.mktime(time.strptime(text[:19], fmt))
        except Exception:
            continue
    return 0.0


def _session_start_unix(session):
    """取一个场次的开始时间（unix 秒）。

    ⚠️ 实测（2026-10-13）：主机的 sessions.jsonl 里**只有格式化的 start 字符串**，
    没有 start_unix 字段 —— 一开始按"两边都有 start_unix"去匹配，结果一场都并不上。
    所以这里统一**解析字符串**（和从机上报的格式一致：YYYY-mm-dd HH:MM:SS，
    两边都是各自机器上的本地时间，同一套 code 解析出来可直接比）。
    """
    if not isinstance(session, dict):
        return 0.0
    raw = session.get("start_unix")
    try:
        if raw:
            return float(raw)
    except (TypeError, ValueError):
        pass
    text = str(session.get("start") or "").strip()
    if not text:
        return 0.0
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return time.mktime(time.strptime(text[:19], fmt))
        except Exception:
            continue
    return 0.0


def _edge_ips():
    """所有登记过的从机 IP（从机自己的探测/回源不算观众）。读不到就返回空集合。"""
    try:
        path = os.path.join(os.path.dirname(STATS_DIR.rstrip("/")), "edges.json")
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return set(str(e.get("ip") or "") for e in (data.get("edges") or []))
    except Exception:
        return set()


def _session_span(session):
    """取一个场次的 (开始unix, 结束unix)。结束时间拿不到就用 start+seconds，再不行用"现在"。

    2026-10-25：从机那边一场的"开始"是**它的第一个观众进来**的时间，可能比主机开场晚
    十几分钟甚至更久（实测：主机 18:53 开场，图书馆从机 19:45 才有第一个观众）。
    所以不能再按"开始时间相差 10 分钟"对齐，改成按**时间段是否重叠**对齐。
    """
    st = _session_start_unix(session)
    if not st:
        return 0.0, 0.0
    en = 0.0
    raw = session.get("end")
    if raw:
        try:
            en = time.mktime(time.strptime(str(raw)[:19], "%Y-%m-%d %H:%M:%S"))
        except Exception:
            en = 0.0
    if not en:
        sec = session.get("seconds")
        try:
            if sec:
                en = st + float(sec)
        except Exception:
            en = 0.0
    if not en:
        # 从机样本如果没给 seconds（比如只采样了 1 次的短场次），**不能**当成"到现在为止" ——
        # 否则过去的一条样本会跟之后每一个新场次都算"重叠"，把它的峰值挂到所有短场次上。
        # 这里给从机一个保守的默认时长（60 秒）。
        en = (st + 60) if session.get("ip") else time.time()
    return st, en


def _merge_edges_into(session, samples):
    """把从机样本里属于这一场的部分挂到 session 上。

    返回 {"edges": [...], "edge_peak_sum": N, "device_count": N, "devices": [...]}
    （没有任何匹配时返回 None）。

    为什么抽成一个函数：**进行中的那一场也要能合并**。
    2026-10-15 用户报"从机观看的用户没有显示在列表里" —— 原来只有
    _merge_edge_sessions（只处理**已结束**的 sessions.jsonl），而控制台「观看统计」
    页签在直播进行中看的是 current；从机的数据要等这场结束才出现，等于直播期间看不到。
    现在进行中 / 已结束走同一套合并规则（同一路流 + 开始时间相差 10 分钟以内）。
    """
    if not isinstance(session, dict) or not samples:
        return None
    s_start, s_end = _session_span(session)
    s_stream = session.get("stream")
    edges = []
    for rec in samples:
        if s_start:
            r_start, r_end = _session_span(rec)
            # 2026-10-25 修：按"时间段是否重叠"对齐，而不是"开始时间相差不超过 10 分钟"。
            # 原因：从机的场次是从它第一个观众进来看起，可能比主机开场晚很多
            # （实测 18:53 开场、19:45 才有第一个观众），按开始时间对齐会把整场漏掉。
            # 这里保留 60 秒的余量，容忍两台机器的时钟误差。
            if not r_start:
                continue
            if r_end + 60 < s_start or r_start - 60 > s_end:
                continue
        if s_stream and rec.get("stream") and rec["stream"] != s_stream:
            continue
        edges.append({
            "line": rec.get("line"),
            "name": rec.get("name") or "",
            "ip": rec.get("ip") or "",
            "peak_viewers": int(rec.get("peak_viewers") or 0),
            "avg_viewers": rec.get("avg_viewers") or 0,
            "devices": rec.get("devices") or [],
        })
    if not edges:
        return None

    # 同一台从机可能有多条样本（改了名字、或一段时间断过又连上），
    # 按 IP 合并成一行：峰值取最大、名字取最后那条、设备去重。
    # （2026-10-25：不合并的话列表里会出现"高楼层节点 ×3"这种重复行，峰值还会被加总成 9）
    by_ip = {}
    for e in edges:
        ip = e.get("ip") or ""
        cur = by_ip.get(ip)
        if cur is None:
            by_ip[ip] = dict(e, devices=list(e.get("devices") or []))
            continue
        cur["peak_viewers"] = max(int(cur.get("peak_viewers") or 0),
                                  int(e.get("peak_viewers") or 0))
        cur["avg_viewers"] = max(float(cur.get("avg_viewers") or 0),
                                 float(e.get("avg_viewers") or 0))
        if e.get("name"):
            cur["name"] = e["name"]
        if e.get("line"):
            cur["line"] = e["line"]
        seen = set(str((d or {}).get("ip") or "") for d in cur["devices"])
        for d in (e.get("devices") or []):
            if str((d or {}).get("ip") or "") not in seen:
                cur["devices"].append(d)
    edges = list(by_ip.values())

    # 设备按 IP 去重（主机自己的 + 各从机的），每台标注它来自哪条线路
    # （从机的设备标成 "线路 N"，主机的设备没有 line 字段 = 本机）
    #
    # 2026-10-26 修：主机的设备表里会把"从机自己的 IP"也算进来（从机 nginx 会把观众的
    # /streamstatus 探测转发到主机）。从机不是观众，这里剔掉，否则设备台数虚高/对不上。
    edge_ips = set(str(s.get("ip") or "") for s in samples if isinstance(s, dict))
    edge_ips |= _edge_ips()
    ips = set()
    devices = []
    for d in (session.get("devices") or []):
        if isinstance(d, dict) and d.get("ip"):
            if d["ip"] in ips or d["ip"] in edge_ips:
                continue
            ips.add(d["ip"])
            devices.append(d)
    for e in edges:
        for d in (e.get("devices") or []):
            if not isinstance(d, dict) or not d.get("ip"):
                continue
            if d["ip"] in ips:
                continue
            ips.add(d["ip"])
            item = dict(d)
            item["line"] = e.get("line")
            item["line_name"] = e.get("name") or ""
            # 从机上报的是 first/last/hits（和主机内部格式一样），这里补一个
            # seconds（= last - first）好让设备明细表直接显示"看了多久"
            if "seconds" not in item:
                try:
                    f = time.mktime(time.strptime(str(item.get("first"))[:19], "%Y-%m-%d %H:%M:%S"))
                    l = time.mktime(time.strptime(str(item.get("last"))[:19], "%Y-%m-%d %H:%M:%S"))
                    item["seconds"] = max(0, int(round(l - f)))
                except Exception:
                    item["seconds"] = 0
            devices.append(item)
    return {
        "edges": edges,
        "edge_peak_sum": sum(int(e.get("peak_viewers") or 0) for e in edges),
        "device_count": len(devices),
        "devices": devices,
    }


def _merge_edge_sessions(sessions):
    """把从机样本对齐到主机的场次上（用户要求：从机的观众要算进主机、导出也要体现）。

    怎么对齐：**同一路流 + 场次开始时间相差 10 分钟以内**算同一场。
    （主机的场次开始时间由主机采样决定，从机的是从机自己首见观众的时间，
      两者差个几十秒到几分钟很正常。用"开始时间 + 流名"是这里最稳的钥匙。）

    合并结果写在场次的 `edges` 字段里：
        [{"line","name","ip","peak_viewers","avg_viewers","devices":[...]}, ...]
    并给出 `edge_peak_sum`（各从机峰值之和），主机自己的 peak_viewers 不变。
    返回 (session_start -> [edge...]) 的字典，供导出用。
    """
    # 2026-10-25 修：历史场次合并**不能**按"上报新鲜度"过滤。
    # 原来这里传了 max_age=EDGE_SAMPLE_MAX_AGE（10 分钟），导致直播结束十几分钟后
    # 再看「观看统计」/导出，从机的数据已经被当成"过期"全部丢掉（用户报"导出的内容里
    # 没有从机的观看数据"就是这个原因）。进行中的那一场才需要新鲜度过滤。
    samples = read_edge_samples()
    by_start = {}
    if not samples:
        for s in sessions:
            s.pop("edges", None)
            s.pop("edge_peak_sum", None)
        return by_start

    # 每条从机样本找一个最合适的主机场次
    for s in sessions:
        s.pop("edges", None)
        s.pop("edge_peak_sum", None)

    for s in sessions:
        merged = _merge_edges_into(s, samples)
        if not merged:
            continue
        s["edges"] = merged["edges"]
        s["edge_peak_sum"] = merged["edge_peak_sum"]
        # 2026-10-25：历史场次也要给一个"合计最高"（主机 + 各从机），
        # 否则列表/导出里只显示主机自己那 1 个人，和现场看到的几十人对不上。
        try:
            s["peak_viewers_all"] = int(s.get("peak_viewers") or 0) + int(merged.get("edge_peak_sum") or 0)
        except (TypeError, ValueError):
            pass
        # 注意：设备台数要**合并后**的数字。get_stats() 后面会把 sessions 里的
        # devices 明细摘掉（接口太大），那时它是按"剩余 devices 条数"重算台数的 ——
        # 所以这里必须把明细一起换掉，否则台数会被打回主机自己的数量。
        s["devices"] = merged["devices"]
        s["device_count"] = merged["device_count"]
    return {s.get("start"): s.get("edges") for s in sessions if s.get("edges")}


def _session_end_unix(record):
    """取一个场次的结束时间（unix 秒）；拿不到就用 start+seconds。"""
    raw = record.get("end") if isinstance(record, dict) else None
    if raw:
        try:
            return time.mktime(time.strptime(str(raw)[:19], "%Y-%m-%d %H:%M:%S"))
        except Exception:
            pass
    st = _session_start_unix(record)
    if not st:
        return 0.0
    try:
        return st + float(record.get("seconds") or 0)
    except (TypeError, ValueError):
        return st


# 推流端抖断（OBS/网络断了又重连）会在一场直播里切出好几段"场次"。
# 2026-11-25 实测：一场 18:45–20:52 的大型直播被切成 6 段，
# 每段只能并到部分从机样本 → 峰值显示 51，而实际各线路峰值合计 118。
# 处理：**只在展示/导出时**把"同一路流、间隔 ≤10 分钟"的相邻场次并成一场（不改文件）。
SESSION_MERGE_GAP_SEC = 10 * 60


def _merge_adjacent_sessions(sessions):
    """把碎片场次并成一场（同流 + 间隔不超过 SESSION_MERGE_GAP_SEC）。

    合并规则：起点取第一段、终点取最后一段、时长按墙钟（end-start）、
    采样数相加、峰值取最大、设备按 IP 去重（各取较大时长/累加次数）。
    """
    out = []
    for rec in sessions:
        if not isinstance(rec, dict):
            continue
        if not out:
            out.append(dict(rec))
            continue
        prev = out[-1]
        same_stream = str(rec.get("stream") or "") == str(prev.get("stream") or "")
        p_end = _session_end_unix(prev)
        c_start = _session_start_unix(rec)
        gap = (c_start - p_end) if (p_end and c_start) else None
        if same_stream and gap is not None and 0 <= gap <= SESSION_MERGE_GAP_SEC:
            prev["end"] = rec.get("end") or prev.get("end")
            try:
                prev["seconds"] = max(0, int(round(_session_end_unix(prev) - _session_start_unix(prev))))
            except Exception:
                pass
            try:
                prev["samples"] = int(prev.get("samples") or 0) + int(rec.get("samples") or 0)
            except (TypeError, ValueError):
                pass
            try:
                prev["peak_viewers"] = max(int(prev.get("peak_viewers") or 0),
                                           int(rec.get("peak_viewers") or 0))
            except (TypeError, ValueError):
                pass
            devs = {}
            for d in (prev.get("devices") or []) + (rec.get("devices") or []):
                if not isinstance(d, dict) or not d.get("ip"):
                    continue
                cur = devs.get(d["ip"])
                if cur is None:
                    devs[d["ip"]] = dict(d)
                else:
                    try:
                        cur["seconds"] = max(int(cur.get("seconds") or 0), int(d.get("seconds") or 0))
                    except (TypeError, ValueError):
                        pass
                    try:
                        cur["hits"] = int(cur.get("hits") or 0) + int(d.get("hits") or 0)
                    except (TypeError, ValueError):
                        pass
                    if d.get("last"):
                        cur["last"] = d["last"]
            prev["devices"] = list(devs.values())
            # 合并后要重新算从机那部分
            prev.pop("edges", None)
            prev.pop("edge_peak_sum", None)
            prev.pop("peak_viewers_all", None)
            continue
        out.append(dict(rec))
    return out


def get_stats(limit=50):
    """读取统计结果。

    返回：
      {"ok": True,
       "current": 当前进行中的场次或 None,
       "sessions": 已结束场次，最新在前，最多 limit 条（limit <= 0 表示不限）,
       "totals": {"count": 已结束总场次, "peak": 历史最高同时在线, "last_end": 最近结束时间},
       "limits": LIMITS}
    """
    with _LOCK:
        current = _public_session(_current)
        current_peak = int(_current.get("peak_viewers") or 0) if _current else 0
        # 进行中这一场的设备表也拿出来：从机的观众要**当场**并进来
        # （2026-10-15 用户报"从机观看的用户没有显示在列表里"）
        current_view = None
        if _current is not None:
            rows, _dropped = _device_rows(_current.get("_devices"))
            # 注意键名要用 "devices" —— _merge_edges_into 就是按 devices 去重的
            current_view = {
                "start": _current.get("start"),
                "stream": _current.get("stream"),
                "devices": rows,
            }

    # 合并从机样本（读文件 + 解析，不持锁做，别拖住采样线程）
    if current_view is not None:
        try:
            merged = _merge_edges_into(current_view, read_edge_samples(max_age=EDGE_SAMPLE_MAX_AGE))
        except Exception:
            merged = None
        if merged and current is not None:
            current["edges"] = merged["edges"]
            current["edge_peak_sum"] = merged["edge_peak_sum"]
            current["device_count"] = merged["device_count"]
            # 从机观众也算进"这一场来了多少人"：在线人数对不上的时候，
            # 至少峰值要把从机那份加进去（主机自己的 peak_viewers 保持不变，
            # 这样"主机峰值"和"各线路峰值之和"两个数都还看得出）
            current["peak_viewers_all"] = int(current.get("peak_viewers") or 0) + merged["edge_peak_sum"]

    sessions = _read_sessions()
    # 2026-11-26：先把"推流端抖断"切出来的碎片场次并回一场（只在展示/导出时合并）
    sessions = _merge_adjacent_sessions(sessions)
    total_count = len(sessions)
    last_end = sessions[-1].get("end") if sessions else None

    peak = current_peak   # 先记主机自己的峰值，合并完从机后再更新（见下方）

    try:
        count_limit = int(limit)
    except (TypeError, ValueError):
        count_limit = 50
    # 2026-10-25：先合并从机数据、再剔空场次，最后才截 limit。
    # 顺序很重要：先截 limit 会被一串 30 秒的空场次占满名额，真正的长场次反而被截掉
    # （用户就是因此"在控制台找不到刚才那场"）。
    sessions = list(reversed(sessions))
    try:
        _merge_edge_sessions(sessions)
    except Exception:
        pass
    sessions = [s for s in sessions
                if isinstance(s, dict) and not (
                    (s.get("samples") or 0) == 0
                    and (s.get("peak_viewers") or 0) == 0
                    and (s.get("seconds") or 0) < 120)]

    # 2026-11-26：历史峰值要算上从机（用户报"实时监控里的历史峰值只显示本机缓存人数"）。
    # 口径 = 各场次"主机峰值 + 各从机峰值之和"里的最大值，也就是真实同时在线人数的上限。
    for item in sessions:
        try:
            value = int(item.get("peak_viewers_all") or item.get("peak_viewers") or 0)
        except (TypeError, ValueError):
            value = 0
        if value > peak:
            peak = value
    try:
        cur_all = int(current.get("peak_viewers_all") or current_peak or 0) if current else 0
        if cur_all > peak:
            peak = cur_all
    except (TypeError, ValueError):
        pass

    if count_limit > 0:
        sessions = sessions[:count_limit]

    # 列表里只带"这一场有几台设备"，**不带明细** —— 明细按需再取（见
    # get_session_devices），否则 500 场 × 上百台设备会把接口撑爆。
    for item in sessions:
        if not isinstance(item, dict):
            continue
        devices = item.get("devices")
        item["device_count"] = len(devices) if isinstance(devices, list) else 0
        item.pop("devices", None)

    return {
        "ok": True,
        "current": current,
        "sessions": sessions,
        "totals": {
            "count": total_count,
            "peak": peak,
            "last_end": last_end,
        },
        "limits": LIMITS,
    }


def get_session_devices(start, stream=None):
    """取"某一场都有哪些设备在看、各看了多久"。

    start 用场次的开始时间当钥匙（页面上就是这么拿到的），必须完全一致。
    进行中的那一场也能取（看到的是"到目前为止"）。

    返回：
      {"ok": True, "live": 是否进行中, "session": {...}, "devices": [...],
       "dropped": 超过上限被略过的台数, "note": 说明文字}
    """
    if not start:
        return {"ok": False, "message": "缺少场次开始时间"}

    def _with_edges(session, base_devices, extra):
        """把从机的设备并进这一场的设备清单（进行中 / 已结束都用它）。

        从机设备的格式和主机一样（ip/first/last/hits），只是多一个 line 标注；
        去重按 ip（主机看到的从机设备是"从机那一台机器"，从机自己看到的是真人
        设备，正常情况下不会重）。
        """
        devices = list(base_devices or [])
        try:
            # 2026-10-26：历史场次的设备明细也要能看（原来带 10 分钟新鲜度，
            # 直播结束一会儿再点"设备"就空了），这里取全部样本。
            merged = _merge_edges_into(dict(session, devices=devices),
                                       read_edge_samples())
        except Exception:
            merged = None
        if not merged:
            return devices, extra
        out = dict(extra or {})
        out["edges"] = merged["edges"]
        out["edge_peak_sum"] = merged["edge_peak_sum"]
        out["device_count"] = merged["device_count"]
        return merged["devices"], out

    with _LOCK:
        current = _current
        if current is not None and str(current.get("start")) == str(start):
            rows, dropped = _device_rows(current.get("_devices"))
            public = _public_session(current, time.time())
            all_rows, extra = _with_edges(public, rows, None)
            public.update(extra or {})
            public["device_count"] = len(all_rows)
            return {
                "ok": True,
                "live": True,
                "session": public,
                "devices": all_rows,
                "dropped": dropped,
                "note": "这一场还在进行中，看到的是到目前为止的情况（已含各从机/线路的设备）。",
            }

    for record in reversed(_read_sessions()):
        if not isinstance(record, dict):
            continue
        if str(record.get("start")) != str(start):
            continue
        devices = record.get("devices")
        if not isinstance(devices, list):
            devices = []
        all_rows, _extra = _with_edges(record, devices, None)
        note = ""
        if not all_rows:
            note = ("这一场没有设备记录：可能是记录这个功能上线之前的老数据，"
                    "或者那一场根本没有人打开观看页。")
        return {
            "ok": True,
            "live": False,
            "session": {
                "start": record.get("start"),
                "end": record.get("end"),
                "seconds": record.get("seconds"),
                "stream": record.get("stream"),
                "peak_viewers": record.get("peak_viewers"),
                "avg_viewers": record.get("avg_viewers"),
                "samples": record.get("samples"),
                "device_count": len(all_rows),
            },
            "devices": all_rows,
            "dropped": int(record.get("devices_dropped") or 0),
            "note": note,
        }

    return {"ok": False, "message": "没有找到这一场（可能已经超出保留上限被清理掉了）"}


# ---------------------------------------------------------------- 离线自测

if __name__ == "__main__":
    # 自测：注入假 fetch，不联网、不写真实路径。
    def _pick_selftest_dir():
        """优先用 /tmp/stats_selftest；不可写（例如被沙箱限制）时退回模块同级目录。"""
        candidates = [
            "/tmp/stats_selftest",
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "_stats_selftest"),
        ]
        for candidate in candidates:
            try:
                os.makedirs(candidate, exist_ok=True)
                probe = os.path.join(candidate, ".write_probe")
                with open(probe, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write("ok")
                os.remove(probe)
                return candidate
            except OSError:
                continue
        raise RuntimeError("找不到可写的自测临时目录")

    _selftest_dir = _pick_selftest_dir()
    STATS_DIR = _selftest_dir
    SESSIONS_FILE = _selftest_dir.rstrip("/").rstrip("\\") + "/sessions.jsonl"
    CURRENT_FILE = _selftest_dir.rstrip("/").rstrip("\\") + "/current.json"

    # 重置内存状态，保证自测从干净状态开始
    _current = None
    _restored = True

    # 清掉上一次自测可能残留的文件，保证从空目录开始
    for _stale in ("sessions.jsonl", "current.json", "sessions.jsonl.tmp", "current.json.tmp"):
        _stale_path = os.path.join(_selftest_dir, _stale)
        try:
            if os.path.exists(_stale_path):
                os.remove(_stale_path)
        except OSError:
            pass

    _clock = [1700000000.0]

    def _next_now():
        """每次采样把时间往前推 30 秒。"""
        _clock[0] += 30.0
        return _clock[0]

    def _make_fetch(active, viewers):
        """构造假 fetch：模拟 SRS 的 streams / clients 两个接口。"""
        def _fetch(url):
            if "streams" in url:
                streams = []
                if active:
                    streams.append({
                        "name": "livestream",
                        "publish": {"active": True},
                        "video": {"codec": "H264", "width": 1920, "height": 1080},
                    })
                return {"code": 0, "streams": streams}
            clients = []
            for index in range(viewers):
                # ⚠️ 字段要和**真实 SRS** 一致：观看端是 type="flv-play"（2026-10-13 实测）。
                # 这个夹具以前写的是 publish=False + 没有 type，所以"按 publish 数观众"
                # 那套错误口径在自测里也能过 —— 改成真实字段后才能真正测住。
                clients.append({
                    "id": "viewer-%d" % index,
                    "ip": "192.168.1.%d" % (index + 2),
                    "type": "flv-play",
                    "url": "/live/livestream",
                    "alive": 100,
                })
            if active:
                clients.append({
                    "id": "publisher",
                    "ip": "192.168.1.9",
                    "type": "fmle-publish",
                    "publish": {"active": True},
                    "url": "/live/livestream",
                    "alive": 100,
                })
            return {"code": 0, "clients": clients}
        return _fetch

    def _read_lines():
        try:
            with open(SESSIONS_FILE, "r", encoding="utf-8") as handle:
                return [line for line in handle.read().splitlines() if line.strip()]
        except OSError:
            return []

    # 1) 无推流 -> 有推流(3 人) -> 5 人 -> 1 人 -> 无推流，应当只产生 1 场
    sample_once(fetch=_make_fetch(False, 0), now=_next_now)
    started = sample_once(fetch=_make_fetch(True, 3), now=_next_now)
    result = sample_once(fetch=_make_fetch(True, 5), now=_next_now)
    sample_once(fetch=_make_fetch(True, 1), now=_next_now)

    # 1.5) 观看设备：两个地址，各被探测若干次（模拟播放器每 3 秒探一次）
    assert touch_device("192.168.1.11", now=_next_now) is True
    assert touch_device("192.168.1.12", now=_next_now) is True
    assert touch_device("192.168.1.11", now=_next_now) is True
    assert touch_device("192.168.1.11", now=_next_now) is True
    assert touch_device("192.168.1.12", now=_next_now) is True
    assert touch_device("", now=_next_now) is False, "空地址不应被记下"
    assert touch_device("192.168.1.11", stream="别的流", now=_next_now) is False, \
        "看的流和场上推的流对不上时不应记入本场"

    live_dev = get_session_devices(get_stats()["current"]["start"])
    assert live_dev["ok"] is True and live_dev["live"] is True, "进行中的场次也要能取到设备"
    assert live_dev["session"]["device_count"] == 2, "进行中应已记下 2 台设备"

    ended = sample_once(fetch=_make_fetch(False, 0), now=_next_now)

    assert started["opened"] is True, "有推流时应新开一场"
    assert started["viewers"] == 3, "观看人数应为 3，实际 %r" % (started["viewers"],)

    # 单测：从机回源那条连接（rtmp-play）**不能算成观众**
    # （2026-10-13 实测修正：以前按 "publish 为假" 数，从机一接入就凭空多 1 人）
    edge_pull = {"code": 0, "clients": [
        {"id": "viewer-0", "ip": "192.168.1.2", "type": "flv-play"},
        {"id": "edge", "ip": "192.168.1.5", "type": "rtmp-play"},
    ]}
    assert _viewer_count(edge_pull) == 1, \
        "从机回源(rtmp-play)不该算观众，应为 1，实际 %r" % (_viewer_count(edge_pull),)
    assert _viewer_count({"code": 0, "clients": [
        {"id": "p", "ip": "192.168.1.9", "type": "fmle-publish", "publish": {"active": True}},
    ]}) == 0, "推流端不该算观众"
    assert result["opened"] is False, "同一场里不应重复开场"
    assert result["viewers"] == 5, "观看人数应为 5，实际 %r" % (result["viewers"],)
    assert ended["closed"] is not None, "推流结束时应结束这一场"

    lines = _read_lines()
    assert len(lines) == 1, "应只产生 1 场记录，实际 %d 场" % len(lines)
    session = json.loads(lines[0])
    assert session["peak_viewers"] == 5, "peak_viewers 应为 5，实际 %r" % (session["peak_viewers"],)
    assert 1 <= session["avg_viewers"] <= 5, "avg_viewers 应在 1~5 之间，实际 %r" % (session["avg_viewers"],)
    assert session["seconds"] > 0, "seconds 应大于 0，实际 %r" % (session["seconds"],)
    assert session["samples"] == 3, "本次连续推流应采样 3 次，实际 %r" % (session["samples"],)
    assert session["stream"] == "livestream", "流名应为 livestream，实际 %r" % (session["stream"],)
    assert session["start"] and session["end"], "start / end 都不应为空"

    # 1.6) 设备清单要跟着落盘，并能按场次取回来
    devs = session.get("devices")
    assert isinstance(devs, list) and len(devs) == 2, "应记下 2 台设备，实际 %r" % (devs,)
    by_ip = dict((d["ip"], d) for d in devs)
    assert by_ip["192.168.1.11"]["hits"] == 3, "192.168.1.11 应被探测 3 次"
    assert by_ip["192.168.1.12"]["hits"] == 2, "192.168.1.12 应被探测 2 次"
    assert by_ip["192.168.1.11"]["seconds"] == 90, \
        "192.168.1.11 的观看时长应为 90 秒，实际 %r" % (by_ip["192.168.1.11"]["seconds"],)
    assert devs[0]["ip"] == "192.168.1.12", "最近还在看的应该排在前面"
    assert by_ip["192.168.1.11"]["first"] and by_ip["192.168.1.11"]["last"], \
        "首次 / 最后出现时间都不应为空"

    detail = get_session_devices(session["start"])
    assert detail["ok"] is True and detail["live"] is False, "已结束的场次应能取到设备"
    assert len(detail["devices"]) == 2, "取回的设备数应为 2"
    bad = get_session_devices("2024-01-01 00:00:00")
    assert bad["ok"] is False, "不存在的场次应返回 ok=False"
    assert get_session_devices("")["ok"] is False, "不给开始时间应返回 ok=False"

    # 2) get_stats() 能读回这一场
    stats = get_stats()
    assert stats["ok"] is True, "get_stats 应返回 ok=True"
    assert stats["current"] is None, "此时不应有进行中的场次"
    assert len(stats["sessions"]) == 1, "get_stats 应能读回 1 场，实际 %d 场" % len(stats["sessions"])
    assert stats["sessions"][0]["peak_viewers"] == 5, "读回的 peak_viewers 不正确"
    assert stats["sessions"][0]["device_count"] == 2, \
        "列表里应带出这一场的设备台数，实际 %r" % (stats["sessions"][0].get("device_count"),)
    assert "devices" not in stats["sessions"][0], \
        "列表里不该带设备明细（500 场会撑爆接口），明细要按需再取"
    assert stats["totals"]["count"] == 1, "totals.count 应为 1，实际 %r" % (stats["totals"]["count"],)
    assert stats["totals"]["peak"] == 5, "totals.peak 应为 5，实际 %r" % (stats["totals"]["peak"],)
    assert stats["totals"]["last_end"], "totals.last_end 不应为空"
    assert stats["limits"] == LIMITS, "limits 说明文字不正确"

    # 3) 再跑一轮无推流采样，不会多出新的场次
    sample_once(fetch=_make_fetch(False, 0), now=_next_now)
    assert len(_read_lines()) == 1, "无推流时不应产生新的场次"

    # 4) SRS 不可达（抛异常 / 返回 None）时不崩、不产生场次
    def _broken_fetch(url):
        raise OSError("SRS 不可达")

    broken = sample_once(fetch=_broken_fetch, now=_next_now)
    assert broken["ok"] is False, "取数失败时 ok 应为 False"
    missing = sample_once(fetch=lambda url: None, now=_next_now)
    assert missing["ok"] is False, "返回 None 时 ok 应为 False"
    assert len(_read_lines()) == 1, "SRS 不可达时不应产生场次"
    assert get_stats()["current"] is None, "SRS 不可达时不应留下进行中的场次"

    # 5) 先写 505 场再触发清理，文件里应只剩 <= 400 场
    with open(SESSIONS_FILE, "w", encoding="utf-8", newline="\n") as handle:
        for index in range(505):
            record = {
                "start": "2024-01-01 00:00:00",
                "end": "2024-01-01 00:10:00",
                "seconds": 600,
                "stream": "livestream",
                "peak_viewers": index,
                "avg_viewers": 1.0,
                "samples": 20,
            }
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    kept = _enforce_limits()
    lines = _read_lines()
    assert kept <= KEEP_SESSIONS, "清理后保留条数应 <= %d，实际 %d" % (KEEP_SESSIONS, kept)
    assert len(lines) <= KEEP_SESSIONS, "清理后文件应只剩 <= %d 行，实际 %d 行" % (KEEP_SESSIONS, len(lines))
    assert len(lines) == KEEP_SESSIONS, "清理后应正好保留最新 %d 场，实际 %d 场" % (KEEP_SESSIONS, len(lines))
    assert json.loads(lines[-1])["peak_viewers"] == 504, "保留的应是最新场次"

    # 6) 采样器每 30 秒才跑一次；"刚开播的前 30 秒"里已经有人在看时，
    #    也要先把这一场开起来，否则会把最早那批观众漏掉
    _current = None
    assert get_stats()["current"] is None, "此时不应有进行中的场次"
    assert touch_device("192.168.1.77", stream="livestream", now=_next_now) is True
    fresh = get_stats()["current"]
    assert fresh is not None, "有人在看时应先把这一场开起来"
    assert fresh["device_count"] == 1, "这一场应已记下 1 台设备"
    assert get_session_devices(fresh["start"])["ok"] is True, "刚开起来的那一场也要能取设备"

    # 收尾：删掉自测产生的临时文件
    try:
        for name in ("sessions.jsonl", "current.json", "sessions.jsonl.tmp", "current.json.tmp", ".write_probe"):
            path = os.path.join(_selftest_dir, name)
            if os.path.exists(path):
                os.remove(path)
        os.rmdir(_selftest_dir)
    except OSError:
        pass

    print("stats.py 自测通过")
