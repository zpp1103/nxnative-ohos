# nxnative-ohos

把你自己拥有的 Nintendo Switch 游戏，以**静态转译**方式原生跑在鸿蒙（HarmonyOS NEXT）手机与平板上。

**它不是模拟器**：游戏自带的 ARM64 代码直接运行在手机 CPU 上，Switch 的 NVN 图形调用由内置的 Vulkan 后端（`nvn_vk2`）重建。自带游戏文件（NSP）与 `prod.keys`，一条脚本即可产出可安装的签名 HAP。

**本仓库不包含任何游戏内容**：游戏程序、美术、音频、文本、数据表、着色器二进制与密钥一律不入库，须由使用者在自己机器上、从自己拥有的游戏副本生成。本项目与任天堂无任何关联；Nintendo Switch 是任天堂的商标，请勿用于侵犯版权。详见 `NOTICE`。

## 仓库结构（四层）

| 目录 | 职责 |
|---|---|
| `template/` | 鸿蒙宿主模板工程：ArkTS 前端壳 + platform HLE 层 + `nvn_vk2` Vulkan 图形后端。游戏 id、标题、版本等全部走占位符，模板代码不硬编码任何游戏 |
| `games/` | 每游戏档案：`game.tsv` 键表（内存布局/呈现行为/资源策略）+ 补丁与着色器组。**一切游戏差异只允许写在这里** |
| `tools/` + `scripts/` | 离线转译与构建工具：NSP→HAP 一键构建、新游戏建档、符号缺口扫描、shader unit 映射补齐（`add_shader_units.py`）、合规自查 `tools/check_public.py` |
| `docs/` | 移植标准流程（SOP）与键表契约说明 |

架构铁律：**everything game-specific belongs in `games/<titleID>/`**——代码读档案，不为某个游戏写死分支。

## 前置要求

1. **DevEco Studio（必需）**：提供 HarmonyOS SDK、NDK（clang）、`hvigorw` 与 `hdc` 工具链。
   - 安装后首次打开任意鸿蒙工程，进入 `File → Project Structure → Signing Configs`，登录华为账号并勾选 **Automatically generate signature**，完成一次免费调试签名配置；此后日常构建与真机部署均可纯命令行完成，无需再打开 IDE。
   - 本仓库模板的 `signingConfigs` 永远保持空列表；签名材料只在本地构建区注入，绝不写入工作树。
2. **Python 3.10+**（解包、建档与构建脚本）。
3. **自备正版游戏文件**：你自己拥有的 Switch 游戏 NSP 与 `prod.keys`。本仓库不包含、也不提供任何游戏文件或密钥。

## 构建（从档案到签名 HAP）

标准命令（在仓库根执行；脚本用 `__file__` 自推仓库根，从任何目录用绝对路径调用均可）：

```bash
python3 scripts/build_hap_from_profile.py games/0100000000010000
```

- 成功时**最后两行**是机器可读结果（门禁/CI 按此解析）：

  ```
  HAP: <签名 HAP 的绝对路径>
  BYTES: <字节数，纯数字>
  ```

- 失败时退出码非 0，并打印构建日志（`.build/<titleID>/build-log.txt`）尾部 40 行。
- 默认**增量**：复用 `.build/<titleID>/` 构建区，只同步有变化的模板/档案/素材文件再走 hvigor
  增量；`--clean` 全量重建。每次运行会打印本次是「全量重建」还是「增量」以及总耗时秒数。
  源码改动后的重复构建会把改动带进产物（同步清单 `.build-manifest.json` 记录每轮同步的文件，
  源里已删除的文件也会从构建区清掉，不会残留进 HAP）。
- 构建前后各停一次 hvigor daemon；hvigor 用 DevEco Studio 自带工具链，探测规则见下一小节。
- **应用图标按游戏档案取**：档案目录下可选放 `icon.jpg`（必须原创或自有版权，厂商原图不得入库，
  pre-commit 会扫描图片字节）；存在则覆盖构建区 `AppScope` 与 `entry` 两处 `media/icon.jpg`，
  缺省用模板的中性占位图。`--print-plan` 的 `icon:` 行显示本次用哪张。

### DevEco 工具链怎么找（P2-1，`build_hap_from_profile.py` 与 `build_hap_from_nsp.py` 同一套）

优先级从高到低；`node` / `hvigorw` / `sdk` 三件缺任何一件即视为失败：

1. **`--deveco-home "<DevEco 安装目录>"`**（两个构建脚本都有此参数，nsp 版会原样转发给 profile 版）。
   CLI 覆盖是**钉死**：`--deveco-home` / `--node` / `--hvigorw` / `--sdk` 给了但磁盘上不存在或按官方
   布局找不全 → 打印中英文引导并以**退出码 2** 结束，**不回落**到其他位置，也不产生任何构建区改动。
2. **环境变量与本机配置（候选）**：`DEVECO_HOME`（别名 `DEVECO_APP`）、`DEVECO_NODE`、
   `DEVECO_HVIGORW`、`DEVECO_SDK_HOME`，以及 `local.json5` 的 `"devecoApp"` 字段。
   候选设了但磁盘上不可用时，只打一行警告并继续往下找（环境变量是历史面，不能挡住能用的探测）。
3. **macOS 自动探测**：`/Applications/DevEco-Studio.app`（`Contents/tools/node`、
   `Contents/tools/hvigor/bin/hvigorw`、`Contents/sdk`）。
4. **Windows 自动探测**：`C:/Program Files/Huawei/DevEco Studio`（`tools/node/node.exe`、
   `tools/hvigor/bin/hvigorw.js`、`sdk`；`hvigorw.js` 由自带 node 直接执行）。

