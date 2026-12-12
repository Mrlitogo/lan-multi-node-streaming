#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""直播系统 —— 用「模板 + 当前参数」重新生成 /opt/live 下的文件。

为什么需要它
------------
换端口、换地址时，同一组参数要写进十几个文件（nginx.conf / srs.conf /
check.py / stats.py / liveconfig ...）。在开发机上这件事由 deploy.py 做；
但**服务器本机也得能改** —— 不能每次都回开发机、也不该再麻烦 AI。
所以把"渲染"这一步做成服务器本地的小工具，由 liveconfig 调用。

它读什么
--------
    /opt/live/system.conf    当前参数（[VARS]）与文件对应表（[FILES]）
    /opt/live/templates/     原始模板（带 __占位符__），由 deploy.py 上传
    /opt/live/secret.txt     推流密钥的"活值"（存在时优先于 [VARS] 里的值）

它写什么
--------
    按 [FILES] 把每个模板渲染后写到目标路径，然后重新生成 system.conf 本身
    （让它记录的值与文件内容保持一致）。**不改动模板表以外的任何文件** ——
    secret.txt / webpass.txt / 上传的封面 / 观看统计数据都不受影响。

安全设计（这几条是重点）
------------------------
    1) 全部在内存里渲染完，再决定写：任何一个模板缺失、任何一个占位符没有
       对应的参数，就**整体放弃、一个文件都不写**（不会留下改了一半的状态）。
    2) 只有内容真的变了才写（不无意义地改 mtime、不无意义地重启服务）。
    3) 写文件是"先写临时文件再改名"，断电不会留下半个文件；写完恢复原来的
       属主与权限。
    4) 重启只重启"受影响的服务"，而且 nginx 放在最后。

用法
----
    python3 apply.py --check                       只检查，不写任何文件
    python3 apply.py --write                       渲染并写入
    python3 apply.py --write --restart             写入后重启受影响的服务
    python3 apply.py --write --restart-all         无条件重启全部服务
    python3 apply.py --check --set WATCH_PORT=9000 试算"改成 9000 会怎样"
    python3 apply.py --write --root /tmp/fake      换根目录（测试用）
