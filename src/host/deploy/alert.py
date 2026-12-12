#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
告警通知模块 —— 发邮件 / 企业微信机器人 / 自动定时检查。

几种用法：
  1) 作为模块被 auth.py 导入（/control/alert 三个接口读配置/存配置/发测试，
     以及 /control/alert/check「立即检查一次」）；
  2) 作为命令行工具（服务器本机自测用）：
       python3 /opt/live/alert.py check
       python3 /opt/live/alert.py watch
       python3 /opt/live/alert.py send-test email
       python3 /opt/live/alert.py send-test wecom
  watch 是"自动触发"的入口：由 systemd 定时器每分钟调一次，检查
  直播服务（srs / nginx 容器、srs-auth 服务）和磁盘使用率，**只在发现异常时**
  发通知（恢复正常不发信，只在告警日志里留痕），并带三重界限防封号：
    ① 连续 2 次异常才当真（去抖）；
    ② 同一问题 30 分钟内最多 1 封（冷却）；
    ③ 每天最多 6 封，到顶即停（每日上限，跨天清零）。
  默认不启用：alert.conf 里 autotrigger.enabled 为 false 时，watch
  只打印"未启用"就退出，不查、不发、不建状态文件。用户在网页「告警」
  页签打开开关后才会真正工作。

配置存 /opt/live/alert.conf（JSON，权限 600，属主跟随 /opt/live 的属主 ——
和 webpass.txt 同一套规矩：root 写过的文件要还回服务用户的属主，否则
服务进程读不到，会"悄悄退回默认值"骗人，见运维文档坑 17）。
自动触发的进度（上一轮状态 / 冷却 / 当日计数）存 /opt/live/alert-watch.state，
同样是 600、属主跟随目录；这个文件丢了也没关系（按"一切正常"重新开始）。

安全约定：
  - 授权密码 / 机器人网址只写本地文件，接口回传时只给掩码和"已设置"布尔；
  - 网页上保存时，这两项"留空 = 不修改"，避免密码在页面间来回传。
