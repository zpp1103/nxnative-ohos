#!/usr/bin/env python3
"""build_hap_from_profile.py —— 游戏档案 → 签名 HAP（Phase 1 构建入口）。

从 template/ 实例化参数化工程到 .build/<titleID>/，注入不入库的私有素材与签名材料，
再调 DevEco hvigor 出签名 HAP。仓库里永远只有模板；素材与口令只进构建区（.build/ 已被
git 忽略）与仓库外的本机私有配置。

流程（五阶段）：
  1 profile      读 games/<titleID>/game.tsv（键表：games/README.md）
  2 local        读本机私有配置：素材源目录（按 DevEco 工程目录布局摆放）+ 签名材料来源。
                 默认 ~/.nxnative-ohos/local.json5，环境变量 NXNATIVE_LOCAL（或 --local）可指到
                 别处。缺失/缺字段 → 中英文说明 + 示例 + 退出码 2。
                 并做跨平台 DevEco 工具链探测（deveco_toolchain.py，P2-1）：
                 --deveco-home 钉死 → 环境变量与 --node/--hvigorw/--sdk → macOS/Windows 自动探测；
                 找不全 → 中英文引导 + 退出码 2，不产生任何构建区改动
  3 instantiate  template/ → .build/<titleID>/：{{TITLE_ID}}/{{HAP_BUNDLE}}/{{HAP_VERSION}}/
                 {{HAP_LABEL}} 占位替换；档案 *.c、*.h 与 generated/ 拷入 games/<titleID>/；
                 档案 icon.jpg 存在则覆盖两处应用图标（缺省模板中性占位图）；私有素材从素材源
                 硬链进构建区（同盘零拷贝，失败退拷贝）；签名材料写进构建区
                 build-profile.json5（模板的 signingConfigs 永远保持 []，绝不回写模板）
  4 build        hvigor assembleHap（默认增量；--clean 全量重建。构建前后各停一次 daemon，
                 BUILD-RECIPE §2 同款环境：NODE_HOME / DEVECO_SDK_HOME / PATH 带 node）
  5 report       成功时最后两行：`HAP: <签名 HAP 绝对路径>` 与 `BYTES: <纯数字字节数>`；
                 失败时退出码非 0 并打印构建日志尾部 40 行

退出码：0 成功；1 构建失败（含日志尾部）；2 本机私有配置或 DevEco 工具链缺失。

标准命令（在仓库根执行；脚本用 __file__ 自推仓库根，从任何目录调用均可）：
  python3 scripts/build_hap_from_profile.py games/0100000000010000

增量语义：默认复用 .build/<titleID>/，只同步有变化的模板/档案/素材文件再走 hvigor 增量；
每次运行打印本次是「全量重建」还是「增量」以及总耗时秒数。

P2-2：
  --dev-bundle <bundleName>  本次构建临时代替档案 hap_bundle（只改构建区 AppScope/app.json5 的
                             bundleName 与由包名推导的日志面；不改档案文件。rawfile 解包目录仍按
                             档案包名推导——模板 EntryAbility 硬编码 smo/，不能随包名漂）。需与
                             签名材料（p7b）绑定的包名一致，否则真实构建前即报错退出（说明绑定包名）。
  --print-plan               只打印本次实例化计划值（每行「键: 值」：titleID/bundleName/versionName/
                             label/icon/buildArea/assetSource/signing）即退出码 0；不构建、不改任何
                             文件、不因签名问题报错（签名不可用只在 signing 行说明）。给 Agent 动手前
                             核对用。

退出码：0 成功（含 --print-plan）；1 构建失败（含日志尾部）；2 本机私有配置、DevEco 工具链缺失，
或签名材料与本次包名绑定不一致（均发生在动构建区之前）。
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]          # nxnative-ohos/（scripts/ 的上一级）

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:                   # 供任何 cwd / import 方式下找到同目录模块
    sys.path.insert(0, str(_SCRIPTS))
import deveco_toolchain                             # noqa: E402（P2-1 跨平台工具链探测）

LOCAL_CONFIG_DEFAULT = Path("~/.nxnative-ohos/local.json5")
LOCAL_CONFIG_ENV = "NXNATIVE_LOCAL"

LOCAL_CONFIG_EXAMPLE = """{
  // 素材源：按 DevEco 工程目录布局摆放、含不入库素材的目录
  // （rawfile 的 *.patched.bin 与 shadercache、entry/libs 的 .so、
  //   platform/generated/shared_fonts_data.h、games/<titleID>/generated/ 两表头）
  "assetSource": "~/harmony/mario-odessy-harmony",
  // 签名材料来源：任意已在 DevEco 里配好自动签名的工程根 build-profile.json5
  // （脚本只读它的 app.signingConfigs 段；口令只进构建区，绝不进仓库）
  "signingProfile": "~/harmony/mario-odessy-harmony/build-profile.json5",
  // 可选：DevEco Studio 安装位置（默认 /Applications/DevEco-Studio.app）
  "devecoApp": "/Applications/DevEco-Studio.app"
}"""

PROGRESS = False


def ev(kind, **kw):
    """--progress json 事件：一行一个。"""
    print(json.dumps({"event": kind, "ts": round(time.time(), 3), **kw}, ensure_ascii=False), flush=True)


def log(stage, step, detail):
    if PROGRESS:
        print(f"[{stage}] {step}: {detail}", file=sys.stderr)
        ev("step", stage=stage, step=step, say=detail)
    else:
        print(f"[{stage}] {step}: {detail}", flush=True)


def stage(name, status):
    if PROGRESS:
        ev("stage", stage=name, status=status)


def die(msg, code=1):
    print(f"build_hap: {msg}", file=sys.stderr)
    sys.exit(code)


# ---------------------------------------------------------------- JSON5（极小子集）
def parse_json5(text: str):
    """解析 local.json5 / DevEco build-profile.json5 用的小型 JSON5 解析器。

    支持：object/array、双引号与单引号字符串、数字、true/false/null、// 与 /* */ 注释、
    尾逗号、无引号键名。足够覆盖这两类文件；遇到不支持的语法会带位置报错。
    """
    i, n = 0, len(text)

    def skip_ws():
        nonlocal i
        while i < n:
            c = text[i]
            if c in " \t\r\n":
                i += 1
            elif text.startswith("//", i):
                j = text.find("\n", i)
                i = n if j < 0 else j + 1
            elif text.startswith("/*", i):
                j = text.find("*/", i + 2)
                if j < 0:
                    raise ValueError(f"unterminated block comment at {i}")
                i = j + 2
            else:
                return

    def parse_value():
        nonlocal i
        skip_ws()
        if i >= n:
            raise ValueError("unexpected end of input")
        c = text[i]
        if c == "{":
            return parse_object()
        if c == "[":
            return parse_array()
        if c in "\"'":
            return parse_string()
        if c.isdigit() or c in "+-.":
            return parse_number()
        for lit, val in (("true", True), ("false", False), ("null", None)):
            if text.startswith(lit, i):
                i += len(lit)
                return val
        raise ValueError(f"unexpected character {c!r} at {i}")

    def parse_object():
        nonlocal i
        i += 1  # {
        obj = {}
        skip_ws()
        if i < n and text[i] == "}":
            i += 1
            return obj
        while True:
            skip_ws()
            if i < n and text[i] == "}":      # 容忍尾逗号
                i += 1
                return obj
            if i < n and text[i] in "\"'":
                key = parse_string()
            else:
                m = re.match(r"[A-Za-z_$][\w$]*", text[i:])
                if not m:
                    raise ValueError(f"bad object key at {i}")
                key = m.group(0)
                i += len(key)
            skip_ws()
            if i >= n or text[i] != ":":
                raise ValueError(f"expected ':' at {i}")
            i += 1
            obj[key] = parse_value()
            skip_ws()
            if i < n and text[i] == ",":
                i += 1
            elif i < n and text[i] == "}":
                i += 1
                return obj
            else:
                raise ValueError(f"expected ',' or '}}' at {i}")

    def parse_array():
        nonlocal i
        i += 1  # [
        arr = []
        skip_ws()
        if i < n and text[i] == "]":
            i += 1
            return arr
        while True:
            skip_ws()
            if i < n and text[i] == "]":      # 容忍尾逗号
                i += 1
                return arr
            arr.append(parse_value())
            skip_ws()
            if i < n and text[i] == ",":
                i += 1
            elif i < n and text[i] == "]":
                i += 1
                return arr
            else:
                raise ValueError(f"expected ',' or ']' at {i}")

    def parse_string():
        nonlocal i
        quote = text[i]
        i += 1
        out = []
        while i < n:
            c = text[i]
            if c == quote:
                i += 1
                return "".join(out)
            if c == "\\":
                i += 1
                esc = text[i]
                out.append({"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f",
                            "/": "/", "\\": "\\", '"': '"', "'": "'"}.get(esc, esc))
                if esc == "u":
                    out[-1] = chr(int(text[i + 1:i + 5], 16))
                    i += 4
                i += 1
                continue
            out.append(c)
            i += 1
        raise ValueError("unterminated string")

    def parse_number():
        nonlocal i
        m = re.match(r"[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?", text[i:])
        tok = m.group(0)
        i += len(tok)
        return float(tok) if any(ch in tok for ch in ".eE") else int(tok)

    val = parse_value()
    skip_ws()
    if i != n:
        raise ValueError(f"trailing content at {i}")
    return val


# ---------------------------------------------------------------- 小工具
def parse_game_tsv(path: Path) -> dict:
    keys = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 2:
            keys[parts[0]] = parts[1]
    return keys


def build_version(tsv: dict, package: str) -> str:
    """build 行里 package 对应那版的展示版本（如 v393216 → 1.4.1）。"""
    for ln in Path(tsv["_tsv_path"]).read_text(encoding="utf-8").splitlines():
        parts = ln.split("\t")
        if parts and parts[0] == "build" and len(parts) >= 3 and parts[1] == package:
            return parts[2]
    die(f"game.tsv: build 行没有 {package} 的版本（build\\t<ver>\\t<display>\\t…）")


def substitute(text: str, subs: dict) -> str:
    out = text
    for k, v in subs.items():
        out = out.replace("{{" + k + "}}", str(v))
    left = sorted(set(re.findall(r"\{\{[A-Z_][A-Z0-9_]*\}\}", out)))
    if left:
        die(f"unresolved placeholders {left}（模板占位符没被 game.tsv 覆盖）")
    return out


# 占位符=大写字母/下划线开头（首字母排除数字：不误伤 C 代码里的 {{0}} 初始化列表）
PLACEHOLDER_RE = re.compile(r"\{\{[A-Z_][A-Z0-9_]*\}\}")


def render_template_file(src: Path, subs: dict) -> bytes:
    """模板文件 → 实例化字节。文本且含占位符的做替换，其余原样。"""
    raw = src.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw                                    # 图标等二进制：原样
    if not PLACEHOLDER_RE.search(text):
        return raw
    return substitute(text, subs).encode("utf-8")


def link_or_copy(src: Path, dst: Path) -> str:
    """大文件硬链（同盘零拷贝），失败退拷贝。红线：私有素材只进构建区，绝不进仓库跟踪区。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        if dst.exists() or dst.is_symlink():
            dst.unlink()
        dst.hardlink_to(src)
        return "link"
    except OSError:
        shutil.copy2(src, dst)
        return "copy"