"""

import argparse
import os
import re
import subprocess
import sys

DEFAULT_ROOT = "/opt/live"
SYSTEM_CONF_NAME = "system.conf"
TEMPLATE_DIRNAME = "templates"

# auth.py 的登录页里有两个**运行时**占位符，不是部署参数：
#   __NEXT__  登录后跳回哪个页面（每次请求都不一样）
#   __ERROR__ 错误提示（每次请求都不一样）
# 它们不是"漏了参数"，所以检查占位符时要把它们排除掉。
# 注意：这里故意做成"白名单 + 发现别的就报错"，因为新加运行时占位符时
# 会**大声失败**（拒绝写入），而不是悄悄把配置写坏。
RUNTIME_PLACEHOLDERS = ("__NEXT__", "__ERROR__")

# 只认"全大写的占位符"，也就是部署参数那种写法。
# 不能写成 __[A-Za-z]...__ —— 那会把 Python 自带的 __name__ / __main__ /
# __file__ 也算成"没替换的占位符"，于是每个 .py 文件都会被误判成配置坏了。
PLACEHOLDER_RE = re.compile(r"__[A-Z][A-Z0-9_]*__")

# 哪几个文件改了，需要重启哪个服务。
# nginx 放最后：它要连别人，等别人先起来。
RESTART_MAP = (
    ("srs.conf", "srs"),
    ("compose.yaml", "srs"),
    ("auth.py", "srs-auth"),
    ("stats.py", "srs-auth"),
    ("passwd_util.py", "srs-auth"),
    ("nginx.conf", "srs-nginx"),
)
RESTART_ORDER = ("srs", "srs-auth", "srs-nginx")


class ApplyError(Exception):
    """参数或模板有问题 —— 遇到就整体放弃，什么都不写。"""


# ============================================================ 解析 / 渲染
def parse_system_conf(text):
    """解析 system.conf，返回 (vars, files)。

    vars 的键是**不带下划线**的名字（WATCH_PORT），渲染时对应 __WATCH_PORT__。
    """
    variables, files = {}, {}
    section = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().upper()
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not key:
            continue
        if section == "VARS":
            variables[key] = value
        elif section == "FILES":
            files[key] = value
    return variables, files


HEADER = """\
# 直播系统的当前参数 —— 由部署脚本（deploy.py 或 install.sh）生成，请勿手改。
#
# 这个文件是「服务器本机也能改配置」的依据（见 liveconfig 的「修改端口 / 地址」）：
#   [VARS]   当前各项参数的值
#   [FILES]  模板名 -> 部署到哪个路径
# 对应的原始模板（带 __占位符__）在 <安装目录>/templates/ 下，由部署脚本一起放上去。
#
# 改配置请用：  sudo liveconfig
# 手改这个文件不会自动重新生成其它文件；改坏了要重跑一次部署才能恢复。
"""


def system_conf_text(variables, files):
    """生成 system.conf 的内容（键都排序，保证同样的参数生成同样的文件）。"""
    var_lines = "\n".join("%s=%s" % (k, variables[k]) for k in sorted(variables))
    file_lines = "\n".join("%s=%s" % (k, files[k]) for k in sorted(files))
    return ("%s\n[VARS]\n%s\n\n[FILES]\n%s\n" % (HEADER, var_lines, file_lines))


def render(text, variables):
    for key, value in variables.items():
        text = text.replace("__%s__" % key, value)
    return text


def leftovers(text, allowed=RUNTIME_PLACEHOLDERS):
    """找出还没被替换掉的占位符（排除运行时占位符）。"""
    found = set()
    for match in PLACEHOLDER_RE.finditer(text):
        token = match.group(0)
        if token not in allowed:
            found.add(token)
    return sorted(found)


def check_port_values(variables):
    """参数里的端口必须是 1-65535 的整数（防手改坏、也防调用方传错）。"""
    bad = []
    for key, value in sorted(variables.items()):
        if not key.endswith("_PORT"):
            continue
        try:
            number = int(value)
        except Exception:
            bad.append("%s=%s（不是数字）" % (key, value))
            continue
        if not (1 <= number <= 65535):
            bad.append("%s=%s（超出 1-65535）" % (key, value))
    return bad


def sync_secret_var(root, variables):
    """让 [VARS] 里的 STREAM_SECRET 跟着 secret.txt 走。

    推流密钥的"活值"在 secret.txt（网页和 liveconfig 改密钥都写那里）。
    system.conf 里的 STREAM_SECRET 只是**部署时的初始值**，改过密钥之后它就过时了。
    如果重新渲染时还用那个旧值，控制台里显示/预填的密钥就会被改回旧的 ——
    所以渲染前先用它覆盖。返回是否发生了覆盖。
    """
    if "STREAM_SECRET" not in variables:
        return False
    path = os.path.join(root, "secret.txt")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            live = fh.read().strip()
    except Exception:
        return False
    if live and live != variables["STREAM_SECRET"]:
        variables["STREAM_SECRET"] = live
        return True
    return False


# ============================================================ 读 / 写
def read_text(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def write_atomic(path, content, mode=None, owner=None, inplace=False):
    """先写临时文件再改名；写完把权限（和属主）恢复成原来的样子。

    inplace=True 时改成**原地写入（保留 inode）**。为什么要这个：
    srs.conf / nginx.conf 这类文件是"**单个文件**挂载进容器"的，容器认的是
    启动那一刻的 inode；用"写临时文件再改名"会换掉 inode，**容器仍旧读旧内容**
    （2026-10-10 实测踩到：宿主机的 srs.conf 已经是 enabled on，容器里看到的
    还是 off，inode 都不一样）。需要"改了不重启容器就生效"时就得原地写。
    """
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)

    if inplace:
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        return

    if mode is None:
        try:
            mode = os.stat(path).st_mode & 0o7777
        except Exception:
            mode = 0o664
    if owner is None:
        try:
            st = os.stat(directory)
            owner = (st.st_uid, st.st_gid)
        except Exception:
            owner = None

    tmp = path + ".apply-tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
        fh.flush()
        os.fsync(fh.fileno())
    try:
        os.chmod(tmp, mode)
    except Exception:
        pass
    if owner and hasattr(os, "chown"):
        try:
            os.chown(tmp, owner[0], owner[1])
        except Exception:
            pass
    os.replace(tmp, path)


def load_system_conf(root):
    path = os.path.join(root, SYSTEM_CONF_NAME)
    if not os.path.isfile(path):
        raise ApplyError(
            "找不到 %s。\n"
            "  说明这次部署没有上传参数文件（或者服务器还是旧版本）。\n"
            "  处理办法：在开发机上重新执行一次部署（python deploy.py）。" % path)
    variables, files = parse_system_conf(read_text(path))
    if not variables:
        raise ApplyError("%s 里没有 [VARS] 段，无法确定当前参数。" % path)
    if not files:
        raise ApplyError("%s 里没有 [FILES] 段，不知道要生成哪些文件。" % path)
    return variables, files


def build(root, variables, files):
    """把每个模板渲染好。返回 (rendered, errors)。

    rendered 是 [(模板名, 目标路径, 内容)]；errors 非空表示必须整体放弃。
    """
    rendered, errors = [], []
    template_dir = os.path.join(root, TEMPLATE_DIRNAME)
    for name in sorted(files):
        if name == SYSTEM_CONF_NAME:
            # system.conf 不是"渲染出来的"，它由 apply 自己重新生成
            continue
        dest = files[name]
        if not os.path.isabs(dest):
            dest = os.path.join(root, dest)
        template = os.path.join(template_dir, name)
        if not os.path.isfile(template):
            errors.append("模板不存在：%s" % template)
            continue
        content = render(read_text(template), variables)
        left = leftovers(content)
        if left:
            errors.append("%s 里这些占位符没有对应的参数：%s" % (name, "、".join(left)))
            continue
        rendered.append((name, dest, content))
    return rendered, errors


def plan_writes(rendered, system_conf_path, system_conf_body):
    """算出"哪些文件的内容真的变了"。返回 [(名字, 路径, 新内容)]。"""
    changes = []
    for name, dest, content in rendered:
        old = None
        if os.path.isfile(dest):
            try:
                old = read_text(dest)
            except Exception:
                old = None
        if old != content:
            changes.append((name, dest, content))
    old_conf = None
    if os.path.isfile(system_conf_path):
        try:
            old_conf = read_text(system_conf_path)
        except Exception:
            old_conf = None
    if old_conf != system_conf_body:
        changes.append((SYSTEM_CONF_NAME, system_conf_path, system_conf_body))
    return changes


# ============================================================ 重启
def groups_to_restart(changed_names):
    groups = []
    for name in changed_names:
        for file_name, group in RESTART_MAP:
            if name == file_name and group not in groups:
                groups.append(group)
    return [g for g in RESTART_ORDER if g in groups]


def run_command(cmd):
    try:
        p = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=180)
        return p.returncode, p.stdout.decode("utf-8", "replace").strip()
    except Exception as e:  # 命令本身跑不起来也要说清楚，不要静默
        return 1, str(e)


def restart_services(groups, root=DEFAULT_ROOT, compose_changed=False):
    log = []
    for group in groups:
        if group == "srs":
            if compose_changed:
                cmd = "cd %s && docker compose up -d" % root
            else:
                cmd = "docker restart srs"
        elif group == "srs-auth":
            cmd = "systemctl restart srs-auth.service"
        else:
            cmd = "docker restart srs-nginx"
        rc, out = run_command(cmd)
        log.append("  %s %s：%s" % ("[OK]" if rc == 0 else "[失败]", cmd,
                                    out.splitlines()[-1] if out else "(无输出)"))
    return log


# ============================================================ 主流程
def parse_key_values(text):
    """读 KEY=值 形式的清单（给 install.sh 用：默认参数表 / 文件对应表）。"""
    out = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if key:
            out[key] = value
    return out


def do_init(root, args):
    """新装一台机器时，先写出 system.conf（其它文件随后用 --write 生成）。

    这一步单独拿出来的原因：渲染需要 system.conf 先存在，而 system.conf
    又必须由**同一处代码**生成（否则格式一走动，两边就长期不一致）。
    """
    variables = {}
    if args.init_vars:
        variables.update(parse_key_values(read_text(args.init_vars)))
    files = {}
    if args.init_files:
        files.update(parse_key_values(read_text(args.init_files)))
    if not variables:
        raise ApplyError("--init 需要 --init-vars 给出一份默认参数表。")
    if not files:
        raise ApplyError("--init 需要 --init-files 给出文件对应表。")
    # 参数文件自己也登记进去（本机改配置时要靠它找到自己）
    files.setdefault(SYSTEM_CONF_NAME,
                     os.path.join(root, SYSTEM_CONF_NAME))
    parse_set_args(args.set, variables)

    bad_ports = check_port_values(variables)
    if bad_ports:
        raise ApplyError("端口参数不合法：%s" % "；".join(bad_ports))

    path = os.path.join(root, SYSTEM_CONF_NAME)
    if os.path.exists(path) and not args.force:
        raise ApplyError(
            "%s 已经存在（这台机器上已经装过）。\n"
            "  如果确实要用新参数覆盖它，请加 --force。" % path)
    write_atomic(path, system_conf_text(variables, files))
    print("已生成参数文件：%s（%d 项参数、%d 个文件）"
          % (path, len(variables), len(files)))
    return 0


def parse_set_args(items, variables):
    """把 ["WATCH_PORT=9000"] 应用到 parameters 上。"""
    for item in items or []:
        if "=" not in item:
            raise ApplyError("--set 的格式应该是 名字=值 ，收到的是：%s" % item)
        key, _, value = item.partition("=")
        key, value = key.strip(), value.strip()
        if not key:
            raise ApplyError("--set 里缺少参数名：%s" % item)
        variables[key] = value


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="apply.py",
        description="用模板 + 当前参数重新生成 /opt/live 下的文件")
    parser.add_argument("--root", default=DEFAULT_ROOT,
                        help="根目录（默认 %s）" % DEFAULT_ROOT)
    parser.add_argument("--check", action="store_true",
                        help="只检查，不写任何文件（不加 --write 时本来就是检查）")
    parser.add_argument("--write", action="store_true",
                        help="真的写文件（不加这个只做检查）")
    parser.add_argument("--inplace", action="store_true",
                        help="原地写入（保留 inode）—— 给单文件挂载进容器的配置用，"
                             "改完不用重启容器就能生效")
    parser.add_argument("--restart", action="store_true",
                        help="写入后重启受影响的服务")
    parser.add_argument("--restart-all", action="store_true",
                        help="无条件重启全部服务（恢复备份后用）")
    parser.add_argument("--set", action="append", metavar="名字=值",
                        help="临时改一个参数，可以写多次")
    parser.add_argument("--init", action="store_true",
                        help="只写出参数文件 system.conf（新装机器时第一步用）")
    parser.add_argument("--init-vars", metavar="文件",
                        help="初始参数表（KEY=值，每行一项）")
    parser.add_argument("--init-files", metavar="文件",
                        help="文件对应表（模板名=目标路径，每行一项）")
    parser.add_argument("--force", action="store_true",
                        help="--init 时允许覆盖已存在的 system.conf")
    parser.add_argument("--quiet", action="store_true", help="少说几句话")
    args = parser.parse_args(argv)

    root = os.path.abspath(args.root)
    say = (lambda *a: None) if args.quiet else (lambda *a: print(*a))

    try:
        if args.init:
            return do_init(root, args)

        variables, files = load_system_conf(root)

        if args.set:
            try:
                parse_set_args(args.set, variables)
            except ApplyError as e:
                raise ApplyError(str(e))
        bad_ports = check_port_values(variables)
        if bad_ports:
            raise ApplyError("端口参数不合法：%s" % "；".join(bad_ports))

        if sync_secret_var(root, variables):
            say("提示：secret.txt 里的推流密钥与 system.conf 里的不同，"
                "已按 secret.txt 的值重新生成。")

        rendered, errors = build(root, variables, files)
        if errors:
            raise ApplyError(
                "检查没通过，一个文件都没有改：\n  - " + "\n  - ".join(errors))

        system_conf_path = os.path.join(root, SYSTEM_CONF_NAME)
        body = system_conf_text(variables, files)
        changes = plan_writes(rendered, system_conf_path, body)

        if not changes:
            if not args.inplace:
                say("检查通过：%d 个文件的内容都是最新的，不需要改动。" % len(rendered))
            else:
                # --inplace 时不能说"不用改"就收工：那些**单文件挂载进容器**的配置
                # （srs.conf / nginx.conf）认的是 inode，只要宿主机上换过文件
                # （scp 上传、编辑器保存、apply 自己的"写临时文件再改名"都会换），
                # 容器里看到的就还是旧内容。所以 --inplace 一律**原地重写一遍**，
                # 把 inode 对应的内容重新对齐（见下面 write_atomic 的说明）。
                changes = list(rendered)
                say("--inplace：%d 个文件原地重写一遍（保住单文件挂载的 inode）。" % len(changes))
        else:
            say("%d 个文件需要更新：" % len(changes))
            for name, dest, _ in changes:
                say("  - %s  ->  %s" % (name, dest))

        if not args.write:
            say("（这是检查模式，没有写任何文件。要真的写，加 --write）")
            return 0

        for name, dest, content in changes:
            write_atomic(dest, content, inplace=args.inplace)
        if changes:
            say("已写入 %d 个文件（权限与属主保持原样）。" % len(changes))
        else:
            say("没有文件需要写入。")

        changed_names = [name for name, _, _ in changes]
        if args.restart_all:
            groups = list(RESTART_ORDER)
        elif args.restart:
            groups = groups_to_restart(changed_names)
        else:
            groups = []

        if groups:
            say("正在重启受影响的服务：%s" % "、".join(groups))
            for line in restart_services(groups, root,
                                         "compose.yaml" in changed_names):
                say(line)
        elif args.restart or args.restart_all:
            say("没有任何服务需要重启。")

        return 0
    except ApplyError as e:
        print("没有做任何修改。原因：")
        print("  " + str(e).replace("\n", "\n  "))
        return 1
    except KeyboardInterrupt:
        print("\n已中断，没有做任何修改。")
        return 130


if __name__ == "__main__":
    sys.exit(main())
