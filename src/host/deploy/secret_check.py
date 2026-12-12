#!/usr/bin/env python3
"""推流密钥校验逻辑（独立模块，便于自测）。

为什么单独拆出来：
    原来的实现是 `if f'secret={SECRET}' in param`（子串匹配），
    导致 'change-me2' / 'change-meXXXX' 这类"正确密钥 + 后缀"也能通过校验。
    这里改为：把 SRS 传来的 param 当成查询串精确解析，再整串比较。
"""

import urllib.parse


def parse_param_values(param: str, key: str):
    """从 SRS 回调的 param 串里取出指定参数的所有取值。

    param 形如 '?secret=abc&foo=1'，也可能是 'secret=abc'。
    """
    if not param:
        return []
    raw = param[1:] if param.startswith('?') else param
    try:
        pairs = urllib.parse.parse_qsl(raw, keep_blank_values=True)
    except Exception:
        return []
    return [v for k, v in pairs if k == key]


def is_secret_valid(param: str, secret: str) -> bool:
    """精确校验：param 中 secret 的值必须与当前密钥完全相等。"""
    if not secret:
        return False
    values = parse_param_values(param, 'secret')
    if not values:
        return False
    # 取最后一个（与多数服务端的取值习惯一致）
    return values[-1] == secret


if __name__ == "__main__":
    SECRET = "change-me"
    cases = [
        # (param, 期望是否放行, 说明)
        ("?secret=change-me", True, "正确密钥"),
        ("secret=change-me", True, "无问号前缀"),
        ("?secret=change-me2", False, "正确密钥+后缀（原来的漏洞）"),
        ("?secret=change-meXXXX", False, "正确密钥+更长后缀"),
        ("?secret=xxxchange-me", False, "前缀干扰"),
        ("?secret=wrongkey", False, "完全错误"),
        ("?secret=", False, "空密钥"),
        ("?foo=1", False, "没有 secret 参数"),
        ("", False, "空 param"),
        ("?secret=change-me&foo=1", True, "正确密钥+其他参数"),
        ("?foo=1&secret=change-me", True, "其他参数在前"),
        ("?secret=wrong&secret=change-me", True, "重复参数，取最后一个"),
        ("?secret=change-me&secret=wrong", False, "重复参数，最后一个是错的"),
        ("?secret=change-me%20", False, "尾部带空格（URL 编码）"),
    ]

    fail = 0
    for param, expect, desc in cases:
        got = is_secret_valid(param, SECRET)
        ok = (got == expect)
        if not ok:
            fail += 1
        print("  [%s] %-34s param=%-32r 期望=%s 实际=%s" % (
            "PASS" if ok else "FAIL", desc, param, expect, got))

    print()
    if fail:
        print("  %d 个用例失败" % fail)
    else:
        print("  全部 %d 个用例通过" % len(cases))
    raise SystemExit(1 if fail else 0)