def same_stat(path: Path, rec: dict) -> bool:
    try:
        st = path.stat()
    except OSError:
        return False
    return (st.st_size == rec.get("size") and st.st_mtime_ns == rec.get("mtime"))


def same_inode(path: Path, rec: dict) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    return (st.st_ino == rec.get("ino") and st.st_size == rec.get("size")
            and st.st_mtime_ns == rec.get("mtime"))


def stat_rec(path: Path, ino: bool = False) -> dict:
    st = path.lstat() if ino else path.stat()
    rec = {"size": st.st_size, "mtime": st.st_mtime_ns}
    if ino:
        rec["ino"] = st.st_ino
    return rec


def rmtree_retry(path: Path, tries: int = 5):
    """daemon/索引器可能短暂握住构建区句柄：重试兜底，仍失败则改名隔离后尽力删。"""
    for i in range(tries):
        try:
            shutil.rmtree(path)
            return
        except OSError:
            if i == tries - 1:
                alt = path.with_name(f"{path.name}.stale-{int(time.time())}")
                try:
                    path.rename(alt)
                    shutil.rmtree(alt, ignore_errors=True)
                except OSError:
                    pass
                shutil.rmtree(path, ignore_errors=True)
                return
            time.sleep(2)


# ---------------------------------------------------------------- 本机私有配置
def load_local_config(explicit: str) -> dict:
    """读本机私有配置（仓库外）。缺失/缺字段 → 中英文说明 + 示例 + 退出码 2。"""
    if explicit:
        cfg_path = Path(explicit).expanduser()
        how = f"--local {explicit}"
    else:
        env = os.environ.get(LOCAL_CONFIG_ENV)
        if env:
            cfg_path = Path(env).expanduser()
            how = f"{LOCAL_CONFIG_ENV}={env}"
        else:
            cfg_path = LOCAL_CONFIG_DEFAULT.expanduser()
            how = f"{LOCAL_CONFIG_ENV} 未设置，默认 {LOCAL_CONFIG_DEFAULT}"

    def complain(reason_en):
        print(
            "＝＝ 缺少本机私有配置（missing local private config）＝＝\n"
            f"原因/reason: {reason_en}\n"
            f"查找位置/looked at: {cfg_path}（来源/source: {how}）\n"
            "\n"
            "本仓库不含私有素材与签名口令；它们由本机配置指路：\n"
            "This repo ships no private assets or signing secrets; a machine-local config tells the build where they are:\n"
            "  1. 素材源 assetSource：一个按 DevEco 工程目录布局摆放、含不入库素材的目录（rawfile/*.patched.bin、\n"
            "     rawfile/shadercache、entry/libs/arm64-v8a/*.so、cpp/platform/generated/shared_fonts_data.h、\n"
            "     cpp/games/<titleID>/generated/{runtime_tables.h,romfs_config.h}）；\n"
            "  2. 签名来源 signingProfile：任意已在 DevEco「Project Structure → Signing Configs」里配好\n"
            "     自动签名的工程根 build-profile.json5（脚本只读它的 app.signingConfigs 段）。\n"
            "\n"
            "请在下面任一位置创建配置（JSON5，支持注释），或用环境变量 "
            f"{LOCAL_CONFIG_ENV} 指向它：\n"
            f"Create it at either location (JSON5), or point {LOCAL_CONFIG_ENV} at it:\n"
            f"  · {LOCAL_CONFIG_DEFAULT}\n"
            f"  · export {LOCAL_CONFIG_ENV}=/path/to/local.json5\n"
            "\n示例/example:\n" + LOCAL_CONFIG_EXAMPLE + "\n",
            file=sys.stderr)
        sys.exit(2)

    if not cfg_path.is_file():
        complain(f"config file not found（配置文件不存在）: {cfg_path}")
    try:
        cfg = parse_json5(cfg_path.read_text(encoding="utf-8"))
    except ValueError as e:
        complain(f"config is not valid JSON5（配置不是合法 JSON5）: {e}")
    if not isinstance(cfg, dict):
        complain("config root must be an object（配置根必须是对象）")

    for field in ("assetSource", "signingProfile"):
        if field not in cfg or not str(cfg[field]).strip():
            complain(f"field \"{field}\" missing（缺字段 {field}）")
    asset_src = Path(str(cfg["assetSource"])).expanduser().resolve()
    sign_prof = Path(str(cfg["signingProfile"])).expanduser().resolve()
    if not asset_src.is_dir():
        complain(f"assetSource is not a directory（assetSource 不是目录）: {asset_src}")
    if not sign_prof.is_file():
        complain(f"signingProfile is not a file（signingProfile 不是文件）: {sign_prof}")

    deveco_app = Path(str(cfg["devecoApp"])).expanduser() if cfg.get("devecoApp") else None
    cfg_out = {
        "assetSource": asset_src,
        "signingProfile": sign_prof,
        "devecoApp": deveco_app,                        # 可选；工具链探测的候选之一（deveco_toolchain）
        "path": cfg_path,
    }
    return cfg_out


