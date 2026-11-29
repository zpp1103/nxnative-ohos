#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公开合规门禁的唯一规则实现（nxnative-ohos）。

两种入口（可在任意当前目录下运行，仓库根从本文件位置向上推导）：

  python3 tools/check_public.py            # 扫描工作树中所有未被 .gitignore 忽略的文件
  python3 tools/check_public.py --staged   # 只扫暂存区里 A/C/M/R 的文件内容（pre-commit 转调）

规则 a-g 见 check_file()。命中任何一条就按「相对仓库根的路径: 原因」打印一行；
有任何命中退出码 1，否则 0；git 调用失败退出码 2。

本文件是唯一实现，.githooks/pre-commit 只是薄封装；不要在别处复制规则。
"""
import fnmatch
import os
import re
import subprocess
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# a) 图片字节里的厂商标记
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")
VENDOR_MARKERS = (b"Nintendo", b"AuthoringTool")
# b) 签名口令（build-profile.json5 里值非空即违规；键名可带可不带引号）
PASSWORD_RE = re.compile(
    r"[\"']?(keyPassword|storePassword)[\"']?\s*:\s*['\"]([^'\"]*)['\"]"
)
# c) 游戏本体与密钥
GAME_DATA_EXTS = (".nsp", ".xci", ".nca", ".keys")
# e) 本地签名材料
SIGNING_EXTS = (".p12", ".p7b", ".cer")
# g) 个人主目录绝对路径（正则写法刻意避开本文件被自身规则命中）
HOME_PATH_RES = (
    re.compile("/(?:Users|home)/[^/\\s\\\\]+/"),
    re.compile("[cC]:[/\\\\][uU]sers[/\\\\][^/\\s\\\\]+[/\\\\]"),
)

# 超过该字节数的文件只按文件名规则检查，跳过内容规则（游戏大文件已被文件名规则覆盖）
MAX_CONTENT_BYTES = 256 * 1024 * 1024


def check_file(rel, read_bytes):
    """对一个相对仓库根的路径做全部规则检查，返回原因列表。"""
    reasons = []
    path = rel.replace("\\", "/")
    low = path.lower()
    name = path.rsplit("/", 1)[-1]
    if "." in name:
        ext = "." + name.rsplit(".", 1)[1].lower()  # 统一带点：".nsp"、".jpg"
    else:
        ext = ""

    # c) 游戏本体与密钥：扩展名，或 prod.keys，或补丁后的二进制
    if ext in GAME_DATA_EXTS:
        reasons.append("游戏本体/密钥（扩展名 %s，绝不入库）" % ext)
    elif name == "prod.keys":
        reasons.append("游戏密钥（prod.keys）")
    if fnmatch.fnmatch(name.lower(), "*.patched.bin"):
        reasons.append("游戏派生二进制（*.patched.bin）")
    # d) 不可再分发的派生物
    if name == "shared_fonts_data.h":
        reasons.append("不可再分发的派生物（字体数据表）")
    # e) 本地签名材料
    if ext in SIGNING_EXTS:
        reasons.append("本地签名材料（%s）" % ext)
    # f) 编译缓存
    if ext == ".pyc" or "/__pycache__/" in "/" + low:
        reasons.append("编译缓存（__pycache__ / *.pyc）")

    # 规则 a/b/g 都要读内容（g 对所有文本文件生效），统一惰性读一次
    data = read_bytes()
    if data is None or len(data) > MAX_CONTENT_BYTES:
        if data is not None:
            sys.stderr.write(
                "check_public: 跳过超大文件的内容规则（仅按文件名检查）: %s\n" % rel
            )
        return reasons

    # a) 图片字节含厂商标记
    if ext in IMAGE_EXTS:
        for marker in VENDOR_MARKERS:
            if marker in data:
                reasons.append("图片字节含厂商标记（%s）" % marker.decode("ascii"))
                break

    # b) 签名口令非空
    if name == "build-profile.json5":
        text = data.decode("utf-8", "replace")
        for m in PASSWORD_RE.finditer(text):
            if m.group(2) and m.group(2).strip():
                reasons.append("签名口令非空（%s）" % m.group(1))
                break

    # g) 个人主目录绝对路径（二进制文件跳过）
    if b"\x00" not in data:
        text = data.decode("utf-8", "replace")
        for rx in HOME_PATH_RES:
            m = rx.search(text)
            if m:
                reasons.append("个人主目录绝对路径（%s）" % m.group(0))
                break

    return reasons


def git_run(*args):
    return subprocess.run(
        ["git", "-C", REPO_ROOT] + list(args),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def scan_worktree():
    """工作树里所有未被 .gitignore 忽略的文件（已跟踪 + 未跟踪未忽略）。

    返回 [(raw_path_bytes, reader)]，reader 惰性读磁盘字节；失败返回 None。
    """
    proc = git_run("ls-files", "--cached", "--others", "--exclude-standard", "-z")
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr.decode("utf-8", "replace"))
        return None
    entries = []
    for raw in proc.stdout.split(b"\x00"):
        if not raw:
            continue
        full = os.path.join(os.fsencode(REPO_ROOT), raw)

        def reader(full=full):
            try:
                with open(full, "rb") as f:
                    return f.read()
            except OSError:
                return None

        entries.append((raw, reader))
    return entries


def scan_staged():
    """暂存区里新增/修改/改名（A/C/M/R）的文件。

    用 git diff --cached --name-status -z 解析（仓库尚无首个提交时同样可用）；
    内容用 git show :路径 从暂存区取，而不是工作树。
    返回 [(raw_path_bytes, reader)]，失败返回 None。
    """
    proc = git_run("diff", "--cached", "--name-status", "-z")
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr.decode("utf-8", "replace"))
        return None
    toks = proc.stdout.split(b"\x00")
    entries = []
    i = 0
    while i < len(toks):
        tok = toks[i]
        if not tok:
            i += 1
            continue
        code = tok[:1]
        if code in (b"A", b"M"):
            raw = toks[i + 1]
            entries.append((raw, _staged_reader(raw)))
            i += 2
        elif code in (b"R", b"C"):
            raw = toks[i + 2]  # 新路径；旧路径已不在暂存区
            entries.append((raw, _staged_reader(raw)))
            i += 3
        else:
            i += 2  # D/T 等状态：跳过
    return entries


def _staged_reader(raw):
    def reader():
        proc = git_run("show", b":" + raw)
        if proc.returncode != 0:
            return None
        return proc.stdout

    return reader


def main(argv):
    if "--staged" in argv:
        entries = scan_staged()
    else:
        entries = scan_worktree()
    if entries is None:
        return 2

    hit_files = 0
    hit_lines = 0
    for raw, reader in sorted(entries):
        rel = raw.decode("utf-8", "surrogateescape")
        reasons = check_file(rel, reader)
        if reasons:
            hit_files += 1
        for reason in reasons:
            hit_lines += 1
            print("%s: %s" % (rel, reason))
    if hit_lines:
        print(
            "check_public: %d 个文件命中 %d 条门禁规则，禁止进入公开仓。"
            % (hit_files, hit_lines)
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