钉死的 home 允许指向任一平台布局的安装目录（两套官方布局都认）；自动探测只在没有任何
显式指定生效时进行。全部失败时的引导包含：安装 DevEco Studio、首次打开任一鸿蒙工程在
`File → Project Structure → Signing Configs` 登录华为账号并勾选 **Automatically generate
signature** 完成一次调试签名、以及上述四种指定方式。



### 调试包名与构建计划（`--dev-bundle` / `--print-plan`）

- **正式打包**用档案 `game.tsv` 里的 `hap_bundle`（如 `com.vibecc.smo`）——签名材料（p7b）与包名
  是绑定的，DevEco 自动签名按 bundleName 生成材料。
- **换新游戏调试**想复用已有的调试签名装机：先在新包名下用 DevEco 生成一次签名
  （`File → Project Structure → Signing Configs → Fix`，包名填新值），把 `local.json5` 的
  `signingProfile` 指向新材料，然后 `--dev-bundle <新包名>` 跑构建。该参数只在本次构建把
  **构建区** `AppScope/app.json5` 的 `bundleName` 换掉（不改档案文件；rawfile 解包目录仍按档案
  包名推导——模板 EntryAbility 硬编码 `smo/`；新模板 hilog tag 已中性化为 `GameHost`，不随包名变）。
  与签名材料绑定的包名**不一致时，真实构建之前就报错退出**（说明材料绑的是哪个包名），不会拖到
  hvigor 签名阶段才失败。
- **`--print-plan`**：给 Agent/人动手前核对。每行「键: 值」打印本次实例化将采用的
  `titleID` / `bundleName` / `versionName` / `label` / `buildArea` / `assetSource` /
  `signing`（有没有可用签名配置），随即**退出码 0**：不构建、不改任何文件；签名不可用或绑定
  不一致只反映在 `signing:` 行（`signing: no（…原因…）`），不会让 plan 失败。

### 本机私有配置（不入库）

仓库不含私有素材与签名口令。脚本需要一个**仓库外**的本机配置文件指路：

- 默认路径 `~/.nxnative-ohos/local.json5`；
- 可用环境变量 `NXNATIVE_LOCAL`（或 `--local <路径>`）指到别处；
- 找不到文件或缺字段时，脚本会打印中英文说明与下面的示例，并以**退出码 2** 结束。

```json5
{
  // 素材源：按 DevEco 工程目录布局摆放、含不入库素材的目录
  // （rawfile 的 *.patched.bin 与 shadercache、entry/libs 的 .so、
  //   platform/generated/shared_fonts_data.h、games/<titleID>/generated/ 两表头）
  "assetSource": "~/harmony/mario-odessy-harmony",
  // 签名材料来源：任意已在 DevEco 里配好自动签名的工程根 build-profile.json5
  // （脚本只读它的 app.signingConfigs 段；口令只进构建区，绝不进仓库）
  "signingProfile": "~/harmony/mario-odessy-harmony/build-profile.json5",
  // 可选：DevEco Studio 安装位置（默认 /Applications/DevEco-Studio.app）
  "devecoApp": "/Applications/DevEco-Studio.app"
}
```

两点说明：

1. **签名材料来源**：先用 DevEco 打开任意鸿蒙工程，进 `File → Project Structure → Signing Configs`
   登录华为账号并勾选 Automatically generate signature，完成一次免费调试签名；然后把该工程的
   `build-profile.json5` 填进 `signingProfile`。脚本只**读**它的 `app.signingConfigs` 段
   （含口令与证书绝对路径），写进构建区 `build-profile.json5`（在 `.build/` 里，已被 git 忽略），
   并给 products 挂上 `signingConfig`。
2. **模板永远干净**：`template/build-profile.json5` 的 `signingConfigs` 保持空列表，脚本绝不回写
   模板；私有素材从素材源**硬链**进构建区（同盘零拷贝，跨盘退拷贝），不会出现在任何被 git
   跟踪的位置。



这是从第一天起就公开的仓库。以下内容一旦提交即上公网且无法撤回；pre-commit 钩子（`core.hooksPath` 指向 `.githooks/`）会在本地提交时拦截：

1. **游戏本体与密钥**：`*.nsp` / `*.xci` / `*.nca` / `*.keys` / `prod.keys` / `*.patched.bin`；
2. **不可再分发的派生物**：`shared_fonts_data.h`、`runtime_tables.h`（由系统字体与游戏重定位信息派生，不得入库）；
3. **图片字节含厂商标记**：`.jpg/.jpeg/.png/.webp` 中出现 `Nintendo` / `AuthoringTool` 字节——应用图标一律用中性占位图；
4. **签名口令**：`build-profile.json5` 里 `keyPassword` / `storePassword` 值非空；
5. **本地签名材料**：`*.p12` / `*.p7b` / `*.cer`；
6. **个人主目录绝对路径**：任何文本文件里的本机用户目录路径（规则会逐文件扫描）；
7. **产物与缓存**：`*.hap` / `*.so` / 构建目录 / `__pycache__` 等（完整清单见 `.gitignore`）。

## 提交前自查

```bash
python3 tools/check_public.py             # 扫描工作树中所有未被 .gitignore 忽略的文件
python3 tools/check_public.py --staged    # 只扫暂存区（pre-commit 钩子即转调它）
```

有任何违规会逐行打印「路径: 原因」并以退出码 1 结束；全绿则静默放行。

新克隆本仓库后启用钩子（每台机器做一次）：

```bash
git config core.hooksPath .githooks
```

若某文件被 `.gitignore` 挡住但仍想提交，先确认它不属于上面的任何一类红线——`git add -f` 会绕过 ignore，但绕不过 pre-commit。