def load_signing_materials(signing_profile: Path, soft: bool = False) -> tuple:
    """从签名来源工程根 build-profile.json5 读 app.signingConfigs（含口令与证书绝对路径）。

    只读：材料只进构建区与本机配置，绝不写进任何被 git 跟踪的文件。
    soft=True（--print-plan 用）：出错不退出，返回 (None, 原因)。
    """
    err = None
    configs = []
    try:
        data = parse_json5(signing_profile.read_text(encoding="utf-8"))
        configs = (data.get("app") or {}).get("signingConfigs") or []
        if not configs:
            err = (f"signingProfile 里 app.signingConfigs 为空（no signingConfigs in {signing_profile}）——"
                   "请先在 DevEco Project Structure → Signing Configs 里完成一次自动签名")
        for c in configs:
            if not isinstance(c, dict) or not c.get("name") or not isinstance(c.get("material"), dict):
                err = f"signingProfile 的 signingConfigs 段缺 name/material（bad signing config entry in {signing_profile}）"
                break
            mat = c["material"]
            for key in ("storeFile", "certpath", "profile"):
                p = Path(str(mat.get(key, ""))).expanduser()
                if not str(mat.get(key, "")).strip():
                    err = f"签名材料 {c['name']}.{key} 为空（missing {key}）"
                    break
                if not p.is_file():
                    err = f"签名材料文件不存在（signing material file missing）: {p}"
                    break
    except (ValueError, OSError) as e:
        err = f"signingProfile 解析失败（cannot parse signing profile）{signing_profile}: {e}"
    if err:
        if soft:
            return None, err
        die(err)
    return configs, None


