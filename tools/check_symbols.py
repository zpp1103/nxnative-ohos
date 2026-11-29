#!/usr/bin/env python3
"""check_symbols.py —— 新游戏「符号缺口」静态扫描器（P2-3）。

对档案 games/<titleID> 做：客体模块未定义符号 ∪ ↔ 宿主 libgame.so 导出面 的静态对照，
按四桶归类（已实现 / 已有桩 / 系统库提供 / 缺失必补），写 Markdown + JSON 两份报告进
构建区（.build/ 已被 git 忽略），并给门禁三行机器信号（MODULES / UND / MISSING）。
退出码：0 = 缺失必补为 0；1 = 有缺失（给 Agent 的信号，不是报错）；2 = 环境/输入问题
（本机私有配置缺失、HAP 未出包、素材模块缺文件或格式不认识）。

用法（门禁从任何目录用绝对路径调用均可；仓库根从 __file__ 自推，不写任何本机路径）：
  python3 tools/check_symbols.py games/<titleID> [--out <报告路径前缀>] [--local <local.json5>]
  缺省报告：<repo>/.build/<titleID>/check_symbols.md 与 .json；--out 给前缀则两份都落在
  <前缀>.md / <前缀>.json。

输入与口径（报告里同名小节逐条展开）：
  · 客体模块：素材源 entry/src/main/resources/rawfile/<raw_sub>/<模块>.patched.bin。
    子目录与模块清单沿 build_hap_from_profile.py 的做法（collect_desired:515）：
    子目录 = hap_bundle 尾段（com.vibecc.smo → smo）；模块 = rtld 优先 + game.tsv modules。
    注意：这些映像不是带节头的 ELF 文件，而是 nxnative 重写器的 NSO/MOD0 布线内存映像
    （u32@4=MOD0 偏移 → 动态表 → DT_SYMTAB/DT_STRTAB/DT_HASH，与 tools/prepare_runtime.py:
    module_table 同法；DT 值按文件偏移读）。rtld/…/*.patched.bin 四类都按此解析。
  · 宿主导出面：构建区最近一次出包 HAP（.build/<titleID>/entry/build/default/outputs/
    default/entry-default-signed.hap）里 libs/arm64-v8a/libgame.so 的 .dynsym。
    标准带节头 ELF64，纯标准库解析（zipfile + struct），不依赖 pyelftools/readelf/nm。
  · 本机私有配置：import 复用 scripts/build_hap_from_profile.py 的 load_local_config /
    parse_game_tsv（能 import 就复用，不复制第二份；其缺配置引导 + 退出码 2 一并沿用）。

分桶（按 UND 并集逐符号判定，先命中先归桶）：
  1 已有桩   导出于 libgame.so，且该名字由桩源文件定义（文件名含 stub 的源文件——
             platform/ohos_compat/ohos_stub.c、nvn_vk2/ohos_dm_stub.c 这类；源码树优先
             取构建区实例、缺则 template/。口径：解析其中非 static 全局定义，函数定义
             + 简单数据定义；typedef/static/extern 除外）。
  2 已实现   导出于 libgame.so，且不是桩源提供的。
  3 系统库   未导出、也未被任何客体模块定义，命中实现保留名/系统名单：`__` 开头的
             保留命名空间（rtld 链接边界标记 __rel_* 等全在此）、__cxa_/__gxx_/_Unwind/
             __aeabi_ 等，libc/libm/pthread/dl/unistd/stdio 等 POSIX 与 OHOS NDK 公共
             符号精确名单（SYSTEM_NAMES / math 三后缀展开）。名单可能偏窄：真实可解析
             但名单外的符号会计入缺失——宁多报缺失不漏报。
  4 缺失必补 其余。这是给移植者的清单：宿主侧要实现/接线/确认的符号。
  UND 口径（四桶之和必须恰等于 stdout 的 UND）：客体模块 .dynsym 未定义符号并集
  再剔除客体模块自身定义面——UND 名字被其他客体模块定义的，运行期 loader.c
  relocate() 走 runtime_symbol()（loader.c:337，遍历全部客体模块定义面，loader.c:110）
  就地解析，轮不到宿主补，也不属于四桶任何一类；净未定义才是四桶的分桶对象
  （SMO 实测：原始并集 1243 → 净 25）。原始并集另记 JSON und_raw_union / MD 表行，
  跨模块剔除清单在报告 cross_module 节全列备查。
  运行期兜底提示：loader 还会过 observer/override 名表（loader.c:329/335，
  platform/services.c:467/472），那是运行期字符串表，静态扫描不可见——"缺失"里若某
  符号其实被这两张表接走，以运行日志为准。

stdout（最后三行，只有这三行进 stdout；进度/说明全走 stderr）：
  MODULES: <扫描的客体模块数>
  UND: <净未定义符号数（四桶之和恒等于它）>
  MISSING: <缺失必补数>
"""
import argparse
import json
import re
import struct
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True                    # import 复用不落 __pycache__（.gitignore 本也忽略）

_REPO = Path(__file__).resolve().parents[1]       # nxnative-ohos/（tools/ 的上一级）
_SCRIPTS = _REPO / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))
import build_hap_from_profile as bhp              # noqa: E402 复用其配置解析（parse_json5/parse_game_tsv/load_local_config）

STUB_BASENAME = "stub"                            # 桩文件判据：源文件名含 "stub"（ohos_stub.c / ohos_dm_stub.c / *_stubs.c / *stub*.cpp…）
SRC_RELPATH = "entry/src/main/cpp"                # 构建区实例与 template 同相对路径
HAP_RELPATH = "entry/build/default/outputs/default/entry-default-signed.hap"
HAP_MEMBER = "libs/arm64-v8a/libgame.so"

ST_DYNSYM, ST_STRTAB = 11, 3
SHN_UNDEF, SHN_XINDEX = 0, 0xFFFF
STB_LOCAL, STB_GLOBAL, STB_WEAK = 0, 1, 2
DT_NULL, DT_HASH, DT_STRTAB, DT_SYMTAB, DT_STRSZ = 0, 4, 5, 6, 10
DT_SYMENT, DT_GNU_HASH = 11, 0x6FFFFEF5
PT_LOAD, PT_DYNAMIC = 1, 2

BIND_NAME = {STB_LOCAL: "LOCAL", STB_GLOBAL: "GLOBAL", STB_WEAK: "WEAK"}
VIS_NAME = {0: "DEFAULT", 1: "INTERNAL", 2: "HIDDEN", 3: "PROTECTED"}


def p(msg):
    print(f"[check_symbols] {msg}", file=sys.stderr, flush=True)


