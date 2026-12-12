from flask import Flask, request, jsonify, make_response, redirect
import json
import os
import re
import secrets
import sys
import threading
import time

# 密钥校验逻辑单独放，便于自测（deploy/secret_check.py 有 14 个用例）
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from secret_check import is_secret_valid  # noqa: E402
import passwd_util  # noqa: E402

# 观看统计模块。用 try 包住：万一这个文件没上传成功，
# 也不能让整个鉴权服务起不来（那会导致推流全部被拒）。
try:
    import stats  # noqa: E402
except Exception:      # pragma: no cover
    stats = None

# 告警通知模块（发邮件 / 企业微信机器人）。同样用 try 包住：
# 万一这个文件没上传成功，也不能让鉴权服务起不来。
try:
    import alert  # noqa: E402
except Exception:      # pragma: no cover
    alert = None

app = Flask(__name__)

SECRET_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'secret.txt')
APP_DIR = os.path.dirname(os.path.abspath(__file__))

# SRS HTTP API（本机回环），用于查询"当前有没有在推流"
SRS_API = 'http://127.0.0.1:__API_PORT__'
# 注意：SRS API 只监听回环地址，且已取消 API 密码（见 srs.conf 的说明），
# 所以这里调用它不需要任何凭据。


def load_secret():
    if os.path.exists(SECRET_FILE):
        with open(SECRET_FILE, 'r') as f:
            return f.read().strip()
    return "changeme"


def save_secret(secret):
    with open(SECRET_FILE, 'w') as f:
        f.write(secret)


SECRET = load_secret()

# ============ 多路流：频道表（2026-10-21） ============
# 一个频道 = 一个流名 + 自己的一把密钥；默认只有一个 livestream。
# 存在 channels.json；文件不在时按老规矩（只认 SECRET），老机器完全不受影响。
# 注意：这只是"不公开"级别的控制，不是加密 —— 知道地址的人仍然能看。
CHANNELS_FILE = os.path.join(APP_DIR, 'channels.json')
DEFAULT_CHANNEL = 'livestream'
MAX_CHANNELS = 20
CHANNEL_NAME_RE = re.compile(r'^[A-Za-z0-9_-]{1,48}$')
_channels_lock = threading.Lock()


def _random_name(n=10):
    alphabet = 'abcdefghjkmnpqrstuvwxyz23456789'
    return ''.join(secrets.choice(alphabet) for _ in range(n))


def _random_secret(n=16):
    alphabet = 'abcdefghijkmnpqrstuvwxyz23456789ABCDEFGHJKLMNPQRSTUVWXYZ'
    return ''.join(secrets.choice(alphabet) for _ in range(n))


def load_channels():
    """读频道表；文件不存在/坏了就返回 None（=按老规矩只认 SECRET）。"""
    try:
        with open(CHANNELS_FILE, encoding='utf-8') as fh:
            data = json.load(fh)
        chans = data.get('channels')
        if not isinstance(chans, list) or not chans:
            return None
        out = []
        for c in chans:
            name = str(c.get('name') or '').strip()
            sec = str(c.get('secret') or '')
            if not CHANNEL_NAME_RE.match(name) or not sec:
                continue
            out.append({
                'name': name,
                'secret': sec,
                'public': bool(c.get('public', True)),
                'enabled': bool(c.get('enabled', True)),
                'created': c.get('created') or '',
            })
        return out or None
    except Exception:
        return None


def _read_channels_raw():
    """整个 channels.json（含 host_page 这类附加项）；坏了就返回空字典。"""
    try:
        with open(CHANNELS_FILE, encoding='utf-8') as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def save_channels(chans):
    # 注意：channels.json 里除了 channels 还有 host_page（主机首页显示哪几路，
    # 2026-10-21 新增）。这里必须把附加项原样带回去，否则改一次频道就把主机首页
    # 的选择清掉了。
    body = {'channels': chans}
    keep = _read_channels_raw().get('host_page')
    if isinstance(keep, list):
        body['host_page'] = keep
    tmp = CHANNELS_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(body, fh, ensure_ascii=False, indent=2)
        fh.write('\n')
    os.replace(tmp, CHANNELS_FILE)
    try:
        os.chmod(CHANNELS_FILE, 0o600)
    except OSError:
        pass


def load_host_page():
    """主机首页（导航页）显示哪几路；None = 没设置过，按"公开频道"来。"""
    v = _read_channels_raw().get('host_page')
    if isinstance(v, list):
        return [str(x) for x in v]
    return None


def save_host_page(names):
    """只改 host_page，不动 channels。返回是否写成功。"""
    with _channels_lock:
        data = _read_channels_raw()
        if not isinstance(data.get('channels'), list) or not data['channels']:
            return False
        data['host_page'] = list(names)
        tmp = CHANNELS_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write('\n')
        os.replace(tmp, CHANNELS_FILE)
        try:
            os.chmod(CHANNELS_FILE, 0o600)
        except OSError:
            pass
        return True


def host_page_for_ui():
    """网页上主机那行「频道」对话框要打勾的名单（没设置过 = 公开频道）。"""
    try:
        chans = ensure_channels()
    except Exception:
        return [DEFAULT_CHANNEL]
    names = [c['name'] for c in chans if c.get('enabled', True)]
    hp = load_host_page()
    if hp:
        return [n for n in hp if n in names] or [DEFAULT_CHANNEL]
    pub = [c['name'] for c in chans if c.get('enabled', True) and c.get('public')]
    return pub or [DEFAULT_CHANNEL]


def ensure_channels():
    """拿到频道表；没有就按当前 SECRET 建一个 livestream。"""
    with _channels_lock:
        chans = load_channels()
        if chans:
            return chans
        chans = [{
            'name': DEFAULT_CHANNEL,
            'secret': SECRET,
            'public': True,
            'enabled': True,
            'created': time.strftime('%Y-%m-%d %H:%M:%S'),
        }]
        try:
            save_channels(chans)
        except Exception as e:
            app.logger.error('channels.json 写不了: %s', e)
        return chans


def publish_allowed(stream, param):
    """推流是否放行：按流名找频道，再核对该频道的密钥。"""
    chans = load_channels()
    if not chans:
        # 老机器（还没有频道表）：行为不变
        return is_secret_valid(param, SECRET)
    for c in chans:
        if c['name'] == stream:
            return bool(c.get('enabled', True)) and is_secret_valid(param, c['secret'])
    return False

# ============ 内部令牌 ============
# 鉴权服务只监听 127.0.0.1（见文件末尾的 app.run），容器 nginx 也用 host 网络，
# 所以它只需经宿主机回环访问即可，局域网根本连不到。
# 为避免"能到回环的进程"直接调用 /admin/*（可读取或篡改推流密钥），
# 除 /publish 与 /health 外，其余接口都要求带上这个内部令牌。
# nginx 侧在 proxy 时自动附加该请求头，浏览器接触不到它。
INTERNAL_TOKEN = "__INTERNAL_TOKEN__"

# 出口速率汇总的短缓存（5 秒），见 /control/throughput
_THROUGHPUT_CACHE = {}

# 从机注册的共享密钥：由 system.conf 的 EDGE_REG_KEY 提供（安装时生成一次）。
# 从机装好后带着它来上报，主机据此把从机登记进「从机管理」页签。
EDGE_REG_KEY_PLACEHOLDER = "__EDGE_REG_KEY__"


def _token_ok():
    return request.headers.get('X-Internal-Token', '') == INTERNAL_TOKEN


# CORS 头（不依赖 flask-cors）
@app.after_request
def add_cors(response):
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type'
    return response


# ============ 网页登录（登录页 + 会话 Cookie）============
# 为什么不用 nginx 的 basic auth：浏览器会自己记住凭据、并对后续请求自动带上，
# 等于"永远登录着"；而且 basic auth 没有可靠的退出办法。
# 改成自己的登录页 + 会话 Cookie 之后：
#   - Cookie 不设过期时间 => 会话级，关掉浏览器即失效；
#   - 点"退出"立刻在服务端销毁会话；
#   - 每次重新打开都要重新输密码。
# 会话只存在内存里：服务重启即全部失效（这正符合"每次都要重新输"的预期），
# 也避免把会话令牌落盘。
SESSION_COOKIE = 'live_session'
SESSION_HOURS = 8          # 绝对有效期（兜底：万一关闭通知没发出去）
_sessions = {}

# 页面关掉之后多久真正销毁会话（秒）。
# 浏览器刷新会在 1 秒内重新发起请求，所以"小于这个时间就回来"算刷新、
# "超过这个时间还没回来"算关掉 —— 刷新不会把人踢下线，关掉页面则必须重新登录。
CLOSE_GRACE = 4

LOGIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>登录 · 直播系统</title>
<style>
    * { margin: 0; padding: 0; box-sizing: border-box; }
    body {
        font-family: 'Ubuntu', 'Microsoft YaHei', 'PingFang SC', sans-serif;
        background: #2c2c2c; color: #f5f5f5; min-height: 100vh;
        display: flex; align-items: center; justify-content: center;
    }
    .box {
        background: #3c3c3c; padding: 40px 48px 30px; border-radius: 8px;
        border-top: 4px solid #E95420; min-width: 340px;
    }
    h1 { font-size: 20px; font-weight: 400; margin-bottom: 6px; }
    .sub { font-size: 12px; color: #888; margin-bottom: 24px; letter-spacing: 1px; }
    label { display: block; font-size: 12px; color: #999; margin: 14px 0 6px; }
    input[type=text], input[type=password] {
        width: 100%; padding: 9px 12px; border-radius: 4px;
        background: #2a2a2a; border: 1px solid #4a4a4a; color: #eee;
        font-family: inherit; font-size: 14px;
    }
    input:focus { outline: none; border-color: #E95420; }
    button {
        width: 100%; margin-top: 22px; padding: 11px; border: none;
        border-radius: 4px; background: #E95420; color: #fff;
        font-size: 15px; font-family: inherit; cursor: pointer;
    }
    button:hover { background: #c7431a; }
    .err { margin-top: 16px; font-size: 13px; color: #e07a5f; }
    .tip { margin-top: 22px; font-size: 11px; color: #777; line-height: 1.9; }
</style>
</head>
<body>
    <form class="box" method="post" action="/login">
        <h1>直播系统</h1>
        <div class="sub">LIVE CONSOLE</div>
        <input type="hidden" name="next" value="__NEXT__">
        <label>账号</label>
        <input type="text" name="username" autocomplete="username" autocapitalize="off"
               autocorrect="off" spellcheck="false" autofocus>
        <label>密码</label>
        <input type="password" name="password" autocomplete="current-password">
        <button type="submit">登录</button>
        __ERROR__
        <div class="tip">只有控制台需要登录；观众看直播不需要密码。<br>
            关掉浏览器后需要重新登录 —— 但可以让浏览器的密码管理器记住它，下次自动填出来。</div>
    </form>
</body>
</html>"""


def _new_session(user):
    tok = secrets.token_urlsafe(32)
    _sessions[tok] = {'user': user, 'expire': time.time() + SESSION_HOURS * 3600}
    return tok


def _session_user():
    tok = request.cookies.get(SESSION_COOKIE, '')
    s = _sessions.get(tok)
    if not s:
        return None
    now = time.time()
    if s.get('expire', 0) < now:
        _sessions.pop(tok, None)
        return None
    pend = s.get('pending_close')
    if pend:
        if now - pend <= CLOSE_GRACE:
            # 页面又回来了（绝大多数情况是刷新）→ 取消"即将关闭"标记
            s.pop('pending_close', None)
        else:
            # 关掉之后没回来 → 真正销毁，下次打开必须重新输密码
            _sessions.pop(tok, None)
            return None
    return s.get('user')


@app.route('/leaving', methods=['POST', 'OPTIONS'])
def leaving():
    """页面关闭时由浏览器 sendBeacon 调用（只标记，不立刻销毁）。

    为什么要延迟销毁：刷新页面同样会触发 pagehide。如果立刻销毁，
    每次刷新都会把自己踢下线。所以这里只打标记，
    真正的销毁交给 _session_user 里的宽限期判断（见 CLOSE_GRACE）。
    """
    if request.method == 'OPTIONS':
        return '', 200
    tok = request.cookies.get(SESSION_COOKIE, '')
    s = _sessions.get(tok)
    if s:
        s['pending_close'] = time.time()
    return '', 204


def _drop_all_sessions():
    _sessions.clear()


def _safe_next(value):
    """只允许站内相对路径，且限制字符集，避免把用户带到别处。"""
    s = str(value or '')
    s = ''.join(ch for ch in s if ch.isalnum() or ch in '/._-?=&')
    if not s.startswith('/'):
        return '/console.html'
    return s


def _login_page(error='', next_url='/console.html'):
    err_html = ''
    if error:
        err_html = '<div class="err">' + error.replace('<', '&lt;').replace('>', '&gt;') + '</div>'
    return LOGIN_HTML.replace('__NEXT__', next_url).replace('__ERROR__', err_html)


@app.route('/login', methods=['GET', 'POST'])
def login():
    next_url = _safe_next(request.values.get('next', '/console.html'))
    if request.method == 'POST':
        user = (request.form.get('username') or '').strip()
        pw = request.form.get('password') or ''
        if passwd_util.check_login(user, pw):
            tok = _new_session(user)
            resp = make_response(redirect(next_url))
            # 不设 max_age/expires：这是会话 Cookie，关掉浏览器即失效
            resp.set_cookie(SESSION_COOKIE, tok, httponly=True, samesite='Lax', path='/')
            # 把"刚登录进来的是谁"用响应头回给 nginx，让访问日志能记下操作人。
            # 为什么需要它：登录这一下还没有会话，nginx 的 $auth_user 是空的，
            # 「操作记录」里那一行就会显示成"(未登录)" —— 看着像没记下来（用户提过）。
            # 只在这一条成功路径上加，别的响应不带它。
            resp.headers['X-Auth-User'] = user
            app.logger.warning("login ok user=%s", user)
            return resp
        app.logger.warning("login FAILED user=%s", user)
        time.sleep(0.6)          # 拖慢反复猜密码
        return _login_page('账号或密码不对', next_url)
    return _login_page('', next_url)


@app.route('/logout')
def logout():
    tok = request.cookies.get(SESSION_COOKIE, '')
    _sessions.pop(tok, None)
    resp = make_response(redirect('/login'))
    resp.set_cookie(SESSION_COOKIE, '', expires=0, path='/')
    return resp


@app.route('/authcheck')
def authcheck():
    """给 nginx 的 auth_request 用：200 = 已登录，401 = 未登录。

    顺带用 X-Auth-User 把"是谁"告诉 nginx -- nginx 会把它记进访问日志，
    这样"操作记录"里才看得出操作人（改用会话 Cookie 后 $remote_user 是空的）。
    """
    user = _session_user()
    if user:
        return 'ok', 200, {'X-Auth-User': user}
    return 'no', 401


@app.route('/control/password', methods=['POST', 'OPTIONS'])
def control_password():
    """修改网页登录密码。

    注意分工（用户定的）：**网页端只能改；"重置为默认"只在服务器本机的
    liveconfig 里做** —— 万一密码被改坏，还能进服务器救回来。
    """
    if request.method == 'OPTIONS':
        return '', 200
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403
    if not _session_user():
        return jsonify({'ok': False, 'message': '未登录'}), 401

    data = request.get_json(silent=True) or {}
    cur = data.get('current') or ''
    new = data.get('password') or ''

    if not passwd_util.check_login(passwd_util.DEFAULT_USER, cur):
        return jsonify({'ok': False, 'message': '当前密码不对'})
    if len(new) < 6:
        return jsonify({'ok': False, 'message': '新密码至少 6 位'})
    if new == cur:
        return jsonify({'ok': False, 'message': '新密码不能和当前密码相同'})
    try:
        passwd_util.set_password(new)
    except Exception as e:
        return jsonify({'ok': False, 'message': '保存失败：%s' % e})

    _drop_all_sessions()      # 改完强制重新登录
    app.logger.warning("web login password changed")
    return jsonify({'ok': True, 'message': '密码已修改，请用新密码重新登录'})


def _is_edge_ip(ip):
    """这个地址是不是我们登记过的从机（从机的探测/回源不算观众）。"""
    s = str(ip or '').strip()
    if not s:
        return False
    try:
        for e in _edges_load().get('edges') or []:
            if str(e.get('ip') or '') == s:
                return True
    except Exception:
        pass
    return False


def _log_stream_event(text):
    """把"收到推流 / 推流结束"记进告警日志（会自动并进「操作记录」）。

    为什么放在这里：SRS 的 on_publish / on_unpublish 回调只在推流开始/结束时各来一次，
    这是拿"谁、什么时候、推了哪一路"最准的地方。写进 alert.log 是因为
    service-control.py 已经把那个文件并进「操作记录」了，不用再新增一套日志。
    """
    try:
        if alert is not None and hasattr(alert, 'log_event'):
            alert.log_event('system', 'event', text, sent=[], result='')
    except Exception:
        pass


@app.route('/publish', methods=['POST'])
def publish():
    """SRS on_publish 回调：返回 0 放行，返回 1 拒绝。

    注意：SRS 回调失败时的默认行为是「放行」，所以本服务必须保持运行。
    多路流（2026-10-21 起）：按请求里的 stream（流名）找频道，再核对那个频道的密钥；
    没有 channels.json 的老机器仍按原来的单密钥校验。
    """
    global SECRET
    try:
        data = request.get_json(silent=True) or {}
        param = data.get('param', '') or ''
        stream = (data.get('stream') or '').strip() or DEFAULT_CHANNEL
        app.logger.info("publish request stream=%s param=%s", stream, param)
        if publish_allowed(stream, param):
            who = (data.get('ip') or '').strip()
            _log_stream_event('收到推流：%s%s' % (stream, ('（来自 %s）' % who) if who else ''))
            return '0', 200, {'Content-Type': 'text/plain'}
        app.logger.warning("publish REJECTED: stream=%s secret mismatch (param=%s)", stream, param)
        return '1', 200, {'Content-Type': 'text/plain'}
    except Exception as e:
        app.logger.error("publish error: %s", e)
        return '1', 200, {'Content-Type': 'text/plain'}


@app.route('/unpublish', methods=['POST'])
def unpublish():
    """SRS on_unpublish 回调（2026-10-25 新增）：推流断开时记一条。

    SRS 对 on_unpublish 也要返回 0 才认为"处理完"；这里任何时候都回 0，
    **绝不能因为记日志失败影响推流**。
    """
    try:
        data = request.get_json(silent=True) or {}
        stream = (data.get('stream') or '').strip() or DEFAULT_CHANNEL
        who = (data.get('ip') or '').strip()
        _log_stream_event('推流结束：%s%s' % (stream, ('（来自 %s）' % who) if who else ''))
    except Exception:
        pass
    return '0', 200, {'Content-Type': 'text/plain'}


@app.route('/admin/change-secret', methods=['POST', 'OPTIONS'])
def change_secret():
    if request.method == 'OPTIONS':
        return '', 200
    if not _token_ok():
        return jsonify({'code': 403, 'msg': '无权限'}), 403
    global SECRET
    try:
        data = request.get_json(silent=True) or {}
        new_secret = (data.get('secret') or '').strip()
        if not new_secret:
            return jsonify({'code': 1, 'msg': '密钥不能为空'})
        if len(new_secret) < 3:
            return jsonify({'code': 1, 'msg': '密钥至少 3 位'})
        SECRET = new_secret
        save_secret(new_secret)
        # 同步到默认频道，免得两处密钥不一致
        try:
            chans = ensure_channels()
            for c in chans:
                if c['name'] == DEFAULT_CHANNEL:
                    c['secret'] = new_secret
            save_channels(chans)
        except Exception:
            pass
        app.logger.warning("stream secret updated")
        return jsonify({'code': 0, 'msg': '成功', 'secret': new_secret})
    except Exception as e:
        return jsonify({'code': 1, 'msg': str(e)})


@app.route('/control/channels', methods=['GET', 'POST', 'OPTIONS'])
def control_channels():
    """频道管理（多路流）。

    GET  -> {code:0, channels:[{name,secret,public,enabled,created}]}
    POST -> {action: add|rename|secret|public|enabled|delete, ...}
           add    : name(可空=随机), public(默认 false)
           rename : name, new_name(可空=随机)
           secret : name, secret(可空=随机)
           public : name, public
           enabled: name, enabled
           delete : name（默认频道不能删）
    """
    if request.method == 'OPTIONS':
        return '', 200
    if not _token_ok():
        return jsonify({'code': 403, 'msg': '无权限'}), 403

    global SECRET
    chans = ensure_channels()

    def _find(n):
        for c in chans:
            if c['name'] == n:
                return c
        return None

    if request.method == 'GET':
        return jsonify({'code': 0, 'channels': chans})

    data = request.get_json(silent=True) or {}
    action = (data.get('action') or '').strip()
    name = (data.get('name') or '').strip()
    # 改名时记下前后两个名字，改完后同步更新"主机首页显示哪几路"那份名单
    renamed_from = renamed_to = None

    try:
        if action == 'add':
            if len(chans) >= MAX_CHANNELS:
                return jsonify({'code': 1, 'msg': '最多 %d 个频道' % MAX_CHANNELS})
            new_name = name or _random_name()
            if not CHANNEL_NAME_RE.match(new_name):
                return jsonify({'code': 1, 'msg': '流名只能用字母、数字、下划线、短横线（1~48 位）'})
            if _find(new_name):
                return jsonify({'code': 1, 'msg': '这个流名已经存在了'})
            chans.append({
                'name': new_name,
                'secret': _random_secret(),
                'public': bool(data.get('public', False)),
                'enabled': True,
                'created': time.strftime('%Y-%m-%d %H:%M:%S'),
            })
        elif action == 'rename':
            c = _find(name)
            if not c:
                return jsonify({'code': 1, 'msg': '没有这个频道'})
            if name == DEFAULT_CHANNEL:
                return jsonify({'code': 1, 'msg': '默认频道 livestream 不能改名（可以改密钥）'})
            new_name = (data.get('new_name') or '').strip() or _random_name()
            if not CHANNEL_NAME_RE.match(new_name):
                return jsonify({'code': 1, 'msg': '流名只能用字母、数字、下划线、短横线（1~48 位）'})
            if new_name != name and _find(new_name):
                return jsonify({'code': 1, 'msg': '这个流名已经存在了'})
            renamed_from, renamed_to = name, new_name
            c['name'] = new_name
        elif action == 'secret':
            c = _find(name)
            if not c:
                return jsonify({'code': 1, 'msg': '没有这个频道'})
            sec = (data.get('secret') or '').strip() or _random_secret()
            if len(sec) < 3:
                return jsonify({'code': 1, 'msg': '密钥至少 3 位'})
            c['secret'] = sec
            if c['name'] == DEFAULT_CHANNEL:
                SECRET = sec
                save_secret(sec)
        elif action in ('public', 'enabled'):
            c = _find(name)
            if not c:
                return jsonify({'code': 1, 'msg': '没有这个频道'})
            c[action] = bool(data.get(action))
        elif action == 'delete':
            c = _find(name)
            if not c:
                return jsonify({'code': 1, 'msg': '没有这个频道'})
            if c['name'] == DEFAULT_CHANNEL:
                return jsonify({'code': 1, 'msg': '默认频道 livestream 不能删'})
            chans = [x for x in chans if x['name'] != name]
        else:
            return jsonify({'code': 1, 'msg': '不认识的操作：%s' % action})
        save_channels(chans)
        # 主机首页那份"显示哪几路"要跟着频道表走：改名要跟着换名、删掉的要去掉，
        # 否则主机首页会指着一个已经不存在的流。
        hp = load_host_page()
        if hp is not None:
            if renamed_from and renamed_to:
                hp = [renamed_to if x == renamed_from else x for x in hp]
            names_now = [c['name'] for c in chans]
            hp = [x for x in hp if x in names_now]
            try:
                save_host_page(hp)
            except Exception:
                pass
        app.logger.warning('channels updated: %s (total=%d)', action, len(chans))
        return jsonify({'code': 0, 'channels': chans})
    except Exception as e:
        app.logger.error('channels update failed: %s', e)
        return jsonify({'code': 1, 'msg': str(e)})


@app.route('/channels', methods=['GET', 'OPTIONS'])
def public_channels():
    """给观看页用的频道清单（**不需要登录**，但只给流名，不给密钥）。

    不带 edge 参数 = 主机自己的页面：默认只返回「公开且启用」的频道；
                     如果管理员在「从机列表 → 主机那行的『频道』」里挑过，
                     就按挑的那几路来（可以含私有频道）—— 2026-10-21 用户要求。
    带 edge=<从机IP>  = 那台从机：返回它被允许显示的频道（可以是私有频道）。
    """
    if request.method == 'OPTIONS':
        return '', 200
    edge_ip = (request.args.get('edge') or '').strip()
    chans = ensure_channels()
    enabled = [c for c in chans if c.get('enabled', True)]
    if edge_ip:
        store = _edges_load()
        rec = _edge_find(store, edge_ip)
        allowed = set((rec or {}).get('channels') or [DEFAULT_CHANNEL])
        out = [{'name': c['name'], 'public': bool(c.get('public'))}
               for c in enabled if c['name'] in allowed]
    else:
        host_page = load_host_page()
        if host_page:
            allowed = set(host_page)
            out = [{'name': c['name'], 'public': bool(c.get('public'))}
                   for c in enabled if c['name'] in allowed]
        else:
            out = [{'name': c['name'], 'public': bool(c.get('public'))}
                   for c in enabled if c.get('public')]
    if not out:
        out = [{'name': DEFAULT_CHANNEL, 'public': True}]
    return jsonify({'channels': out})


@app.route('/admin/get-secret', methods=['GET', 'OPTIONS'])
def get_secret():
    if request.method == 'OPTIONS':
        return '', 200
    if not _token_ok():
        return jsonify({'code': 403, 'msg': '无权限'}), 403
    return jsonify({'code': 0, 'secret': SECRET})


@app.route('/health', methods=['GET'])
def health():
    return jsonify({'status': 'ok'})


# 上一轮采样的字节计数，用来自己算码率。
# 为什么不用 SRS 的 kbps 字段：实测 recv / recv_30s 在流的头 30-45 秒内都是 0
# （滑动窗口未填满），刚开播时播放器只能显示 0。字节计数器差分则立刻有数。
_rate_samples = {}


def _compute_kbps(name, streams):
    """算某个流的码率（kbps）：优先自算，拿不到再退回 SRS 自报值。

    自算用「字节计数器差分 + 指数平滑」：
      短窗口差分抖动很大（实测 1.3~3.0 Mbps 之间跳），
      而 SRS 的 kbps 字段在流的头 30-45 秒内是 0。
      平滑系数取 0.35，既能快速跟随又不会乱跳。
    """
    stream = None
    for s in streams:
        if s.get('name') == name:
            stream = s
            break
    if stream is None:
        _rate_samples.pop(name, None)
        return 0.0

    now = time.time()
    recv_bytes = stream.get('recv_bytes') or 0
    prev = _rate_samples.get(name, {})

    # 采样间隔太短时必须放弃本次计算。
    # 实测（SRS 6.0.193）：字节计数器不是平滑更新的，间隔小于 1 秒时
    # 差分算出的码率会虚高到几十甚至上百 Mbps；更糟的是这个错值会被
    # 指数平滑带着走，要好几轮才降回来（控制台早就有同样的保护，
    # 这里以前漏了）。所以短间隔直接沿用上一次的平滑值，
    # 并且**不更新基线**，等下一个足够长的间隔再算。
    MIN_INTERVAL = 1.0
    if prev.get('t') and now > prev['t'] and (now - prev['t']) < MIN_INTERVAL:
        return round(prev.get('smooth', 0.0), 1)

    raw = 0.0
    if prev.get('t') and now > prev['t'] and recv_bytes > prev.get('bytes', 0):
        dt = now - prev['t']
        raw = (recv_bytes - prev['bytes']) * 8.0 / dt / 1000.0

    smooth = prev.get('smooth', 0.0)
    if raw > 0:
        smooth = smooth * 0.65 + raw * 0.35 if smooth > 0 else raw

    # 还没有可用样本（流的头几秒）时，退回 SRS 自报值。
    # 注意必须在这里算完再存 —— 原先把这一段放在存缓存之后，
    # 结果存进去的仍是 0，导致紧接着的第二次探测直接返回 0。
    if smooth <= 0:
        k = stream.get('kbps') or {}
        v = k.get('recv') or k.get('recv_30s') or 0
        try:
            smooth = float(v)
        except Exception:
            smooth = 0.0

    _rate_samples[name] = {
        'bytes': recv_bytes,
        't': now,
        'smooth': smooth,
        'first_bytes': prev.get('first_bytes', recv_bytes),
        'first_t': prev.get('first_t', now),
    }

    return round(smooth, 1)


def _stream_average_kbps(name):
    """从第一次看到该流算起的整体平均码率（用于校验自算值是否可信）。"""
    s = _rate_samples.get(name)
    if not s:
        return 0.0
    dt = time.time() - s.get('first_t', 0)
    delta = s.get('bytes', 0) - s.get('first_bytes', 0)
    if dt <= 0 or delta <= 0:
        return 0.0
    return round(delta * 8.0 / dt / 1000.0, 1)


@app.route('/streamstatus', methods=['GET'])
def streamstatus():
    """供播放器（不含密码）查询"现在有没有人在推流"，并附带码率。

    为什么需要这个接口：
      直接对 /live/<name>.flv 发 HEAD 请求时，若该流不存在，
      SRS 会把连接挂住直到超时，浏览器侧拿不到及时的否定结果。
      本接口读 SRS 的 streams API（服务端本机调用，快且可靠）。

    安全说明：本接口不加令牌，因为播放器页面本身是免密的；
    它只返回"某个流是否存在"和码率，不泄露地址或密钥。
    """
    name = request.args.get('stream', 'livestream')
    try:
        import urllib.request as _u
        import json as _json
        req = _u.Request(SRS_API + '/api/v1/streams/')
        with _u.urlopen(req, timeout=5) as r:
            data = _json.load(r)
        streams = data.get('streams') or []
        # 2026-10-25 修：必须看 publish.active，不能只看"有这个流名"。
        # SRS 在推流断开后仍会保留 stream 对象（publish.active=False），
        # 只看名字会让页面一直显示"在播"，还会让设备探测不断开新场次
        # （表现为每 30 秒一场、peak=0 的碎片场次，把真正的长场次挤下去）。
        live = any(s.get('name') == name and (s.get('publish') or {}).get('active')
                   for s in streams)
        kbps = _compute_kbps(name, streams)
        avg = _stream_average_kbps(name)

        # 顺手记一笔"这台设备还在看"（播放器每 3 秒探一次，正好当心跳）。
        # 观看统计靠它算出"这一场都有哪些设备在看、各看了多久"。
        # 用 X-Real-IP：请求是从 nginx 转过来的，否则看到的全是 127.0.0.1。
        # 整段包在 try 里 —— 统计绝不能影响播放器探测。
        if live:
            try:
                if APP_DIR not in sys.path:
                    sys.path.insert(0, APP_DIR)
                import stats as _stats
                client_ip = (request.headers.get('X-Real-IP')
                             or request.remote_addr or '').strip()
                # 2026-10-26 修：从机的 nginx 会把观众的 /streamstatus 探测转发到主机，
                # 于是主机会把"从机的 IP"当成一台观看设备记下来（用户报"导出的设备数量不对"）。
                # 从机自己的 IP 不算观众，直接跳过。
                if not _is_edge_ip(client_ip):
                    _stats.touch_device(client_ip, stream=name)
                    # 顺手记下"这台观众的真实地址"，用来给控制台的 127.0.0.1 换真地址
                    _note_viewer_ip(client_ip)
            except Exception:
                pass

        return jsonify({
            'ok': True,
            'live': bool(live),
            'streams': len(streams),
            'publishers': len([s for s in streams if (s.get('publish') or {}).get('active')]),
            'kbps': kbps,
            'mbps': round(kbps / 1000.0, 2),
            'avg_kbps': avg,
        })
    except Exception as e:
        app.logger.error('streamstatus failed: %s', e)
        return jsonify({'ok': False, 'live': False, 'streams': 0, 'publishers': 0, 'error': str(e)}), 200


@app.route('/check', methods=['GET'])
def check():
    """系统自检接口 —— 供监控面板的「系统自检」按钮调用。

    安全说明：本接口要求内部令牌（由 nginx 代理时附加），
    面板只能通过 nginx 的 /check 代理访问，那一层还有密码保护。
    """
    if not _token_ok():
        return jsonify({'ok': False, 'summary': '无权限', 'items': [], 'failed': 1}), 403
    try:
        if APP_DIR not in sys.path:
            sys.path.insert(0, APP_DIR)
        import check as check_mod
        import importlib
        importlib.reload(check_mod)   # 每次都重新加载，保证逻辑是最新的
        result = check_mod.run_checks()
        return jsonify(result)
    except Exception as e:
        app.logger.error("check failed: %s", e)
        return jsonify({
            'ok': False,
            'checked_at': '',
            'items': [],
            'failed': 1,
            'summary': f'自检执行失败：{e}',
            'info': {},
        }), 500


CONTROL_SCRIPT = '/opt/live/service-control.py'


def _run_control(action, stdin_bytes=None, extra=None):
    """调用服务控制脚本（已通过 sudoers 白名单授权免密执行）。

    stdin_bytes 不为 None 时，把数据通过标准输入传给脚本（用于上传封面）。
    extra 是追加的命令行参数（日志接口用它传「来源」和「行数」）。
    """
    import subprocess
    cmd = ['sudo', '-n', '/usr/bin/python3', CONTROL_SCRIPT, action] \
        + [str(a) for a in (extra or [])]
    rc, out, err = 1, '', ''
    try:
        p = subprocess.run(
            cmd,
            input=stdin_bytes,
            capture_output=True, timeout=240,
        )
        out = p.stdout.decode('utf-8', 'replace').strip()
        err = p.stderr.decode('utf-8', 'replace').strip()
        rc = p.returncode
    except Exception as e:
        return {'ok': False, 'message': '执行失败：%s' % e}
    if rc != 0 and not out:
        return {'ok': False, 'message': '脚本执行失败：%s' % (err or ('exit %d' % rc))}
    import json as _json
    try:
        return _json.loads(out)
    except Exception:
        return {'ok': False, 'message': '返回内容无法解析：%s' % out[:300]}


# 从机（边缘节点）注册表 —— 2026-10-13 新增（从机管理功能）
#
# 设计：从机装好后**主动上报**自己（IP/线路/名字/agent 令牌），主机存下来。
# 为什么用上报而不是"主人在网页上输从机地址"：用户要的是"装完就出现在主机网页上"。
# 文件放 /opt/live/edges.json，和 webpass.txt 同目录（由 run 用户可写）。
EDGES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'edges.json')


def _sysconf_var(name, default=''):
    """从 system.conf 的 [VARS] 里读一个值（注册共享密钥用它）。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'system.conf')
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            for line in fh:
                line = line.strip()
                if line.startswith(name + '='):
                    return line.split('=', 1)[1].strip()
    except Exception:
        pass
    return default


EDGE_REG_KEY = _sysconf_var('EDGE_REG_KEY', '')
# 正常情况：部署脚本把上面的占位符渲染成真值（auth.py 是被渲染的模板之一）。
# 兜底：模板没渲染（例如手工拷了源码），就从 system.conf 读 EDGE_REG_KEY。
if not EDGE_REG_KEY or EDGE_REG_KEY == EDGE_REG_KEY_PLACEHOLDER:
    EDGE_REG_KEY = _sysconf_var('EDGE_REG_KEY', '') or EDGE_REG_KEY_PLACEHOLDER


def _edges_load():
    import json
    try:
        with open(EDGES_FILE, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get('edges'), list):
            return data
    except Exception:
        pass
    return {'edges': []}


def _edges_save(data):
    import json
    tmp = EDGES_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, EDGES_FILE)
    try:
        os.chmod(EDGES_FILE, 0o644)
    except Exception:
        pass


def _edge_find(data, ip):
    for e in data['edges']:
        if e.get('ip') == ip:
            return e
    return None


def _edge_call(edge, path, method='GET', body=None, timeout=6):
    """去调从机的 edge agent。返回 (ok, 数据或错误说明)。"""
    import json
    import urllib.request
    url = 'http://%s:%s%s' % (edge.get('ip'), edge.get('agent_port') or 8890, path)
    try:
        req = urllib.request.Request(
            url,
            data=(json.dumps(body, ensure_ascii=False).encode('utf-8') if body is not None else None),
            headers={'X-Edge-Token': edge.get('agent_token') or '',
                     'Content-Type': 'application/json'},
            method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return True, json.loads(resp.read().decode('utf-8', 'replace'))
    except Exception as exc:
        return False, str(exc)


@app.route('/edge/register', methods=['POST', 'OPTIONS'])
def edge_register():
    """从机来注册（免登录，但要有共享密钥 EDGE_REG_KEY）。

    免登录的原因：这是**机器对机器**的调用，从机没有浏览器会话。
    安全靠两条：共享密钥 + 只能写"自己那一行"。
    """
    if request.method == 'OPTIONS':
        return '', 200
    data = request.get_json(silent=True) or {}
    if not EDGE_REG_KEY or data.get('token') != EDGE_REG_KEY:
        return jsonify({'ok': False, 'message': '注册密钥不对'}), 403
    ip = (data.get('ip') or '').strip()
    if not ip:
        return jsonify({'ok': False, 'message': '没带 IP'}), 400

    store = _edges_load()
    rec = _edge_find(store, ip)
    fresh = rec is None
    if fresh:
        rec = {'ip': ip}
        store['edges'].append(rec)
    rec['agent_port'] = int(data.get('agent_port') or 8890)
    rec['agent_token'] = (data.get('agent_token') or '').strip()
    rec['watch_port'] = str(data.get('watch_port') or 8888)
    # 线路号**可以没有**（2026-10-17 用户：认机器靠 IP + 名字，线路号不再是必须的）
    rec['line'] = str(data.get('line') or '')
    # 名字只在从机第一次上报、或主机没改过名字时采用（主机的改名优先）；
    # 从机没给名字就给个自动的「从机-<IP最后一段>」，网页上随时可以改。
    if fresh or not rec.get('name'):
        given = (data.get('name') or '').strip()
        if not given:
            tail = ip.rsplit('.', 1)[-1] if '.' in ip else ''
            given = ('从机-%s' % tail) if tail else '从机'
        rec['name'] = given
    rec['registered_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
    rec['last_seen'] = rec['registered_at']
    _edges_save(store)
    return jsonify({'ok': True, 'message': '已登记', 'line': rec.get('line'),
                    'name': rec.get('name')})


@app.route('/control/edge', methods=['GET', 'DELETE', 'OPTIONS'])
def control_edge():
    """从机列表（GET）/ 删除一台从机（DELETE）。要登录 + 内部令牌。"""
    if request.method == 'OPTIONS':
        return '', 200
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403

    store = _edges_load()
    if request.method == 'DELETE':
        ip = (request.args.get('ip') or '').strip()
        if not ip:
            return jsonify({'ok': False, 'message': '没给要删的从机地址'})
        rec = _edge_find(store, ip)
        if rec is None:
            return jsonify({'ok': False, 'message': '列表里没有这台从机：%s' % ip})
        store['edges'] = [e for e in store['edges'] if e.get('ip') != ip]
        _edges_save(store)
        name = rec.get('name') or ip
        return jsonify({'ok': True, 'message': '已从列表里删除「%s」' % name})

    # 每台从机顺带探一次连通性（网页上那一列"状态"）。
    # 2026-10-29：改成调 /status 而不是 /ping —— 一次调用同时拿到在线状态和**观众数**，
    # 省一次往返，也避免"在线但拿不到人数"。
    out = []
    for e in store['edges']:
        ok, res = _edge_call(e, '/status', timeout=3)
        item = dict(e)
        item['online'] = bool(ok)
        item['ping_ms'] = None
        item['viewers'] = 0
        item['streams'] = 0
        item['out_kbps'] = 0
        # 这台从机允许显示哪些频道（没配过 = 只显示默认频道）
        item['channels'] = list(e.get('channels') or [DEFAULT_CHANNEL])
        if ok and isinstance(res, dict):
            item['line'] = res.get('line') or item.get('line')
            item['name'] = item.get('name') or res.get('name') or ''
            try:
                item['viewers'] = int(res.get('viewers') or 0)
                item['streams'] = int(res.get('streams') or 0)
                item['out_kbps'] = int(res.get('out_kbps') or 0)
            except (TypeError, ValueError):
                pass
        out.append(item)
    # 排序：**名字优先**（线路号可能没有，别再拿它当排序键），名字相同再看 IP
    out.sort(key=lambda x: (str(x.get('name') or ''), str(x.get('ip') or '')))
    # 「主机」那行在网页上排在第一位，它的「频道」按钮用这份名单
    # （None = 没设置过，网页按"公开频道"打勾）
    return jsonify({'ok': True, 'edges': out, 'host_channels': host_page_for_ui()})


@app.route('/control/throughput', methods=['GET', 'OPTIONS'])
def control_throughput():
    """实时出口速率：主机 + 各从机，一行显示用的汇总。

    口径（2026-10-26 用户要求"不要列表、越简单越好"）：
      host_kbps   = 主机 SRS 发给所有播放连接的总量（含发给从机回源的那几路）
      host_direct = 其中发给"直接从主机看"的观众（不含从机回源）
      edges_kbps  = 各从机 agent 上报的"发给本机观众"的总量
      total_kbps  = host_kbps + edges_kbps（回源只在主机那边算一次）
    结果缓存 5 秒，避免每次刷新都把每台从机敲一遍。
    """
    import urllib.request
    if request.method == 'OPTIONS':
        return '', 200
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403

    now = time.time()
    cached = _THROUGHPUT_CACHE.get('data')
    if cached and now - _THROUGHPUT_CACHE.get('ts', 0) < 5:
        return jsonify(cached)

    edge_ips = set()
    for e in (_edges_load().get('edges') or []):
        if e.get('ip'):
            edge_ips.add(str(e['ip']))

    host_all = host_direct = 0
    try:
        with urllib.request.urlopen(SRS_API + '/api/v1/clients/?count=9999', timeout=3) as resp:
            payload = json.loads(resp.read().decode('utf-8', 'ignore'))
        for c in (payload.get('clients') or []):
            kb = (c.get('kbps') or {}).get('send_30s')
            if not isinstance(kb, (int, float)) or kb <= 0:
                continue
            if c.get('publish'):
                continue
            host_all += int(kb)
            if str(c.get('ip') or '') not in edge_ips:
                host_direct += int(kb)
    except Exception:
        pass

    edges_total = 0
    rows = []
    for e in (_edges_load().get('edges') or []):
        ok, res = _edge_call(e, '/status', timeout=2)
        kb = 0
        if ok and isinstance(res, dict):
            try:
                kb = int(res.get('out_kbps') or 0)
            except (TypeError, ValueError):
                kb = 0
        edges_total += kb
        rows.append({'ip': e.get('ip'), 'name': e.get('name') or '', 'online': bool(ok), 'kbps': kb})

    data = {
        'ok': True,
        'host_kbps': host_all,
        'host_direct_kbps': host_direct,
        'edges_kbps': edges_total,
        'total_kbps': host_all + edges_total,
        'edges': rows,
        'time': time.strftime('%H:%M:%S'),
    }
    _THROUGHPUT_CACHE['data'] = data
    _THROUGHPUT_CACHE['ts'] = now
    return jsonify(data)


@app.route('/control/edge/action', methods=['POST', 'OPTIONS'])
def control_edge_action():
    """对某台从机做动作：测试连接 / 看状态 / 重命名 / 重启。要登录 + 内部令牌。"""
    if request.method == 'OPTIONS':
        return '', 200
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403

    data = request.get_json(silent=True) or {}
    ip = (data.get('ip') or '').strip()
    action = (data.get('action') or '').strip()

    # 主机自己那行（2026-10-21 用户要求：从机列表第一行是主机，只留「频道」按钮）。
    # 主机没有 agent，所以这个动作不走 _edge_call，直接写 channels.json 的 host_page。
    if action == 'host_channels':
        wanted = data.get('channels')
        if not isinstance(wanted, list):
            return jsonify({'ok': False, 'message': '没给频道列表'})
        names = [c['name'] for c in ensure_channels()]
        picked = []
        for x in wanted:
            s = str(x)
            if s in names and s not in picked:
                picked.append(s)
        if not picked:
            picked = [DEFAULT_CHANNEL]
        if not save_host_page(picked):
            return jsonify({'ok': False, 'message': '保存失败：频道表不可写'})
        app.logger.warning('host page channels updated: %s', picked)
        return jsonify({'ok': True, 'message': '已保存，主机首页显示 %d 路' % len(picked),
                        'channels': picked})

    store = _edges_load()
    edge = _edge_find(store, ip)
    if edge is None:
        return jsonify({'ok': False, 'message': '没有这台从机：%s' % ip})

    if action == 'test':
        t0 = time.time()
        ok, res = _edge_call(edge, '/ping', timeout=4)
        ms = int((time.time() - t0) * 1000)
        if ok:
            return jsonify({'ok': True, 'message': '连通（%d 毫秒）' % ms,
                            'line': (res or {}).get('line'), 'name': (res or {}).get('name')})
        return jsonify({'ok': False, 'message': '连不上：%s' % res})

    if action == 'status':
        ok, res = _edge_call(edge, '/status', timeout=8)
        if not ok:
            return jsonify({'ok': False, 'message': '读不到状态：%s' % res})
        edge['last_seen'] = time.strftime('%Y-%m-%d %H:%M:%S')
        _edges_save(store)
        return jsonify({'ok': True, 'status': res})

    if action == 'rename':
        name = (data.get('name') or '').strip()
        # 2026-10-17：线路号可以**留空**（不再必须）。这里区分"没传"和"传了空"：
        #   没传（键不存在）→ 不动线路号；传了空字符串 → 把线路号清掉。
        has_line = 'line' in data
        line = str(data.get('line') or '').strip()
        body = {}
        if name:
            body['name'] = name
        if has_line:
            body['line'] = line          # 可能是空字符串 = 清掉
        if not body:
            return jsonify({'ok': False, 'message': '没给要改的内容'})
        ok, res = _edge_call(edge, '/rename', method='POST', body=body, timeout=20)
        if not ok:
            return jsonify({'ok': False, 'message': '改不了：%s' % res})
        if (res or {}).get('ok'):
            if name:
                edge['name'] = name      # 主机侧也记一份（重装从机后仍用主机这个名字）
            if has_line:
                edge['line'] = line
            _edges_save(store)
        return jsonify(res or {'ok': False, 'message': '从机没有回应'})

    if action == 'channels':
        # 设置这台从机能显示哪几路（2026-10-21：放在从机列表里的「频道」按钮）
        wanted = data.get('channels')
        if not isinstance(wanted, list):
            return jsonify({'ok': False, 'message': '没给频道列表'})
        names = set(c['name'] for c in ensure_channels())
        picked = [str(x) for x in wanted if str(x) in names]
        if not picked:
            picked = [DEFAULT_CHANNEL]
        edge['channels'] = picked
        _edges_save(store)
        return jsonify({'ok': True, 'message': '已保存', 'channels': picked})

    if action == 'restart':
        ok, res = _edge_call(edge, '/restart', method='POST', body={}, timeout=150)
        if not ok:
            return jsonify({'ok': False, 'message': '重启失败：%s' % res})
        return jsonify(res or {'ok': False, 'message': '从机没有回应'})

    if action == 'kick':
        # 踢从机上的一个观众（2026-10-17 用户要求"做成能踢的"）。
        #
        # 为什么必须转给从机：踢人的接口是"连接所在的那台 SRS"的
        # DELETE /api/v1/clients/<id>，而 SRS 只监听本机回环 —— 主机碰不到从机的 SRS。
        # 这里只做三件事：校验参数、把真实 id 转给从机 agent、把从机的结论原样回给网页。
        # 真正的安全边界在从机侧（先查再删、只删观看连接、删完复核），见 edge-agent 的 kick_client。
        client_id = str(data.get('client_id') or '').strip()
        if not client_id:
            return jsonify({'ok': False, 'message': '没给要踢的连接 id'})
        ok, res = _edge_call(edge, '/kick', method='POST', body={'id': client_id}, timeout=15)
        if not ok:
            return jsonify({'ok': False, 'message': '从机没有回应：%s' % res})
        return jsonify(res or {'ok': False, 'message': '从机没有回应'})

    return jsonify({'ok': False, 'message': '不认识的动作：%s' % action})


@app.route('/admin/edge-key', methods=['GET'])
def admin_edge_key():
    """把「从机注册密钥」给控制台（装新从机时要填它）。

    要登录 + 内部令牌：这是密钥，不能让局域网随便读。
    """
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403
    return jsonify({'ok': True, 'key': EDGE_REG_KEY})


@app.route('/edge/stats', methods=['POST', 'OPTIONS'])
def edge_stats():
    """从机上报"这一场我这边的观众"。免登录（机器对机器），要共享密钥。

    为什么单独存一份（而不是塞进主机的 sessions.jsonl）：
    主机的场次边界由主机自己采样决定，从机的采样时刻和它不完全一样；
    硬塞进去会让"一场直播"变成两条记录。所以这里按"从机 + 场次"存原始数据，
    导出/展示时再和主机的场次对齐合并（见 stats.py 的 _merge_edge_sessions）。
    """
    if request.method == 'OPTIONS':
        return '', 200
    data = request.get_json(silent=True) or {}
    if not EDGE_REG_KEY or data.get('token') != EDGE_REG_KEY:
        return jsonify({'ok': False, 'message': '上报密钥不对'}), 403

    ip = (data.get('ip') or '').strip()
    line = str(data.get('line') or '').strip()
    # 2026-10-25 修：线路号**可以是空的**（2026-10-17 起就不是必须的，认机器靠 IP + 名字）。
    # 以前这里要求 ip 和 line 都非空，没填线路号的从机（如 192.168.1.24）上报会被 400 拒绝，
    # 它的观众数就永远进不了主机统计。现在只要求 ip；line 空着就用名字、再不行用 IP 顶上。
    if not ip:
        return jsonify({'ok': False, 'message': '缺少 ip'}), 400
    if not line:
        line = str(data.get('name') or '').strip() or ip

    import stats as _stats
    ok = False
    if _stats is not None and hasattr(_stats, 'record_edge_sample'):
        ok = _stats.record_edge_sample(line=line, ip=ip, payload=data)
    return jsonify({'ok': bool(ok), 'message': '已记录' if ok else '记录失败'})


@app.route('/control/status', methods=['GET'])
def control_status():
    """查询各个服务的运行状态（只读，不改变任何东西）。"""
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403
    return jsonify(_run_control('status'))


@app.route('/control/restart', methods=['POST', 'OPTIONS'])
def control_restart():
    """重启全部服务（SRS、nginx、鉴权服务）。不重启服务器。"""
    if request.method == 'OPTIONS':
        return '', 200
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403
    app.logger.warning("service restart requested via panel")
    return jsonify(_run_control('restart'))


@app.route('/control/stats', methods=['GET'])
def control_stats():
    """观看统计（只读）：正在进行的这一场 + 历史场次。

    这个接口只读 /opt/live/stats/ 下的文件，不需要提权；
    采样由本进程里的后台线程负责（见文件末尾的 start_recorder）。
    """
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403
    if stats is None:
        return jsonify({'ok': False, 'message': '统计模块未安装（stats.py 缺失）'})
    try:
        limit = max(1, min(int(request.args.get('limit', '50')), 500))
    except Exception:
        limit = 50
    try:
        return jsonify(stats.get_stats(limit=limit))
    except Exception as e:
        app.logger.error("stats read failed: %s", e)
        return jsonify({'ok': False, 'message': '读取统计失败：%s' % e})


@app.route('/control/session-devices', methods=['GET'])
def control_session_devices():
    """某一场的观看设备明细（只读）：谁在看、各看了多久。

    为什么单独一个接口：历史场次最多留 500 场，每场可能有上百台设备，
    全塞进 /control/stats 会把那个接口撑爆。这里按需取一场。

    钥匙是场次的开始时间（页面上就有），必须和记录里的完全一致。
    """
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403
    if stats is None:
        return jsonify({'ok': False, 'message': '统计模块未安装（stats.py 缺失）'})
    start = (request.args.get('start') or '').strip()
    stream = (request.args.get('stream') or '').strip() or None
    try:
        return jsonify(stats.get_session_devices(start, stream=stream))
    except Exception as e:
        app.logger.error("session devices read failed: %s", e)
        return jsonify({'ok': False, 'message': '读取设备明细失败：%s' % e})


@app.route('/control/logs', methods=['GET'])
def control_logs():
    """读取最近日志（只读）。来源和行数都有白名单/上限，见 service-control.py。"""
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403
    source = request.args.get('source', 'actions')
    lines = request.args.get('lines', '200')
    return jsonify(_run_control('logs', extra=[source, lines]))


@app.route('/control/records', methods=['GET', 'OPTIONS'])
def control_records():
    """录制页签：读开关状态 + 文件清单 + 磁盘占用（只读；会把录完的文件改名）。

    真正的"改名/删除"由以 root 运行的 service-control.py 做 —— 录制文件是
    root 属主，普通用户改不动（见该脚本里的说明）。
    """
    if request.method == 'OPTIONS':
        return '', 200
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403
    return jsonify(_run_control('records-list'))


@app.route('/control/records/delete', methods=['POST', 'OPTIONS'])
def control_records_delete():
    """删除一个录制文件（只允许录制目录下的视频文件，见 service-control.py）。"""
    if request.method == 'OPTIONS':
        return '', 200
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403
    data = request.get_json(silent=True) or {}
    name = str(data.get('name') or '')
    app.logger.warning("record delete requested: %s", name)
    return jsonify(_run_control('records-delete', extra=[name]))


@app.route('/control/records/toggle', methods=['POST', 'OPTIONS'])
def control_records_toggle():
    """开 / 关录制。实测不会中断直播（SRS 热加载 dvr 配置）。"""
    if request.method == 'OPTIONS':
        return '', 200
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403
    data = request.get_json(silent=True) or {}
    on = bool(data.get('enabled'))
    app.logger.warning("record toggle requested -> %s", on)
    return jsonify(_run_control('records-toggle', extra=['on' if on else 'off']))


@app.route('/control/records/auto', methods=['POST', 'OPTIONS'])
def control_records_auto():
    """开 / 关【自动录制】：有流推上来就自动录、流一停自动收尾（SRS 自己的行为）。"""
    if request.method == 'OPTIONS':
        return '', 200
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403
    data = request.get_json(silent=True) or {}
    on = bool(data.get('enabled'))
    app.logger.warning("record AUTO requested -> %s", on)
    return jsonify(_run_control('records-auto', extra=['on' if on else 'off']))


@app.route('/control/ui', methods=['POST', 'OPTIONS'])
def control_ui():
    """开关导航页上的「SRS 原生播放器」入口（默认隐藏）。"""
    if request.method == 'OPTIONS':
        return '', 200
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403
    data = request.get_json(silent=True) or {}
    enable = bool(data.get('native_player'))
    app.logger.warning("native player entry -> %s", enable)
    return jsonify(_run_control('native-on' if enable else 'native-off'))


@app.route('/control/alert', methods=['GET', 'OPTIONS'])
def control_alert_get():
    """告警页签：读取当前配置（授权密码/机器人网址只回掩码，不回明文）。

    配置存在 /opt/live/alert.conf（权限 600），由 alert.py 负责读写；
    这里只做"登录 + 内部令牌"两道把关后转发。
    """
    if request.method == 'OPTIONS':
        return '', 200
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403
    if alert is None:
        return jsonify({'ok': False, 'message': '告警模块未安装（alert.py 缺失）'})
    try:
        return jsonify({'ok': True, 'channels': alert.public_view()})
    except Exception as e:
        app.logger.error("alert read failed: %s", e)
        return jsonify({'ok': False, 'message': '读取告警配置失败：%s' % e})


@app.route('/control/alert/config', methods=['POST', 'OPTIONS'])
def control_alert_config():
    """告警页签：保存某个渠道的配置（敏感项留空 = 不修改，保留旧值）。"""
    if request.method == 'OPTIONS':
        return '', 200
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403
    if alert is None:
        return jsonify({'ok': False, 'message': '告警模块未安装（alert.py 缺失）'})
    data = request.get_json(silent=True) or {}
    ok, message = alert.save_config(str(data.get('channel') or ''), data)
    if not ok:
        return jsonify({'ok': False, 'message': message}), 400
    return jsonify({'ok': True, 'message': message})


@app.route('/control/alert/test', methods=['POST', 'OPTIONS'])
def control_alert_test():
    """告警页签：用当前已保存的配置发一条测试通知（验证链路通不通）。"""
    if request.method == 'OPTIONS':
        return '', 200
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403
    if alert is None:
        return jsonify({'ok': False, 'message': '告警模块未安装（alert.py 缺失）'})
    data = request.get_json(silent=True) or {}
    channel = str(data.get('channel') or 'email')
    # 2026-11-26 多地址：网页上可以只测列表里的某一个 {"index": N}；不传就测全部
    target = data.get('target') if isinstance(data.get('target'), dict) else None
    try:
        message = alert.send_test(channel, operator=(_session_user() or ''), target=target)
        return jsonify({'ok': True, 'message': message})
    except Exception as e:
        app.logger.error("alert test failed: %s", e)
        return jsonify({'ok': False, 'message': alert.friendly_message(e)})


@app.route('/control/alert/check', methods=['POST', 'OPTIONS'])
def control_alert_check():
    """告警页签：「立即检查一次」—— 只读体检，看当前各项服务/磁盘状态，**不发信**。

    为什么做这个：让用户点一下按钮就能确认"服务器眼里的世界"正常与否，
    而不必等定时器、也不会有误发风险（本接口什么都不发）。
    """
    if request.method == 'OPTIONS':
        return '', 200
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403
    if alert is None:
        return jsonify({'ok': False, 'message': '告警模块未安装（alert.py 缺失）'})
    try:
        return jsonify(alert.manual_check())
    except Exception as e:
        app.logger.error("alert check failed: %s", e)
        return jsonify({'ok': False, 'message': '检查失败：%s' % e})


@app.route('/control/poster', methods=['POST', 'OPTIONS'])
def control_poster():
    """上传播放器封面（无人推流时显示的画面）。

    请求体直接是图片二进制（不解析 multipart，避免额外依赖）。
    脚本那侧会校验文件头，只接受 JPG / PNG / GIF。
    """
    if request.method == 'OPTIONS':
        return '', 200
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403

    raw = request.get_data(cache=False)
    if not raw:
        return jsonify({'ok': False, 'message': '没有收到图片数据'}), 400

    app.logger.warning("poster upload requested, %d bytes", len(raw))
    return jsonify(_run_control('poster-save', stdin_bytes=raw))


@app.route('/control/poster', methods=['DELETE', 'OPTIONS'])
def control_poster_clear():
    """恢复默认封面（删除上传的封面图）。"""
    if request.method == 'OPTIONS':
        return '', 200
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403
    app.logger.warning("poster reset requested")
    return jsonify(_run_control('poster-clear'))


# ============================================================
#  /control/clients —— 「实时在线用户表」的数据源（主机 + 各从机）
#
#  背景：控制台原先每 1 秒直接读主机 SRS 的 /api/v1/clients/，所以表格和
#  顶部「在线观众」只统计得到**主机自己**的观众；从机（边缘节点）上的观众
#  一台都看不到。这个接口把「主机 SRS 客户端」和「各从机 agent 的观众」
#  合成一份列表交给页面。
#
#  为什么要有缓存（关键）：
#    页面每 1 秒调一次。如果每次都同步去问每台从机，一台从机卡住（agent
#    超时 6 秒）就会把这一轮拖死、页面数字停住不动。所以：
#      * 结果整体缓存 1 秒（TTL），TTL 内重复请求直接吃缓存；
#      * 刷新时给每台从机一个**独立锁**，并发请求不会对同一台从机重复打，
#        也不会因为某台慢而压在别的从机身上；
#      * 调从机的超时压到 1.5 秒，整轮刷新最坏 ≈ 主机 API + 1.5 秒。
#  另外：任何从机出问题（404 / 连不上 / ok=false）都**不影响**接口本身，
#  仍返回 200 和主机自己的客户端，只在 edges 里标注 ok=false。
# ============================================================
CLIENTS_CACHE_TTL = 1.0            # 秒。页面 1 秒一刷，缓存 1 秒刚好"每刷一次新一次"
EDGE_VIEWERS_TIMEOUT = 1.5         # 秒。从机 agent 的调用超时（默认 6 秒太长）
EDGE_VIEWERS_PATH = '/viewers'     # 从机 agent 的观众列表接口（另一个同事在加）

_clients_cache = {'ts': 0.0, 'clients': [], 'edges': []}
_clients_cache_lock = threading.Lock()   # 保证同一时刻只有一轮刷新在跑

# 每台从机一把独立锁：同一台从机不会被并发重复请求，
# 某台慢也不会阻塞别的从机的请求（它们各自并发出去）。
_edge_locks = {}
_edge_locks_guard = threading.Lock()


def _edge_lock(ip):
    key = str(ip or '')
    with _edge_locks_guard:
        lk = _edge_locks.get(key)
        if lk is None:
            lk = threading.Lock()
            _edge_locks[key] = lk
        return lk


def _edge_ok_flag(res):
    """判断从机返回体算不算"成功"。

    agent 约定是 {"ok": true, "viewers": [...]}；
    但为了不让"没有 ok 字段 / 直接返回数组"这类实现差异把功能整个打死，
    这里宽松一点：ok 不为 False、且能给出一份 viewers 列表，就算成功。
    """
    if isinstance(res, list):
        return True
    if not isinstance(res, dict):
        return False
    if res.get('ok') is False:
        return False
    return isinstance(res.get('viewers'), list)


def _edge_viewers_error(res):
    if isinstance(res, dict):
        return str(res.get('message') or res.get('msg') or res.get('error') or '') or '从机返回 ok=false'
    return '从机返回格式不对'


def _edge_viewers_raw(edge):
    """问一台从机要观众列表。返回 (ok, viewers 列表, 错误说明)。

    这是**唯一**直接调从机的地方：单测注入假 _edge_call 即可完全离线验证。
    """
    ok, res = _edge_call(edge, EDGE_VIEWERS_PATH, timeout=EDGE_VIEWERS_TIMEOUT)
    if not ok:
        return False, [], str(res)
    if not _edge_ok_flag(res):
        return False, [], _edge_viewers_error(res)
    viewers = res if isinstance(res, list) else res.get('viewers')
    return True, list(viewers or []), ''


def _edge_viewers(edge):
    """带独立锁的 _edge_viewers_raw：同一台从机不会被并发重复请求。"""
    ip = edge.get('ip')
    with _edge_lock(ip):
        return _edge_viewers_raw(edge)


def _clients_from_srs():
    """读主机 SRS 的客户端列表（原样返回，只做解析，不动字段）。"""
    import json
    import urllib.request
    with urllib.request.urlopen(SRS_API + '/api/v1/clients/?count=99999', timeout=3) as resp:
        data = json.loads(resp.read().decode('utf-8', 'replace'))
    if isinstance(data, dict) and data.get('code') not in (None, 0):
        raise RuntimeError('SRS API code=%s' % data.get('code'))
    if isinstance(data, dict):
        clients = data.get('clients')
    elif isinstance(data, list):
        clients = data
    else:
        clients = None
    if not isinstance(clients, list):
        raise RuntimeError('SRS API 返回里没有 clients 列表')
    return clients


def _collect_one_edge(edge):
    """收集一台从机的观众。返回 (viewers 列表, edges 状态项)。

    三种异常（404 / 连不上 / ok=false）都在这里被吸收成 ok=false，
    不会往外抛，也不会让 /control/clients 失败。
    """
    line = str(edge.get('line') or '')
    name = edge.get('name') or ''
    status = {'ip': edge.get('ip'), 'line': line, 'name': name, 'ok': False, 'count': 0}
    try:
        ok, viewers, err = _edge_viewers(edge)
    except Exception as exc:                       # 兜底：任何意外都只记一次失败
        ok, viewers, err = False, [], str(exc)
    if not ok:
        status['message'] = err or '连不上'
        return [], status
    out = []
    for v in viewers:
        if not isinstance(v, dict):
            continue
        item = dict(v)
        # 从机返回里没有 publish 字段 —— 补上，让前端按「观看」处理
        # （前端就是靠 publish === false 认观众的）。
        item['publish'] = False
        item['source'] = 'edge'
        # 这台观众在哪台从机上：前端点「踢出」时要把请求发到这台（见 /control/edge/action 的 kick）
        item['edge_ip'] = edge.get('ip')
        if not item.get('line'):
            item['line'] = line
        if not item.get('name'):
            item['name'] = name
        # ip_source 若从机带了一并透传（前端据此标注「日志推断」）
        out.append(item)
    status['ok'] = True
    status['count'] = len(out)
    return out, status


def _is_loopback_ip(ip):
    s = str(ip or '').strip().lower()
    return (not s) or s.startswith('127.') or s in ('::1', 'localhost') or s.startswith('::ffff:127.')


# 主机观众的**真实地址**（2026-10-21 用户报"控制台全是 127.0.0.1"）：
# 观众拉流走的是 nginx 的 /live/，nginx 再反代给回环上的 SRS —— SRS 眼里每个人都是
# 127.0.0.1（实测给 SRS 发 X-Real-IP 它也不认）。所以真实地址只能从播放器每 3 秒一次的
# /streamstatus 探测里拿（那个请求经过 nginx，带着 X-Real-IP）。
# 这里只存"最近谁探测过"，用来给列表里的 127.0.0.1 换上真地址；对不上就老实留 127.0.0.1。
_viewer_seen = {}          # ip -> 最后一次探测的时间
_viewer_seen_lock = threading.Lock()
VIEWER_SEEN_TTL = 15.0     # 超过这么久没探测 = 页面已经关了


def _note_viewer_ip(ip):
    s = str(ip or '').strip()
    if _is_loopback_ip(s):
        return
    now = time.time()
    with _viewer_seen_lock:
        _viewer_seen[s] = now
        # 顺手清掉过期的，别让这个字典越滚越大
        if len(_viewer_seen) > 200:
            for k, ts in list(_viewer_seen.items()):
                if now - ts > VIEWER_SEEN_TTL:
                    _viewer_seen.pop(k, None)


def _fill_master_viewer_ips(clients, edges):
    """把主机观众的 127.0.0.1 换成页面探测到的真实地址。

    只动"主机的观看客户端"（source=master、非推流、非从机回源）；
    地址不够分时，剩下的保持 127.0.0.1 并标 ip_source='srs'（宁可不猜）。
    从机自己的地址不参与（它们是回源/心跳，不是人）。
    """
    edge_ips = set(str(e.get('ip') or '') for e in (edges or []))
    now = time.time()
    with _viewer_seen_lock:
        cands = [(ip, ts) for ip, ts in _viewer_seen.items()
                 if now - ts <= VIEWER_SEEN_TTL and ip not in edge_ips]
    cands.sort(key=lambda kv: kv[1], reverse=True)
    pool = [ip for ip, _ in cands]
    used = 0
    for c in clients:
        if c.get('source') != 'master':
            continue
        if c.get('publish') is not False or c.get('role') == 'edge_pull':
            continue
        if not _is_loopback_ip(c.get('ip')):
            continue
        if used < len(pool):
            c['ip'] = pool[used]
            c['ip_source'] = 'page'      # 来自播放器的探测（不是 SRS）
            used += 1
        else:
            c['ip_source'] = 'srs'       # 拿不到真地址，界面上照实标


def _refresh_clients_cache():
    """刷新一期缓存：主机 SRS + 各从机（并发、各自独立锁），结果写进 _clients_cache。"""
    edges = _edges_load().get('edges') or []

    master_clients = []
    master_error = ''
    try:
        master_clients = _clients_from_srs()
    except Exception as exc:
        master_error = str(exc)

    clients = []
    for c in master_clients:
        if not isinstance(c, dict):
            continue
        item = dict(c)                  # 原样复制：字段一个都不动（排序/速率/踢人都靠它们）
        item['source'] = 'master'
        # 从机回源（2026-10-17 用户指出的那条 192.168.1.5）：
        # 主机 SRS 里那条 **rtmp-play** 不是观众，是**从机在拉这一路流**。
        # 标成 role=edge_pull，界面据此显示"从机"、置顶（仅次于推流）、且不算进在线观众。
        ctype = str(item.get('type') or '').lower()
        if 'rtmp-play' in ctype:
            item['role'] = 'edge_pull'
            hit = _edge_find({'edges': edges}, str(item.get('ip') or ''))
            if hit:
                item['edge_line'] = str(hit.get('line') or '')
                item['edge_name'] = hit.get('name') or ''
        clients.append(item)

    edge_status = []
    if edges:
        # 每台从机起一个线程（各自独立锁、独立 1.5 秒超时）：
        # 一台离线不会拖住另一台，整轮耗时 ≈ 最慢的那一台，而不是累加。
        results = [None] * len(edges)

        def _work(i, e):
            try:
                results[i] = _collect_one_edge(e)
            except Exception as exc:                    # pragma: no cover
                results[i] = ([], {'ip': e.get('ip'), 'line': str(e.get('line') or ''),
                                   'name': e.get('name') or '', 'ok': False, 'count': 0,
                                   'message': str(exc)})

        threads = []
        for i, e in enumerate(edges):
            t = threading.Thread(target=_work, args=(i, e), daemon=True)
            t.start()
            threads.append(t)
        deadline = time.time() + EDGE_VIEWERS_TIMEOUT + 2.0
        for t in threads:
            t.join(max(0.0, deadline - time.time()))
        for i, e in enumerate(edges):
            if results[i] is None:
                results[i] = ([], {'ip': e.get('ip'), 'line': str(e.get('line') or ''),
                                   'name': e.get('name') or '', 'ok': False, 'count': 0,
                                   'message': '超时未返回'})
            vs, st = results[i]
            clients.extend(vs)
            edge_status.append(st)

    _fill_master_viewer_ips(clients, edges)
    info = {'ok': True, 'clients': clients, 'edges': edge_status}
    if master_error:
        # 主机 SRS 读不到时仍返回 ok:true（页面不该白屏），但把原因带上便于排查
        info['master_error'] = master_error
    _clients_cache['ts'] = time.time()
    _clients_cache['clients'] = clients
    _clients_cache['edges'] = edge_status
    _clients_cache['info'] = info
    return info


def _clients_info_cached():
    """带 1 秒 TTL 的取数。TTL 内直接返回缓存；刷新失败则退回上一期缓存。"""
    now = time.time()
    with _clients_cache_lock:
        cached = _clients_cache.get('info')
        if cached and (now - _clients_cache.get('ts', 0.0)) < CLIENTS_CACHE_TTL:
            return cached
        try:
            return _refresh_clients_cache()
        except Exception as exc:                    # pragma: no cover
            if cached:
                return cached
            return {'ok': True, 'clients': [], 'edges': [],
                    'master_error': '取数失败：%s' % exc}


@app.route('/control/clients', methods=['GET', 'OPTIONS'])
def control_clients():
    """主机 SRS 客户端 ∪ 各从机观众的合并列表。要登录（由 nginx 注入内部令牌）。

    返回 {"ok": true, "clients": [...], "edges": [...]}
      * 主机客户端原样返回 + source=master；
      * 从机观众 + source=edge、line、name、publish=false、ip_source（若有）；
      * edges 是每台从机的采集状态（ok/count/message），前端据此提示离线。
    """
    if request.method == 'OPTIONS':
        return '', 200
    if not _token_ok():
        return jsonify({'ok': False, 'message': '无权限'}), 403
    return jsonify(_clients_info_cached())


if __name__ == '__main__':
    # 观看统计：起一个后台线程，每 30 秒采一次样（有推流就记这一场）。
    # 放在 __main__ 里，避免被别的程序 import 时意外起线程。
    if stats is not None:
        try:
            stats.start_recorder()
            app.logger.warning("stats recorder started (interval=%ss)", stats.SAMPLE_INTERVAL)
        except Exception as e:
            app.logger.error("stats recorder not started: %s", e)

    # 只监听回环地址：
    #   SRS 与 nginx 都用 host 网络，与宿主机共享 loopback，
    #   因此它们都能访问 127.0.0.1:5000，而局域网访问不到。
    # 敏感接口另有内部令牌保护（见文件开头的 INTERNAL_TOKEN 说明）。
    app.run(host='127.0.0.1', port=__AUTH_PORT__, debug=False)
