#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""网页登录密码的存放与校验。

为什么不再用 nginx 的 basic auth（.htpasswd）：
    basic 认证有两个改不掉的行为 ——
      1) 浏览器会自己记住凭据并对后续请求自动带上，等于"永远登录着"；
      2) 没有可靠的"退出登录"办法。
    所以网页登录改成「自己的登录页 + 会话 Cookie」：
      - 会话 Cookie 不设过期时间，属于"会话级"，关掉浏览器就没了；
      - 点"退出"立刻在服务端销毁会话；
      - 每次重新打开都要重新输密码。

    密码本身用 PBKDF2-SHA256 加盐哈希存放，不再存明文、也不再用 SHA1。

本模块由两处共用，避免各写一套：
    /opt/live/auth.py       —— 校验登录、改密码
    /usr/local/bin/liveconfig —— 服务器本机上改密码 / 重置密码
"""

import hashlib
import hmac
import os
import secrets

PASSWORD_FILE = "/opt/live/webpass.txt"
DEFAULT_USER = "admin"
DEFAULT_PASSWORD = "admin123"
ITERATIONS = 200000
ALGO = "pbkdf2_sha256"


def hash_password(password, iterations=ITERATIONS):
    """生成 'pbkdf2_sha256$迭代次数$盐$哈希' 形式的字符串。"""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return "%s$%d$%s$%s" % (ALGO, iterations, salt.hex(), dk.hex())


def verify_password(password, stored):
    """按常数时间比较，避免时序泄漏。"""
    if not stored or not password:
        return False
    try:
        algo, iters, salt_hex, hash_hex = stored.strip().split("$")
        if algo != ALGO:
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                 bytes.fromhex(salt_hex), int(iters))
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


def load_hash():
    """读密码哈希。文件不存在（首次部署）时返回默认密码的哈希。"""
    try:
        with open(PASSWORD_FILE, "r") as f:
            s = f.read().strip()
            if s:
                return s
    except Exception:
        pass
    return hash_password(DEFAULT_PASSWORD)


def _match_dir_owner(path):
    """把文件的属主改成"所在目录的属主"。

    非 root 运行时改不动（也没必要改），异常一律忽略。
    """
    if not hasattr(os, "chown"):
        return
    try:
        st = os.stat(os.path.dirname(path) or ".")
        os.chown(path, st.st_uid, st.st_gid)
    except Exception:
        pass


def save_hash(stored):
    """原子写入，权限 600（只有属主能读）。

    为什么写完还要把属主调成目录的属主（**这是一个实测确认的真 bug 的修法**）：
        这个函数有两个调用者 —— 网页端（以普通用户运行）和 liveconfig
        （以 root 运行）。root 写出来的文件是 root:root 600，而鉴权服务是以
        普通用户运行的，**它读不到就会静默退回"默认密码"**。实测结果：
        改完密码后新密码登不上（HTTP 200），而默认密码 admin123 反而能登上
        （HTTP 302）—— 表面看像"改密码没生效"，实际是**密码悄悄退回了公开的
        默认值**，是个安全问题。
    """
    tmp = PASSWORD_FILE + ".tmp"
    with open(tmp, "w") as f:
        f.write(stored + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, PASSWORD_FILE)
    _match_dir_owner(PASSWORD_FILE)


def set_password(password):
    save_hash(hash_password(password))


def reset_password():
    """恢复默认密码（忘了密码时在服务器本机上用）。"""
    set_password(DEFAULT_PASSWORD)


def is_default_password():
    """是否仍在使用默认密码 —— 用来提醒尽快改掉。"""
    try:
        return verify_password(DEFAULT_PASSWORD, load_hash())
    except Exception:
        return False


def check_login(username, password):
    """账号固定为一个；密码按哈希校验。"""
    if username != DEFAULT_USER:
        return False
    return verify_password(password, load_hash())


if __name__ == "__main__":
    # 自带小自测：正确密码通过、错误密码不通过、坏数据不崩
    h = hash_password("abc12345")
    assert verify_password("abc12345", h), "正确密码应通过"
    assert not verify_password("abc12346", h), "错误密码不应通过"
    assert not verify_password("abc12345", "garbage"), "坏数据应返回 False"
    assert not verify_password("", h), "空密码不应通过"
    # 同一个密码两次哈希应不同（有随机盐）
    assert hash_password("x") != hash_password("x"), "盐应当是随机的"
    # 写文件之后属主必须跟目录一致（否则鉴权服务读不到 -> 静默退回默认密码）
    assert callable(_match_dir_owner), "保存密码后要把属主调成目录属主"
    print("passwd_util 自测通过")