def check_dev_bundle(b: str) -> str:
    """--dev-bundle 值校验：点分多段包名。"""
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_-]+)+", b):
        die(f"--dev-bundle {b} 不是合法 bundleName（需点分多段，如 com.vibecc.nxhost）", 2)
    return b


def signing_bind_check(signing_configs: list, eff_bundle: str, archive_bundle: str) -> tuple:
    """检查签名 profile（p7b，内嵌 bundle-name）与本次包名是否绑定一致。

    返回 (ok, bound, detail)：ok=False 时真实构建应在动构建区之前报错退出；
    bound=None 表示 p7b 里解析不出包名（跳过校验，交给 hvigor 判定）。
    """
    p7b = Path(str(signing_configs[0]["material"].get("profile", ""))).expanduser()
    try:
        data = p7b.read_bytes()
    except OSError as e:
        return True, None, f"p7b 不可读（{e}），跳过绑定校验，交给 hvigor 判定"
    cands = sorted({b.decode(errors="replace") for b in re.findall(rb"com\.[A-Za-z0-9_.]+", data)},
                   key=lambda s: (s.count("."), len(s)), reverse=True)
    if eff_bundle in cands:
        return True, eff_bundle, f"绑定 {eff_bundle}，与本次一致"
    if archive_bundle in cands:
        return False, archive_bundle, f"签名 profile 绑定 {archive_bundle}"
    if cands:
        return False, cands[0], f"签名 profile 绑定 {cands[0]}（p7b 里既无本次也无档案包名）"
    return True, None, "p7b 里解析不出包名，跳过绑定校验，交给 hvigor 判定"