def die(msg, code=2):
    print(f"check_symbols: {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


# ============================================================ ELF64 / NSO(MOD0) 解析（纯标准库）
def _cstr(buf, off, end=None):
    if end is not None:                              # 有界：在 [off, end) 内找 NUL（prepare_runtime 同法）
        e = buf.find(b"\0", off, end)
        off_e = end if e < 0 else e
        return buf[off:off_e].decode("utf-8", "replace")
    e = buf.find(b"\0", off)
    if e < 0:
        return ""
    return buf[off:e].decode("utf-8", "replace")


class SymView:
    """一份动态符号表的视角：und={name:(bind,vis)}、defined={name:(bind,vis,shndx)}、nsym。"""

    def __init__(self, label):
        self.label = label
        self.nsym = 0
        self.und = {}        # name -> (bind, vis)
        self.defined = {}    # name -> (bind, vis, shndx)
        self.local_defined = 0
        self.defined_hidden_global = 0   # GLOBAL/HIDDEN 等非默认 visibility（口径用）

    def add(self, name, bind, vis, shndx):
        if not name:
            return
        if shndx == SHN_UNDEF:
            self.und.setdefault(name, (bind, vis))
        else:
            if bind == STB_LOCAL:
                self.local_defined += 1
                return                          # LOCAL 定义不构成导出面（跨模块不可绑定）
            if vis in (2, 3):                   # HIDDEN/PROTECTED：记数，口径里说明
                self.defined_hidden_global += 1
            self.defined.setdefault(name, (bind, vis, shndx))


def _feed_symbols(view, data, symtab_off, strtab_off, strsz, nsym, entsize=24):
    if entsize != 24:
        die(f"{view.label}: 非法 DT_SYMENT/entsize={entsize}（ELF64 必为 24）")
    for i in range(nsym):
        try:
            st_name, st_info, st_other, st_shndx, _val, _sz = struct.unpack_from(
                "<IBBHQQ", data, symtab_off + entsize * i)
        except struct.error:
            die(f"{view.label}: 符号表越界（nsym={nsym} @ {symtab_off:#x}）")
        if st_shndx == SHN_XINDEX:
            die(f"{view.label}: SHN_XINDEX 扩展节号不支持（极少见；需要时再说）")
        name = _cstr(data, strtab_off + st_name, strtab_off + strsz)
        view.add(name, st_info >> 4, st_other & 3, st_shndx)
    view.nsym = nsym


def _count_by_hash(data, tags, label):
    """nsym：DT_HASH nchain 优先，DT_GNU_HASH 兜底，都没有则报错。"""
    if DT_HASH in tags:
        return struct.unpack_from("<I", data, tags[DT_HASH] + 4)[0]
    if DT_GNU_HASH in tags:
        g = tags[DT_GNU_HASH]
        nbucket, symoffset, bloom_size, _shift = struct.unpack_from("<IIII", data, g)
        buckets_at = g + 16 + 8 * bloom_size
        chains_at = buckets_at + 4 * nbucket
        hi = symoffset
        for i in range(nbucket):
            b = struct.unpack_from("<I", data, buckets_at + 4 * i)[0]
            if b < symoffset:
                continue
            j = b
            while not struct.unpack_from("<I", data, chains_at + 4 * (j - symoffset))[0] & 1:
                j += 1
            hi = max(hi, j)
        return hi + 1
    die(f"{label}: 动态表既无 DT_HASH 也无 DT_GNU_HASH，符号总数无法确定")


def parse_nso_image(data, label):
    """客体模块（nxnative 重写器产物）：NSO/MOD0 布线内存映像，DT 值=文件偏移。

    同 tools/prepare_runtime.py module_table 的读法：u32@4=MOD0 偏移 → MOD0+4 处 i32
    =动态表相对 MOD0 的偏移 → 16 字节 Elf64_Dyn 走到 DT_NULL。
    """
    if len(data) < 12:
        die(f"{label}: 映像过小（{len(data)} 字节），不是客体模块")
    mod0 = struct.unpack_from("<I", data, 4)[0]
    if not (0 < mod0 < len(data) - 4) or data[mod0:mod0 + 4] != b"MOD0":
        die(f"{label}: u32@4 指到 {mod0:#x} 但那里不是 MOD0 —— 不是 nxnative 重写器产物？"
            "（素材源里的 *.patched.bin 应为 NSO/MOD0 映像）")
    dyn = mod0 + struct.unpack_from("<i", data, mod0 + 4)[0]
    tags = {}
    for off in range(dyn, min(len(data), dyn + 4096 * 16), 16):
        tag, value = struct.unpack_from("<qQ", data, off)
        if tag == DT_NULL:
            break
        tags[tag] = value
    else:
        die(f"{label}: 动态表未在 64K 项内终止")
    for need in (DT_STRTAB, DT_SYMTAB, DT_STRSZ):
        if need not in tags:
            die(f"{label}: 动态表缺 DT tag {need}（STRTAB/SYMTAB/STRSZ）")
    nsym = _count_by_hash(data, tags, label)
    view = SymView(label)
    _feed_symbols(view, data, tags[DT_SYMTAB], tags[DT_STRTAB], tags[DT_STRSZ], nsym,
                  entsize=tags.get(DT_SYMENT, 24))
    return view


def parse_elf64_dynsym(data, label):
    """标准 ELF64：节头找 SHT_DYNSYM（+sh_link 字符串表）；无节头回退 PT_DYNAMIC。"""
    if len(data) < 64 or data[:4] != b"\x7fELF":
        die(f"{label}: 不是 ELF（magic={data[:4]!r}）")
    ei_class, ei_data = data[4], data[5]
    if ei_class != 2 or ei_data != 1:
        die(f"{label}: 只支持 ELF64 小端（class={ei_class} data={ei_data}）")
    e_shoff, = struct.unpack_from("<Q", data, 0x28)
    e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", data, 0x3A)
    if e_shoff and e_shentsize >= 64:
        if e_shnum == 0:                              # 扩展节号：真实节数在节头 0 的 sh_size
            e_shnum = struct.unpack_from("<Q", data, e_shoff + 0x20)[0]
        shs = []
        for i in range(e_shnum):
            sh_type, = struct.unpack_from("<I", data, e_shoff + e_shentsize * i + 4)
            sh_offset, sh_size = struct.unpack_from("<QQ", data, e_shoff + e_shentsize * i + 0x18)
            sh_link, = struct.unpack_from("<I", data, e_shoff + e_shentsize * i + 0x28)
            sh_entsize, = struct.unpack_from("<Q", data, e_shoff + e_shentsize * i + 0x38)
            shs.append((sh_type, sh_offset, sh_size, sh_link, sh_entsize))
        for sh_type, sh_offset, sh_size, sh_link, sh_entsize in shs:
            if sh_type != ST_DYNSYM or sh_link >= len(shs):
                continue
            str_off, str_size = shs[sh_link][1], shs[sh_link][2]
            if shs[sh_link][0] != ST_STRTAB:
                die(f"{label}: .dynsym 的 sh_link 不指向字符串表（type={shs[sh_link][0]}）")
            nsym = sh_size // (sh_entsize or 24)
            view = SymView(label)
            _feed_symbols(view, data, sh_offset, str_off, str_size, nsym,
                          entsize=sh_entsize or 24)
            return view
        p(f"{label}: 有节头但没有 SHT_DYNSYM 节，回退 PT_DYNAMIC")
    # ---- 回退：PT_DYNAMIC（DT 值是 vaddr，需经 PT_LOAD 折算文件偏移）----
    e_phoff, = struct.unpack_from("<Q", data, 0x20)
    e_phentsize, e_phnum = struct.unpack_from("<HH", data, 0x36)
    loads, dyn_at = [], None
    for i in range(e_phnum):
        p_type, = struct.unpack_from("<I", data, e_phoff + e_phentsize * i)
        p_offset, p_vaddr, _pa, p_filesz = struct.unpack_from("<QQQQ", data, e_phoff + e_phentsize * i + 8)
        if p_type == PT_LOAD:
            loads.append((p_vaddr, p_offset, p_filesz))
        elif p_type == PT_DYNAMIC:
            dyn_at = (p_offset, p_filesz)
    if dyn_at is None:
        die(f"{label}: 既无可用的节头/.dynsym，也无 PT_DYNAMIC —— 无法取动态符号表")

    def v2o(vaddr):
        for v, o, sz in loads:
            if v <= vaddr < v + sz:
                return o + (vaddr - v)
        die(f"{label}: vaddr {vaddr:#x} 不在任何 PT_LOAD 内")

    tags, off = {}, dyn_at[0]
    while off + 16 <= dyn_at[0] + dyn_at[1]:
        tag, value = struct.unpack_from("<qQ", data, off)
        off += 16
        if tag == DT_NULL:
            break
        tags[tag] = value
    for need in (DT_STRTAB, DT_SYMTAB, DT_STRSZ):
        if need not in tags:
            die(f"{label}: PT_DYNAMIC 缺 DT tag {need}")
    hash_tags = {k: v2o(tags[k]) for k in (DT_HASH, DT_GNU_HASH) if k in tags}
    if not hash_tags:
        die(f"{label}: PT_DYNAMIC 无 DT_HASH/DT_GNU_HASH，符号总数无法确定")
    nsym = _count_by_hash(data, hash_tags, label)
    view = SymView(label)
    _feed_symbols(view, data, v2o(tags[DT_SYMTAB]), v2o(tags[DT_STRTAB]), tags[DT_STRSZ], nsym,
                  entsize=tags.get(DT_SYMENT, 24))
    return view


# ============================================================ 桩源文件的非 static 全局定义提取
_ATTRIBUTE_RE = re.compile(r"__attribute__\s*\(\([^()]*(?:\([^()]*\)[^()]*)*\)\)", re.S)
_IDENT_BEFORE_PAREN_RE = re.compile(r"([A-Za-z_]\w*)\s*$")
_DATA_INIT_RE = re.compile(r"([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*=")
_DATA_TENTATIVE_RE = re.compile(r"([A-Za-z_]\w*)\s*$")
_KEYWORDS = {"if", "for", "while", "switch", "return", "sizeof", "case", "do", "else"}
_TRANSPARENT_OPEN_RE = re.compile(r"(?:\bextern\s*\"[^\"]*\"|\bnamespace\b[^{;]*)\s*$")


def strip_c_noise(text):
    """去注释/字符串字面量/预处理行（内容整段抹成空格，保持括号配平）。"""
    out = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "/" and text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif c == "/" and text.startswith("/*", i):
            j = text.find("*/", i + 2)
            out.append(" ")
            i = n if j < 0 else j + 2
        elif c in "\"'":
            quote = c
            out.append(quote)
            i += 1
            while i < n:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == quote:
                    break
                i += 1
            out.append(quote)
            i += 1
        else:
            out.append(c)
            i += 1
    text = "".join(out)
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


def stub_defined_names(path):
    """桩源里的非 static 全局定义名集合：函数定义 + 简单数据定义（口径见模块 docstring）。"""
    text = strip_c_noise(path.read_text(encoding="utf-8", errors="replace"))
    names, depth, seg_start = set(), 0, 0
    skip_tentative_next = False   # typedef/struct/enum 块收尾后的 `Name;` 是类型名不是定义

    def fn_name_of(header):
        if re.search(r"\b(?:typedef|static|extern)\b", header):
            return None
        h = _ATTRIBUTE_RE.sub(" ", header)
        close = h.rfind(")")
        if close < 0:
            return None
        depth_p, open_at = 0, -1
        for k in range(close, -1, -1):
            if h[k] == ")":
                depth_p += 1
            elif h[k] == "(":
                depth_p -= 1
                if depth_p == 0:
                    open_at = k
                    break
        if open_at < 0:
            return None
        m = _IDENT_BEFORE_PAREN_RE.search(h[:open_at])
        if not m or m.group(1) in _KEYWORDS:
            return None
        return m.group(1)

    def data_name_of(stmt):
        if re.search(r"\b(?:typedef|static|extern)\b", stmt):
            return None
        stmt = _ATTRIBUTE_RE.sub(" ", stmt)         # 先抹 __attribute__((…))，再看剩余括号
        if "(" in stmt:
            return None
        if "=" in stmt:
            m = _DATA_INIT_RE.search(stmt)
        else:
            m = _DATA_TENTATIVE_RE.search(stmt)     # 隐式声明式定义（如 char _mh_execute_header;）
        return m.group(1) if m and m.group(1) not in _KEYWORDS else None

    for i, ch in enumerate(text):
        if ch == "{":
            if depth == 0:
                header = text[seg_start:i]
                if _TRANSPARENT_OPEN_RE.search(header.lstrip()):
                    # extern "C" { / namespace … {：透传括号，不抬深度（里面的定义仍是全局面）
                    seg_start = i + 1
                    continue
                name = fn_name_of(header)
                skip_tentative_next = bool(
                    re.search(r"\b(?:typedef|struct|union|enum|class)\b", header))
                if name:
                    names.add(name)
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
            if depth == 0:
                seg_start = i + 1
        elif ch == ";" and depth == 0:
            stmt = text[seg_start:i]
            if skip_tentative_next:
                # 类型收尾（…} OhosPadCh;）：只认带 = 的显式数据定义
                name = None
                s2 = _ATTRIBUTE_RE.sub(" ", stmt)
                if "=" in s2 and "(" not in s2:
                    m = _DATA_INIT_RE.search(s2)
                    name = m.group(1) if m and m.group(1) not in _KEYWORDS else None
            else:
                name = data_name_of(stmt)
            if name:
                names.add(name)
            skip_tentative_next = False
            seg_start = i + 1
    return names


# ============================================================ 系统库 / 保留名匹配（保守名单，宁窄勿宽）
SYSTEM_PREFIXES = (
    # 实现保留命名空间（C/C++ 标准保留给实现；宿主自补接口不该用保留名）
    "__",
    # 编译器/运行时/ sanitizers / unwind
    "_Unwind", "__cxa_", "__gxx_", "__emutls_", "__atomic_", "__sync_", "__aeabi_",
    "__asan_", "__ubsan_", "__msan_", "__tsan_", "__sanitizer_", "__unw_",
    # OHOS NDK / NAPI 公共面
    "OH_", "napi_",
)

_CXX_ABI_EXACT = (
    "_Znwm", "_ZnwmRKSt9nothrow_t", "_ZnwmSt11align_val_t", "_ZnwmSt11align_val_tRKSt9nothrow_t",
    "_Znaj", "_ZnajRKSt9nothrow_t", "_ZnajSt11align_val_t", "_ZnajSt11align_val_tRKSt9nothrow_t",
    "_ZdlPv", "_ZdlPvm", "_ZdlPvRKSt9nothrow_t", "_ZdlPvmSt11align_val_t", "_ZdlPvSt11align_val_t",
    "_ZdaPv", "_ZdaPvm", "_ZdaPvRKSt9nothrow_t", "_ZdaPvmSt11align_val_t", "_ZdaPvSt11align_val_t",
    "__gxx_personality_v0",
    "_ZTVN10__cxxabiv117__class_type_infoE", "_ZTVN10__cxxabiv120__si_class_type_infoE",
    "_ZTVN10__cxxabiv121__vmi_class_type_infoE",
    "_ZTIN10__cxxabiv117__class_type_infoE", "_ZTIN10__cxxabiv120__si_class_type_infoE",
    "_ZTIN10__cxxabiv121__vmi_class_type_infoE",
    "_ZTSN10__cxxabiv117__class_type_infoE", "_ZTSN10__cxxabiv120__si_class_type_infoE",
    "_ZTSN10__cxxabiv121__vmi_class_type_infoE",
    "_ZSt9terminatev", "_ZSt14terminate_handler",
)

_MATH_BASES = (
    "sin cos tan asin acos atan atan2 sinh cosh tanh exp exp2 expm1 log log10 log2 log1p pow sqrt cbrt "
    "hypot fabs floor ceil round lround llround rint lrint llrint nearbyint trunc fmod remainder remquo "
    "copysign nan fmax fmin fdim fma frexp ldexp scalbn scalbln modf erf erfc tgamma lgamma j0 j1 y0 y1 "
    "drem significand"
).split()

_LIBC_EXACT = """
malloc calloc realloc free aligned_alloc posix_memalign malloc_usable_size reallocarray
memcpy memmove memset memcmp memchr memrchr memmem mempcpy memalign bcopy bzero bcmp index rindex
strlen strnlen strcpy strncpy stpcpy stpncpy strcat strncat strcmp strncmp strcasecmp strncasecmp
strchr strrchr strchrnul strstr strcasestr strtok strtok_r strspn strcspn strpbrk strdup strndup
strlcpy strlcat strsignal strerror strerror_r strcoll strxfrm ffs ffsl ffsll
printf fprintf sprintf snprintf asprintf vasprintf vprintf vfprintf vsprintf vsnprintf
puts putchar fputc fputs fwrite fread getchar fgetc getc fgets ungetc fflush feof ferror clearerr
fopen fdopen freopen fclose fseek ftell ftello fgetpos fsetpos rewind fileno setbuf setvbuf
remove rename tmpfile fscanf scanf sscanf vscanf vsscanf vfscanf getline getdelim
popen pclose stdin stdout stderr
flockfile ftrylockfile funlockfile fseeko
open close read write lseek lseek64 ftruncate dup dup2 dup3 pipe pipe2
isatty ttyname link linkat unlink unlinkat symlink symlinkat mkdir mkdirat rmdir
chdir fchdir getcwd access faccessat stat lstat fstat fstatat chmod fchmod fchmodat
chown lchown fchown fchownat utime utimes futimens utimensat
nanosleep usleep sleep getpagesize sysconf confstr pathconf fpathconf
getpid getppid getuid geteuid getgid getegid gettid gethostname uname sync fsync fdatasync truncate
pread pwrite pread64 pwrite64 readv writev poll select pselect fcntl ioctl flock lockf alarm ualarm
sendfile copy_file_range getdents64
opendir readdir readdir_r telldir seekdir rewinddir closedir dirfd scandir alphasort
syscall getpid
exit _exit _Exit atexit at_quick_exit abort quick_exit
system getenv setenv unsetenv putenv clearenv
wait waitpid waitid fork vfork execv execve execvp execvpe execl execle execlp
posix_spawn posix_spawnp posix_spawn_file_actions_init posix_spawn_file_actions_destroy
posix_spawn_file_actions_addopen posix_spawn_file_actions_addclose posix_spawn_file_actions_adddup2
posix_spawnattr_init posix_spawnattr_destroy posix_spawnattr_setflags posix_spawnattr_getflags
getrusage getrlimit setrlimit prlimit
qsort qsort_r bsearch abs labs llabs div ldiv lldiv
atoi atol atoll strtol strtoul strtoll strtoull strtof strtod strtold
imaxabs imaxdiv strtoimax strtoumax
rand srand random srandom rand_r drand48 erand48 lrand48 nrand48 mrand48 seed48 lcong48
arc4random arc4random_buf arc4random_uniform getentropy
realpath abort assert getopt getopt_long getopt_long_only
iconv iconv_open iconv_close regcomp regexec regerror regfree fnmatch glob globfree
setlocale localeconv newlocale duplocale freelocale uselocale nl_langinfo
time gettimeofday clock_gettime clock_getres clock_settime clock_nanosleep clock_getcpuclockid
localtime localtime_r gmtime gmtime_r mktime timegm asctime asctime_r ctime ctime_r
strftime strptime tzset difftime timespec_get tzname timezone daylight
dlopen dlsym dlvsym dlclose dlerror dladdr dlinfo dl_iterate_phdr
pthread_create pthread_exit pthread_join pthread_detach pthread_self pthread_equal
pthread_kill pthread_cancel pthread_once pthread_atfork pthread_sigmask pthread_getcpuclockid
pthread_attr_init pthread_attr_destroy pthread_attr_getstack pthread_attr_setstack
pthread_attr_getstacksize pthread_attr_setstacksize pthread_attr_getstackaddr pthread_attr_setstackaddr
pthread_attr_getdetachstate pthread_attr_setdetachstate pthread_attr_getguardsize pthread_attr_setguardsize
pthread_attr_getscope pthread_attr_setscope pthread_attr_getschedparam pthread_attr_setschedparam
pthread_attr_getschedpolicy pthread_attr_setschedpolicy pthread_attr_getinheritsched pthread_attr_setinheritsched
pthread_getschedparam pthread_setschedparam
pthread_mutex_init pthread_mutex_destroy pthread_mutex_lock pthread_mutex_trylock pthread_mutex_unlock
pthread_mutex_timedlock pthread_mutex_consistent_np
pthread_mutexattr_init pthread_mutexattr_destroy pthread_mutexattr_settype pthread_mutexattr_gettype
pthread_cond_init pthread_cond_destroy pthread_cond_wait pthread_cond_timedwait pthread_cond_signal
pthread_cond_broadcast pthread_condattr_init pthread_condattr_destroy pthread_condattr_setclock
pthread_condattr_getclock
pthread_rwlock_init pthread_rwlock_destroy pthread_rwlock_rdlock pthread_rwlock_tryrdlock
pthread_rwlock_wrlock pthread_rwlock_trywrlock pthread_rwlock_unlock
pthread_rwlockattr_init pthread_rwlockattr_destroy pthread_rwlockattr_setpshared
pthread_spin_init pthread_spin_destroy pthread_spin_lock pthread_spin_trylock pthread_spin_unlock
pthread_barrier_init pthread_barrier_destroy pthread_barrier_wait pthread_barrierattr_init
pthread_barrierattr_destroy
pthread_key_create pthread_key_delete pthread_getspecific pthread_setspecific
pthread_setaffinity_np pthread_getaffinity_np pthread_setname_np pthread_getname_np pthread_getattr_np
sem_init sem_destroy sem_open sem_close sem_unlink sem_wait sem_trywait sem_timedwait sem_post sem_getvalue
signal sigaction sigprocmask sigpending sigsuspend sigwait sigwaitinfo sigtimedwait sigaltstack
sigemptyset sigfillset sigaddset sigdelset sigismember kill raise sigqueue siginterrupt
setjmp _setjmp longjmp _longjmp sigsetjmp siglongjmp __sigsetjmp
socket bind listen accept accept4 connect shutdown send sendto sendmsg recv recvfrom recvmsg
setsockopt getsockopt getsockname getpeername socketpair
inet_addr inet_aton inet_ntoa inet_ntop inet_pton getaddrinfo freeaddrinfo gai_strerror getnameinfo
gethostbyname gethostbyaddr h_errno
wcslen wcsnlen wcscpy wcsncpy wcscat wcsncat wcscmp wcsncmp wcscasecmp wcsncasecmp wcscoll wcsxfrm
wcschr wcsrchr wcsstr wcspbrk wcsspn wcscspn wcstok wcsdup
wmemchr wmemcmp wmemcpy wmemmove wmemset
mbsinit mbrlen mbrtowc mbsrtowcs mbsnrtowcs wcrtomb wcsrtombs wcsnrtombs btowc wctob
mbstowcs wcstombs mblen mbtowc wctomb
timer_create timer_settime timer_gettime timer_getoverrun timer_delete
sched_yield sched_getscheduler sched_setscheduler sched_getparam sched_setparam
sched_get_priority_max sched_get_priority_min
getpwnam getpwuid getpwent setpwent endpwent getgrnam getgrgid getgroups
epoll_create epoll_create1 epoll_ctl epoll_wait eventfd
__stack_chk_fail __stack_chk_guard
_ctype_ __ctype_b_loc __ctype_tolower_loc __ctype_toupper_loc
optarg optind optopt opterr environ __environ _environ signgam sys_errlist sys_nerr program_invocation_name
""".split()

SYSTEM_NAMES = frozenset(_LIBC_EXACT) | frozenset(_CXX_ABI_EXACT) | {
    base + suf for base in _MATH_BASES for suf in ("", "f", "l")
}


def is_system_symbol(name):
    if name in SYSTEM_NAMES:
        return True
    return any(name.startswith(pref) for pref in SYSTEM_PREFIXES)


# ============================================================ 缺失分组前缀（Markdown 归类用，机械规则）
_MANGLED_LEN_RE = re.compile(r"^_Z[A-Z]{0,2}N?K?(\d+)")   # _ZN… / _ZNK…（const 成员）→ 取长度前缀组件


def symbol_group(name):
    if name.startswith("_Z"):
        # ITanium mangling：_ZN<长度><首组件>…（_ZN2nn2os… → "nn"）；长度前缀必须兑现，
        # 否则 \w* 会把整个尾段吞进来
        m = _MANGLED_LEN_RE.match(name)
        if m:
            ln = int(m.group(1))
            comp = name[m.end():m.end() + ln]
            if len(comp) == ln and re.match(r"[A-Za-z_]", comp):
                return comp
        return "_Z*"
    if "_" in name[:16]:
        lead = name[:len(name) - len(name.lstrip("_"))]   # 保住前导下划线：__rel_dyn_start → "__rel"
        return lead + name.lstrip("_").split("_", 1)[0]
    toks = re.findall(r"[A-Z][a-z0-9]+|[A-Z]+(?![a-z])|[a-z0-9]+", name)
    if not toks:
        return name[:12]
    g = toks[0]
    for t in toks[1:]:
        if len(g) >= 4:
            break
        g += t
    return g


# ============================================================ 主流程
def load_archive(arg):
    archive = Path(arg).expanduser().resolve()
    if not archive.is_dir() and archive.name == "game.tsv":
        archive = archive.parent
    if not archive.is_dir():                        # 相对路径兜底：相对仓库根再试一次
        cand = _REPO / arg
        if cand.is_dir():
            archive = cand
    tsv_path = archive / "game.tsv"
    if not tsv_path.is_file():
        die(f"档案不存在或没有 game.tsv（archive not found）: {tsv_path}")
    tsv = bhp.parse_game_tsv(tsv_path)              # 复用 build_hap_from_profile 的解析
    tsv["_tsv_path"] = str(tsv_path)                # build_hap 同款：build_version 需要
    for need in ("title_id", "name", "modules", "hap_bundle"):
        if need not in tsv:
            die(f"game.tsv missing key {need}（键表见 games/README.md）")
    tid = tsv["title_id"]
    if archive.name != tid:
        die(f"档案目录名 {archive.name} != title_id {tid}（铁律：目录名即 title ID）")
    return archive, tsv, tid


def display_version(tsv):
    """展示版本（复用 build_hap_from_profile.build_version；其失败退出转成退出码 2）。"""
    if "package" not in tsv or "_tsv_path" not in tsv:
        return "?"
    try:
        return bhp.build_version(tsv, tsv["package"])
    except SystemExit:
        die("game.tsv 的 build 行缺该 package 的版本（build_hap_from_profile.build_version 退出）")


def guest_modules(asset_src, raw_sub, want_bins, tid):
    """逐模块读 patched.bin 并解析 UND/defined（缺文件按 build_hap 同款口径报错退出 2）。"""
    mods = []
    for m in want_bins:
        f = asset_src / "entry/src/main/resources/rawfile" / raw_sub / f"{m}.patched.bin"
        if not f.is_file():
            die(f"素材源缺 {f.relative_to(asset_src)}（asset source missing patched module）——"
                "模块清单与子目录沿 build_hap_from_profile.collect_desired 同法")
        data = f.read_bytes()
        view = parse_nso_image(data, f"{m}.patched.bin")
        mods.append({"name": m, "path": str(f), "bytes": len(data), "view": view})
        p(f"module {m}: {len(data)} bytes, nsym={view.nsym}, und={len(view.und)}, "
          f"defined={len(view.defined)}")
    return mods


def host_exports(hap_path, tid):
    if not hap_path.is_file():
        unsigned = hap_path.with_name("entry-default-unsigned.hap")
        print(
            "＝＝ 没有可用的已签名 HAP（missing signed HAP）＝＝\n"
            f"查找路径/looked at: {hap_path}\n"
            + (f"（同目录有未签名包 {unsigned.name}：本工具只认已签名出包，见任务口径）\n"
               if unsigned.is_file() else "") +
            "先出一次包再扫描/check_symbols scans the libgame.so inside the most recent signed HAP:\n"
            f"  python3 scripts/build_hap_from_profile.py games/{tid}\n",
            file=sys.stderr)
        sys.exit(2)
    with zipfile.ZipFile(hap_path) as z:
        names = z.namelist()
        member = HAP_MEMBER if HAP_MEMBER in names else next(
            (n for n in names if n.endswith("/" + HAP_MEMBER)), None)
        if not member:
            die(f"{hap_path} 里没有 {HAP_MEMBER}（HAP 成员: {len(names)} 个，"
                f"so 库: {[n for n in names if n.endswith('.so')][:8]}…）")
        data = z.read(member)
    view = parse_elf64_dynsym(data, member)
    p(f"host {member}: {len(data)} bytes, dynsym nsym={view.nsym}, "
      f"exports={len(view.defined)}, hostUND={len(view.und)}")
    return str(hap_path), member, len(data), view


def stub_surface(tid):
    """桩源文件清单与其定义名集合。源码树优先构建区实例（.build/<tid>/…，与出包 HAP 同树），
    没有构建区才回落 template/（两者同名同相对路径）。"""
    root = _REPO / ".build" / tid / SRC_RELPATH
    if not root.is_dir():
        root = _REPO / "template" / SRC_RELPATH
    files = sorted(f for f in root.rglob("*")
                   if f.is_file() and f.suffix.lower() in (".c", ".cpp", ".cc", ".cxx")
                   and STUB_BASENAME in f.name.lower())
    per_file, all_names = [], set()
    for f in files:
        ns = stub_defined_names(f)
        all_names |= ns
        per_file.append({"path": str(f.relative_to(root)), "defined": len(ns), "names": sorted(ns)})
    p(f"stub files: {len(files)} ({', '.join(q['path'] for q in per_file)}) -> {len(all_names)} names")
    return root, per_file, all_names


def bucket(und_net, exports, stub_names):
    """净未定义符号四桶分（先命中先归桶，四桶之和==len(und_net)）。返回 {bucket: [entries]}。"""
    buckets = {"stub": [], "implemented": [], "system": [], "missing": []}
    for name, hits in sorted(und_net.items()):
        if name in exports:
            key = "stub" if name in stub_names else "implemented"
            buckets[key].append({"name": name})
        elif is_system_symbol(name):
            buckets["system"].append({"name": name})
        else:
            entry = {"name": name, "bind": sorted({BIND_NAME.get(b, str(b)) for _, b in hits}),
                     "modules": sorted(m for m, _ in hits)}
            if name in stub_names:
                entry["note"] = ("桩源定义了它但没有出现在 libgame.so 导出面——检查该桩是否被编入/"
                                 "是否 static")
            buckets["missing"].append(entry)
    return buckets


def write_reports(out_prefix, ctx):
    out_prefix.parent.mkdir(parents=True, exist_ok=True)
    b = ctx["buckets"]
    missing = b["missing"]

    # ---- JSON（顶层 buckets 四键为门禁契约）----
    doc = {
        "tool": "check_symbols",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "title_id": ctx["tid"],
        "game": ctx["name"],
        "display_version": ctx["version"],
        "archive": str(ctx["archive"]),
        "modules": [{"name": m["name"], "path": m["path"], "bytes": m["bytes"],
                     "nsym": m["view"].nsym, "und": len(m["view"].und),
                     "defined": len(m["view"].defined)} for m in ctx["modules"]],
        "hap": {"path": ctx["hap_path"], "member": ctx["member"], "bytes": ctx["hap_bytes"],
                "dynsym_nsym": ctx["host"].nsym,
                "exports_non_local_defined": len(ctx["host"].defined),
                "local_defined_not_exported": ctx["host"].local_defined,
                "defined_global_hidden_protected": ctx["host"].defined_hidden_global},
        "口径": ctx["policy"],
        "und": len(ctx["und_net"]),                   # 净未定义 = 四桶之和（stdout UND 同值）
        "und_raw_union": len(ctx["und_raw"]),         # 原始并集（含客体互定义的跨模块引用）
        "buckets": {"implemented": len(b["implemented"]), "stub": len(b["stub"]),
                    "system": len(b["system"]), "missing": len(missing)},
        "implemented": sorted(e["name"] for e in b["implemented"]),
        "stub": sorted(e["name"] for e in b["stub"]),
        "system": sorted(e["name"] for e in b["system"]),
        "cross_module": {"count": len(ctx["cross_names"]),
                         "note": ctx["policy"]["cross_module"],
                         "names": ctx["cross_names"]},
        "missing": missing,
        "stub_files": ctx["stub_files"],
    }
    json_path = out_prefix.with_suffix(".json")
    json_path.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    # ---- Markdown ----
    L = []
    L.append(f"# 符号缺口扫描：{ctx['name']}（{ctx['tid']}，{ctx['version']}）")
    L.append("")
    L.append(f"生成：{doc['generated_at']} ｜ 工具：`tools/check_symbols.py`（静态扫描，"
             "不依赖 pyelftools/readelf/nm）")
    L.append("")
    L.append("| 桶 | 数 | 说明 |")
    L.append("|---|---:|---|")
    L.append(f"| 已实现 | {len(b['implemented'])} | libgame.so 导出，且非桩源提供 |")
    L.append(f"| 已有桩 | {len(b['stub'])} | libgame.so 导出，名字来自桩源文件 |")
    L.append(f"| 系统库提供 | {len(b['system'])} | 保留名/POSIX·OHOS NDK 名单命中 |")
    L.append(f"| **缺失必补** | **{len(missing)}** | 其余；宿主侧要实现/接线/确认 |")
    L.append(f"| （客体互定义，不计四桶） | {len(ctx['cross_names'])} | 其他客体模块已定义，"
             "运行期 loader.c:337 `runtime_symbol` 就地解析（已从 UND 剔除，清单见下文备查节） |")
    L.append(f"| **UND（净，四桶分对象）** | **{len(ctx['und_net'])}** | 四桶之和恒等于此值；"
             f"原始并集 {len(ctx['und_raw'])} 剔除客体互定义 |")
    L.append("")
    L.append("## 口径")
    for k, v in ctx["policy"].items():
        L.append(f"- **{k}**：{v}")
    L.append("")
    L.append("## 扫描对象")
    L.append("")
    L.append("| 客体模块 | 字节 | dynsym | UND | defined |")
    L.append("|---|---:|---:|---:|---:|")
    for m in ctx["modules"]:
        L.append(f"| {m['name']} | {m['bytes']} | {m['view'].nsym} | {len(m['view'].und)} "
                 f"| {len(m['view'].defined)} |")
    L.append(f"| 宿主 {Path(ctx['member']).name}（{ctx['member']}） | {ctx['hap_bytes']} "
             f"| {ctx['host'].nsym} | {len(ctx['host'].und)} | 导出 {len(ctx['host'].defined)} "
             f"（LOCAL 定义 {ctx['host'].local_defined} 不算；GLOBAL+HIDDEN/PROTECTED "
             f"{ctx['host'].defined_hidden_global} 个） |")
    L.append("")

    L.append(f"## 缺失必补（{len(missing)}，按符号名前缀归类，列全）")
    L.append("")
    if not missing:
        L.append("无。")
    else:
        groups = {}
        for e in missing:
            groups.setdefault(symbol_group(e["name"]), []).append(e)
        for g in sorted(groups, key=lambda x: (x == "_Z*", x)):
            es = sorted(groups[g], key=lambda e: e["name"])
            L.append(f"### `{g}*`（{len(es)}）")
            L.append("")
            for e in es:
                bind = "/".join(e.get("bind", ["?"]))
                mods = ",".join(e.get("modules", []))
                extra = f" —— {e['note']}" if e.get("note") else ""
                L.append(f"- `{e['name']}`（{bind} @ {mods}）{extra}")
            L.append("")
    L.append("弱符号（WEAK）未解析运行期落 null、不致命（loader.c:339 `m->weak++`）；"
             "强符号（GLOBAL）未解析即 `runtime_fail`（loader.c:338）。\"缺失必补\"两"
             "类都列，WEAK 的是功能面缺口（今天走弱空路径），GLOBAL 的是硬阻断。")
    L.append("")

    def section(title, entries, note=None):
        L.append(f"## {title}（{len(entries)}）")
        L.append("")
        if note:
            L.append(note)
            L.append("")
        if entries:
            gs = {}
            for e in entries:
                gs.setdefault(symbol_group(e["name"]), []).append(e["name"])
            for g in sorted(gs, key=lambda x: (x == "_Z*", x)):
                ns = sorted(gs[g])
                shown = ", ".join(f"`{n}`" for n in ns[:24])
                more = f" …（本组共 {len(ns)} 个，全表见 JSON）" if len(ns) > 24 else ""
                L.append(f"- `{g}*`（{len(ns)}）：{shown}{more}")
        else:
            L.append("无。")
        L.append("")

    section("已有桩（桩源文件提供，libgame.so 已导出）", b["stub"],
            "判据：文件名含 \"stub\" 的源文件（构建区实例优先、template 兜底）里解析出的非 static "
            "全局定义。本次提取的桩文件与名字数见文末附录。")
    section("已实现（libgame.so 导出，非桩源提供）", b["implemented"])
    section("系统库提供（保留名 + 名单命中，口径宁窄勿宽）", b["system"])
    section("客体互定义（已从 UND 剔除：运行期 loader.c:337 就地解析，仅备查）",
            [{"name": n} for n in ctx["cross_names"]])

    L.append("## 附录：桩源文件")
    L.append("")
    L.append("| 文件 | 提取到的非 static 全局定义 |")
    L.append("|---|---:|")
    for q in ctx["stub_files"]:
        L.append(f"| `{q['path']}` | {q['defined']} |")
    L.append("")
    L.append(f"提取出的名字（{sum(q['defined'] for q in ctx['stub_files'])} 个，去重前）："
             + ", ".join(f"`{n}`" for q in ctx["stub_files"] for n in q["names"]))
    L.append("")
    md_path = out_prefix.with_suffix(".md")
    md_path.write_text("\n".join(L) + "\n", encoding="utf-8")
    return json_path, md_path


def main():
    global _REPO
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("archive", help="档案目录 games/<titleID>/（或其 game.tsv 路径；门禁用绝对路径）")
    ap.add_argument("--out", help="报告路径前缀（写 <前缀>.md 与 <前缀>.json）；缺省 "
                                  f"{_REPO}/.build/<titleID>/check_symbols")
    ap.add_argument("--local", help="本机私有配置路径（沿 build_hap_from_profile：缺省环境变量 "
                                    "NXNATIVE_LOCAL，再缺省 ~/.nxnative-ohos/local.json5）")
    args = ap.parse_args()

    # ---- 1 profile ----
    archive, tsv, tid = load_archive(args.archive)
    version = display_version(tsv)
    modules_key = tsv["modules"].split()                    # 加载序 main subsdk0 sdk
    want_bins = ["rtld"] + [m for m in modules_key if m != "rtld"]   # build_hap collect_desired 同法
    raw_sub = tsv["hap_bundle"].rsplit(".", 1)[-1]          # com.vibecc.smo → smo
    p(f"archive {archive} ({tsv['name']} {version}); modules={want_bins}; rawfile/{raw_sub}/")

    # ---- 2 local（复用 build_hap_from_profile.load_local_config：缺配置即其引导 + 退出码 2）----
    local = bhp.load_local_config(args.local)
    p(f"local config {local['path']}（assetSource={local['assetSource']}）")

    # ---- 3 输入 ----
    mods = guest_modules(local["assetSource"], raw_sub, want_bins, tid)
    hap_path = _REPO / ".build" / tid / HAP_RELPATH
    hap_path_s, member, hap_bytes, host = host_exports(hap_path, tid)
    src_root, stub_files, stub_names = stub_surface(tid)

    # ---- 4 分桶 ----
    und_raw = {}                                      # 原始并集：各模块 UND 名字 -> [(模块, bind)]
    for m in mods:
        for n, (bind, _vis) in m["view"].und.items():
            und_raw.setdefault(n, []).append((m["name"], bind))
    guest_defined = set()
    for m in mods:
        guest_defined |= m["view"].defined.keys()
    # 净未定义 = 原始并集 − 客体模块自身定义面（loader.c:337 runtime_symbol 就地解析的
    # 跨模块引用，轮不到宿主补）。四桶恰好分完净未定义 → sum(buckets) == stdout 的 UND。
    und_net = {n: hits for n, hits in und_raw.items() if n not in guest_defined}
    cross_names = sorted(n for n in und_raw if n in guest_defined)
    buckets = bucket(und_net, host.defined, stub_names)
    missing_n = len(buckets["missing"])
    p(f"und raw={len(und_raw)} net={len(und_net)} (cross-module={len(cross_names)}); "
      f"buckets implemented={len(buckets['implemented'])} stub={len(buckets['stub'])} "
      f"system={len(buckets['system'])} missing={missing_n}")

    policy = {
        "模块清单": f"want_bins 同 build_hap_from_profile.py collect_desired（rtld 优先 + "
                   f"game.tsv modules：{' '.join(want_bins)}）；子目录 = hap_bundle 尾段 "
                   f"{raw_sub}；缺模块文件即退出码 2。",
        "客体映像格式": "*.patched.bin 不是带节头的 ELF 文件，而是 nxnative 重写器的 NSO/MOD0 "
                       "布线内存映像：u32@4=MOD0 偏移 → 动态表 → DT_SYMTAB/DT_STRTAB/DT_HASH，"
                       "DT 值按文件偏移读（tools/prepare_runtime.py module_table 同法）；"
                       "nsym 取 DT_HASH nchain（无则 DT_GNU_HASH 推最大桶链）。",
        "UND 定义": ".dynsym 中 st_shndx==SHN_UNDEF 且 st_name 非空的条目；GLOBAL 与 WEAK "
                    "都算（明细标注 bind）。先跨模块并集去重，再剔除客体模块自身定义面得到"
                    "**净未定义**（四桶的分桶对象，四桶之和==stdout 的 UND）；原始并集另记 "
                    "und_raw_union 与文末备查节。SMO 实测 1243 → 净 25。",
        "导出定义": "libgame.so .dynsym 中已定义（st_shndx≠SHN_UNDEF）且 bind≠LOCAL 的符号——"
                   "按名字集合，**区分 BINDING**（LOCAL 定义不构成导出面，不计）；"
                   "**不按 VISIBILITY 过滤**（当前 HAP 里 GLOBAL+HIDDEN/PROTECTED 为 "
                   f"{host.defined_hidden_global} 个，已在此注明；若未来出现，按提供算，"
                   "只可能低估缺失）。WEAK 定义也算导出。",
        "已有桩判据": f"文件名含 \"{STUB_BASENAME}\" 的源文件（{src_root} 下 "
                     f"{len(stub_files)} 个：{', '.join(q['path'] for q in stub_files)}），"
                     "解析其中非 static 全局定义（函数定义 + 简单数据定义；typedef/static/"
                     "extern 及函数指针/复杂初始化除外——只影响 implemented/stub 标签，"
                     "不影响缺失判定，因为桩定义缺导出时会落到 missing 并带注记）。",
        "系统库判据": "保留命名空间前缀（`__` 开头一律视为实现/链接器域——rtld 的 __rel_* 等"
                     "链接边界标记全在此）+ SYSTEM_PREFIXES（__cxa_/__gxx_/_Unwind/__aeabi_/"
                     "OH_/napi_ 等）+ SYSTEM_NAMES 精确名单（libc/libm/pthread/dl/unistd/"
                     "stdio 等与 math 三后缀展开，见脚本内清单）。名单宁窄勿宽：真实可解析但"
                     "名单外的会计入缺失。",
        "cross_module": "UND 名字被其他客体模块定义：运行期 loader.c relocate() 第 337 行先走"
                        " runtime_symbol()（loader.c:110，遍历全部客体模块定义面）就地解析，"
                        "轮不到宿主补，算进四桶任何一类都不实——故在 UND 口径里直接剔除，"
                        "不进四桶（所以四桶之和恒等于净 UND）；全清单在报告备查节与 JSON "
                        "cross_module 里。",
        "运行期兜底提醒": "loader 还有 observer/override 两张运行期名字表（loader.c:329/335，"
                         "platform/services.c:467/472）会在静态不可见的层面接走个别符号；"
                         "缺失清单以运行日志为准复核。",
    }
    ctx = {
        "tid": tid, "name": tsv["name"], "version": version, "archive": str(archive),
        "modules": mods, "hap_path": hap_path_s, "member": member, "hap_bytes": hap_bytes,
        "host": host, "und_raw": und_raw, "und_net": und_net, "cross_names": cross_names,
        "buckets": buckets, "stub_files": stub_files, "policy": policy,
    }
    out_prefix = Path(args.out).expanduser().resolve() if args.out else \
        _REPO / ".build" / tid / "check_symbols"
    json_path, md_path = write_reports(out_prefix, ctx)
    p(f"reports: {json_path}")
    p(f"reports: {md_path}")

    # ---- 5 门禁三行（只这三行进 stdout；UND = 净未定义 = 四桶之和）----
    print(f"MODULES: {len(mods)}")
    print(f"UND: {len(und_net)}")
    print(f"MISSING: {missing_n}")
    sys.exit(0 if missing_n == 0 else 1)


if __name__ == "__main__":
    main()
