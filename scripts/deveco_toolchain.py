"""deveco_toolchain.py —— 跨平台 DevEco 工具链探测（P2-1，build_hap_from_profile.py 与
build_hap_from_nsp.py 共用）。

优先级（高 → 低，P2-1 定版）：
  1 `--deveco-home <目录>` 参数（CLI 钉死：给了就只认它，找不全即引导失败，不回落）
  2 环境变量 DEVECO_HOME（别名 DEVECO_APP）、DEVECO_NODE / DEVECO_HVIGORW / DEVECO_SDK_HOME，
    与 CLI 的 --node / --hvigorw / --sdk 覆盖；本机配置 local.json5 的 "devecoApp" 同层候选
  3 macOS 自动探测 /Applications/DevEco-Studio.app
    （node=Contents/tools/node，hvigorw=Contents/tools/hvigor/bin/hvigorw，sdk=Contents/sdk）
  4 Windows 自动探测 C:/Program Files/Huawei/DevEco Studio
    （node=tools/node/node.exe，hvigorw=tools/hvigor/bin/hvigorw.js，sdk=sdk）

钉死与候选的语义（README 同文）：
  · CLI 覆盖是**钉死**：--deveco-home / --node / --hvigorw / --sdk 指了但磁盘上不存在或不完整
    → 中英文引导 + 退出码 2，不回落到其他位置（用户明确钉了哪就是哪）。
  · 环境变量与本机配置是**候选**：设了但磁盘上不存在 → 打一行警告继续往下找（历史教训：
    本机曾有过指向残缺 command-line-tools 的 DEVECO_SDK_HOME，run_cycle.sh 因此无条件改用
    Studio 自带 SDK——环境变量是不可信的历史面，不能让它挡住能用的自动探测）。

官方安装布局（两套都认，按当前平台排前；钉死的 home 允许是任一平台布局的安装目录）：
  macOS   <home>/Contents/tools/node[/{bin/,}node|node.exe]
          <home>/Contents/tools/hvigor/bin/hvigorw（bash 壳）或 hvigorw.js
          <home>/Contents/sdk
  Windows <home>/tools/node/node.exe
          <home>/tools/hvigor/bin/hvigorw.js（由 node 直接跑）
          <home>/sdk

找不到或找不全（node / hvigorw / sdk 缺任一）→ ToolchainError：消息含中英文安装与首次
签名指引、四种指定方式；调用方以退出码 2 结束，且不得产生任何构建区改动。
"""
import os
import sys
from pathlib import Path

MACOS_HOME = Path("/Applications/DevEco-Studio.app")
WINDOWS_HOME = Path("C:/Program Files/Huawei/DevEco Studio")

ENV_HOME_KEYS = ("DEVECO_HOME", "DEVECO_APP")          # DEVECO_APP：BUILD-RECIPE §2 的旧名，继续认
ENV_NODE_KEY = "DEVECO_NODE"
ENV_HVIGORW_KEY = "DEVECO_HVIGORW"
ENV_SDK_KEY = "DEVECO_SDK_HOME"


class ToolchainError(Exception):
    """探测失败：message 是拼好的中英文引导全文，调用方打印后退出码 2。"""


class Toolchain:
    """一份可用工具链。node/hvigorw/sdk 均为已验证存在的路径。"""

    def __init__(self, node: Path, hvigorw: Path, sdk: Path,
                 home: Path = None, node_home: Path = None, via: dict = None, notes=None):
        self.node = node
        self.hvigorw = hvigorw
        self.sdk = sdk
        self.home = home
        # NODE_HOME：hvigorw bash 壳找 $NODE_HOME/bin/node 用；node.exe 直接躺在 tools/node/ 时取其父目录
        self.node_home = node_home or (node.parent.parent if node.parent.name == "bin" else node.parent)
        self.via = via or {}
        self.notes = notes or []

    def hvigor_command(self, extra) -> list:
        """hvigor 调用命令。Windows 的 hvigorw.js 由 node 直接跑；bash 壳直接执行（自己找 node）。"""
        if self.hvigorw.suffix == ".js":
            return [str(self.node), str(self.hvigorw), *extra]
        return [str(self.hvigorw), *extra]

    def build_env(self, base: dict = None) -> dict:
        """hvigor 子进程环境：NODE_HOME + DEVECO_SDK_HOME + PATH 前插 node（BUILD-RECIPE §2 同款）。"""
        env = dict(base if base is not None else os.environ)
        env["NODE_HOME"] = str(self.node_home)
        env["DEVECO_SDK_HOME"] = str(self.sdk)
        env["PATH"] = f"{self.node_home / 'bin'}{os.pathsep}{self.node_home}{os.pathsep}{env.get('PATH', '')}"
        return env

    def describe(self) -> str:
        via = " ".join(f"{k}={v}" for k, v in self.via.items())
        return (f"home={self.home} node={self.node} hvigorw={self.hvigorw} sdk={self.sdk}（{via}）")