# ---------------------------------------------------------------- 实例化
def collect_desired(template: Path, archive: Path, asset_src: Path, subs: dict,
                    tid: str, raw_sub: str, modules: list) -> tuple:
    """desired: rel → ("render"|"bytes"|"asset", src_path)；fixed_assets 逐一校验存在。

    - 模板全部文件（.tmpl 实例化后去后缀；含占位符的文本做替换）
    - 档案 *.c、*.h 与 generated/ 整体 → entry/src/main/cpp/games/<tid>/
    - 私有素材（不入库）：rawfile 的 patched.bin 与 shadercache、entry/libs 三个 .so、
      platform/generated/shared_fonts_data.h、games/<tid>/generated/ 两表头（以素材源为准）
    """
    desired = {}
    for f in sorted(template.rglob("*")):
        if not f.is_file():
            continue
        rel = f.relative_to(template).as_posix()
        if rel.endswith(".tmpl"):
            rel = rel[:-len(".tmpl")]
        desired[rel] = ("render", f)

    game_dst = f"entry/src/main/cpp/games/{tid}"
    for pat in ("*.c", "*.h"):
        for f in sorted(archive.glob(pat)):
            if f.is_file():
                desired[f"{game_dst}/{f.name}"] = ("bytes", f)
    gen = archive / "generated"
    if gen.is_dir():
        for f in sorted(gen.rglob("*")):
            if f.is_file():
                desired[f"{game_dst}/generated/{f.relative_to(gen).as_posix()}"] = ("bytes", f)

    # ---- 私有素材（素材源与构建区同相对路径）----
    raw_rel_dir = f"entry/src/main/resources/rawfile/{raw_sub}"
    want_bins = ["rtld"] + [m for m in modules if m != "rtld"]
    for m in want_bins:
        f = asset_src / raw_rel_dir / f"{m}.patched.bin"
        if not f.is_file():
            die(f"素材源缺 {f.relative_to(asset_src)}（asset source missing patched module {m}）")
        desired[f"{raw_rel_dir}/{m}.patched.bin"] = ("asset", f)
    extra = [p.name for p in (asset_src / raw_rel_dir).glob("*.patched.bin")]
    extra = [e for e in extra if f"{e[:-len('.patched.bin')]}" not in want_bins]
    if extra:
        log("instantiate", "rawfile", f"素材源多出未链入的 patched.bin（ignored）: {', '.join(sorted(extra))}")

    fixed = [
        "entry/src/main/resources/rawfile/shadercache/index.json",
        "entry/src/main/resources/rawfile/shadercache/spv.bin",
        "entry/src/main/resources/rawfile/shadercache/index_m27a.json",
        "entry/libs/arm64-v8a/libvulkan.so",
        "entry/libs/arm64-v8a/libvk_swiftshader.so",
        "entry/libs/arm64-v8a/libc++_shared.so",
        "entry/src/main/cpp/platform/generated/shared_fonts_data.h",
        f"{game_dst}/generated/runtime_tables.h",
        f"{game_dst}/generated/romfs_config.h",
    ]
    for rel in fixed:
        f = asset_src / rel
        if not f.is_file():
            die(f"素材源缺 {rel}（asset source missing private file）")
        desired[rel] = ("asset", f)

    # 应用图标按游戏档案取（P2-3）：档案 icon.jpg 存在则覆盖构建区两处 media/icon.jpg（asset 类，
    # 硬链 + inode 增量判据，不会被后续模板同步冲回占位图；档案里撤掉 icon.jpg 则自动回落模板占位图）。
    # 图标必须是原创或自有版权（厂商原图不得入库，pre-commit 扫描图片字节）；缺省保留模板中性占位图。
    archive_icon = archive / "icon.jpg"
    if archive_icon.is_file():
        for rel in ("AppScope/resources/base/media/icon.jpg",
                    "entry/src/main/resources/base/media/icon.jpg"):
            desired[rel] = ("asset", archive_icon)
    return desired


def sync_build_area(out_dir: Path, template: Path, desired: dict, subs: dict, subs_sig: str,
                    manifest: dict, full: bool) -> tuple:
    """把 desired 同步进构建区。返回 (files, synced, removed)。

    增量判据（避免重读大文件）：源文件 stat 未变 且 构建区产物 stat 未变 → 跳过；
    占位值签名（subs_sig）变化（如换 --dev-bundle / 版本号）→ 全部 render 类产物强制重渲染；
    上一轮同步过、这一轮源里已消失的文件 → 删除（rawfile 整目录打包，残留会混进 HAP）。
    """
    prev = manifest.get("files", {})
    stale_subs = manifest.get("subs_sig") != subs_sig
    out: dict = {}
    synced = removed = 0
    for rel, (kind, src) in sorted(desired.items()):
        dst = out_dir / rel
        rec = prev.get(rel)
        src_stat = stat_rec(src, ino=(kind == "asset"))
        if (not full and not (stale_subs and kind == "render")
                and rec and rec.get("src") == src_stat and dst.is_file() and same_stat(dst, rec["dst"])):
            out[rel] = rec
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if kind == "asset":
            mode = link_or_copy(src, dst)
        else:
            data = render_template_file(src, subs) if kind == "render" else src.read_bytes()
            if dst.exists() or dst.is_symlink():
                dst.unlink()
            dst.write_bytes(data)
            shutil.copystat(src, dst)                 # 保源 mtime，hvigor/cmake 增量判据才成立
            mode = "write"
        out[rel] = {"src": src_stat, "dst": stat_rec(dst), "kind": kind, "via": mode}
        synced += 1
    for rel, rec in prev.items():
        if rel not in desired:
            dst = out_dir / rel
            try:
                if dst.is_file() or dst.is_symlink():
                    dst.unlink()
                    removed += 1
            except OSError:
                pass
    return out, synced, removed


