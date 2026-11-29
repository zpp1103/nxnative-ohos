#!/usr/bin/env python3
"""nx_build.py —— AI Agent 一键构建入口（设计文档 P3-1）。

用法（可在任何 cwd 用绝对路径调用；仓库根从 __file__ 自推，不依赖当前目录）：
  python3 tools/nx_build.py <titleID> [--clean]

行为：校验 games/<titleID>/game.tsv 在位后，原样转调 scripts/build_hap_from_profile.py
（不复制其逻辑、不改它），--clean 透传（全量重建；缺省增量）。

成功：回放子进程全部输出后，stdout 最后五行固定为（每行一项，供门禁解析）：
  HAP: <签名 HAP 的绝对路径>
  BYTES: <字节数，纯数字>
  SHA256: <HAP 文件的 SHA-256，小写十六进制>
  LIBGAME_MD5: <包内 libs/arm64-v8a/libgame.so 的 MD5，小写十六进制>
  SECS: <本次总耗时秒数，一位小数>

失败：退出码沿用子进程的退出码，并把子进程输出尾部 40 行带到 stdout
（缺档案 / 缺构建脚本这类本入口自检失败时退出码 2）。

只用标准库（subprocess / zipfile / hashlib）。
"""
import argparse
import hashlib
import subprocess
import sys
import time
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]      # nxnative-ohos/（tools/ 的上一级）
BUILDER = REPO / "scripts" / "build_hap_from_profile.py"
ARCHIVE_DIR = REPO / "games"
LIB_IN_HAP = "libs/arm64-v8a/libgame.so"
TAIL_LINES = 40


def die(msg, code=2):
    print(f"nx_build: {msg}", file=sys.stderr)
    sys.exit(code)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def md5_zip_entry(hap: Path, name: str) -> str:
    h = hashlib.md5()
    with zipfile.ZipFile(hap) as z:
        names = z.namelist()
        if name not in names:
            cands = [n for n in names if n.endswith("libgame.so")]
            hint = f"；包内相似条目：{', '.join(cands)}" if cands else "；包内无任何 libgame.so"
            die(f"签名 HAP 里没有条目 {name}（{hap}）{hint}", 1)
        with z.open(name) as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    return h.hexdigest()


def main():
    t0 = time.time()
    ap = argparse.ArgumentParser(
        description="一键构建：titleID → 签名 HAP（转调 scripts/build_hap_from_profile.py）",
        epilog="成功时 stdout 最后五行：HAP: / BYTES: / SHA256: / LIBGAME_MD5: / SECS:")
    ap.add_argument("title_id", help="游戏 titleID（须存在 games/<titleID>/game.tsv）")
    ap.add_argument("--clean", action="store_true",
                    help="全量重建（透传给 build_hap_from_profile.py；缺省增量）")
    args = ap.parse_args()

    tid = args.title_id.strip()
    archive = ARCHIVE_DIR / tid
    if not (archive / "game.tsv").is_file():
        known = sorted(p.parent.name for p in ARCHIVE_DIR.glob("*/game.tsv"))
        die(f"档案不存在：{archive}（缺 game.tsv）。可用的 titleID：{'、'.join(known)}", 2)
    if not BUILDER.is_file():
        die(f"找不到构建脚本：{BUILDER}", 2)

    cmd = [sys.executable, str(BUILDER), str(archive)]
    if args.clean:
        cmd.append("--clean")
    print(f"[nx_build] 转调：{' '.join(cmd)}", flush=True)

    try:
        proc = subprocess.run(cmd, cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except KeyboardInterrupt:
        die("被中断（KeyboardInterrupt）", 130)
    out = proc.stdout.decode("utf-8", errors="replace")
    lines = out.splitlines()

    if proc.returncode != 0:
        print(f"nx_build: 构建失败（退出码 {proc.returncode}）——子进程输出尾部 {TAIL_LINES} 行：", flush=True)
        for ln in lines[-TAIL_LINES:]:
            print(ln, flush=True)
        sys.exit(proc.returncode)

    hap_idx = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].startswith("HAP: ")), None)
    if hap_idx is None:
        die("子进程退出码 0，但输出里没有 'HAP: ' 行，无法定位签名 HAP（构建脚本输出约定变了？）", 1)
    hap = Path(lines[hap_idx][len("HAP: "):].strip())
    if not hap.is_file():
        die(f"'HAP: ' 行指向的文件不存在：{hap}", 1)

    # 成功：先回放子过程输出（过程信息必须在末尾五行之前），再统一补最后五行。
    # 子进程自身的报告块（末尾 HAP:/BYTES: 两行）从这里起截掉，避免与下面五行重复、
    # 保证 stdout 的最后五行恰好是 HAP:/BYTES:/SHA256:/LIBGAME_MD5:/SECS:。
    for ln in lines[:hap_idx]:
        print(ln, flush=True)

    bytes_line = next((ln for ln in reversed(lines) if ln.startswith("BYTES: ")), None)
    bytes_tok = bytes_line[len("BYTES: "):].strip() if bytes_line else ""
    if not bytes_tok.isdigit():
        die(f"子进程输出里没有合法的 'BYTES: ' 行（got {bytes_line!r}）", 1)
    nbytes = int(bytes_tok)
    actual = hap.stat().st_size
    if actual != nbytes:
        die(f"HAP 字节数对不上：子进程报告 BYTES: {nbytes}，实测 {actual}（{hap}）", 1)

    secs = time.time() - t0
    print(f"HAP: {hap}", flush=True)
    print(f"BYTES: {nbytes}", flush=True)
    print(f"SHA256: {sha256_file(hap)}", flush=True)
    print(f"LIBGAME_MD5: {md5_zip_entry(hap, LIB_IN_HAP)}", flush=True)
    print(f"SECS: {secs:.1f}", flush=True)


if __name__ == "__main__":
    main()