"""

import json
import os
import re
import socket
import smtplib
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONF_FILE = os.path.join(APP_DIR, 'alert.conf')

# 自动触发的进度文件（上一轮状态 / 冷却 / 当日计数）。与 alert.conf 分开：
# conf 是用户配置，这个是"自动触发的进度"，丢了就当"一切正常"重新开始。
# 权限 600、属主跟随目录 —— 同坑 17 的规矩。
WATCH_STATE_FILE = os.path.join(APP_DIR, 'alert-watch.state')

# 告警活动日志：记录"谁发的（系统自动 / 网页手动）、发了什么、走哪个渠道、结果"。
# 为什么需要它：自动触发是 systemd 定时器跑的，**不经过 nginx**，
# 所以从 nginx 日志翻译出来的「操作记录」根本看不到它。service-control.py
# 会把本文件的内容一并汇进「操作记录」。
ALERT_LOG_FILE = os.path.join(APP_DIR, 'alert.log')
ALERT_LOG_MAX = 500          # 最多留 500 条；超过后只留最新 400 条

CHANNELS = ('email', 'wecom', 'feishu')

# 自动触发（定时检查，只在状态变化时发信）的默认参数。
# 三重界限（用户核心要求：防止死循环发邮件导致 163 封号）：
#   1) debounce=2      连续 2 次都异常才算异常（去抖，瞬时抖动不发信）
#   2) cooldown=30min  同一问题在 30 分钟内最多发 1 封（转折各一封，反复抖也只 1 封）
#   3) daily_max=6     每天总共最多发 6 封（到顶即停，当天不再发）
# 这些只决定"要不要发、发几条"，实际发信渠道仍是 email / wecom。
DEFAULTS = {
    'email': {
        'enabled': False,
        'smtp_server': 'smtp.example.com',
        'smtp_port': 465,
        'sender': '',
        'auth_pass': '',
        'recipients': '',        # 老字段：逗号分隔（保留兼容，新逻辑会同步成它）
        'recipients_list': [],   # 2026-11-26 新：收件人列表 [{name, addr, enabled}]
    },
    'wecom': {
        'enabled': False,
        'webhook_url': '',       # 老字段：单个地址（保留兼容，新逻辑会同步成第一个可用机器人）
        'bots': [],              # 2026-11-26 新：机器人列表 [{name, url, enabled}]
    },
    'feishu': {
        'enabled': False,
        'webhook_url': '',
        'bots': [],
    },
}

# ============ 自动触发参数（网页「告警」页签里能改）============
AUTOTRIGGER_DEFAULTS = {
    # 总开关：默认关。开了它，定时检查才会真正跑（定时器本身一直在，但没开就不检查不发送）。
    # 用户明确担心封号，所以这条默认关，等他确认无误后再自己打开。
    'enabled': False,
    # 服务停机类：srs 容器 / srs-nginx 容器 / srs-auth 服务
    'service_check': True,
    # 从机（边缘节点）在线状态（2026-10-22 用户要求：从机掉线要记录、要发消息）
    'edge_check': True,
    # 磁盘类：根分区 / opt/live 挂载点使用率
    'disk_check': True,
    'disk_threshold_pct': 90,   # 磁盘使用率超过这个值告警
    'cooldown_minutes': 30,     # 同一问题 30 分钟内最多 1 封（防反复抖）
    'daily_max': 6,             # 每天最多 6 封（到顶即停，防封号）
}

# 网页允许改的字段（白名单：多传的字段一律忽略）
EMAIL_FIELDS = ('enabled', 'smtp_server', 'smtp_port', 'sender', 'recipients',
                'auth_pass', 'recipients_list')
WECOM_FIELDS = ('enabled', 'webhook_url', 'bots')
FEISHU_FIELDS = ('enabled', 'webhook_url', 'bots')
AUTOTRIGGER_FIELDS = ('enabled', 'service_check', 'edge_check', 'disk_check',
                      'disk_threshold_pct', 'cooldown_minutes', 'daily_max')


def _now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


# ============================================================================
#  多地址支持（2026-11-26 加）
#  背景：用户要求邮件的收件人和机器人可以像"频道"一样加很多个。
#  设计原则（投产系统，必须向后兼容）：
#    - 老字段 recipients（逗号串）/ webhook_url（单个）**继续有效**；
#    - 新字段 recipients_list / bots 是列表；
#    - 读到老配置时自动在内存里"升级"成列表，**不写盘**；下次在网页保存时才落盘；
#    - 发送时只发给列表里 enabled=True 的项。
# ============================================================================
_EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
_BOT_URL_PREFIX = ('http://', 'https://')


def _norm_email_list(items):
    """清洗收件人列表：支持 ["a@x.com"] 和 [{"name","addr","enabled"}] 两种写法。"""
    out = []
    for it in (items or []):
        if isinstance(it, str):
            name, addr = '', it.strip()
        elif isinstance(it, dict):
            name = str(it.get('name') or '').strip()
            addr = str(it.get('addr') or '').strip()
        else:
            continue
        if not addr or not _EMAIL_RE.match(addr):
            continue
        enabled = bool(it.get('enabled', True)) if isinstance(it, dict) else True
        out.append({'name': name, 'addr': addr, 'enabled': enabled})
    return out


def _norm_bot_list(items):
    """清洗机器人列表：支持 ["https://..."] 和 [{"name","url","enabled"}] 两种写法。"""
    out = []
    for it in (items or []):
        if isinstance(it, str):
            name, url = '', it.strip()
        elif isinstance(it, dict):
            name = str(it.get('name') or '').strip()
            url = str(it.get('url') or '').strip()
        else:
            continue
        if not url or not url.startswith(_BOT_URL_PREFIX):
            continue
        enabled = bool(it.get('enabled', True)) if isinstance(it, dict) else True
        out.append({'name': name, 'url': url, 'enabled': enabled})
    return out


def _normalize_targets(cfg):
    """把老配置升级成列表（只在内存里，不写盘）。返回 cfg 本身。"""
    e = cfg.get('email') or {}
    if not e.get('recipients_list'):
        raw = [x.strip() for x in str(e.get('recipients') or '').split(',') if x.strip()]
        e['recipients_list'] = _norm_email_list(raw)
    for ch in ('wecom', 'feishu'):
        c = cfg.get(ch) or {}
        if not c.get('bots'):
            url = str(c.get('webhook_url') or '').strip()
            c['bots'] = _norm_bot_list([url] if url else [])
    return cfg


def _enabled_emails(cfg):
    """当前启用中的收件人地址列表。"""
    return [t['addr'] for t in (cfg.get('recipients_list') or [])
            if t.get('enabled') and t.get('addr')]


def _enabled_bots(cfg):
    """当前启用中的机器人列表（每项含 name/url）。"""
    return [t for t in (cfg.get('bots') or [])
            if t.get('enabled') and t.get('url')]


def _sync_legacy_fields(channel, cfg):
    """列表改完后同步老字段，保证老代码/老页面读到的还是对的。"""
    if channel == 'email':
        c = cfg['email']
        c['recipients'] = ', '.join(_enabled_emails(c))
    elif channel in ('wecom', 'feishu'):
        c = cfg[channel]
        bots = _enabled_bots(c)
        c['webhook_url'] = bots[0]['url'] if bots else ''


def load_config():
    """读配置并补齐默认字段。文件不存在/解析不了 -> 全部走默认（停用）。"""
    raw = {}
    if os.path.exists(CONF_FILE):
        try:
            with open(CONF_FILE, 'r', encoding='utf-8') as fh:
                raw = json.loads(fh.read()) or {}
        except Exception:
            raw = {}
    cfg = {}
    for ch in CHANNELS:
        sub = raw.get(ch) or {}
        merged = dict(DEFAULTS[ch])
        for k in merged:
            if k in sub and sub[k] is not None:
                merged[k] = sub[k]
        cfg[ch] = merged
    # 自动触发参数（独立于两个发送渠道）
    at = raw.get('autotrigger') or {}
    merged_at = dict(AUTOTRIGGER_DEFAULTS)
    for k in merged_at:
        if k in at and at[k] is not None:
            merged_at[k] = at[k]
    cfg['autotrigger'] = merged_at
    return _normalize_targets(cfg)


def _merge_bots(current, incoming):
    """合并网页传来的机器人列表。

    网页上**看不到**已有的 Webhook 网址（只给掩码），所以改名字/启停时
    传上来的是 {"keep": true, "index": i, "name": ..., "enabled": ...}。
    这里按 index 从旧配置里把 url 取回来，避免"一保存就把网址冲掉"。
    """
    out = []
    for pos, it in enumerate(incoming or []):
        if isinstance(it, dict) and it.get('keep'):
            try:
                base = current[int(it.get('index', pos))]
            except (IndexError, ValueError, TypeError):
                continue
            if not (base or {}).get('url'):
                continue
            out.append({'name': str(it.get('name') or base.get('name') or '').strip(),
                        'url': base.get('url'),
                        'enabled': bool(it.get('enabled', True))})
        else:
            out.extend(_norm_bot_list([it]))
    return out


def save_config(channel, fields):
    """合并保存某个渠道的配置。敏感项（授权密码/机器人网址）留空 = 不修改。

    返回 (ok, message)。
    """
    if channel == 'autotrigger':
        return save_autotrigger(fields)
    if channel not in CHANNELS:
        return False, '未知的告警渠道'
    if channel == 'email':
        allowed = EMAIL_FIELDS
    elif channel == 'feishu':
        allowed = FEISHU_FIELDS
    else:
        allowed = WECOM_FIELDS
    cfg = load_config()
    cur = cfg[channel]

    for k, v in (fields or {}).items():
        if k not in allowed:
            continue
        if k == 'enabled':
            cur['enabled'] = bool(v)
        elif k == 'recipients_list':
            # 2026-11-26 新：收件人列表（数组）。传了就以它为准。
            cur['recipients_list'] = _norm_email_list(v if isinstance(v, list) else [])
        elif k == 'bots':
            # 2026-11-26 新：机器人列表（数组）。传了就以它为准。
            # 已有的项只改名字/启停时带 keep=True，按 index 保留原网址（见 _merge_bots）。
            cur['bots'] = _merge_bots(cur.get('bots') or [],
                                      v if isinstance(v, list) else [])
        elif k == 'smtp_port':
            try:
                cur['smtp_port'] = int(v)
            except Exception:
                return False, '端口必须是数字'
            if not (1 <= cur['smtp_port'] <= 65535):
                return False, '端口必须在 1-65535 之间'
        elif k in ('auth_pass', 'webhook_url'):
            # 敏感项：空字符串 = 不修改（保留旧的）
            val = str(v or '').strip()
            if val:
                cur[k] = val
        else:
            cur[k] = str(v or '').strip()

    # 列表与老字段保持一致（老页面/老代码读 recipients、webhook_url 也不会错）
    _sync_legacy_fields(channel, cfg)
    if not _write_config(cfg):
        return False, '写入配置文件失败'
    return True, '已保存'


def save_autotrigger(fields):
    """合并保存自动触发参数。数值项做范围校验，防止把界限设成 0（失去保护）或负数。"""
    cfg = load_config()
    at = cfg.get('autotrigger') or dict(AUTOTRIGGER_DEFAULTS)
    for k, v in (fields or {}).items():
        if k not in AUTOTRIGGER_FIELDS:
            continue
        if k in ('enabled', 'service_check', 'disk_check'):
            at[k] = bool(v)
        elif k == 'disk_threshold_pct':
            try:
                val = int(v)
            except Exception:
                return False, '磁盘阈值必须是数字'
            if not (1 <= val <= 100):
                return False, '磁盘阈值要在 1-100 之间'
            at[k] = val
        elif k == 'cooldown_minutes':
            try:
                val = int(v)
            except Exception:
                return False, '冷却分钟数必须是数字'
            if val < 1:
                return False, '冷却分钟数至少是 1'
            at[k] = val
        elif k == 'daily_max':
            try:
                val = int(v)
            except Exception:
                return False, '每日上限必须是数字'
            if val < 1:
                return False, '每日上限至少是 1'
            at[k] = val
        else:
            at[k] = str(v or '').strip()
    cfg['autotrigger'] = at
    if not _write_config(cfg):
        return False, '写入配置文件失败'
    return True, '已保存'


def _write_config(cfg):
    tmp = CONF_FILE + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(cfg, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, CONF_FILE)
        os.chmod(CONF_FILE, 0o600)
        # 坑 17：以 root 写的文件要还回"所在目录的属主"，
        # 否则以普通用户跑的鉴权服务读不到，配置会"悄悄失效"。
        try:
            st = os.stat(APP_DIR)
            os.chown(CONF_FILE, st.st_uid, st.st_gid)
        except Exception:
            pass
        return True
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False


def _mask(secret):
    """打码：空返回空串，非空只留后 4 位，前面用星号。"""
    s = str(secret or '')
    if not s:
        return ''
    if len(s) <= 4:
        return '****'
    return '*' * min(len(s) - 4, 12) + s[-4:]


def public_view():
    """给网页展示用的配置视图：密码/网址只给掩码和"已设置"标记。"""
    cfg = load_config()
    out = {}
    for ch in CHANNELS:
        c = cfg[ch]
        v = dict(c)
        if ch == 'email':
            v['auth_pass'] = _mask(c.get('auth_pass'))
            v['auth_set'] = bool(c.get('auth_pass'))
            # 收件人列表：邮箱地址本身不算机密，原样给网页（不 enabled 的也返回，方便勾选）
            v['recipients_list'] = [dict(t) for t in (c.get('recipients_list') or [])]
        else:
            v['webhook_url'] = _mask(c.get('webhook_url'))
            v['webhook_set'] = bool(c.get('webhook_url'))
            # 机器人：网址是机密（谁拿到都能往群里发消息），只给掩码 + 名称/启用
            v['bots'] = [{'name': t.get('name') or '',
                          'enabled': bool(t.get('enabled')),
                          'url_set': bool(t.get('url')),
                          'url_masked': _mask(t.get('url'))}
                         for t in (c.get('bots') or [])]
        out[ch] = v
    # 自动触发参数：没有密钥，直接返回
    out['autotrigger'] = dict(cfg.get('autotrigger') or {})
    return out


def send_email(cfg, subject, body, only=None):
    """发一封邮件。配置不完整或发送失败会抛异常（由上层转成友好文案）。

    only：只发给这一个地址（点某一行的"测试"时用）；None = 发给所有启用中的收件人。
    """
    server = (cfg.get('smtp_server') or '').strip()
    sender = (cfg.get('sender') or '').strip()
    auth_pass = (cfg.get('auth_pass') or '').strip()
    if not server or not sender or not auth_pass:
        raise ValueError('邮箱告警没配置完整：SMTP 服务器 / 发件邮箱 / 授权密码都要填')
    if only:
        recipients = [str(only).strip()]
    else:
        recipients = _enabled_emails(cfg)
        if not recipients:
            # 兜底：老配置里可能只有逗号串
            recipients = [r.strip() for r in str(cfg.get('recipients') or '').split(',') if r.strip()]
    if not recipients:
        raise ValueError('还没有填收件人邮箱')

    msg = MIMEText(body, 'plain', 'utf-8')
    msg['Subject'] = Header(subject, 'utf-8')
    msg['From'] = formataddr((str(Header('直播系统告警', 'utf-8')), sender))
    msg['To'] = ', '.join(recipients)
    msg['Date'] = formatdate(localtime=True)

    smtp = smtplib.SMTP_SSL(server, int(cfg.get('smtp_port') or 465), timeout=15)
    try:
        smtp.login(sender, auth_pass)
        smtp.sendmail(sender, recipients, msg.as_string())
    finally:
        try:
            smtp.quit()
        except Exception:
            pass


def _post_bot(url, payload_obj):
    """往机器人 webhook POST 一段 JSON，返回解析后的响应。"""
    payload = json.dumps(payload_obj, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(url, data=payload,
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode('utf-8'))


def send_wecom_url(url, content):
    """往指定企业微信群机器人地址发一条文本消息。失败会抛异常。"""
    if not (url or '').strip():
        raise ValueError('企业微信机器人还没配置（缺 Webhook 网址）')
    data = _post_bot(url.strip(), {'msgtype': 'text', 'text': {'content': content}})
    if data.get('errcode', 0) != 0:
        raise ValueError('企业微信返回错误：%s' % data.get('errmsg', '未知'))


def send_feishu_url(url, content):
    """往指定飞书群机器人地址发一条文本消息。失败会抛异常。

    飞书的报文格式与企业微信不同：{"msg_type":"text","content":{"text":...}}，
    成功时代码在 code / StatusCode（0 表示成功）。
    """
    if not (url or '').strip():
        raise ValueError('飞书机器人还没配置（缺 Webhook 网址）')
    data = _post_bot(url.strip(), {'msg_type': 'text', 'content': {'text': content}})
    code = data.get('code', data.get('StatusCode', 0))
    if code != 0:
        raise ValueError('飞书返回错误：%s' % (data.get('msg') or data.get('StatusMessage') or '未知'))


def send_wecom(cfg, content):
    """兼容老调用：往第一个启用中的企业微信机器人发。"""
    bots = _enabled_bots(cfg)
    url = bots[0]['url'] if bots else str(cfg.get('webhook_url') or '').strip()
    send_wecom_url(url, content)


def send_feishu(cfg, content):
    """兼容老调用：往第一个启用中的飞书机器人发。"""
    bots = _enabled_bots(cfg)
    url = bots[0]['url'] if bots else str(cfg.get('webhook_url') or '').strip()
    send_feishu_url(url, content)


def _target_index(target):
    """把网页传来的 target 解析成列表下标；没有/不合法返回 None。"""
    if not isinstance(target, dict):
        return None
    try:
        idx = int(target.get('index'))
    except (TypeError, ValueError):
        return None
    return idx if idx >= 0 else None


def send_test(channel, operator='', target=None):
    """发一条测试通知（用当前已保存的配置）。成功返回提示文案。

    operator：网页上点【发测试】的那个人（记进告警日志，用来与"系统自动发"区分）。
    target：{"index": N} —— 只测列表里的第 N 个；不传 = 测全部启用中的地址
            （2026-11-26 多地址支持：每行可以单独"测试这个"，不用一次炸全群）。
    """
    cfg = load_config()[channel]
    idx = _target_index(target)

    if channel == 'email':
        subject = '【直播系统】告警测试'
        body = (
            '这是一封测试邮件。\n'
            '看到它，说明服务器能把"告警邮件"发出来了。\n'
            '时间：%s\n'
            '（此邮件由直播系统的告警模块发出，无需回复）' % _now()
        )
        lst = cfg.get('recipients_list') or []
        only = None
        if idx is not None and 0 <= idx < len(lst):
            only = lst[idx].get('addr') or None
        who = only or (', '.join(_enabled_emails(cfg)) or (cfg.get('recipients') or '').strip() or '(未填收件人)')
        detail = '测试邮件（主题：%s；收件人：%s）' % (subject, who)
        try:
            send_email(cfg, subject, body, only=only)
        except Exception as e:
            log_event('user', 'test', detail,
                      result='发送失败：%s' % friendly_message(e), operator=operator)
            raise
        log_event('user', 'test', detail, sent=['email'], result='已发出', operator=operator)
        return '测试邮件已发出，请到收件箱查收（注意垃圾箱）'

    # 企业微信 / 飞书：可以只测某一个机器人，也可以一次测全部启用中的
    bots = cfg.get('bots') or []
    picked = []
    if idx is not None and 0 <= idx < len(bots):
        picked = [bots[idx]]
    else:
        picked = _enabled_bots(cfg)
        if not picked and (cfg.get('webhook_url') or '').strip():
            picked = [{'name': '', 'url': cfg['webhook_url'].strip(), 'enabled': True}]
    if not picked:
        raise ValueError('%s机器人还没配置（先在列表里添加一个）' %
                         ('企业微信' if channel != 'feishu' else '飞书'))
    text = '【直播系统】告警测试\n看到这条消息，说明%s机器人配好了。\n时间：%s' % (
        '飞书' if channel == 'feishu' else '企业微信', _now())
    errors, ok_names = [], []
    for b in picked:
        try:
            if channel == 'feishu':
                send_feishu_url(b.get('url'), text)
            else:
                send_wecom_url(b.get('url'), text)
            ok_names.append(b.get('name') or '默认机器人')
        except Exception as e:
            errors.append('%s：%s' % (b.get('name') or '默认机器人', friendly_message(e)))
    who = '、'.join(ok_names) or '、'.join(b.get('name') or '默认机器人' for b in picked)
    detail = '测试消息（%s机器人：%s）' % ('飞书' if channel == 'feishu' else '企业微信', who)
    if errors:
        log_event('user', 'test', detail,
                  result='部分/全部失败：%s' % '；'.join(errors), operator=operator)
        raise ValueError('；'.join(errors))
    log_event('user', 'test', detail, sent=[channel], result='已发出', operator=operator)
    return '测试消息已发出，请查看%s' % ('飞书' if channel == 'feishu' else '企业微信')


def friendly_message(exc):
    """把底层异常翻译成人话。"""
    if isinstance(exc, socket.timeout):
        return '连不上对方服务器（网络不通，或 465 发送端口被网络策略挡了）'
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return '发信账号或授权密码不对（163 要求用"授权密码"，不是登录密码）'
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return '收件人地址被邮件服务器拒绝了，请检查收件人邮箱'
    if isinstance(exc, smtplib.SMTPServerDisconnected):
        return '邮件服务器断开了连接'
    if isinstance(exc, urllib.error.URLError):
        return '连不上企业微信（检查网络，或网址是否完整）'
    if isinstance(exc, ValueError):
        return str(exc)
    return '发送失败：%s' % exc


# ============================================================
#  自动触发：定时检查，只在状态变化时发信（带三重界限防封号）
# ============================================================

# 默认认为"正常"的探测项。key 是稳定标识（写进状态文件找得到）。
SERVICE_CHECKS = (
    ('srs', 'SRS 推流服务'),
    ('nginx', '网页服务(nginx)'),
    ('auth', '登录鉴权服务'),
)
DISK_PATHS = (('/', '系统盘'), ('/opt/live', '安装目录'))
# 录制目录（单独一项检查，见 collect_health 里的说明）
RECORD_DIR = '/opt/live/records'


def _today():
    return datetime.now().strftime('%Y-%m-%d')


def load_watch_state():
    raw = {}
    try:
        if os.path.exists(WATCH_STATE_FILE):
            with open(WATCH_STATE_FILE, 'r', encoding='utf-8') as fh:
                raw = json.loads(fh.read()) or {}
    except Exception:
        raw = {}
    state = {
        'issues': raw.get('issues') or {},
        'daily': raw.get('daily') or {'date': _today(), 'email': 0, 'wecom': 0, 'feishu': 0},
    }
    return state


def save_watch_state(state):
    tmp = WATCH_STATE_FILE + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, WATCH_STATE_FILE)
        os.chmod(WATCH_STATE_FILE, 0o600)
        st = os.stat(APP_DIR)
        try:
            os.chown(WATCH_STATE_FILE, st.st_uid, st.st_gid)
        except Exception:
            pass
        return True
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False


def log_event(src, kind, detail, sent=None, result='', operator=''):
    """把一次告警活动追加进 alert.log（一行一条 JSON，最多 ALERT_LOG_MAX 条）。

    src:  'system'（定时器自动触发）| 'user'（网页上手动点的）
    kind: 'fault'（发现异常）| 'recover'（恢复正常）| 'test'（测试）
    即使"没发出去"也要记（渠道没配、到了每日上限等）—— 用户明确要求
    "系统故障本身也得体现在日志里"。
    """
    rec = {
        't': _now(),
        'src': src,
        'kind': kind,
        'detail': str(detail or ''),
        'sent': list(sent or []),
        'result': str(result or ''),
        'operator': str(operator or ''),
    }
    try:
        lines = []
        if os.path.exists(ALERT_LOG_FILE):
            with open(ALERT_LOG_FILE, 'r', encoding='utf-8') as fh:
                lines = [ln for ln in fh.read().splitlines() if ln.strip()]
        lines.append(json.dumps(rec, ensure_ascii=False))
        if len(lines) > ALERT_LOG_MAX:
            lines = lines[-400:]
        tmp = ALERT_LOG_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            fh.write('\n'.join(lines) + '\n')
        os.replace(tmp, ALERT_LOG_FILE)
        os.chmod(ALERT_LOG_FILE, 0o600)
        st = os.stat(APP_DIR)
        try:
            os.chown(ALERT_LOG_FILE, st.st_uid, st.st_gid)
        except Exception:
            pass
        return True
    except Exception:
        return False


def read_log(limit=50):
    """读最近 limit 条告警活动（最新在最前面）。给 CLI 与「操作记录」用。"""
    recs = []
    try:
        if os.path.exists(ALERT_LOG_FILE):
            with open(ALERT_LOG_FILE, 'r', encoding='utf-8') as fh:
                for ln in fh.read().splitlines():
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        recs.append(json.loads(ln))
                    except Exception:
                        continue
    except Exception:
        return []
    return recs[-int(limit):][::-1]


def _run_cmd(cmd, timeout=15):
    try:
        p = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=timeout)
        return p.returncode, p.stdout.decode('utf-8', 'replace').strip()
    except Exception as e:
        return 1, str(e)


def _container_running(name):
    """容器是否在正常运行。容器不存在 / docker 不可用 -> 不算正常。"""
    rc, out = _run_cmd("docker inspect -f '{{.State.Running}}' %s 2>/dev/null || echo missing" % name)
    return out.strip() == 'true'


def _service_active(name):
    rc, out = _run_cmd("systemctl is-active %s 2>/dev/null || echo unknown" % name)
    return out.strip() == 'active'


def _disk_usage(path):
    """取某个路径所在分区的 (设备名, 使用率 0-100)。取不到返回 (None, -1)。

    为什么要返回设备名：/ 与 /opt/live 可能落在**同一个文件系统**上
    （本机就是，两个都显示 44%）。不区分设备就会把同一块盘报两遍，
    告警消息里出现重复行。按设备去重，同一块盘只报一次。
    """
    rc, out = _run_cmd("df -P '%s' 2>/dev/null | tail -1" % path)
    parts = out.split()
    if len(parts) >= 5:
        dev = parts[0]
        try:
            return dev, int(parts[4].rstrip('%'))
        except Exception:
            return dev, -1
    return None, -1


def _edges_snapshot():
    """读 edges.json，返回 [{ip, name, agent_port}]。读不到就返回空表。

    2026-10-22：用户报"从机掉线不记录、也不发消息"。从机不在主机的服务清单里，
    所以自动检查要单独 ping 每一台的 agent（/ping，2 秒超时，不要令牌）。
    """
    try:
        with open(os.path.join(APP_DIR, 'edges.json'), 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        out = []
        for e in (data.get('edges') or []):
            ip = str(e.get('ip') or '').strip()
            if not ip:
                continue
            out.append({'ip': ip,
                        'name': str(e.get('name') or '').strip() or ip,
                        'agent_port': int(e.get('agent_port') or 8890)})
        return out
    except Exception:
        return []


def _edge_online(edge, timeout=2.0):
    """ping 一台从机的 agent。连不上就返回 False（不抛异常）。"""
    url = 'http://%s:%s/ping' % (edge['ip'], edge['agent_port'])
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return 200 <= int(getattr(resp, 'status', 0) or 0) < 300
    except Exception:
        return False


def collect_health(at):
    """探测本轮各项健康。返回 [{key, title, ok, detail}]。"""
    readings = []
    if at.get('service_check', True):
        for key, title in SERVICE_CHECKS:
            if key == 'srs':
                ok = _container_running('srs')
                detail = '容器正常' if ok else '容器不在运行（或被 docker 清除）'
            elif key == 'nginx':
                ok = _container_running('srs-nginx')
                detail = '容器正常' if ok else '容器不在运行（或被 docker 清除）'
            else:
                ok = _service_active('srs-auth.service')
                detail = '服务正常' if ok else '服务没有运行'
            readings.append({'key': 'service:%s' % key, 'title': title,
                             'ok': ok, 'detail': detail})

    # 从机（边缘节点）：每台单独一项。掉线 → 记日志并发消息；恢复 → 只记日志（不发信）。
    if at.get('edge_check', True):
        for edge in _edges_snapshot():
            ok = _edge_online(edge)
            readings.append({
                'key': 'edge:%s' % edge['ip'],
                'title': '从机「%s」(%s)' % (edge['name'], edge['ip']),
                'ok': ok,
                'detail': ('在线' if ok else '连不上（agent 没有回应）'),
            })

    if at.get('disk_check', True):
        threshold = int(at.get('disk_threshold_pct') or 90)
        seen_dev = set()
        for path, label in DISK_PATHS:
            dev, pct = _disk_usage(path)
            # 同一个文件系统只报一次（/ 与 /opt/live 常常同盘）
            if dev is not None and dev in seen_dev:
                continue
            if dev is not None:
                seen_dev.add(dev)
            key = 'disk:%s' % path
            if pct < 0:
                readings.append({'key': key, 'title': '磁盘 %s(%s)' % (label, path),
                                 'ok': True, 'detail': '读取不到使用率（跳过本轮）'})
                continue
            ok = pct < threshold
            detail = '已用 %d%%' % pct if ok else '已用 %d%%（超过阈值 %d%%）' % (pct, threshold)
            readings.append({'key': key, 'title': '磁盘 %s(%s)' % (label, path),
                             'ok': ok, 'detail': detail})

        # 录制目录单独报一项（用户要求"录制盘满了要发邮件/上横幅"）。
        # 它常常和系统盘是同一块盘，所以**刻意不参与上面的按设备去重**，
        # 单独留一条更直观的（会与上面那条并成同一封邮件，不会多发）。
        if os.path.isdir(RECORD_DIR):
            _, rpct = _disk_usage(RECORD_DIR)
            if rpct >= 0:
                rok = rpct < threshold
                rdetail = ('已用 %d%%' % rpct) if rok else \
                    ('已用 %d%%（超过阈值 %d%%，录制可能写不进去）' % (rpct, threshold))
                readings.append({'key': 'disk:records',
                                 'title': '录制目录(%s)' % RECORD_DIR,
                                 'ok': rok, 'detail': rdetail})
    return readings


def decide_events(readings, state, at, now):
    """按"连续探测 N 次 + 状态变化"推进每个问题的状态机。

    返回 (events, new_state)。
    event: {key, kind: 'down'|'recovered', title, detail, ts}
    """
    debounce = max(1, int(at.get('debounce', 2) or 2))
    issues = state.setdefault('issues', {})
    events = []
    for r in readings:
        key = r['key']
        st = issues.setdefault(key, {'state': 'ok', 'bad_count': 0})
        cur = st.get('state', 'ok')
        if r['ok']:
            st['bad_count'] = 0
            if cur == 'bad':
                st['state'] = 'ok'
                events.append({'key': key, 'kind': 'recovered', 'title': r['title'],
                               'detail': r['detail'], 'ts': now})
        else:
            st['bad_count'] = int(st.get('bad_count', 0)) + 1
            if cur == 'bad':
                pass  # 已经报过异常，不再重复报
            elif st['bad_count'] >= debounce:
                st['state'] = 'bad'
                events.append({'key': key, 'kind': 'down', 'title': r['title'],
                               'detail': r['detail'], 'ts': now})
    return events, state


def filter_cooldown(events, state, at, now):
    """决定哪几条要发信。

    规则（2026-10-22 起，用户要"恢复也发信"）：
      * 异常（down）：同一个问题在冷却期内（默认 30 分钟）最多发 1 封 —— 防反复抖动；
      * 恢复（recovered）：**不受冷却限制**，但只在"这次的异常信真的发出去过"时才发
        （否则会出现"没收到掉线、却收到恢复"的怪事）。发完就把标记清掉。
      * 不论发不发，状态变化本身都进告警日志（那部分不在这里管）。
    """
    cooldown = max(0, int(at.get('cooldown_minutes') or 30)) * 60
    issues = state.setdefault('issues', {})
    out = []
    for e in events:
        st = issues.setdefault(e['key'], {'state': 'ok', 'bad_count': 0})
        if e['kind'] == 'recovered':
            if st.get('down_notified'):
                st['down_notified'] = False
                out.append(e)
            continue
        last = st.get('last_sent')
        if last is not None and (now - last) < cooldown:
            continue  # 冷却期内：状态照常记录，只是不发信
        out.append(e)
    return out


def compose_message(events, now_str):
    lines = []
    for e in events:
        if e['kind'] == 'down':
            lines.append('【异常】%s：%s' % (e['title'], e['detail']))
        else:
            lines.append('【恢复】%s：%s' % (e['title'], e['detail']))
    return '直播系统自动检查（%s）\n%s' % (now_str, '\n'.join(lines))


def channel_configured(ch, chcfg):
    if ch == 'email':
        return bool((chcfg.get('sender') or '').strip()
                    and (chcfg.get('auth_pass') or '').strip()
                    and (_enabled_emails(chcfg)
                         or (chcfg.get('recipients') or '').strip()))
    if ch in ('wecom', 'feishu'):
        return bool(_enabled_bots(chcfg) or (chcfg.get('webhook_url') or '').strip())
    return False


def send_notification(text, at, full, state, now):
    """把一条通知发给已启用且配置完整的渠道；每个渠道每天最多 daily_max 封。

    ！2026-11-26 多地址：一个渠道下可能有多个收件人/机器人。
    - 逐个发，任何一个成功，就算这个渠道"发出去了"（每日计数 +1，不按地址重复计数）；
    - 失败的地址记进 notes，方便网页/日志里看到是哪一个出了问题；
    - 每天上限仍按"渠道"算（和以前一样，不改变防封号的口径）。

    返回 (sent_channel_list, notes)。
    """
    daily_max = max(0, int(at.get('daily_max') or 6))
    daily = state.setdefault('daily', {'date': _today(), 'email': 0, 'wecom': 0, 'feishu': 0})
    if daily.get('date') != _today():
        daily['date'] = _today()
        daily['email'] = 0
        daily['wecom'] = 0
        daily['feishu'] = 0
    sent, notes = [], []
    for ch in ('email', 'wecom', 'feishu'):
        chcfg = full.get(ch) or {}
        if not chcfg.get('enabled'):
            continue
        if not channel_configured(ch, chcfg):
            notes.append('%s 没配置完整，未发送' % ch)
            continue
        if daily.get(ch, 0) >= daily_max:
            notes.append('%s 今天已达上限（%d 封），不再发送' % (ch, daily_max))
            continue
        ok_count, fails = 0, []
        try:
            if ch == 'email':
                send_email(chcfg, '【直播系统】自动告警', text)
                ok_count = 1
            else:
                bots = _enabled_bots(chcfg)
                if not bots and (chcfg.get('webhook_url') or '').strip():
                    bots = [{'name': '', 'url': chcfg['webhook_url'].strip()}]
                for b in bots:
                    label = b.get('name') or '默认机器人'
                    try:
                        if ch == 'feishu':
                            send_feishu_url(b.get('url'), text)
                        else:
                            send_wecom_url(b.get('url'), text)
                        ok_count += 1
                    except Exception as be:
                        fails.append('%s（%s）' % (label, friendly_message(be)))
        except Exception as e:
            notes.append('%s 发送失败：%s' % (ch, friendly_message(e)))
            continue
        if ok_count:
            daily[ch] = daily.get(ch, 0) + 1
            sent.append(ch)
        if fails:
            notes.append('%s 部分地址失败：%s' % (ch, '；'.join(fails)))
    return sent, notes


# 机器刚启动后的宽限期（分钟）：期间跳过自动检查。
# 为什么：重启后 docker / 容器 / 鉴权服务要花 1 分多钟才完全恢复
# （2026-10-08 实测：重启后完全恢复 59–69 秒）。如果开机头几分钟就查，
# 会把"正在启动"误判成"服务挂了"而发假告警；配合 debounce=2，
# 开机 6 分钟内不可能误发。manual_check（网页立即检查）不受此限制，它只读不发。
BOOT_GRACE_MINUTES = 4

# 2026-10-09 用户先要求"恢复不发信"；2026-10-22 改成"恢复也发"（掉线一封、恢复一封，成对出现）。
# 想改回去，把这里改成 False 即可（只此一处）。
NOTIFY_ON_RECOVER = True


def _uptime_minutes():
    try:
        with open('/proc/uptime', 'r') as fh:
            sec = float(fh.read().split()[0])
        return int(sec // 60)
    except Exception:
        return 9999   # 读不到就算了，不要因为这个挡住检查


def run_watch():
    """定时检查入口（systemd timer 调用）。返回退出码。"""
    full = load_config()
    at = full.get('autotrigger') or dict(AUTOTRIGGER_DEFAULTS)
    if not at.get('enabled'):
        print('自动触发未启用，本轮跳过（在网页「告警」页签打开开关后生效）')
        return 0
    if _uptime_minutes() < BOOT_GRACE_MINUTES:
        print('机器刚启动，跳过本轮检查（开机宽限期 %d 分钟）' % BOOT_GRACE_MINUTES)
        return 0
    state = load_watch_state()
    readings = collect_health(at)
    now = time.time()
    events, state = decide_events(readings, state, at, now)
    if not events:
        save_watch_state(state)
        print('本轮无告警事件（状态已更新）')
        return 0

    # 冷却只决定"发不发信"，**不决定"记不记账"** —— 状态变化本身一律进告警日志。
    # （此前把冷却套在 events 上，导致"恢复正常"在冷却期内连日志都不留，与约定不符。）
    sendable = filter_cooldown(events, state, at, now)
    if not NOTIFY_ON_RECOVER:
        sendable = [e for e in sendable if e['kind'] == 'down']
    send_ids = set(id(x) for x in sendable)

    if sendable:
        text = compose_message(sendable, _now())
        sent, notes = send_notification(text, at, full, state, now)
        if sent:
            result = '已发送给 ' + '、'.join(sent)
        elif notes:
            result = '；'.join(notes)
        else:
            result = '没有启用的发送渠道'
    else:
        text, sent, notes = '', [], []
        result = ''

    issues = state.setdefault('issues', {})
    for e in events:
        is_fault = (e['kind'] == 'down')
        chosen = id(e) in send_ids
        if is_fault and chosen:
            # 冷却时间只跟着"异常"走：无论渠道是否真的发出都开始计冷却，
            # 避免"配置没填导致失败后反复重发"
            issues.setdefault(e['key'], {})['last_sent'] = e['ts']
        if is_fault:
            # 这一次的异常信到底有没有真发出去 —— 恢复信靠它决定发不发（成对出现）
            issues.setdefault(e['key'], {})['down_notified'] = bool(sent) and chosen
        if chosen:
            chans = sent
            res = result if is_fault else ('已发送给 ' + '、'.join(sent) if sent else result)
        else:
            chans = []
            res = '冷却中，未发信' if is_fault else '恢复：仅记录，不发信'
        # 系统自动发现的事件一律进告警日志 —— 即使没发出去也要记
        # （用户要求"系统故障出现问题也得体现在日志里"）
        log_event('system', 'fault' if is_fault else 'recover',
                  '%s：%s' % (e['title'], e['detail']), sent=chans, result=res)

    save_watch_state(state)
    if sendable:
        print(text)
        for n in notes:
            print(' - ' + n)
        if sent:
            print('已通过 %s 发出' % '、'.join(sent))
    else:
        print('本轮没有需要发信的事件（恢复不发信 / 冷却中 / 没有渠道），已记入告警日志')
    return 0


def manual_check():
    """「立即检查一次」：只读体检，**绝不发信**。返回 JSON 可序列化结构。

    用途：网页上让用户点一下，看到当前各项服务的实时状态（服务/磁盘），
    用来验证"服务器眼里的世界"正常与否 —— 不触发任何发送，零封号风险。
    与 watch 的区别：watch 会在状态变化时发信（有冷却/上限），本函数只报告。
    """
    full = load_config()
    at = full.get('autotrigger') or dict(AUTOTRIGGER_DEFAULTS)
    try:
        readings = collect_health(at)
    except Exception as e:
        return {'ok': False, 'message': '检查失败：%s' % e}
    items = [{'key': r['key'], 'title': r['title'],
              'ok': bool(r['ok']), 'detail': r['detail']} for r in readings]
    bad = [i for i in items if not i['ok']]
    return {
        'ok': True,
        'checked_at': _now(),
        'items': items,
        'has_issue': bool(bad),
        'summary': ('所有项目正常' if not bad else '发现 %d 个异常：%s'
                    % (len(bad), '、'.join(i['title'] for i in bad))),
    }


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else 'check'
    if cmd == 'check':
        print(json.dumps(public_view(), ensure_ascii=False, indent=2))
        return 0
    if cmd == 'watch':
        # 自动触发（供 systemd timer 调用；默认只检查不发送，开了自动触发才发）
        return run_watch()
    if cmd == 'log':
        n = int(argv[1]) if len(argv) > 1 and argv[1].isdigit() else 20
        for r in read_log(n):
            print('%s  %s/%s  %s  %s' % (r.get('t', ''), r.get('src', ''),
                                         r.get('operator', '') or '-',
                                         r.get('kind', ''), r.get('detail', '')))
        return 0
    if cmd == 'send-test':
        channel = argv[1] if len(argv) > 1 else 'email'
        if channel not in CHANNELS:
            print('未知渠道：%s（可选 email / wecom）' % channel)
            return 2
        try:
            print(send_test(channel))
        except Exception as e:
            print('失败：' + friendly_message(e))
            return 1
        return 0
    print('用法：python3 alert.py check | watch | log [N] | send-test email|wecom|feishu')
    return 2


if __name__ == '__main__':
    sys.exit(main())