def inject_signing(bp_path: Path, signing_configs: list):
    """把签名材料写进构建区 build-profile.json5（模板文件永远不动，signingConfigs 保持 []）。"""
    text = bp_path.read_text(encoding="utf-8")
    cfg_name = signing_configs[0]["name"]
    if '"signingConfigs": []' in text:
        material = json.dumps(signing_configs, indent=2, ensure_ascii=False)
        text = text.replace('"signingConfigs": []', f'"signingConfigs": {material}', 1)
    elif f'"signingConfig": "{cfg_name}"' not in text:
        die("构建区 build-profile.json5 里既没有空 signingConfigs 也没有已有签名配置，模板被改动？")
    if f'"signingConfig": "{cfg_name}"' not in text:
        text, k = re.subn(r'("products"\s*:\s*\[\s*\{\s*"name"\s*:\s*"default"\s*,)',
                          rf'\1 "signingConfig": "{cfg_name}",', text, count=1)
        if k != 1:
            die("构建区 build-profile.json5 的 products[0] 结构与模板不符，无法挂 signingConfig")
    bp_path.write_text(text, encoding="utf-8")


def verify_version_code(app_json5: Path, tsv: dict):
    m = re.search(r'"versionCode"\s*:\s*(\d+)', app_json5.read_text(encoding="utf-8"))
    want = tsv.get("hap_version_code")
    if m and want and m.group(1) != want:
        die(f"versionCode 不一致：game.tsv hap_version_code={want}，模板实例化结果={m.group(1)}"
            "（模板 app.json5.tmpl 与档案值冲突，请核对两处）")


