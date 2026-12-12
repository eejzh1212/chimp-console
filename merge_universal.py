#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把 arm64 和 x86_64 两个 PyInstaller .app 合并成一个 universal2 .app。
用法: python3 merge_universal.py <arm.app> <x86.app> <out.app>

原理：遍历 arm 版 App 里的所有文件，凡是 Mach-O 可执行文件/动态库，
就用 lipo 把两种架构合并；非 Mach-O 文件（plist、zip、配置）直接复制。
"""

import os
import shutil
import subprocess
import sys

MAGICS = {
    b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe",  # Mach-O 64/32 little endian
    b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce",  # Mach-O big endian
    b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca",  # fat / swapped
    b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca",  # fat64
}


def is_macho(path):
    try:
        with open(path, "rb") as f:
            return f.read(4) in MAGICS
    except Exception:
        return False


def archs(path):
    try:
        r = subprocess.run(["lipo", "-archs", path], capture_output=True, text=True)
        return set(r.stdout.split()) if r.returncode == 0 else set()
    except Exception:
        return set()


def main():
    if len(sys.argv) != 4:
        print("用法: python3 merge_universal.py <arm.app> <x86.app> <out.app>")
        sys.exit(2)

    arm, x86, out = sys.argv[1], sys.argv[2], sys.argv[3]
    if os.path.exists(out):
        shutil.rmtree(out)
    os.makedirs(out, exist_ok=True)

    merged = copied = already = fallback = 0
    for dirpath, _dirs, files in os.walk(arm):
        rel = os.path.relpath(dirpath, arm)
        outdir = out if rel == "." else os.path.join(out, rel)
        os.makedirs(outdir, exist_ok=True)
        for name in files:
            a = os.path.join(dirpath, name)
            o = os.path.join(outdir, name)
            x = os.path.join(x86, rel, name) if rel != "." else os.path.join(x86, name)

            if is_macho(a):
                have = archs(a)
                # PySide6 的 wheel 本身就是 universal2，已含两种架构则直接复制
                if {"arm64", "x86_64"}.issubset(have):
                    shutil.copy2(a, o)
                    already += 1
                    continue
                if os.path.isfile(x) and is_macho(x):
                    r = subprocess.run(
                        ["lipo", "-create", a, x, "-output", o],
                        capture_output=True, text=True,
                    )
                    if r.returncode == 0:
                        merged += 1
                        continue
                    print("WARN lipo 失败，回退 arm 版: %s/%s (%s)" % (rel, name, r.stderr.strip()))
                shutil.copy2(a, o)
                fallback += 1
            else:
                # 非 Mach-O：优先复制 arm 版；arm 缺文件时用 x86 版补
                src = a if os.path.isfile(a) else x
                if os.path.isfile(src):
                    shutil.copy2(src, o)
                copied += 1

    print("合并完成: lipo合并=%d, 本就通用=%d, 直接复制=%d, 回退=%d"
          % (merged, already, copied, fallback))


if __name__ == "__main__":
    main()