def _x_ok(p: Path) -> bool:
    return os.access(p, os.X_OK)


def _norm_node(p: Path) -> Path:
    """node 件：给目录时认目录里的可执行（bin/node、node.exe）。"""
    if p.is_dir():
        for cand in (p / "bin/node", p / "bin/node.exe", p / "node.exe"):
            if cand.is_file():
                return cand
        return p
    return p


def _node_valid(p: Path) -> bool:
    p = _norm_node(p)
    return p.is_file() and (_x_ok(p) if os.name == "posix" else True)


def _hvigorw_valid(p: Path) -> bool:
    if not p.is_file():
        return False
    if p.suffix == ".js":                                  # .js 由 node 跑，无需 +x
        return True
    return _x_ok(p) if os.name == "posix" else True


def _sdk_valid(p: Path) -> bool:
    return p.is_dir()


COMPONENTS = {                                          # 组件名 → (取整函数, 校验函数, 说明)
    "node": (_norm_node, _node_valid, "node 可执行（目录或文件）"),
    "hvigorw": ((lambda p: p), _hvigorw_valid, "hvigorw（bin/hvigorw 或 hvigorw.js）"),
    "sdk": ((lambda p: p), _sdk_valid, "SDK 目录"),
}


def layout_candidates(home: Path):
    """一个 home 的两套官方布局（按当前平台排前）。返回 (布局名, {组件: 路径}) 列表。"""
    layouts = [("macos", {
        "node": home / "Contents/tools/node",
        "hvigorw": home / "Contents/tools/hvigor/bin/hvigorw",
        "sdk": home / "Contents/sdk",
    }), ("windows", {
        "node": home / "tools/node/node.exe",
        "hvigorw": home / "tools/hvigor/bin/hvigorw.js",
        "sdk": home / "sdk",
    })]
    if sys.platform == "win32":
        layouts.reverse()
    return layouts


def _complete(comps: dict) -> bool:
    return all(COMPONENTS[c][1](comps[c]) for c in COMPONENTS)


def _missing(comps: dict) -> list:
    return [c for c in ("node", "hvigorw", "sdk") if not COMPONENTS[c][1](comps[c])]


def _best_missing(home: Path) -> list:
    """home 两套布局里缺得最少的那套的缺失清单（错误信息用）。"""
    return min((_missing(c) for _, c in layout_candidates(home)), key=len)


def guidance(missing, via=None, notes=None, pinned_home=None, pinned_comp=None) -> str:
    """中英文引导全文（含安装、首次签名、四种指定方式）。"""
    via = via or {}
    lines = [
        "＝＝ 找不到完整的 DevEco Studio 工具链（DevEco toolchain missing or incomplete）＝＝",
        f"缺失/missing: {', '.join(missing) if missing else '（home 布局不完整/home layout incomplete）'}",
    ]
    if pinned_home is not None:
        lines.append(f"钉死位置/pinned: --deveco-home {pinned_home}（该目录下没找全，不回落/not falling back）")
    if pinned_comp is not None:
        lines.append(f"钉死组件/pinned: {pinned_comp}")
    if via:
        lines.append("已找到/found: " + " ".join(f"{k}→{v}" for k, v in via.items()))
    for n in notes or []:
        lines.append(f"注/note: {n}")
    lines += [
        "自动探测过/probed: "
        f"macOS {MACOS_HOME}（Contents/tools/node、Contents/tools/hvigor/bin/hvigorw、Contents/sdk）；"
        f"Windows {WINDOWS_HOME}（tools\\node\\node.exe、tools\\hvigor\\bin\\hvigorw.js、sdk）",
        "",
        "如何解决/how to fix:",
        "  1. 安装 DevEco Studio（https://developer.huawei.com/consumer/cn/deveco-studio/ 或官网英文站）。",
        "  2. 装好后首次打开任一鸿蒙工程：File → Project Structure → Signing Configs，登录华为账号并",
        "     勾选 Automatically generate signature，完成一次免费调试签名；此后命令行构建/真机部署不再需要 IDE。",
        "     First open any HarmonyOS project, go to File → Project Structure → Signing Configs,",
        "     sign in with your HUAWEI account and tick \"Automatically generate signature\" once.",
        "  3. 或显式指定 DevEco 位置/or point the build at your install（任选其一）:",
        "     · 命令行/CLI（钉死）:  --deveco-home \"<DevEco 安装目录>\"，或 --node/--hvigorw/--sdk 逐项指定",
        "     · 环境变量/env（候选）:  DEVECO_HOME（别名 DEVECO_APP）、DEVECO_NODE、DEVECO_HVIGORW、DEVECO_SDK_HOME",
        "     · 本机配置/local（候选）:  local.json5 的 \"devecoApp\" 字段",
        "",
        "本次未做任何构建区改动（exit 2, build area untouched）。",
    ]
    return "\n".join(lines)


