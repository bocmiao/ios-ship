# ios-ship 保姆级使用说明书（Windows 无 Mac 发 iPhone App 全攻略）

这份说明书专门写给**手里只有 Windows（或 Linux）电脑、没有 Mac，或者不想被苹果后台几十个英文菜单折磨**的开发者。

不管你是刚让 AI 写好第一个 iOS 应用，还是手头已经有跨端工程、现成 `.ipa` 安装包，甚至只是想在 Windows 上提取国内「APP 备案」要求的公钥与证书指纹，按下面的对应场景照着敲命令就行。

---

## 目录

- [一分钟看懂它帮你省了什么事](#一分钟看懂它帮你省了什么事)
- [准备工作（只需做一次的 3 样东西）](#准备工作只需做一次的-3-样东西)
- [场景 1：从零新建一个 SwiftUI iPhone 应用并装进自己手机（5 条命令闭环）](#场景-1从零新建一个-swiftui-iphone-应用并装进自己手机5-条命令闭环)
- [场景 2：手里已经有 AI 写好的项目怎么接入](#场景-2手里已经有-ai-写好的项目怎么接入)
- [场景 3：换电脑不丢证书名额秘诀（`--derive-key` 与 `--reuse-cert`）](#场景-3换电脑不丢证书名额秘诀--derive-key-与---reuse-cert)
- [场景 4：手里已有现成 `.ipa` 直接上传 TestFlight，或导出 `.p12` 给 HBuilderX / uni-app 用](#场景-4手里已有现成-ipa-直接上传-testflight或导出-p12-给-hbuilderx--uni-app-用)
- [场景 5：国内阿里云 / 腾讯云办「APP 备案」一键提取公钥和 SHA-1 指纹](#场景-5国内阿里云--腾讯云办app-备案一键提取公钥和-sha-1-指纹)
- [场景 6：交给 Claude Code / Codex / Antigravity 全自动发版怎么说](#场景-6交给-claude-code--codex--antigravity-全自动发版怎么说)
- [高频红灯急救速查表](#高频红灯急救速查表)

---

## 一分钟看懂它帮你省了什么事

没有苹果电脑时，想把写好的 iPhone 应用装进自己手机里，中间横着**三道墙**。`ios-ship` 做的就是把这三道墙全部推平：

| 挡路的三道墙 | 以前怎么折腾 | 用 `ios-ship` 之后 |
|---|---|---|
| **1. 办证墙**<br>（签名证书与描述文件） | 苹果规定代码必须盖章才能装上真机。以前必须借一台真 Mac 打开「钥匙串访问」才能生成申请书、导出 `.p12` 打包证书；而且整个团队最多只给 **2 张**发布证书名额，弄丢私钥就废掉一个坑。 | 在 Windows 本机直接算好私钥、自动找苹果接口办齐发布证书和所有模块的通行证（`.mobileprovision`）。加上 `--derive-key` 参数后，哪怕重装系统换十台电脑也永远还原同一把私钥，**0 证书名额浪费**。 |
| **2. 云端打包防炸单墙**<br>（借云端 Mac 编译） | 借 GitHub 提供的云端苹果电脑（GitHub Actions）编译代码，经常苦等 5 分钟到上传最后一秒才报错：「App 图标带透明底被拒」「`.p12` 密码解不开（其实是加密算法苹果不认）」「小组件漏配共享权限」。 | 按下打包键前，`doctor` 体检在本地 **1 秒钟**查完图标尺寸与透明通道、拆开描述文件核对 `App Groups` / `iCloud` 权限、合成苹果钥匙串专用的 `3DES` 证书，把所有炸单隐患拦在本地。 |
| **3. 上手机最后一公里墙**<br>（TestFlight 免审测试组） | 好不容易上传成功，打开 iPhone 上的 TestFlight 却一片空白——因为还得建测试组、挂构建包、加测试员；一旦不小心建成了「外部测试组」，还要干等 1～3 天苹果人工审核。 | 自动帮你创建**免审核的内部测试组**，自动把新包挂进去、把你自己的苹果账号拉进组、补齐中文测试说明。打完包几分钟，iPhone 打开 TestFlight 直接点「安装」。 |

---

## 准备工作（只需做一次的 3 样东西）

第一回用之前，花 5 分钟把下面 3 样准备好，以后发第 2 个、第 10 个 App 都不用再弄。

### 第 1 样：安装 Python（3.9 或更新版本）

1. 去 Python 官网 [https://www.python.org/downloads/](https://www.python.org/downloads/) 下载 Windows 安装包。
2. 打开安装程序时，**务必勾选最底下的 `Add python.exe to PATH`**，然后点 Install Now。
3. 打开终端（PowerShell、CMD 或 Git Bash 都行），输入 `python --version` 看能不能打印出版本号。

> **Windows 常见小插曲**：如果你敲 `python` 没有出版本号，反而**弹出了微软应用商店（Microsoft Store）**，是因为 Windows 11 自带了一个空壳快捷方式抢占了名字。
> **不用折腾系统设置**：以后说明书里所有的 `python tools/ship.py ...`，你直接换成 **`tools\ship.cmd ...`**（或者 `py -3 tools/ship.py ...`），脚本会自动绕过微软商店空壳找到你真正装好的 Python！

### 第 2 样：安装 Git 与 GitHub CLI（`gh`）

如果你需要把代码推到 GitHub 让云端苹果电脑帮你编译，装好这两样：

1. **Git**：如果电脑上还没有，去 [https://git-scm.com/](https://git-scm.com/) 默认安装即可。
2. **GitHub CLI（`gh`）**：去 [https://cli.github.com/](https://cli.github.com/) 下载安装。装完打开终端运行下面两条命令登录并授权：

```bash
gh auth login
gh auth refresh -s workflow
```

- 第一条 `gh auth login` 按回车选 `GitHub.com` → `HTTPS` → `Login with a web browser`，在浏览器里点授权就登上了。
- 第二条 `gh auth refresh -s workflow` 是允许命令行帮你推送 `.github/workflows/ios.yml` 自动打包脚本，跑一次永久生效。

*(注：如果你手头已经有现成的 `.ipa` 安装包，只用 `ios-ship` 直传 TestFlight 或提取国内备案公钥，第 2 样可以跳过不装。)*

### 第 3 样：去苹果后台下载那把 `.p8` 总控钥匙（最关键的一步）

你需要有一个已付费的 **Apple Developer 开发者账号**（年费 \$99 / 688 元人民币；免费 Apple ID 苹果不开放自动化打包接口）。

苹果所有的操作都可以自动化，唯独**生成第一把总控钥匙（API Key）**必须你亲自登录网页点一次：

1. **认准网址**：用浏览器打开 **[https://appstoreconnect.apple.com](https://appstoreconnect.apple.com)**
   *(注意：是 `appstoreconnect` 商店管理后台，**不是** `developer.apple.com` 开发者首页！)*
2. 登录后，在首页点击 **「用户和访问（Users and Access）」**。
3. 点击顶部导航栏的 **「集成（Integrations）」**，左侧菜单确保选中 **「App Store Connect API」**。
4. **千万别选错标签页（90% 的新手栽在这里）**：
   页面上方有 **「团队密钥（Team Keys）」** 和「个人密钥（Individual Keys）」两个标签，**一定要停在「团队密钥」**！
   - 「个人密钥」下载下来的文件名长得一模一样，但它没有办证书和描述文件的权限，后面跑脚本必报 `403` 错误。
   - 如果是第一次进这个页面，页面顶部会有一个 **「请求访问权限（Request Access）」** 按钮，点一下勾同意即可生效。
5. 点「生成 API 密钥」（或者列表右上角的 `+` 号）：
   - **名称**：随便起，比如填 `ios-ship`。
   - **访问（Access）**：选 **`App Manager`（App 管理）** 或 **`Admin`（管理）**。点生成。
6. **立刻收好两样东西**：
   - 点刚生成那一行右侧的 **「下载 API 密钥」**，会下载一个名叫 `AuthKey_XXXXXXXXXX.p8` 的文件（中间 10 位大写字母数字就是它的 Key ID，**不要改它的文件名**）。**苹果只给这一次下载机会**，一旦刷新或关掉网页，下载按钮永远消失！建议立刻在自己电脑和加密网盘各备一份。
   - 复制页面表格上方的 **Issuer ID**（一长串带横杠的编号，长这样：`69a6de7c-1234-5678-9abc-def012345678`），记在记事本里备用。

准备工作全部结束！下面按你的实际情况对号入座。

---

## 场景 1：从零新建一个 SwiftUI iPhone 应用并装进自己手机（5 条命令闭环）

先把 `ios-ship` 工具箱克隆到你电脑上（随便放哪个工作目录都行）：

```bash
git clone https://github.com/bocmiao/ios-ship
```

假设你想做一个叫 `PhotoHelper` 的新应用，包名（Bundle ID，也就是 App 在苹果全球商店里的唯一身份证号，一般写成 `com.你的名字拼音.应用名`）定为 `com.zhangsan.photohelper`。

### 前置：用模板生成工程并推上 GitHub

```bash
# 用自带的可编译 SwiftUI 模板一键建好项目
python ios-ship/tools/ship.py new PhotoHelper --bundle-id com.zhangsan.photohelper
```

接着去 GitHub 网页右上角点 `+` → `New repository`，新建一个叫 `PhotoHelper` 的仓库（私有 Private 或公开 Public 都行；私有仓库每月有免费云端时长，公开仓库完全免费。**注意不要勾选** `Add a README`、`.gitignore`、`license`，保持全空仓库），然后在终端把刚生成的工程推上去：

```bash
cd PhotoHelper/ios
git init
git add -A
git commit -m "init"
git branch -M main
git remote add origin https://github.com/你的GitHub用户名/PhotoHelper.git
git push -u origin main
```

把刚才从苹果网页下载的 `AuthKey_XXXXXXXXXX.p8` 文件，复制粘贴进 `PhotoHelper/ios/tools/cert/` 文件夹里（没有 `cert` 文件夹就新建一个；放心，自带的 `.gitignore` 已经把它拉黑了，绝不会被误传到网上）。

### 正式发版：5 条命令走完全程

保持终端在 `PhotoHelper/ios` 目录下，依次执行：

```bash
# 第 1 条：检查并自动装好唯一的密码学依赖库 cryptography
python tools/ship.py deps --yes

# 第 2 条：自动扫描项目，生成 ship.config.json 配置文件
python tools/ship.py init

# 第 3 条：一键办齐发布证书、.p12 打包文件、注册包名、下载描述文件（把 IssuerID 换成你抄下来的那串）
python tools/ship.py setup --derive-key --issuer 69a6de7c-xxxx-xxxx-xxxx-xxxxxxxxxxxx
```

> **在敲第 4 条命令前，花 30 秒去苹果网页建一次「App 档案壳」**：
> 苹果官方故意没有开放「新建 App 商店条目」的自动化接口，所以每个新 App 人生第一次发版前，要去 [https://appstoreconnect.apple.com](https://appstoreconnect.apple.com) → **「我的 App」** → 左上角 **`+` 号（新建 App）** 填四项：
> - **平台**：勾 `iOS`
> - **名称**：填你在商店想叫的名字（如 `拍照小助手`，如果提示重名就加个后缀，以后随时能改）
> - **主要语言**：选 `简体中文`
> - **套装 ID（Bundle ID）**：点下拉框，直接选中第 3 条命令刚刚自动帮你注册好的 `com.zhangsan.photohelper`（没看到就刷新一下网页）
> - **SKU**：随便填个你自己看的编号，比如 `photo001`
> - **用户访问权限**：选 `完全访问`，点「创建」。

建好这个壳之后，回到终端敲完最后两条命令：

```bash
# 第 4 条：把刚生成的 8 个打包密钥一键写进 GitHub 仓库后台（不用自己去网页贴几千字的编码）
python tools/ship.py secrets

# （可选但强烈推荐）发版前做一次全身只读体检，确认没有任何红灯 XX
python tools/ship.py doctor

# 第 5 条：正式发版！（自动把构建号 +1 → 推送 → 唤醒云端苹果电脑编译上传 → 等苹果审核通过 → 挂进内部测试组）
python tools/ship.py release
```

敲下 `release` 输入 `y` 确认后，你什么都不用管，喝口水看终端进度条跑完（云端编译大约 3～5 分钟，苹果后台处理 1～3 分钟）。

看到终端打出绿色的 **`完成。build 2 已进入内部组「内部测试」`** 时：
1. 拿起你的 iPhone，打开 App Store 搜索下载苹果官方出品的蓝色螺旋桨图标应用 **TestFlight**。
2. 打开 TestFlight，确保登录的是你的开发者 Apple ID。
3. 你会直接看到刚打出来的 App，点 **「安装」** —— 几秒钟后它就出现在你 iPhone 桌面上了！以后改完界面代码（在 `App/ContentView.swift`），想更新手机上的版本，**只需要跑 `python tools/ship.py release` 这一条命令**！

---

## 场景 2：手里已经有 AI 写好的项目怎么接入

很多时候你已经让 Cursor、Claude Code、Codex 或 Antigravity 写好了一个完整的 iOS 项目。

**最重要的一句话：不需要推翻重写你的工程结构！**
不管你手里是 `project.yml` 还是现成的 `.xcodeproj`、Capacitor 还是 Flutter，`ios-ship` 都能原样识别。

### 通用接入三步曲

1. **把工具拷进你的项目**：
   - 把 `ios-ship/tools` 整个文件夹复制到你的项目根目录（变成 `<你的项目>/tools/`）。
   - 如果你还没有 GitHub 自动打包配置，把 `ios-ship/template/.github/workflows/ios.yml` 复制到 `<你的项目>/.github/workflows/ios.yml`，打开它把开头的 `PROJECT`、`SCHEME`、`APP_NAME`、`BUNDLE_ID` 四行改成你项目的名字。
   - 检查你项目的 `.gitignore`，确保里面包含下面几行（防止把证书私钥传到代码仓库）：
     ```gitignore
     cert/
     *.p8
     *.p12
     *.key
     *.cer
     *.mobileprovision
     secrets.txt
     ```
2. **把 `.p8` 放进 `<你的项目>/tools/cert/`**。
3. **在你的项目根目录依次运行**：
   ```bash
   python tools/ship.py init
   python tools/ship.py setup --derive-key --issuer 你的IssuerID
   python tools/ship.py secrets
   python tools/ship.py doctor
   ```

*(小技巧：如果你不想往项目里复制 `tools/` 文件夹，也可以在 `ios-ship` 目录运行 `pip install -e .` 装成全局命令，以后在任何项目目录里直接敲 `ios-ship init`、`ios-ship doctor` 即可！)*

### 五种常见工程类型的细节说明

#### 1. XcodeGen 项目（目录里有 `project.yml`）
- `init` 会直接从 `project.yml` 提取应用名、Bundle ID、源码目录、版本号以及本地 Swift Package（如 `Core` 模块）。
- **带环境变量占位的项目**（例如 `project.yml` 里写了 `PRODUCT_BUNDLE_IDENTIFIER: ${BUNDLE_ID_PREFIX}`）：`ios-ship` 会自动依次从当前终端环境变量、`.env` 文件以及 `scripts/generate-project.sh` 里的默认值展开变量；你也可以直接在生成的 `ship.config.json` 里把 `bundleId` 改成你的正式包名。

#### 2. 原生 Xcode 项目（只有 `*.xcodeproj`，没有 `project.yml`）
- **千万不要为了用本工具去手写 `project.yml`！** `ios-ship` 内置了零依赖的 `project.pbxproj` 解析器，直接读取现有的 `.xcodeproj`、`.xcconfig`、`.xcscheme` 和 `.entitlements`。
- 云端 `ios.yml` 检测到仓库里没有 `project.yml` 时，会自动跳过 `xcodegen`，直接归档现有的 `.xcworkspace` 或 `.xcodeproj`。
- 如果原工程 `project.pbxproj` 里已经写死了描述文件名（`PROVISIONING_PROFILE_SPECIFIER`），`init` 会自动沿用一模一样的名字去苹果后台办描述文件，不用手工改 Xcode 工程配置。

#### 3. Capacitor 网页套壳项目（如 `ios/App/App.xcodeproj` 或 `app/ios/App/App.xcodeproj`）
- 直接在仓库最外层根目录运行 `init` 即可，它会自动往下探测三四层找到 `App.xcodeproj` 与 `CapApp-SPM`。
- **发版前必做一步**：Capacitor 工程的网页静态资源在 `App/public/` 下（很多项目默认不提交 `public` 目录）。推代码打包前，记得先在本地执行 `npm run build` 和 `npx cap sync ios`（或者在 `.github/workflows/ios.yml` 的编译步骤前面加上前端打包命令）。如果忘了同步，`ship.py doctor` 会亮黄灯提醒你。

#### 4. Flutter / React Native 项目（如 `ios/Runner.xcodeproj`）
- 自动顺着 `#include "Generated.xcconfig"` 解析 `FLUTTER_BUILD_NAME` 和 `FLUTTER_BUILD_NUMBER`。
- 运行 `ship.py release` 时，也会自动定位到对应的配置文件把构建号加 1。

#### 5. 带桌面小组件（WidgetKit）、系统分享菜单（ShareExtension）或手表应用（Watch）的多模块项目
苹果规定：主 App 里每多嵌一个扩展模块，都必须有**独立的子包名**（必须以 `主包名.` 开头，比如主包是 `com.zhangsan.app`，小组件叫 `com.zhangsan.app.widgets`）和**独立的描述文件**。

`ios-ship` 对多模块工程是全自动的：
1. `ship.py init` 会自动识别所有扩展模块，写进 `ship.config.json` 的 `extensions` 列表。
2. `ship.py setup --derive-key` 会用同一张发布证书，一次性为主包和所有扩展注册好包名、下载齐全部 `.mobileprovision` 描述文件，并自动把扩展描述文件打包进 `IOS_EXTRA_PROFILES_JSON` 密钥同步到 GitHub。
3. **用了 `App Groups`（主包与小组件共享数据）或 `iCloud` 云同步时的额外一步**：
   苹果官方 API 不允许脚本自动给包名勾选 `App Groups` 或 `iCloud` 容器开关。所以当你的工程 `.entitlements` 里用到了这两项时：
   - 先跑一次 `python tools/ship.py setup --derive-key`（让脚本先把主包和扩展的包名建出来）。
   - 打开浏览器进 [https://developer.apple.com/account/resources/identifiers/list](https://developer.apple.com/account/resources/identifiers/list)，分别点开主包和扩展的包名，勾上 **`App Groups`**（或 **`iCloud`**）并选定具体的容器名，点右上角 `Save`。
   - 回到终端**重新跑一次** `python tools/ship.py setup --derive-key` 和 `python tools/ship.py secrets`，刷新描述文件。
   - 跑 `python tools/ship.py doctor`，脚本会在本地直接拆开 `.mobileprovision` 核验权限：看到 `App Groups 已核验` / `iCloud 容器已核验` 绿灯，就说明云端打包稳过！

---

## 场景 3：换电脑不丢证书名额秘诀（`--derive-key` 与 `--reuse-cert`）

### 为什么证书名额这么金贵？

很多人第一次做 iOS 开发不知道苹果这条硬规矩：
- 一个 \$99 的开发者团队，名下**同时最多只能存在 2 张发布证书（Apple Distribution）**。
- 一张发布证书其实足够给你名下 **100 个不同的 App 和扩展**盖章签名（它是跟团队走的，不是一个 App 一张）。
- 但每张证书都配有一把「私钥（`distribution.key`）」，苹果服务器不存私钥，只存在当初运行脚本的那台电脑上。如果你没备份私钥就重装了系统、或者每开一个新项目就随机新申请一张证书，2 个名额瞬间占满；而且哪怕旧证书过期也不会自动退还名额，只能去后台手工吊销（Revoke）重来。

`ios-ship` 提供了两种彻底省名额的办法：

### 方法一（最省心，强烈推荐）：所有项目统一加 `--derive-key`

```bash
python tools/ship.py setup --derive-key
```

**人话原理**：脚本不再抛硬币随机生成私钥，而是用一套确定性的密码学公式（`HMAC-DRBG/SHA-256`），直接从你那把唯一的 `.p8` 总控钥匙里**推导出固定不变的一把 RSA-2048 签名私钥**。

这意味着：
- 只要你手里还是同一把 `.p8` 文件，不管你在办公室台式机、家里笔记本，还是三年后重装完系统的新电脑上运行 `setup --derive-key`，算出来的私钥**每一个字节都完全一样**！
- 脚本算完私钥后会自动去苹果后台比对：发现线上已经有这张配对的发布证书，就**直接下载复用**，新占名额永远是 **0**！

### 方法二：直接指向老项目的证书文件夹 `--reuse-cert`

如果你之前的老项目没用 `--derive-key`，但 `老项目/tools/cert/` 目录还在（里面有 `distribution.key` 和 `distribution.cer`），开新项目时直接指过去就行：

```bash
python tools/ship.py setup --reuse-cert ../老项目/tools/cert
```

脚本会先当场检查老目录里的私钥和证书是不是原配一对（防止拷错文件导致云端签名失败），确认无误后直接用这张老证书给你的新 App 办描述文件，同样不花任何新名额。

---

## 场景 4：手里已有现成 `.ipa` 直接上传 TestFlight，或导出 `.p12` 给 HBuilderX / uni-app 用

### 4.1 在 Windows 本地直接把 `.ipa` 上传到 TestFlight（无需 Mac、无需 Transporter）

苹果官方的 Transporter 上传工具只出过 Mac 版，Windows 用户以前拿到了编译好的 `.ipa` 安装包也干瞪眼。

`ios-ship` 用纯 Python 实现了苹果最新的 `buildUploads` 分片上传协议。只要你有 `.p8` 钥匙（以及该 App 已在网页建好 App 档案壳），在 Windows 上一条命令就能把 `.ipa` 传进 TestFlight 并挂进免审内部测试组：

```bash
# 如果当前目录已有 cert/secrets.txt：
python tools/ship.py upload ./MyApp.ipa --attach

# 如果在任意空文件夹运行，直接把 .p8 和 Issuer ID 传给它即可：
python ios-ship/tools/ship.py upload ./MyApp.ipa --p8 ./AuthKey_XXXXXXXXXX.p8 --issuer 你的IssuerID --attach
```

脚本会自动拆开 `.ipa` 读取里面的包名和版本号、切片直传苹果服务器；加上 `--attach` 后，还会自动等苹果校验通过、建好内部测试组并把你的账号拉进组，全程不碰半点 Mac 软件。

### 4.2 导出干净的 `.p12` + `.mobileprovision` 给 HBuilderX / uni-app / Codemagic 用

如果你写的是 **uni-app（HBuilderX 云打包）**、**Flutter（Codemagic）**，或者用 **`rcodesign`** 在本地重签名，你根本不需要配置 GitHub Actions，只想要一套整理得清清楚楚的 `.p12` 证书、密码和 `.mobileprovision` 描述文件：

```bash
# 第 1 步：办好证书与描述文件（连工程代码都不需要，直接给 --bundle-id 就行）
python ios-ship/tools/ship.py setup --derive-key --bundle-id com.zhangsan.uniapp --p8 ./AuthKey_XXXXXXXXXX.p8 --issuer 你的IssuerID

# 第 2 步：一键导出干净证书包到 ./my-cert 文件夹
python ios-ship/tools/ship.py cert-export --out ./my-cert
```

打开生成的 `my-cert` 文件夹，里面已经按包名给你整理好了：
- `com.zhangsan.uniapp.p12` —— 苹果发布证书（直接选进 HBuilderX 云打包的「私钥证书」框）
- `p12-password.txt` —— 打开这本 `.p12` 的密码（复制粘贴进 HBuilderX 的「证书密码」框）
- `com.zhangsan.uniapp.mobileprovision` —— 描述文件（选进 HBuilderX 的「Profile 文件」框；如果有扩展也会按包名一并导出）
- `icp-beian.txt` 与 `cert-summary.json` —— 证书有效期、SHA-1/MD5 指纹与公钥速查单

---

## 场景 5：国内阿里云 / 腾讯云办「APP 备案」一键提取公钥和 SHA-1 指纹

在中国大陆上架 App Store，必须先在阿里云、腾讯云、华为云等接入商后台完成工信部 **「APP 备案」**。

填表到「iOS 平台信息」这一栏时，系统会让你填两个让人一头雾水的密码学字段：**公钥（Public Key）** 和 **证书签名 SHA-1 指纹**。以前很多 Windows 开发者只为了抄这两串字符，不得不去网上下载各种收费或带广告的第三方辅助工具（如 AppUploader）。

现在在本地跑一条命令，1 秒钟直接打印出来（完全离线运行，不联网、不外传任何文件）：

```bash
# 方式 1：直接读取当前项目 tools/cert/ 里已经办好的发布证书
python tools/ship.py icp-info

# 方式 2：直接把任意现成的 .cer、.p12、.mobileprovision 甚至签好名的 .ipa 丢给它！
python tools/ship.py icp-info ./distribution.cer --bundle-id com.zhangsan.myapp
python tools/ship.py icp-info ./MyApp.p12 --p12-password 你的证书密码
python tools/ship.py icp-info ./MyApp.ipa --out ./备案信息单.txt
```

### 阿里云 / 腾讯云备案填表防错指南（照着抄不踩坑）

1. **必须用正式「发布证书（Apple Distribution）」**：
   管局核验的是上架 App Store 的正式证书，千万不能填开发调试证书（Development）。如果你不小心传错了开发证书，`icp-info` 会在屏幕上亮黄灯提醒你。
2. **Bundle ID（包名）填哪一个**：
   如果你的 App 带有桌面小组件或分享扩展，备案后台**只填主应用的 Bundle ID**（比如 `com.zhangsan.myapp`），不要填 `.widgets` 或 `.share` 子包名。
3. **证书签名 SHA-1 值怎么选**：
   `icp-info` 同时给出了两种写法：
   - **`SHA-1（纯大写无冒号）`**（40 位连续字母数字，如 `CF70538C6852...`）：**阿里云和腾讯云备案系统绝大多数要求这种无冒号格式**，优先复制这一行！
   - **`SHA-1（冒号分隔）`**（如 `CF:70:53:8C:...`）：仅当某个平台输入框明确写了示例带冒号时才用这行。
4. **公钥（Public Key）三种格式怎么选**：
   不同省份管局与云厂商前端输入框的校验规则略有不同，`icp-info` 一次性帮你算齐了全部三种标准格式，看输入框提示二选一（或三选一）：
   - **`[格式 A] 单行 Base64`（以 `MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8A...` 开头）**：去掉了头尾标签和换行符的纯净公钥串，**阿里云 / 腾讯云大多数页面直接粘这串就能过**。
   - **`[格式 B] 完整 PEM`（包含 `-----BEGIN PUBLIC KEY-----` 和 `-----END PUBLIC KEY-----`）**：如果页面提示「请填写 PEM 格式公钥」，把包含头尾虚线在内的整块复制进去。
   - **`[格式 C] 十六进制模数 Modulus`（512 位 `0-9` / `A-F` 字符）**：如果输入框报错「只能输入十六进制字符」（和 Windows 双击 `.cer` 证书点「详细信息 → 公钥」看到的内容一致），复制这串。
5. **粘贴检查**：粘贴进网页输入框后，顺手按一下键盘退格检查首尾有没有多带进一个空格。

---

## 场景 6：交给 Claude Code / Codex / Antigravity 全自动发版怎么说

`ios-ship` 仓库根目录内置了专门给 AI 编程助手阅读的操作规范文件 [`SKILL.md`](../SKILL.md)，而且 `doctor`、`status`、`logs`、`cert-export`、`icp-info`、`upload` 都支持 `--json` 结构化输出，AI 不会因为看不懂终端颜色码而瞎猜。

### 给 AI 下指令的现成话术（直接复制改路径即可）

**话术 1：首次接入与排雷（安全只读 + 配好证书，不消耗发版构建号）**

> 帮我用 `ios-ship`（参考它根目录的 `SKILL.md`）接入当前 iOS 项目：先跑 `init` 和 `doctor --json` 检查图标、权限和本地配置；然后用我放在 `tools/cert/` 下的 `.p8` 和 Issuer ID `69a6de7c-xxxx-...` 执行 `setup --derive-key` 办齐主包与扩展描述文件，同步 `secrets` 到 GitHub，并再次跑 `doctor --json` 汇报还剩哪些需要我在网页确认的事项。未经我允许先不要执行 `release`。

**话术 2：正式打包上手机（遇到云端报错自动拉日志诊断）**

> App Store Connect 里的 App 记录我已经建好了。现在帮我执行 `python tools/ship.py release --yes` 发一版到 TestFlight 内部测试组；如果云端流水线失败，用 `python tools/ship.py logs --json` 提取核心报错原因告诉我怎么修；如果成功，最后跑一次 `python tools/ship.py status --json` 确认我的手机已经可以直接安装。

### AI 遵循的五条内置安全护栏

当 AI 读了仓库里的 [`SKILL.md`](../SKILL.md) 后，会自动守住这五条红线：
1. **绝不在 Windows / Linux 本机乱跑 Mac 专属命令**（不会傻乎乎在 Windows 上调 `xcodebuild` 或 `codesign`）。
2. **未经你明确点头，绝不擅自跑 `release` 或 `upload`**（因为每传一次都会永久消耗一个构建号并占用云端时长）。
3. **办证默认带 `--derive-key` 或 `--reuse-cert`**，绝不乱花你宝贵的 2 张团队发布证书名额。
4. **绝不把 `.p8`、`.p12`、`secrets.txt` 或密码明文打印到对话记录或提交进 Git**。
5. **全程用 `--json` 读体检报告和失败日志**，精准定位报错行，不瞎改工程文件。

---

## 高频红灯急救速查表

跑 `python tools/ship.py doctor`（发版前体检）或 `python tools/ship.py logs`（云端打包失败脱水日志）看到红灯 `XX` / 黄灯 `!!` 时，按这张表对号入座，一分钟搞定：

| 你看到的提示关键词 | 说人话是什么原因 | 一句话怎么修 |
|---|---|---|
| **Windows 敲 `python` 弹出微软商店 / 找不到 Python** | Windows 11 自带的空壳别名排在了真 Python 前面 | 把命令开头的 `python tools/ship.py` 换成 **`tools\ship.cmd`** 或 **`py -3 tools/ship.py`** |
| **`找不到 AuthKey_*.p8`** | 还没把苹果下载的总控钥匙放对地方 | 把 `AuthKey_XXXXXXXXXX.p8` 放进 `tools/cert/` 目录，或在命令后加 `--p8 文件路径` |
| **`API Key 被拒（401）`** | Key ID / Issuer ID 抄错，或者拿错了「推送通知密钥」 | 核对 Issuer ID 是否带完整横杠、`.p8` 文件名里的 10 位编号是否原封未改 |
| **`API Key 权限不足（403）`** | 办钥匙时选错了「个人密钥」，或权限等级不够，或首次没点请求权限 | 去 `appstoreconnect.apple.com` → 用户和访问 → 集成 → **团队密钥**，确保顶部已点「请求访问权限」，新建一个权限为 **App Manager** 的团队密钥 |
| **`App 图标含 Alpha 透明通道` / `缺少 1024×1024` / `ITMS-90022`** | 苹果规定商店图标必须是 `1024×1024` 且完全不透明（哪怕肉眼看不见的透明图层也会被拒） | 运行 `python tools/make-icon.py 你的原图.png --out <源码目录>/Assets.xcassets/AppIcon.appiconset` 一键去透明并裁好尺寸（需装 Pillow：`python tools/ship.py deps --install-optional --yes`） |
| **`证书数量到上限了（Apple 一般只给 2 张发布证书）`** | 团队名下已经占满 2 张发布证书了 | 优先改用 `python tools/ship.py setup --derive-key` 或 `--reuse-cert <老项目cert目录>`；若老私钥已彻底找不回，去 `developer.apple.com` → Certificates 吊销（Revoke）一张不用的旧证再跑 |
| **`App Store Connect 里没有这个 App 的记录` / `Couldn't find app`** | 包名（Bundle ID）虽然注册了，但还没在商店后台建那个「App 档案壳」 | 去 `appstoreconnect.apple.com` → 我的 App → 左上角 `+` → 新建 App，Bundle ID 下拉选刚建好的那个（只需手建这一次） |
| **`缺少本地 .entitlements 声明的 App Groups / iCloud 容器`** | 代码里声明了跨组件共享空间或 iCloud，但苹果后台包名上还没打勾 | 去 `developer.apple.com/account/resources/identifiers/list` 点开对应包名勾选配置 `App Groups` / `iCloud` 保存，再重跑 `ship.py setup --derive-key` 和 `ship.py secrets` |
| **`关键配置含未展开的环境变量占位符：bundleId=${BUNDLE_ID_PREFIX}`** | `project.yml` 用了环境变量写包名，但你本地没设这个变量 | 打开 `ship.config.json` 把 `bundleId` 填成你的真实包名（如 `com.you.app`），或在命令后加 `--bundle-id com.you.app` |
| **`Capacitor Web 静态资源尚未同步（缺 App/public/index.html）`** | Capacitor 前端网页还没编译同步进 iOS 壳工程 | 在前端目录先跑一次 `npm run build && npx cap sync ios` 再提交发版 |
| **`MAC verification failed (wrong password?)`** | 密码其实没写错，是本机没装 `openssl` 导致 `.p12` 用了新版加密算法，云端苹果钥匙串只认老版 `3DES+SHA1` | Windows 装了 Git 就自带 `openssl`（在 Git Bash 里重跑 `ship.py setup --derive-key --force` 再跑 `ship.py secrets` 即可） |
| **`bundle version must be higher` / `build 号比线上最新的还小`** | 这个构建号以前已经传过一次了（苹果规定每次上传构建号必须严格递增，用过作废） | 直接跑 `python tools/ship.py release`（会自动 +1），或者手工把 `CURRENT_PROJECT_VERSION` 改成比线上最新号更大的整数 |
| **上传步骤报 `HTTP 409` 错误** | 有可能是版本字符串（`MARKETING_VERSION`）和商店后台填的不一致，也可能是网络重试导致的「假报错（其实已经传上去了）」 | **先别急着重传！** 跑一下 `python tools/ship.py status`：如果看到新 build 已经在列表里变成 `PROCESSING` 或 `VALID`，说明已经成功了，直接跑 `python tools/testflight.py attach` 挂进组即可 |
| **云端打包全绿，但 iPhone 打开 TestFlight 一片空白** | 包虽然传到了苹果后台，但还没挂进「免审内部测试组」，或者你自己的账号不在组里 | 先运行 `python tools/ship.py status` 看缺哪一环，然后运行 `python tools/testflight.py attach` 一键建内部组、挂包、把你自己拉进组 |
| **`without workflow scope`（`git push` 时报错）** | GitHub 登录令牌默认没开推送 `.github/workflows` 自动化文件的权限 | 运行一次 `gh auth refresh -s workflow` 完成网页授权，再重新 `git push` |

---

想进一步了解底层接口细节或 18 个真实踩坑原委，可以继续翻阅：
- [README.md（项目主页与命令总表）](../README.md)
- [SKILL.md（AI 编程助手自动化操作规范）](../SKILL.md)
- [docs/pitfalls.md（18 条实测踩坑与原始报错全记录）](pitfalls.md)
- [docs/architecture.md（脚本分层与数据流向图）](architecture.md)
- [docs/asc-api.md（App Store Connect REST API 速查）](asc-api.md)
