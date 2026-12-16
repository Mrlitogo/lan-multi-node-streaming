#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""录像容量清理。磁盘使用率达到阈值后，从最旧的录像删起，直到剩余空间回到目标值。
默认：使用率达到 80% 触发，清理到剩余空间不低于 21%（约保留 20% 冗余）。
只删录像目录里的普通文件，正在写入的最新文件与最近 10 分钟修改的文件不动。
"""
import argparse
import os
import sys
import time


def disk_info(path):
    st = os.statvfs(path)
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    used = total - free
    return total, used, free


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024.0:
            return "%.1f%s" % (n, unit)
        n /= 1024.0
    return "%.1fPB" % n


def now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def main():
    ap = argparse.ArgumentParser(description="录像目录容量清理")
    ap.add_argument("--dir", default="/opt/live/records", help="录像目录，默认 /opt/live/records")
    ap.add_argument("--used-threshold", type=float, default=80.0, help="使用率达到该百分比就触发清理，默认 80")
    ap.add_argument("--free-target", type=float, default=21.0, help="清理到剩余空间不低于该百分比，默认 21")
    ap.add_argument("--min-age", type=int, default=600, help="最近多少秒内修改过的文件不动，默认 600")
    ap.add_argument("--keep-newest", type=int, default=1, help="最新几个文件不动，默认 1")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划，不真删")
    args = ap.parse_args()

    rec = args.dir
    if not os.path.isdir(rec):
        print("%s 录像目录不存在，跳过：%s" % (now_str(), rec))
        return 0

    total, used, free = disk_info(rec)
    used_pct = used * 100.0 / total if total else 0.0
    free_pct = free * 100.0 / total if total else 0.0
    print("%s 清理检查：已用 %.1f%%，剩余 %.1f%%（%s / %s）" %
          (now_str(), used_pct, free_pct, human(used), human(total)))

    if used_pct < args.used_threshold:
        print("%s 未达到阈值 %.0f%%，不清理" % (now_str(), args.used_threshold))
        return 0

    # 列录像文件，按 mtime 从旧到新
    items = []
    try:
        for e in os.scandir(rec):
            if not e.is_file():
                continue
            if e.name.startswith(".") or e.name.endswith((".tmp", ".part")):
                continue
            try:
                st = e.stat()
            except OSError:
                continue
            items.append((st.st_mtime, st.st_size, e.path, e.name))
    except OSError as exc:
        print("%s 读取录像目录失败：%s" % (now_str(), exc))
        return 1

    if not items:
        print("%s 录像目录为空，无需清理" % now_str())
        return 0

    items.sort(key=lambda x: x[0])
    now = time.time()
    protected = set()
    for it in items[-args.keep_newest:]:
        protected.add(it[2])
    for it in items:
        if now - it[0] < args.min_age:
            protected.add(it[2])

    candidates = [it for it in items if it[2] not in protected]
    if not candidates:
        print("%s 没有可删除的旧录像（最新文件和最近 %d 分钟的文件都保留）" % (now_str(), args.min_age // 60))
        return 0

    print("%s 使用率 %.1f%% 超过阈值 %.0f%%，开始删除最旧的录像，目标：剩余不低于 %.0f%%" %
          (now_str(), used_pct, args.used_threshold, args.free_target))

    deleted = 0
    freed = 0
    for mtime, size, path, name in candidates:
        if free * 100.0 / total >= args.free_target:
            break
        if args.dry_run:
            print("  [试运行] 将删除 %s  %s  %s" % (name, human(size), time.strftime("%m-%d %H:%M", time.localtime(mtime))))
        else:
            try:
                os.remove(path)
            except OSError as exc:
                print("  删除失败 %s：%s" % (name, exc))
                continue
            print("  已删除 %s  %s  %s" % (name, human(size), time.strftime("%m-%d %H:%M", time.localtime(mtime))))
        deleted += 1
        freed += size
        used -= size
        free += size

    total2, used2, free2 = disk_info(rec)
    if args.dry_run:
        sim_used = used * 100.0 / total
        sim_free = free * 100.0 / total
        print("%s 试运行完成：预计删除 %d 个文件，释放 %s，清理后预计已用 %.1f%%，剩余 %.1f%%（未实际删除）" %
              (now_str(), deleted, human(freed), sim_used, sim_free))
        return 0
    print("%s 完成：删除 %d 个文件，释放 %s，当前已用 %.1f%%，剩余 %.1f%%" %
          (now_str(), deleted, human(freed), used2 * 100.0 / total2, free2 * 100.0 / total2))
    if free2 * 100.0 / total2 < args.free_target:
        print("%s 注意：剩余 %.1f%% 仍低于目标 %.0f%%，可删的旧录像已用完，请人工处理或扩容" %
              (now_str(), free2 * 100.0 / total2, args.free_target))
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