# ---------------------------------------------------------------- 主流程
def main():
    global PROGRESS
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("archive", help="档案目录 games/<titleID>/（或其 game.tsv 路径）")
    ap.add_argument("--out", help="构建区（实例化工程根），缺省 <repo>/.build/<titleID>/")
    ap.add_argument("--clean", action="store_true", help="全量重建（先删构建区再实例化；默认增量复用）")
    ap.add_argument("--dev-bundle", help="本次构建临时代替档案 hap_bundle 的包名（只改构建区 app.json5 与"
                                         "由包名推导的日志面，不改档案；需与签名材料绑定包名一致，否则"
                                         "真实构建前报错退出。换新游戏调试时用它复用已有调试签名）")
    ap.add_argument("--print-plan", action="store_true", help="只打印本次实例化计划值（每行「键: 值」）即退出"
                                                              "码 0：不构建、不改任何文件、不因签名问题报错")
    ap.add_argument("--local", help=f"本机私有配置路径（缺省读环境变量 {LOCAL_CONFIG_ENV}，"
                                    f"再缺省 {LOCAL_CONFIG_DEFAULT}）")
    ap.add_argument("--deveco-home", help="DevEco Studio 安装目录（钉死：按官方布局找不全即退出码 2，不回落；"
                                          "缺省走 环境变量→local.json5→macOS/Windows 自动探测，"
                                          "见 deveco_toolchain.py）")
    ap.add_argument("--node", help="node 可执行（文件或其目录；钉死。候选链：环境变量 DEVECO_NODE→home 派生）")
    ap.add_argument("--hvigorw", help="hvigorw 路径（bin/hvigorw 或 hvigorw.js；钉死。候选链："
                                      "环境变量 DEVECO_HVIGORW→home 派生）")
    ap.add_argument("--sdk", help="HarmonyOS SDK 目录（钉死。候选链：环境变量 DEVECO_SDK_HOME→home 派生）")
    ap.add_argument("--progress", action="store_true", help="每阶段一行 JSON 事件（人类可读日志转 stderr）")
    args = ap.parse_args()
    PROGRESS = args.progress
    t0 = time.time()

    # ---- 1 profile ----
    stage("profile", "start")
    archive = Path(args.archive).expanduser().resolve()
    if archive.name == "game.tsv":
        archive = archive.parent
    tsv_path = archive / "game.tsv"
    if not tsv_path.is_file():
        die(f"档案不存在或没有 game.tsv（archive not found）: {tsv_path}")
    tsv = parse_game_tsv(tsv_path)
    tsv["_tsv_path"] = str(tsv_path)
    for need in ("title_id", "program_id", "name", "modules", "hap_bundle", "hap_label", "package"):
        if need not in tsv:
            die(f"game.tsv missing key {need}（键表见 games/README.md）")
    tid = tsv["title_id"]
    if archive.name != tid:
        die(f"档案目录名 {archive.name} != title_id {tid}（铁律：目录名即 title ID）")
    modules = tsv["modules"].split()                      # 加载序 main subsdk0 sdk
    hap_version = build_version(tsv, tsv["package"])
    raw_sub = tsv["hap_bundle"].rsplit(".", 1)[-1]        # com.vibecc.smo → smo（EntryAbility 解包子目录）
    subs = {
        "TITLE_ID": tid,
        "HAP_BUNDLE": tsv["hap_bundle"],
        "HAP_VERSION": hap_version,
        "HAP_LABEL": tsv["hap_label"],
    }
    log("profile", "game.tsv", f"{tid} {tsv['name']} {hap_version} bundle={tsv['hap_bundle']} modules={' '.join(modules)}")

    # 模板 EntryAbility 的解包子目录必须与 bundle 尾段一致（模板硬编码 smo/，换游戏需先泛化模板）
    ets = (REPO / "template/entry/src/main/ets/entryability/EntryAbility.ets").read_text(encoding="utf-8")
    if f"`{raw_sub}/" not in ets:
        die(f"模板 EntryAbility 解包目录与 bundle 尾段不一致：模板用 smo/，档案推导 {raw_sub}/"
            "（模板硬编码当前游戏解包目录，换游戏需先泛化模板——本步不自动改模板）")
    stage("profile", "done")

    # ---- 2 local ----
    stage("local", "start")
    local = load_local_config(args.local)
    log("local", "config", f"{local['path']}（assetSource={local['assetSource']}）")

    # 本次生效包名：档案 hap_bundle，或 --dev-bundle 临时覆盖（只进构建区 app.json5 与日志面；
    # 不改档案。rawfile 解包目录仍按档案包名推导——模板 EntryAbility 硬编码 smo/，不能随包名漂）。
    bundle = tsv["hap_bundle"]
    if args.dev_bundle:
        bundle = check_dev_bundle(args.dev_bundle)
        subs["HAP_BUNDLE"] = bundle
        log("local", "dev-bundle", f"本次以 {bundle} 代替档案 hap_bundle（rawfile 解包目录仍按 {raw_sub}）")

    # 新模板的 hilog tag 已中性化（platform/game_napi.cpp: LOG_TAG "GameHost"），不存在由包名
    # 推导的日志占位——--dev-bundle 的实际落点即构建区 app.json5 的 bundleName。
    stage("local", "done")

    out_dir = Path(args.out).expanduser().resolve() if args.out else REPO / ".build" / tid
    template = REPO / "template"

    # ---- --print-plan：只打印计划值即退出（不构建、不改任何文件；签名问题绝不报错）----
    if args.print_plan:
        mats, err = load_signing_materials(local["signingProfile"], soft=True)
        if mats is None:
            signing_line = f"signing: no（{err}）"
        else:
            ok, bound, detail = signing_bind_check(mats, bundle, tsv["hap_bundle"])
            if not ok:
                signing_line = f"signing: no（{detail}，与本次 {bundle} 不一致——真实构建会报错退出）"
            else:
                signing_line = f"signing: yes（{mats[0]['name']}，{detail}）"
        icon_line = (f"icon: games/{tid}/icon.jpg" if (archive / "icon.jpg").is_file()
                     else "icon: 模板占位图")
        for ln in (f"titleID: {tid}",
                   f"bundleName: {bundle}",
                   f"versionName: {hap_version}",
                   f"label: {tsv['hap_label']}",
                   icon_line,
                   f"buildArea: {out_dir}",
                   f"assetSource: {local['assetSource']}",
                   signing_line):
            print(ln)
        if args.dev_bundle:
            print(f"devBundle: {bundle}（临时覆盖档案 hap_bundle {tsv['hap_bundle']}，未落任何文件）")
        sys.exit(0)

    signing_configs, _ = load_signing_materials(local["signingProfile"])

    # ---- 工具链：P2-1 跨平台探测（--deveco-home 钉 → env/--node/--hvigorw/--sdk → 自动探测）。
    # 失败在实例化之前抛出（退出码 2）：构建区零改动。
    try:
        tc = deveco_toolchain.resolve(deveco_home=args.deveco_home, node=args.node,
                                      hvigorw=args.hvigorw, sdk=args.sdk,
                                      config_home=local.get("devecoApp"))
    except deveco_toolchain.ToolchainError as e:
        print(str(e), file=sys.stderr)
        sys.exit(2)
    for n in tc.notes:
        log("local", "toolchain-note", n)
    log("local", "toolchain", tc.describe())

    # ---- 签名绑定预检（P2-2）：--dev-bundle（或档案包名）与签名材料 p7b 绑定的包名不一致时，
    # 真实构建之前就明确报错退出（说明绑的是哪个包名），不等 hvigor 签名阶段才失败。
    ok, bound, detail = signing_bind_check(signing_configs, bundle, tsv["hap_bundle"])
    if not ok:
        die(f"本次包名 {bundle} 与签名材料绑定的包名不一致（{detail}，材料 "
            f"{signing_configs[0]['material'].get('profile')}）。\n"
            f"调试新包名请先用该包名在 DevEco（File → Project Structure → Signing Configs → Fix）"
            f"生成一次签名材料，并把 local.json5 的 signingProfile 指向它；或改用绑定该包名的材料。", 2)
    log("local", "signing", f"{len(signing_configs)} 份签名材料（{detail}）")

    # ---- 3 instantiate ----
    stage("instantiate", "start")
    full = bool(args.clean) or not (out_dir / ".build-manifest.json").is_file()
    manifest_path = out_dir / ".build-manifest.json"
    manifest = {"title_id": tid, "files": {}}
    if full and out_dir.exists():
        rmtree_retry(out_dir)
    if full:
        mode_say = f"全量重建（--clean 或首次；构建区 {out_dir}）"
    else:
        old = manifest_path.read_text(encoding="utf-8")
        try:
            old_manifest = json.loads(old)
        except json.JSONDecodeError:
            old_manifest = {}
        manifest = old_manifest if old_manifest.get("title_id") == tid else {"title_id": tid, "files": {}}
        mode_say = f"增量（复用构建区 {out_dir}）"
    log("instantiate", "mode", mode_say)

    desired = collect_desired(template, archive, local["assetSource"], subs, tid, raw_sub, modules)
    subs_sig = repr(sorted(subs.items()))
    old_subs_sig = manifest.get("subs_sig")
    files, synced, removed = sync_build_area(out_dir, template, desired, subs, subs_sig, manifest, full)
    manifest["files"] = files
    manifest["subs_sig"] = subs_sig
    note = "" if (full or old_subs_sig == subs_sig) else "；占位值有变，模板产物已全部重渲染"
    log("instantiate", "sync", f"{len(files)} 文件在位（本轮同步 {synced}、清理过期 {removed}）{note}")
    icon_line = (f"档案图标（{f'games/{tid}/icon.jpg'}）覆盖 AppScope/entry 两处 media/icon.jpg"
                 if (archive / "icon.jpg").is_file() else "档案无 icon.jpg，保留模板中性占位图")
    log("instantiate", "icon", icon_line)

    app_json5 = out_dir / "AppScope/app.json5"
    verify_version_code(app_json5, tsv)
    inject_signing(out_dir / "build-profile.json5", signing_configs)
    log("instantiate", "signing", f"{len(signing_configs)} 份签名材料注入构建区 build-profile.json5"
                                  f"（name={signing_configs[0]['name']}；模板保持 signingConfigs: []）")
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    stage("instantiate", "done")

    # ---- 4 build ----
    stage("build", "start")
    env = tc.build_env()                                   # NODE_HOME / DEVECO_SDK_HOME / PATH 带 node
    build_log = out_dir / "build-log.txt"

    def hvigor(hv_args, append=False) -> int:
        cmd = tc.hvigor_command(hv_args)                   # bash 壳直接跑；hvigorw.js 由 node 跑
        mode = "a" if append else "w"                      # 每轮新日志：失败时的尾部 40 行必属本轮
        with build_log.open(mode, encoding="utf-8", errors="replace") as lf:
            lf.write(f"$ {' '.join(cmd)}\n")
            lf.flush()
            return subprocess.run(cmd, cwd=out_dir, env=env, stdout=lf, stderr=subprocess.STDOUT).returncode

    if hvigor(["--stop-daemon"]) != 0:                     # BUILD-RECIPE §2：构建前后各停一次 daemon
        log("build", "stop-daemon", "前置 --stop-daemon 失败（继续构建）")
    rc = hvigor(["--mode", "module", "-p", "product=default", "assembleHap"], append=True)
    hvigor(["--stop-daemon"], append=True)

    hap = out_dir / "entry/build/default/outputs/default/entry-default-signed.hap"
    if rc != 0 or not hap.is_file():
        unsigned = out_dir / "entry/build/default/outputs/default/entry-default-unsigned.hap"
        why = f"rc={rc}" if rc != 0 else "未产出签名 HAP"
        if rc == 0 and unsigned.is_file():
            why += "（构建成功但产物是 unsigned：签名材料或 bundleName 与 p7b 不匹配？）"
        text = build_log.read_text(encoding="utf-8", errors="replace")
        tail = "\n".join(text.splitlines()[-40:])
        print(f"build_hap: hvigor FAILED（{why}）——构建日志尾部 40 行：\n{tail}\n完整日志：{build_log}",
              file=sys.stderr)
        sys.exit(1)
    log("build", "hvigor", "BUILD SUCCESSFUL（signed）")
    stage("build", "done")

    # ---- 5 report ----
    stage("report", "start")
    size = hap.stat().st_size
    secs = time.time() - t0
    log("report", "hap", f"{hap}（{size} bytes，{secs:.1f}s）")
    if PROGRESS:
        ev("result", hap=str(hap), bytes=size, secs=round(secs, 1),
           mode="full" if full else "incremental", synced=synced, removed=removed)
    stage("report", "done")
    print(f"[done] {'全量重建' if full else '增量'}，耗时 {secs:.1f}s")
    print(f"HAP: {hap}")
    print(f"BYTES: {size}")


if __name__ == "__main__":
    main()