def resolve(deveco_home=None, node=None, hvigorw=None, sdk=None,
            config_home=None) -> Toolchain:
    """按 P2-1 优先级解析工具链；失败抛 ToolchainError（调用方打印后退出码 2）。

    deveco_home/node/hvigorw/sdk：CLI 值（钉死）。config_home：本机配置的 devecoApp（候选）。
    """
    notes = []
    via = {}

    # ---- 1+2：home 链（CLI 钉 → env 候选 → 本机配置候选）----
    home = None
    home_chain = []
    if deveco_home:
        home_chain.append(("arg --deveco-home", Path(str(deveco_home)).expanduser(), True))
    env_home = next((os.environ[k] for k in ENV_HOME_KEYS if os.environ.get(k)), None)
    if env_home:
        home_chain.append((f"env {ENV_HOME_KEYS[0]}/{ENV_HOME_KEYS[1]}", Path(env_home).expanduser(), False))
    if config_home:
        home_chain.append(("local.json5 devecoApp", Path(str(config_home)).expanduser(), False))

    for via_name, cand, pin in home_chain:
        comps, layout = None, None
        for layout_name, c in layout_candidates(cand):
            if _complete(c):
                comps, layout = c, layout_name
                break
        if comps:
            home = cand
            via["home"] = f"{via_name}（{layout} 布局）"
            break
        if pin:
            raise ToolchainError(guidance(
                _best_missing(cand), via, notes,
                pinned_home=cand,
                pinned_comp="--deveco-home（钉死不回落）"))
        notes.append(f"{via_name}={cand} 下按官方布局找不全（缺 {'/'.join(_best_missing(cand))}），"
                     "忽略继续（候选仅提示，不阻断）")

    # ---- 3+4：自动探测（macOS 根 → Windows 根；每根试两套布局）----
    if home is None:
        for root, tag in ((MACOS_HOME, "auto:macOS"), (WINDOWS_HOME, "auto:Windows")):
            for layout_name, comps in layout_candidates(root):
                if _complete(comps):
                    home = root
                    via["home"] = f"{tag}（{layout_name} 布局）"
                    break
            if home is not None:
                break

    # ---- 组件级覆盖：CLI 钉 → env 候选 → home 派生 ----
    final, comp_missing = {}, []
    env_keys = {"node": ENV_NODE_KEY, "hvigorw": ENV_HVIGORW_KEY, "sdk": ENV_SDK_KEY}
    cli_vals = {"node": node, "hvigorw": hvigorw, "sdk": sdk}
    for comp, (norm, valid, _doc) in COMPONENTS.items():
        got, how = None, None
        cli = cli_vals[comp]
        if cli:
            p = norm(Path(str(cli)).expanduser())
            if valid(p):
                got, how = p, f"arg --{comp}"
            else:
                raise ToolchainError(guidance([comp], via, notes,
                                              pinned_comp=f"--{comp} {cli}（磁盘上不存在/不可用，钉死不回落）"))
        env_val = os.environ.get(env_keys[comp])
        if got is None and env_val:
            p = norm(Path(env_val).expanduser())
            if valid(p):
                got, how = p, f"env {env_keys[comp]}"
            else:
                notes.append(f"env {env_keys[comp]}={env_val} 指向的路径不可用，忽略继续（候选仅提示）")
        if got is None and home is not None:
            for layout_name, comps in layout_candidates(home):
                if valid(norm(comps[comp])):
                    got = norm(comps[comp])
                    how = f"derived from home（{layout_name} 布局）"
                    break
        if got is not None:
            final[comp] = got
            via[comp] = how
        else:
            comp_missing.append(comp)

    if comp_missing:
        raise ToolchainError(guidance(comp_missing, via, notes))
    return Toolchain(node=final["node"], hvigorw=final["hvigorw"], sdk=final["sdk"],
                     home=home, via=via, notes=notes)
