# ios-ship

[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![自测](https://github.com/bocmiao/ios-ship/actions/workflows/selftest.yml/badge.svg)](https://github.com/bocmiao/ios-ship/actions/workflows/selftest.yml)
[![Python](https://img.shields.io/badge/python-3.9%2B-3776ab.svg)](https://www.python.org/)

不用 Mac 完成 iOS 证书签发、体检、构建与 TestFlight 上传分发的开源工具集（`v0.4.0`）。

> **新手入门 / 场景实操必读**：👉 **[《ios-ship 保姆级使用说明书（Windows 无 Mac 发 iPhone App 全攻略）》(docs/USAGE_GUIDE.md)](docs/USAGE_GUIDE.md)**
> *（零术语大白话手把手教程：从下载 `.p8` 钥匙、5 条命令新发 App、接入 AI 写好的现有 XcodeGen / `.xcodeproj` / Capacitor / Flutter / 小组件工程、换电脑零名额损耗秘诀、本机直传 `.ipa`、导出 HBuilderX `.p12` 证书包，到**国内阿里云/腾讯云 APP 备案一键提取公钥与 SHA-1 指纹**，全场景一网打尽。）*

- **全栈免 Mac 办证与预检**：在 Windows / Linux 本机自动生成或从 `.p8` 确定性派生 RSA-2048 签名私钥（`--derive-key`）、申请证书、合成 macOS 钥匙串兼容的 3DES `.p12`、批量签发主包与 Widget/Share/Watch 多扩展描述文件，并在本地用标准库解开 `.mobileprovision` 核验 `App Groups` / `iCloud` 容器权限与 PNG 图标透明通道（提前消灭 `ITMS-90022`）。
- **零 XcodeGen 锁定**：同时原生支持 XcodeGen `project.yml`（含 `${BUNDLE_ID_PREFIX}` 等环境变量与脚本默认值展开、SDK 条件 entitlements）与现成 `*.xcodeproj` / `.xcworkspace`（原生 Xcode、Capacitor `app/ios/App/App.xcodeproj`、Flutter `ios/Runner.xcodeproj`、React Native），已有工程一行配置不用重写。
- **跨平台纯 Python 直传 IPA**：内置 Apple 官方 ASC REST API v4.1+ `buildUploads` 分片直传（`ship.py upload <file.ipa> --attach`），在 Windows / Linux / macOS 本机无需 Xcode、Transporter 或 Ruby Fastlane 即可直接把 `.ipa` 传上 TestFlight 并挂入内部免审测试组。
- **国内 APP 备案一键提取 & 独立办证导出**：`ship.py icp-info` 离线读取 `.cer` / `.p12` / `.mobileprovision` / `.ipa`，一键打印阿里云/腾讯云 APP 备案所需的**公钥（Base64 / PEM / Hex 模数）与 SHA-1 / MD5 证书指纹（纯大写无冒号 & 冒号分隔）**，彻底告别为此专门装 AppUploader；`ship.py cert-export` 导出干净证书包供 HBuilderX/uni-app 使用；核心诊断命令全面支持 `--json`。

本机仅依赖 Python 3.9+ 与 `cryptography`，不需要 Xcode、Keychain Access、Ruby 或虚拟环境。

## 准备工作

| 项目 | 要求 |
|---|---|
| Python | 3.9+，[python.org](https://python.org/downloads/) 下载，安装时勾选 Add to PATH。装完在终端跑 `python --version` 确认有输出 |
| git | 已装即可，`git --version` 能出版本 |
| GitHub CLI | [cli.github.com](https://cli.github.com/) 下载安装，然后 `gh auth login` 登录一次 |
| Apple 开发者账号 | 付费账号，[\$99/年](https://developer.apple.com/programs/)。免费账号用不了 App Store Connect API |
| GitHub 账号 | 需要一个仓库放代码（若已有本地 `.ipa` 仅使用 `setup` / `cert-export` / `upload` 则连 GitHub 都不强制） |

`cryptography` 不用手动装，第 4 步的 `ship.py deps` 会检查并安装。也可以通过 `pipx install .` 或 `pip install .` 安装全局 `ios-ship` 命令。

## 先确认你要发的是什么

三种工程都能直接用：

1. **现成 `.xcodeproj` / Capacitor / Flutter / React Native 工程**：无需改写为 `project.yml`！把 `tools/`（和可选的 `.github/workflows/ios.yml`）放进工程目录（或用 `ios-ship -C <工程路径>`），`shipconfig.py` 会自动扫描同级、`ios/`、`ios/App/`、`app/ios/App/` 下的 `*.xcodeproj/project.pbxproj`、`.xcconfig`、`.xcscheme` 与 `.entitlements`，自动识别主包与所有扩展 Target。
2. **已有 Swift 源码配 XcodeGen**：把 `.swift` 文件和资源放进 `App/` 目录，`project.yml` 里的 `sources` 指向这个目录。
3. **从零开始建新项目**：模板自带一个能编译的最小 SwiftUI 工程，跑 `ship.py new` 一条命令建好。

## 第一次发版

### 1. 建项目（已有 `.xcodeproj` 工程可跳到第 3 步）

```bash
git clone https://github.com/bocmiao/ios-ship

python ios-ship/tools/ship.py new PhotoHelper --bundle-id com.testuser.photohelper
```

第二条命令把 `template/` 里的最小工程和 `tools/` 复制到 `PhotoHelper/ios/`，并把工程名和 Bundle ID 一次性改到所有配置文件。

### 2. 推到 GitHub

在 GitHub 网页建一个空仓库（**不要勾** Add a README、.gitignore、license），然后：

```bash
cd PhotoHelper
git init
git add -A
git commit -m "init"
git branch -M main
git remote add origin https://github.com/你的GitHub用户名/PhotoHelper.git
git push -u origin main
```

如果 push 报 `without workflow scope`，执行一次 `gh auth refresh -s workflow` 授权后重推。

### 3. 创建 API Key

地址是 `appstoreconnect.apple.com`（不是 `developer.apple.com`）：

```
用户和访问 → 集成 → App Store Connect API → 团队密钥 → 生成 API Key
```

- 类型选**团队密钥（Team Key）**，Access 选 **App Manager** 或 **Admin**。
- `.p8` 只提供一次下载，页面关掉就再也拿不到；同时记下页面上的 **Issuer ID**（UUID）。
- 账号第一次用 API 需要先点「请求访问权限」。

把下载的 `AuthKey_XXXXXXXXXX.p8` 放进 `tools/cert/`（或传 `--p8` 指定；也支持在环境变量 `ASC_KEY_CONTENT` 中传入原始 PEM 文本或 Base64 编码）。

### 4. 生成配置

```bash
cd PhotoHelper/ios
python tools/ship.py deps
python tools/ship.py init
```

`init` 会自动从 `project.yml` 或现成 `*.xcodeproj/project.pbxproj` 推断 `bundleId`、`scheme`、`xcodeDir`、`appName`、`teamId`、`appGroups`、`icloudContainers` 及多 Target `extensions`，写入 `ship.config.json`。

### 5. 运行体检

```bash
python tools/ship.py doctor
# AI Agent 调用可加 --json 获取结构化输出：
python tools/ship.py doctor --json
```

只读文件和查询接口，不改任何东西。七组检查从本地排到云端：

```
[1. 本地材料]
       证书材料查找位置：PhotoHelper\ios\tools\cert
  OK   API Key  AuthKey_XXXXXXXXXX.p8
  XX   证书链没生成（缺 distribution.key / distribution.cer / distribution.p12）
  !!   没有 cert/secrets.txt
  OK   凭据没有进 Git
  OK   project.yml 版本  1.0 (build 1)
  OK   App 图标  1024×1024 · 无 Alpha 透明通道

[2. 凭据与账号]
  OK   JWT 签名与鉴权
  XX   Bundle ID 未注册：com.testuser.photohelper
...
```

第 1 组会在本地用纯标准库读取 PNG `IHDR` 与 `tRNS` 字节头：一旦图标带有 Alpha 透明通道（`color_type` 4/6 或 `tRNS`）或不是 `1024×1024`，第一秒就拦截，不必等云端 Mac 跑完 4 分钟才在上传那步炸 `ITMS-90022`。若本地已有 `.mobileprovision`，也会当场解开 CMS Plist 校验 `App Groups` 与 `iCloud` 容器是否漏配。

### 6. 生成证书链（支持多 Target 与 `--derive-key` 无状态派生）

```bash
# 推荐：从 .p8 确定性派生固定 RSA-2048 私钥（换电脑哪怕丢了 cert/ 也能 100% 还原并复用线上同一张证书！）
python tools/ship.py setup --derive-key

# 或者显式复用旧项目的 cert 目录：
python tools/ship.py setup --reuse-cert ../old-project/ios/tools/cert
```

脚本依次做：

```
生成（或从 .p8 确定性派生）RSA-2048 私钥（API JWT 鉴权为 ES256）
→ CSR → 复用或向 Apple 申请 Distribution 证书 → 合成 3DES p12
→ 注册主包与所有扩展 Bundle ID → 签发主包与所有扩展描述文件
→ 本地解开 .mobileprovision 核验 App Groups / iCloud 权限 → 写出 secrets.txt
```

产物在 `tools/cert/`：

```
distribution.key                RSA-2048 私钥
distribution.cer                Apple 签发的发布证书
distribution.p12                打包用的证书 + 私钥（3DES + SHA1）
distribution.mobileprovision    主包描述文件
profiles/*.mobileprovision      按 Bundle ID 归档的主包及全部扩展描述文件
secrets.txt                     GitHub Secrets 成品（单包 8 个键；多 Target 含 IOS_EXTRA_PROFILES_JSON）
```

> **证书名额提醒**：一个团队最多同时持有 2～3 张 Apple Distribution 证书，而一张证书能签团队下无限个 App 与扩展。使用 `--derive-key` 或 `--reuse-cert` 可确保绝不浪费证书名额。

#### 仅需导出 `.p12` + `.mobileprovision` 给外部打包工具，或提取国内 APP 备案公钥/指纹？

如果你用 **HBuilderX / uni-app 云打包、Flutter、Codemagic 或 `rcodesign`**，跑完 `setup` 后执行：

```bash
python tools/ship.py cert-export --out ./cert-bundle
```

即可把重命名整理好的 `<bundleId>.p12`、主包与扩展 `<bundleId>.mobileprovision`、`p12-password.txt`、`icp-beian.txt` 以及证书指纹摘要（`cert-summary.json`）导出到干净目录。

如果你在**阿里云 / 腾讯云办理国内 iOS「APP 备案」**，无需下载 AppUploader，直接执行：

```bash
python tools/ship.py icp-info
```

即可离线打印出可直接复制粘贴进备案后台的 **Bundle ID、SHA-1 指纹（纯大写无冒号 40 位与冒号分隔两种格式）、MD5 指纹、公钥（单行 Base64 / PEM / 十六进制模数）、证书序列号与有效期**（也支持直接传入任意 `.cer` / `.p12` / `.mobileprovision` / `.ipa` 文件）。

### 7. 创建 App 记录

Apple 没有开放创建 App 记录的 API，在网页建一次（30 秒）：

```
appstoreconnect.apple.com → 我的 App → 左上角 + → 新建 App
  平台：iOS  /  名称  /  主要语言：简体中文  /  Bundle ID：选第 6 步创建的那个  /  SKU：任意唯一值
```

### 8. 写入 GitHub Secrets

```bash
python tools/ship.py secrets
```

自动把 `secrets.txt` 里的全部键值写入 GitHub Actions（单 Target 为 8 个键，多 Target 自动包含 `IOS_EXTRA_PROFILES_JSON`，模板 `ios.yml` 完全向后兼容）。

### 9. 发版（云端构建，或本机纯 Python 直传 `.ipa`）

**方式 A：GitHub Actions 云端 Mac 一键编译 + 上传 + 挂内部测试组**

```bash
python tools/ship.py release
```

自动完成：`project.yml` 或 `*.xcodeproj/project.pbxproj` 的 build 号 +1 → 仅提交版本文件并推送 → 触发云端 `ios.yml`（自动导入 WWDR G3–G6 中间证书、把描述文件按 `<UUID>.mobileprovision` 双写进 `MobileDevice` 与 Xcode 16/26 的 `Xcode/UserData/Provisioning Profiles`、生成多 Target `ExportOptions.plist`、直传 IPA）→ 等待 Apple 处理到 `VALID` → 自动挂入内部测试组并加上测试员。

**方式 B：手头已有签好名的 `.ipa`，在 Windows / Linux 本机直接上传 TestFlight**

```bash
python tools/ship.py upload ./MyApp.ipa --attach
```

无需 Mac、无需 Xcode、无需 Fastlane：纯 Python 标准库直接解析 `.ipa` 内 `Payload/*.app/Info.plist` 的 Bundle ID 与版本号，调用 Apple ASC REST API `buildUploads` 分片直传二进制，`--attach` 自动等待处理完成并挂入内部测试组。

### 10. 安装

iPhone 打开 TestFlight，用同一个 Apple ID 登录即可直接安装（内部测试组无需等待 Beta App Review 人工审核）。

## 已有 `.xcodeproj` / Capacitor / Flutter / 多 Target 工程怎么接

`v0.3.0` 起**不再需要手写 `project.yml`**：

- **原生 Xcode 多 Target 工程（含 WidgetKit / ShareExtension / Watch）**：直接在工程目录跑 `ship.py init` → `ship.py doctor` → `ship.py setup --derive-key` → `ship.py secrets`。`shipconfig.py` 会从 `project.pbxproj`、`.xcconfig`、`.xcscheme` 和 `.entitlements` 自动提取主应用与全部扩展 Target，`.github/workflows/ios.yml` 检测到没有 `project.yml` 时自动跳过 `xcodegen`，直接归档现有 `.xcworkspace` 或 `.xcodeproj`。
- **Capacitor 工程（如 `ios/App/App.xcodeproj` 或 `app/ios/App/App.xcodeproj`）**：保持 `npx cap sync` 原生结构不动，`shipconfig.py` 自动下探识别 `App.xcodeproj` 与关联扩展。
- **Flutter 工程（`ios/Runner.xcodeproj` + `Flutter/Generated.xcconfig`）**：自动跟随 `#include "Generated.xcconfig"` 解析 `FLUTTER_BUILD_NAME` 与 `FLUTTER_BUILD_NUMBER`。

## 命令速查

| 命令 | 作用 | 副作用 |
|---|---|---|
| `ship.py new <目录>` | 从模板建一个最小 SwiftUI 项目并改名 | 写一个新目录 |
| `ship.py deps` | 检查依赖，缺了可以当场装 | 安装 Python 包，会先问 |
| `ship.py init` | 从 `project.yml` 或 `*.xcodeproj` 推断生成 `ship.config.json` | 写一个配置文件 |
| `ship.py rename` | 改模板项目的工程名与 Bundle ID | 改 `project.yml` 与两个 workflow |
| `ship.py doctor [--json]` | 七组本地+云端全面体检（含 PNG 透明检测与 CMS 权限核验） | 只读 |
| `ship.py setup [--derive-key]` | 生成/派生/复用证书链，签齐主包与全部扩展描述文件 | 调用 API 创建资源 |
| `ship.py cert-export` | 导出 `.p12` + `.mobileprovision` + 备案指纹速查单供外部打包器使用 | 写导出目录 |
| `ship.py icp-info [--json]` | 离线提取国内阿里云/腾讯云 APP 备案所需的公钥与 SHA-1/MD5 指纹 | 只读（加 `--out` 写文本） |
| `ship.py secrets` | 把 `secrets.txt` 同步写入 GitHub Actions Secrets | 改仓库设置 |
| `ship.py upload <ipa> [--attach]` | 纯 Python 跨平台分片直传 `.ipa` 到 TestFlight | 占一个 build 号 |
| `ship.py release` | build 号加一、推送、触发云端构建、等 VALID、挂测试组 | 占一个 build 号，不可撤销 |
| `ship.py logs [--json]` | 脱水提炼最近一次失败流水线的核心报错与修法提示 | 只读 |
| `ship.py status [--json]` | 查看最新构建与内部测试组分发状态 | 只读 |
| `testflight.py attach` | 单独挂 build、加测试员、补 TestFlight 文案 | 写 App Store Connect |
| `make-icon.py` | 生成 1024×1024 无 Alpha 透明通道的图标与 asset catalog | 写文件 |
| `selftest.py` | 340 条离线回归断言（不联网、不调真实 API） | 只读 |

`setup` 的常用参数：

```bash
--derive-key                     # 从 .p8 通过 HMAC-DRBG(SHA-256) 确定性派生固定 RSA-2048 私钥并自动复用线上证书
--reuse-cert ../old/cert         # 复用已有项目的 cert 目录
--bundle-id com.example.app      # 不填则从 project.yml / *.xcodeproj 推断
--cert-dir tools/cert            # 指定材料目录
--force                          # 强制重新生成
```

## 其他文档

| 文档 | 内容 |
|---|---|
| **[docs/USAGE_GUIDE.md](docs/USAGE_GUIDE.md)** | **《ios-ship 保姆级使用说明书（Windows 无 Mac 发 iPhone App 全攻略）》** |
| [SKILL.md](SKILL.md) | 面向 Claude Code / Cursor / Codex / Antigravity 的 AI Agent 操作规范 |
| [docs/why.md](docs/why.md) | 与 fastlane 等方案的对比、实测数据、验证范围 |
| [docs/pitfalls.md](docs/pitfalls.md) | 18 条实际遇到的问题，含原始报错 |
| [docs/architecture.md](docs/architecture.md) | 脚本职责、数据流、一次 release 的时序 |
| [docs/asc-api.md](docs/asc-api.md) | App Store Connect API 速查（含 `buildUploads`） |

## License

Apache-2.0，见 [LICENSE](LICENSE)。
