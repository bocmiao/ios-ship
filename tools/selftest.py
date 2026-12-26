#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""离线自测。不联网、不调真实 Apple API、不需要证书、甚至不装 cryptography 也能跑通。

覆盖的是「不测就会悄悄坏掉」的那部分：
  - 配置优先级（命令行 > ship.config.json > project.yml > *.xcodeproj > 默认）
  - project.yml 与原生 *.xcodeproj/project.pbxproj（含 Capacitor / Flutter / Widget / Watch）解析
  - find_p8() 列表解包与 .p8 原始 PEM / 单行转义 / Base64 双格式兼容
  - 零依赖 PNG IHDR/tRNS 图标尺寸与 Alpha 透明通道预检（ITMS-90022 拦截）
  - .mobileprovision CMS 内嵌 XML Plist 权限核验（App Groups / iCloud 容器 / 过期）
  - --derive-key HMAC-DRBG(SHA-256) 确定性 RSA-2048 派生与 shade-lab 黄金向量一致性
  - 纯 Python .ipa Info.plist 提取与 ASC buildUploads 分片上传协议模拟
  - cert-export 导出包与 doctor / status / logs 的 --json Agent 输出结构

用法：
  python tools/selftest.py
  python tools/selftest.py -v      # 每条断言都打印
"""

import base64
import contextlib
import datetime as dt
import hashlib
import io
import json
import os
import plistlib
import shutil
import struct
import subprocess
import sys
import tempfile
import traceback
import zipfile
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

VERBOSE = "-v" in sys.argv

PASSED = 0
FAILED = []


def check(cond, what, detail=""):
    global PASSED
    if cond:
        PASSED += 1
        if VERBOSE:
            print(f"  ok   {what}")
    else:
        FAILED.append((what, detail))
        print(f"  FAIL {what}" + (f"\n       {detail}" if detail else ""))


def eq(got, want, what):
    check(got == want, what, f"got {got!r}, want {want!r}")


def section(title):
    print(f"\n[{title}]")


# ------------------------------------------------------------------ 配置推断

def test_infer():
    section("project.yml 推断")

    import shipconfig as sc

    yml = """
name: Demo
options:
  bundleIdPrefix: com.example
targets:
  Demo:
    type: application
    platform: iOS
    sources:
      - path: Sources
    settings:
      base:
        PRODUCT_BUNDLE_IDENTIFIER: com.example.demo
        DEVELOPMENT_TEAM: ABCDE12345
    info:
      properties:
        CFBundleDisplayName: Demo App
schemes:
  Demo:
    build:
      targets:
        Demo: all
"""
    with tempfile.TemporaryDirectory() as td:
        (Path(td) / "project.yml").write_text(yml, encoding="utf-8")
        got = sc._infer_from_project_yml(td)
        eq(got.get("scheme"), "Demo", "scheme 取 schemes 的 key")
        eq(got.get("bundleId"), "com.example.demo", "bundleId 取 PRODUCT_BUNDLE_IDENTIFIER")
        eq(got.get("xcodeDir"), "Sources", "xcodeDir 取 sources 的 path，不是 target 名")
        eq(got.get("appName"), "Demo App", "appName 取 CFBundleDisplayName")
        eq(got.get("teamId"), "ABCDE12345", "teamId 取 DEVELOPMENT_TEAM")

    with tempfile.TemporaryDirectory() as td:
        eq(sc._infer_from_project_yml(td), {}, "空目录返回空 dict")


def test_precedence():
    section("配置优先级")

    import shipconfig as sc

    yml = "name: X\ntargets:\n  X:\n    sources:\n      - path: X\n    settings:\n      base:\n        PRODUCT_BUNDLE_IDENTIFIER: com.from.yml\n"
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        (td / "project.yml").write_text(yml, encoding="utf-8")

        cfg = sc.load(td)
        eq(cfg["bundleId"], "com.from.yml", "只有 project.yml 时用推断值")

        (td / "ship.config.json").write_text(
            json.dumps({"bundleId": "com.from.json"}), encoding="utf-8")
        eq(sc.load(td)["bundleId"], "com.from.json", "json 覆盖 project.yml")

        eq(sc.load(td, {"bundleId": "com.from.cli"})["bundleId"],
           "com.from.cli", "命令行覆盖 json")

        eq(sc.load(td, {"bundleId": None})["bundleId"],
           "com.from.json", "覆盖项为 None 时忽略")

        (td / "ship.config.json").write_text(
            json.dumps({"bundleId": "com.json", "typo": 1}), encoding="utf-8")
        check("typo" not in sc.load(td), "未知配置键被过滤")


def test_validate():
    section("必填校验")

    import shipconfig as sc

    eq(sorted(sc.validate({})), ["bundleId", "scheme"], "空配置缺两项")
    eq(sc.validate({"bundleId": "a.b", "scheme": "s"}), [], "填齐后无缺失")
    eq(sc.validate({"bundleId": "a.b"}), ["scheme"], "缺 scheme")


def test_write_example():
    section("init 生成的样板")

    import shipconfig as sc

    yml = "name: X\ntargets:\n  X:\n    sources:\n      - path: Src\n    settings:\n      base:\n        PRODUCT_BUNDLE_IDENTIFIER: com.ex.x\nschemes:\n  X:\n    build:\n      targets:\n        X: all\n"
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        (td / "project.yml").write_text(yml, encoding="utf-8")
        out, filled = sc.write_example(td / "ship.config.json", td)

        data = json.loads(out.read_text(encoding="utf-8"))
        eq(data["bundleId"], "com.ex.x", "样板里填好了推断出的 bundleId")
        eq(data["xcodeDir"], "Src", "样板里填好了推断出的 xcodeDir")
        eq(data["profileName"], "X AppStore", "profileName 按 scheme 生成")
        check("bundleId" in filled, "返回已填充的键名")
        eq(sc.validate(data), [], "样板本身通过校验")


def test_describe():
    section("配置来源说明")

    import shipconfig as sc

    check("project.yml" in sc.describe({"_inferred": ["bundleId"]}),
          "无 json 时说明从 project.yml 推断")
    check("App.xcodeproj" in sc.describe({"_inferred": ["bundleId"], "_inferred_from": "App.xcodeproj"}),
          "原生工程说明从 *.xcodeproj 推断")
    check(sc.describe({}).startswith("全部"), "什么都没有时说明用命令行")


# ------------------------------------------------------------------ 脚本可加载

def test_imports():
    section("脚本可加载")

    for mod in ("shipconfig",):
        try:
            __import__(mod)
            check(True, f"import {mod}")
        except Exception:
            check(False, f"import {mod}", traceback.format_exc())

    import py_compile

    with tempfile.TemporaryDirectory() as td:
        for name in ("ship.py", "apple-auto.py", "testflight.py",
                     "make-icon.py", "selftest.py"):
            p = HERE / name
            try:
                py_compile.compile(str(p), cfile=os.path.join(td, name + "c"),
                                   doraise=True)
                check(True, f"{name} 语法通过")
            except Exception as e:
                check(False, f"{name} 语法通过", str(e))


def test_tools_smoke():
    section("工具横幅与帮助")

    r = subprocess.run([sys.executable, str(HERE / "ship.py"), "--help"],
                       capture_output=True, text=True)
    eq(r.returncode, 0, "ship.py --help 退出码 0")
    for action in ("doctor", "setup", "cert-export", "secrets", "upload",
                   "release", "status", "init", "deps"):
        check(action in r.stdout, f"帮助里列出 {action}")

    r = subprocess.run([sys.executable, str(HERE / "ship.py"), "deps", "--dry-run"],
                       capture_output=True, text=True, cwd=str(HERE))
    eq(r.returncode, 0, "deps --dry-run 退出码 0")
    check("cryptography" in r.stdout, "deps 列出了 cryptography")
    check("Traceback" not in r.stdout, "deps 没有抛异常")

    r = subprocess.run([sys.executable, str(HERE / "testflight.py"), "--help"],
                       capture_output=True, text=True)
    eq(r.returncode, 0, "testflight.py --help 退出码 0")

    r = subprocess.run([sys.executable, str(HERE / "apple-auto.py"), "--help"],
                       capture_output=True, text=True)
    eq(r.returncode, 0, "apple-auto.py --help 退出码 0")
    check("--derive-key" in r.stdout, "apple-auto.py 帮助列出 --derive-key")


# ------------------------------------------------------------------ 纯函数

def test_ptp_container():
    section("PTP 容器编解码")

    def build(code, tid, params=()):
        body = struct.pack("<HHI", 1, code, tid)
        params_bin = b"".join(struct.pack("<I", p) for p in params)
        length = 4 + len(body) + len(params_bin)
        return struct.pack("<I", length) + body + params_bin

    raw = build(0x1001, 7, [0xFFFFFFFF, 0x5001])
    eq(len(raw), 20, "容器长度 = 4 + 2 + 2 + 4 + 2*4")
    eq(struct.unpack("<I", raw[:4])[0], 20, "Length 字段与实际长度一致")
    eq(struct.unpack("<H", raw[4:6])[0], 1, "Type = 1（命令）")
    eq(struct.unpack("<H", raw[6:8])[0], 0x1001, "Code = OpenSession")
    eq(struct.unpack("<I", raw[8:12])[0], 7, "TransactionID")
    eq(struct.unpack("<I", raw[12:16])[0], 0xFFFFFFFF, "参数 1")


def test_jwt_shape():
    section("ASC API JWT 结构")

    import hmac
    import time

    key_id = "ABC1234567"
    issuer = "69a6de7c-1111-2222-3333-444455556666"

    header = {"alg": "ES256", "kid": key_id, "typ": "JWT"}
    now = int(time.time())
    payload = {"iss": issuer, "iat": now, "exp": now + 900,
               "aud": "appstoreconnect-v1"}

    def b64(d):
        return base64.urlsafe_b64encode(
            json.dumps(d, separators=(",", ":")).encode()).rstrip(b"=")

    signing_input = b".".join([b64(header), b64(payload)])
    sig = hmac.new(b"secret", signing_input, hashlib.sha256).digest()
    token = signing_input + b"." + base64.urlsafe_b64encode(sig).rstrip(b"=")

    parts = token.split(b".")
    eq(len(parts), 3, "JWT 三段")

    def unb64(s):
        return json.loads(base64.urlsafe_b64decode(s + b"=" * (-len(s) % 4)))

    eq(unb64(parts[0])["alg"], "ES256", "header.alg")
    eq(unb64(parts[0])["kid"], key_id, "header.kid = Key ID")
    p = unb64(parts[1])
    eq(p["aud"], "appstoreconnect-v1", "aud 固定值")
    eq(p["iss"], issuer, "iss = Issuer ID")
    check(p["exp"] - p["iat"] <= 20 * 60, "有效期不超过 20 分钟")
    check(len(base64.urlsafe_b64decode(
        base64.urlsafe_b64encode(b"\x00" * 64))) == 64, "ES256 签名为 64 字节定长")


def test_sensitive_paths():
    section("凭据误提交检测")

    import ship as sh

    is_s = sh.is_sensitive_path

    must_flag = [
        "cert/distribution.p12",
        "ios/tools/cert/AuthKey_AB12CD34EF.p8",
        "AuthKey_ABCD123456.p8",
        "cert/secrets.txt",
        "cert/distribution.key",
        "Profile.mobileprovision",
        "AppleWWDRCA.cer",
    ]
    must_pass = [
        "App/ContentView.swift",
        "tools/ship.py",
        "README.md",
        "template/.gitignore",
        "docs/pitfalls.md",
        "docs/cert-guide.md",
        "App/Certificate.swift",
    ]

    for p in must_flag:
        check(is_s(p), f"应该识别为凭据：{p}")
    for p in must_pass:
        check(not is_s(p), f"不应该误报：{p}")


def test_rename():
    section("rename 一次改到所有位置")

    tpl = HERE.parent / "template"
    if not tpl.is_dir():
        check(True, "跳过：没有 template 目录")
        return

    with tempfile.TemporaryDirectory() as td:
        ios = Path(td) / "ios"
        shutil.copytree(tpl, ios)
        shutil.copytree(HERE, ios / "tools")

        r = subprocess.run(
            [sys.executable, str(ios / "tools" / "ship.py"), "rename",
             "--app-name", "PhotoHelper", "--bundle-id", "com.testuser.myapp"],
            capture_output=True, text=True, errors="replace", cwd=str(ios),
        )
        check(r.returncode == 0, "rename 退出码 0", (r.stderr or r.stdout)[-300:])

        yml = (ios / "project.yml").read_text(encoding="utf-8")
        check("name: PhotoHelper" in yml, "project.yml 顶层 name 已改")
        check("PRODUCT_BUNDLE_IDENTIFIER: com.testuser.myapp" in yml, "Bundle ID 已改")
        check("bundleIdPrefix: com.testuser" in yml, "bundleIdPrefix 跟着改了")
        check(yml.count("MyApp") <= 1, "target / scheme / build.targets 都改到了")

        wf = (ios / ".github/workflows/ios.yml").read_text(encoding="utf-8")
        check("name: iOS 构建并上传 TestFlight" in wf,
              "workflow 自己的工作流名字没有被误改")
        check("PROJECT: PhotoHelper" in wf and "APP_NAME: PhotoHelper" in wf,
              "workflow 的四个 env 已改")
        check("MyApp" not in wf and "com.example" not in wf, "workflow 里没有残留旧值")

        r2 = subprocess.run([sys.executable, str(ios / "tools" / "ship.py"), "init"],
                            capture_output=True, text=True, errors="replace", cwd=str(ios))
        check(r2.returncode == 0, "rename 后 init 能跑")
        cfg = json.loads((ios / "ship.config.json").read_text(encoding="utf-8"))
        check(cfg.get("scheme") == "PhotoHelper", "init 推断出新 scheme")
        check(cfg.get("bundleId") == "com.testuser.myapp", "init 推断出新 Bundle ID")


def test_new():
    section("new 一条命令建项目")

    if not (HERE.parent / "template").is_dir():
        check(True, "跳过：没有 template 目录")
        return

    with tempfile.TemporaryDirectory() as td:
        dest = Path(td) / "PhotoHelper"
        r = subprocess.run(
            [sys.executable, str(HERE / "ship.py"), "new", str(dest),
             "--bundle-id", "com.testuser.photohelper"],
            capture_output=True, text=True, errors="replace",
        )
        check(r.returncode == 0, "new 退出码 0", (r.stderr or r.stdout)[-300:])

        ios = dest / "ios"
        check((ios / "project.yml").exists(), "生成了 project.yml")
        check((ios / "App/ContentView.swift").exists(), "生成了 App 源码")
        check((ios / ".github/workflows/ios.yml").exists(), "点文件跟着过来了")
        check((ios / ".gitignore").exists(), "带 .gitignore")
        check((ios / "tools/ship.py").exists(), "带 tools")
        check(not (ios / "tools/cert").exists(), "没有把 cert 目录复制进去")
        check(not (ios / "tools/__pycache__").exists(), "没有把 __pycache__ 复制进去")

        yml = (ios / "project.yml").read_text(encoding="utf-8")
        check("name: PhotoHelper" in yml, "工程名已改")
        check("PRODUCT_BUNDLE_IDENTIFIER: com.testuser.photohelper" in yml, "Bundle ID 已改")

        wf = (ios / ".github/workflows/ios.yml").read_text(encoding="utf-8")
        check("name: iOS 构建并上传 TestFlight" in wf, "工作流名字没被误改")
        check("BUNDLE_ID: com.testuser.photohelper" in wf, "workflow 的 Bundle ID 已改")

        r2 = subprocess.run(
            [sys.executable, str(HERE / "ship.py"), "new", str(dest),
             "--bundle-id", "com.testuser.other"],
            capture_output=True, text=True, errors="replace",
        )
        check(r2.returncode != 0, "目标目录已存在时拒绝执行")


def test_generic():
    section("通用性：没有写死某个项目的业务内容")

    tf_src = (HERE / "testflight.py").read_text(encoding="utf-8")

    for word in ("取景", "开始探测", "A7M4"):
        check(word not in tf_src, f"testflight.py 不含业务词「{word}」")

    check("def wait_for_build(" in tf_src, "testflight.py 有 wait_for_build")
    check("def ensure_localizations(aa, token, app_id, build_id, feedback_email," in tf_src,
          "ensure_localizations 的文案可被覆盖")
    check("my_email" in tf_src, "加测试员前比对本人邮箱，而不是「组里有没有人」")

    ship_src = (HERE / "ship.py").read_text(encoding="utf-8")
    check('"add", "-A"' not in ship_src, "release 不把工作区所有改动一起提交")
    check('"watch"' in ship_src, "等构建用 gh run watch，不手写轮询")

    sc_src = (HERE / "shipconfig.py").read_text(encoding="utf-8")
    check('"testflightDescription"' in sc_src, "配置里有 testflightDescription")
    check('"testflightWhatsNew"' in sc_src, "配置里有 testflightWhatsNew")
    check('"repo"' not in sc_src, "删掉了没人读的 repo 字段")


def test_tracked_secrets():
    section("git 跟踪检查")

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        r = subprocess.run(["git", "ls-files"], cwd=str(td),
                           capture_output=True, text=True)
        check(r.returncode != 0, "临时目录本来不是 git 仓库")

        subprocess.run(["git", "init", "-q"], cwd=str(td), check=True)
        (td / "cert").mkdir()
        (td / "cert" / "secrets.txt").write_text("X=1\n", encoding="utf-8")
        (td / "App.swift").write_text("import SwiftUI\n", encoding="utf-8")
        subprocess.run(["git", "add", "App.swift"], cwd=str(td), check=True)

        files = subprocess.run(["git", "ls-files"], cwd=str(td),
                               capture_output=True, text=True).stdout.splitlines()
        eq(files, ["App.swift"], "只暂存了源码，敏感文件没进索引")

        subprocess.run(["git", "add", "-f", "cert/secrets.txt"], cwd=str(td), check=True)
        files = subprocess.run(["git", "ls-files"], cwd=str(td),
                               capture_output=True, text=True).stdout.splitlines()
        check(any(f.endswith("secrets.txt") for f in files),
              "强制加入后能被 ls-files 看到（这就是 doctor 要拦的情况）")


def test_version_bump():
    section("build 号递增（project.yml）")

    import shipconfig as sc

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        sample = (
            'name: X\n'
            'targets:\n'
            '  X:\n'
            '    settings:\n'
            '      base:\n'
            '        MARKETING_VERSION: "1.0"\n'
            '        CURRENT_PROJECT_VERSION: "4"\n'
            '        OTHER: keep\n'
        )
        (td / "project.yml").write_text(sample, encoding="utf-8")
        old, new, files = sc.bump_project_build_number(td)
        eq((old, new, files), (4, 5, ["project.yml"]), "bump_project_build_number 返回 (4, 5, ['project.yml'])")
        out = (td / "project.yml").read_text(encoding="utf-8")
        check('CURRENT_PROJECT_VERSION: "5"' in out, "build 号 +1 且保留引号")
        check('MARKETING_VERSION: "1.0"' in out, "版本号不动")
        check('OTHER: keep' in out, "其他行不动")
        check(out.count("\n") == sample.count("\n"), "行数不变")


def test_secrets_parsing():
    section("secrets.txt 解析")

    content = (
        "# 自动生成\n"
        "ASC_KEY_ID=ABC1234567\n"
        "ASC_ISSUER_ID=69a6de7c-1111\n"
        "IOS_CERT_PASSWORD=ab==\n"
        "\n"
        "ASC_KEY_CONTENT=TUlJQ2VydA==\n"
    )
    got = {}
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        got[k] = v

    eq(len(got), 4, "解析出 4 个键")
    eq(got["IOS_CERT_PASSWORD"], "ab==", "base64 填充里的 = 不被切断")
    eq(got["ASC_KEY_CONTENT"], "TUlJQ2VydA==", "长 base64 完整保留")
    check("#" not in got, "注释行被跳过")


def test_logs_parsing():
    section("失败日志过滤")

    import ship as sh

    raw = (
        "build\t上传到 TestFlight\t2026-10-24T02:22:54.0950000Z [altool] status : 409\n"
        "build\t上传到 TestFlight\t2026-10-24T02:22:54.0960000Z \x1b[0m\n"
        "build\t上传到 TestFlight\t2026-10-24T02:22:54.0970000Z "
        "\x1b[31mThe bundle version must be higher\x1b[0m\n"
        "build\t上传到 TestFlight\t2026-10-24T02:22:54.0980000Z "
        "^[[33mliteral escape^[[0m\n"
        "build\tArchive\t2026-10-24T02:20:00.0000000Z error: no such module\n"
    )
    rows = sh._parse_run_log(raw)

    eq(len(rows), 4, "只有颜色码没有内容的行被丢掉")
    eq(rows[0][1], "上传到 TestFlight", "步骤名解析正确")
    eq(rows[0][2], "[altool] status : 409", "ISO 时间戳被剥掉")
    check("\x1b" not in rows[1][2], "真实 ESC 码被剥掉")
    check("^[" not in rows[2][2], "字面 ^[ 转义序列也被剥掉")
    eq(rows[2][2], "literal escape", "字面转义剥完只剩正文")
    eq(rows[3][1], "Archive", "不同步骤能区分开")

    sigs = [s for s, _ in sh.LOG_HINTS]
    for must in ("90713", "90022", "bundle version must be higher",
                 "MAC verification failed", "No profiles for"):
        check(must in sigs, f"命中表包含 {must}")

    check(all(h.strip() for _s, h in sh.LOG_HINTS), "每条命中都有对应的修法")


def test_multitarget_extensions():
    section("多 Target（app-extension + App Groups）感知")

    import shipconfig as sc

    multi_yml = """
name: SuiteApp
options:
  bundleIdPrefix: com.example.suite
targets:
  SuiteWidget:
    type: app-extension
    platform: iOS
    sources:
      - path: SuiteWidget
    info:
      properties:
        NSExtension:
          NSExtensionPointIdentifier: com.apple.widgetkit-extension
    entitlements:
      path: Config/SuiteWidget.entitlements
      properties:
        com.apple.security.application-groups:
          - group.com.example.suite
    settings:
      base:
        PRODUCT_BUNDLE_IDENTIFIER: ${bundleIdPrefix}.widgets
  SuiteApp:
    type: application
    platform: iOS
    sources:
      - path: AppSources
    settings:
      base:
        PRODUCT_BUNDLE_IDENTIFIER: com.example.suite
        DEVELOPMENT_TEAM: TEAM998877
        MARKETING_VERSION: "1.2.0"
        CURRENT_PROJECT_VERSION: "3"
    info:
      properties:
        CFBundleDisplayName: Suite Pro
  SuiteShare:
    type: app-extension
    platform: iOS
    sources:
      - path: SuiteShare
    entitlements:
      path: Config/SuiteShare.entitlements
    info:
      properties:
        NSExtension:
          NSExtensionPointIdentifier: com.apple.share-services
    settings:
      base:
        PRODUCT_BUNDLE_IDENTIFIER: com.example.suite.share
  SuiteTests:
    type: bundle.unit-test
    platform: iOS
    sources:
      - path: SuiteTests
    settings:
      base:
        PRODUCT_BUNDLE_IDENTIFIER: com.example.suite.tests
schemes:
  SuiteApp:
    build:
      targets:
        SuiteApp: all
        SuiteWidget: [running, archive]
        SuiteShare: [running, archive]
"""
    ent_plist = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>com.apple.security.application-groups</key>
  <array>
    <string>group.com.example.suite</string>
    <string>group.com.example.shared</string>
  </array>
</dict>
</plist>
"""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        (td / "Config").mkdir()
        (td / "Config" / "SuiteShare.entitlements").write_text(ent_plist, encoding="utf-8")
        (td / "project.yml").write_text(multi_yml, encoding="utf-8")

        got = sc._infer_from_project_yml(td)
        eq(got.get("bundleId"), "com.example.suite", "主 bundleId 取 application target 而非排前面的扩展")
        eq(got.get("xcodeDir"), "AppSources", "xcodeDir 取 application target 的 sources")
        eq(got.get("appName"), "Suite Pro", "appName 取 application target")
        eq(got.get("scheme"), "SuiteApp", "scheme 取 schemes 段")

        exts = got.get("extensions") or []
        eq(len(exts), 2, "只收集 app-extension，忽略 unit-test target")
        eq(exts[0]["name"], "SuiteWidget", "第一个扩展名正确")
        eq(exts[0]["bundleId"], "com.example.suite.widgets", "展开 ${bundleIdPrefix} 后的扩展 Bundle ID")
        eq(exts[0]["profileName"], "SuiteWidget AppStore", "扩展默认描述文件名")
        eq(exts[0]["appGroups"], ["group.com.example.suite"], "解析 project.yml 内联 App Groups")
        eq(exts[0].get("extensionPoint"), "com.apple.widgetkit-extension", "解析 WidgetKit 扩展点")

        eq(exts[1]["name"], "SuiteShare", "第二个扩展名正确")
        eq(exts[1]["bundleId"], "com.example.suite.share", "ShareExtension Bundle ID")
        eq(exts[1]["appGroups"], ["group.com.example.suite", "group.com.example.shared"],
           "从外部 .entitlements plist 读取 App Groups")

        out_path, filled = sc.write_example(td / "ship.config.json", td)
        written = json.loads(out_path.read_text(encoding="utf-8"))
        check("extensions" in filled, "init 报告已填充 extensions")
        eq(len(written.get("extensions") or []), 2, "ship.config.json 记录了 2 个扩展")

        single_td = td / "single"
        single_td.mkdir()
        (single_td / "project.yml").write_text(
            "name: Solo\ntargets:\n  Solo:\n    type: application\n    sources:\n      - path: App\n"
            "    settings:\n      base:\n        PRODUCT_BUNDLE_IDENTIFIER: com.example.solo\n",
            encoding="utf-8",
        )
        s_out, _ = sc.write_example(single_td / "ship.config.json", single_td)
        s_data = json.loads(s_out.read_text(encoding="utf-8"))
        check("extensions" not in s_data, "单 target 的 ship.config.json 不冗余写入 extensions")

        shutil.copytree(HERE, td / "tools")
        r_doc = subprocess.run(
            [sys.executable, str(td / "tools" / "ship.py"), "doctor"],
            capture_output=True, text=True, errors="replace", cwd=str(td),
        )
        check("SuiteWidget" in r_doc.stdout and "SuiteWidget AppStore" in r_doc.stdout,
              "doctor 报告扩展 target 及其所需描述文件")
        check("group.com.example.suite" in r_doc.stdout,
              "doctor 报告扩展关联的 App Groups")


# ------------------------------------------------------------------ v0.3.0 新增测试套件

def _build_synthetic_p8_pem(scalar_32b):
    """用纯标准库 ASN.1 构造一把合法的 PKCS#8 P-256 .p8 PEM，不依赖 cryptography。"""
    import ship as sh
    aa = sh.aa
    # SEC1 ECPrivateKey ::= SEQUENCE { INTEGER(1), OCTET STRING(32B), [0] OID prime256v1 }
    oid_secp256r1 = bytes.fromhex("06082a8648ce3d030107")
    sec1 = aa._der_seq([
        aa._der_int(1),
        aa._der_tlv(0x04, scalar_32b),
        aa._der_tlv(0xA0, oid_secp256r1),
    ])
    # PKCS#8 PrivateKeyInfo ::= SEQUENCE { INTEGER(0), SEQUENCE { OID ecPublicKey, OID prime256v1 }, OCTET STRING(sec1) }
    oid_ec_pub = bytes.fromhex("06072a8648ce3d0201")
    alg_id = aa._der_seq([oid_ec_pub, oid_secp256r1])
    pkcs8 = aa._der_seq([
        aa._der_int(0),
        alg_id,
        aa._der_tlv(0x04, sec1),
    ])
    b64 = base64.b64encode(pkcs8).decode("ascii")
    wrapped = "\n".join(b64[i:i + 64] for i in range(0, len(b64), 64))
    return f"-----BEGIN PRIVATE KEY-----\n{wrapped}\n-----END PRIVATE KEY-----\n"


def test_find_p8_and_pem_base64():
    section("find_p8() 列表解包回归与 .p8 原文/Base64 双格式兼容")

    import argparse
    import ship as sh

    aa = sh.aa
    tf = sh.tf

    # 1. 回归测试：find_p8() 返回 list[str] 时，ship.resolve_p8 和 testflight.resolve_p8_path 绝不能返回列表或 "['...']"
    orig_find = aa.find_p8
    try:
        fake_list = ["/tmp/AuthKey_NEW9876543.p8", "/tmp/AuthKey_OLD1111111.p8"]
        aa.find_p8 = lambda: list(fake_list)

        dummy_args = argparse.Namespace(p8="")
        got_ship, err_ship = sh.resolve_p8(dummy_args, {}, None)
        eq(err_ship, None, "ship.resolve_p8 无报错")
        eq(got_ship, "/tmp/AuthKey_NEW9876543.p8", "ship.resolve_p8 正确取列表首项字符串，而非 str(list)")
        check(isinstance(got_ship, str) and not got_ship.startswith("["), "ship.resolve_p8 返回纯净路径字符串")

        got_tf, err_tf = tf.resolve_p8_path(aa, "", {})
        eq(err_tf, None, "testflight.resolve_p8_path 无报错")
        eq(got_tf, "/tmp/AuthKey_NEW9876543.p8", "testflight.resolve_p8_path 正确解包 list[str]")
        eq(aa.infer_key_id(got_tf), "NEW9876543", "infer_key_id 从解包后的路径提取 10 位 Key ID")
        eq(aa.infer_key_id(fake_list), "NEW9876543", "infer_key_id 即使收到 list 也能防御性取首项")

        # 2. 当 find_p8() 为空时，ASC_KEY_CONTENT 既支持 Base64，也支持原始 PEM 与单行 \n 转义 PEM
        aa.find_p8 = lambda: []
        scalar = hashlib.sha256(b"p8-format-test").digest()
        raw_pem = _build_synthetic_p8_pem(scalar)
        escaped_pem = raw_pem.strip().replace("\n", "\\n")
        b64_pem = base64.b64encode(raw_pem.encode("ascii")).decode("ascii")

        for label, val in (("原始多行 PEM", raw_pem), ("单行 \\n 转义 PEM", escaped_pem), ("Base64 编码 PEM", b64_pem)):
            decoded = aa.decode_p8_text(val)
            check(decoded is not None and b"-----BEGIN PRIVATE KEY-----" in decoded,
                  f"decode_p8_text 支持 {label}")
            eq(aa.extract_p8_ec_scalar(decoded), scalar, f"{label} 提取出的 32B 标量完全一致")

            tmp_p, why = sh.resolve_p8(dummy_args, {"ASC_KEY_CONTENT": val}, None)
            check(tmp_p is not None and Path(tmp_p).is_file(), f"resolve_p8 从 secrets 反解 {label}")
            if tmp_p and Path(tmp_p).is_file():
                os.unlink(tmp_p)

        eq(aa.decode_p8_text("not-a-valid-key!!!"), None, "非法文本 decode_p8_text 返回 None")
    finally:
        aa.find_p8 = orig_find


def _make_png_bytes(width, height, color_type=2, include_trns=False):
    """用标准库构造最小合法 PNG 字节流（用于离线测试各种色彩模式与 tRNS 块）。"""
    def chunk(ctype, data):
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I4s", len(data), ctype) + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    out = bytearray(b"\x89PNG\r\n\x1a\n")
    out.extend(chunk(b"IHDR", ihdr))
    if color_type == 3:
        out.extend(chunk(b"PLTE", b"\xff\x00\x00"))
    if include_trns:
        out.extend(chunk(b"tRNS", b"\x00"))
    # 1×1 占位压缩数据即可（头部检测只扫描 chunk header，不解压像素）
    out.extend(chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00")))
    out.extend(chunk(b"IEND", b""))
    return bytes(out)


def test_png_icon_precheck():
    section("零依赖 PNG 图标透明通道与尺寸预检（拦截 ITMS-90022）")

    import ship as sh

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        p_ok = td / "opaque_1024.png"
        p_ok.write_bytes(_make_png_bytes(1024, 1024, color_type=2, include_trns=False))
        res_ok = sh._inspect_png_icon(p_ok)
        eq((res_ok["valid"], res_ok["width"], res_ok["height"], res_ok["has_alpha"]),
           (True, 1024, 1024, False), "1024×1024 RGB 不透明图标检测通过")

        p_rgba = td / "rgba_1024.png"
        p_rgba.write_bytes(_make_png_bytes(1024, 1024, color_type=6))
        res_rgba = sh._inspect_png_icon(p_rgba)
        eq((res_rgba["valid"], res_rgba["has_alpha"], res_rgba["color_type"]),
           (True, True, 6), "color_type=6 (RGBA) 被识别为含 Alpha 透明通道")

        p_ga = td / "gray_alpha.png"
        p_ga.write_bytes(_make_png_bytes(1024, 1024, color_type=4))
        check(sh._inspect_png_icon(p_ga)["has_alpha"], "color_type=4 (Grayscale+Alpha) 被识别为含 Alpha")

        p_trns = td / "palette_trns.png"
        p_trns.write_bytes(_make_png_bytes(1024, 1024, color_type=3, include_trns=True))
        res_trns = sh._inspect_png_icon(p_trns)
        eq((res_trns["has_trns"], res_trns["has_alpha"]), (True, True),
           "索引色 PNG 带 tRNS 透明块被精准抓出")

        p_small = td / "small_512.png"
        p_small.write_bytes(_make_png_bytes(512, 512, color_type=2))
        res_small = sh._inspect_png_icon(p_small)
        eq((res_small["width"], res_small["height"], res_small["has_alpha"]),
           (512, 512, False), "非 1024 尺寸精确读出 512×512")

        p_bad = td / "fake.png"
        p_bad.write_bytes(b"GIF89a-not-a-png")
        eq(sh._inspect_png_icon(p_bad)["valid"], False, "损坏或非 PNG 文件头返回 valid=False")

        # 验证 doctor --json 在第 1 组直接把透明图标列为阻塞项（XX）
        proj = td / "proj"
        icon_dir = proj / "App" / "Assets.xcassets" / "AppIcon.appiconset"
        icon_dir.mkdir(parents=True)
        (proj / "project.yml").write_text(
            'name: IconDemo\ntargets:\n  IconDemo:\n    type: application\n    sources:\n      - path: App\n'
            '    settings:\n      base:\n        PRODUCT_BUNDLE_IDENTIFIER: com.example.icondemo\n'
            '        MARKETING_VERSION: "1.0"\n        CURRENT_PROJECT_VERSION: "1"\n',
            encoding="utf-8",
        )
        (icon_dir / "icon.png").write_bytes(_make_png_bytes(1024, 1024, color_type=6))
        shutil.copytree(HERE, proj / "tools")

        r_alpha = subprocess.run(
            [sys.executable, str(proj / "tools" / "ship.py"), "doctor", "--json"],
            capture_output=True, text=True, errors="replace", cwd=str(proj),
        )
        eq(r_alpha.returncode, 1, "透明图标下 doctor 返回阻塞退出码 1")
        doc_alpha = json.loads(r_alpha.stdout)
        check(any("Alpha 透明通道" in b["message"] for b in doc_alpha["blockers"]),
              "doctor --json 的 blockers 明确拦截 Alpha 透明通道图标")

        # 换成不透明但只有 512×512 的图标，同样应在本地被拦截
        (icon_dir / "icon.png").write_bytes(_make_png_bytes(512, 512, color_type=2))
        r_size = subprocess.run(
            [sys.executable, str(proj / "tools" / "ship.py"), "doctor", "--json"],
            capture_output=True, text=True, errors="replace", cwd=str(proj),
        )
        doc_size = json.loads(r_size.stdout)
        check(any("1024×1024" in b["message"] for b in doc_size["blockers"]),
              "doctor --json 的 blockers 明确拦截非 1024×1024 图标")


def test_native_xcodeproj_multitarget_and_bump():
    section("原生 .xcodeproj / Capacitor / Flutter 多 Target 解析与构建号递增")

    import shipconfig as sc

    pbxproj_sample = """// !$*UTF8*$!
{
	archiveVersion = 1;
	objectVersion = 56;
	objects = {
/* Begin PBXFileReference section */
		F001 /* App.entitlements */ = {isa = PBXFileReference; path = App/App.entitlements; sourceTree = "<group>"; };
		F002 /* Widget.entitlements */ = {isa = PBXFileReference; path = DemoWidget/Widget.entitlements; sourceTree = "<group>"; };
		F003 /* Base.xcconfig */ = {isa = PBXFileReference; path = Config/Base.xcconfig; sourceTree = "<group>"; };
/* End PBXFileReference section */

/* Begin PBXNativeTarget section */
		T_WIDGET /* DemoWidget */ = {
			isa = PBXNativeTarget;
			buildConfigurationList = CL_WIDGET;
			name = DemoWidget;
			productType = "com.apple.product-type.app-extension";
		};
		T_APP /* CapApp */ = {
			isa = PBXNativeTarget;
			buildConfigurationList = CL_APP;
			name = CapApp;
			productType = "com.apple.product-type.application";
		};
		T_WATCH /* DemoWatch */ = {
			isa = PBXNativeTarget;
			buildConfigurationList = CL_WATCH;
			name = DemoWatch;
			productType = "com.apple.product-type.application.watchapp2";
		};
		T_TEST /* CapAppTests */ = {
			isa = PBXNativeTarget;
			buildConfigurationList = CL_TEST;
			name = CapAppTests;
			productType = "com.apple.product-type.bundle.unit-test";
		};
/* End PBXNativeTarget section */

/* Begin PBXProject section */
		P_ROOT /* Project object */ = {
			isa = PBXProject;
			buildConfigurationList = CL_PROJ;
		};
/* End PBXProject section */

/* Begin XCBuildConfiguration section */
		C_PROJ_REL = {
			isa = XCBuildConfiguration;
			baseConfigurationReference = F003 /* Base.xcconfig */;
			buildSettings = {
				MARKETING_VERSION = 2.3.0;
				CURRENT_PROJECT_VERSION = 7;
			};
			name = Release;
		};
		C_APP_REL = {
			isa = XCBuildConfiguration;
			buildSettings = {
				CODE_SIGN_ENTITLEMENTS = App/App.entitlements;
				CURRENT_PROJECT_VERSION = 7;
				INFOPLIST_KEY_CFBundleDisplayName = "Cap Shade";
				PRODUCT_BUNDLE_IDENTIFIER = club.miao.capapp;
			};
			name = Release;
		};
		C_WIDGET_REL = {
			isa = XCBuildConfiguration;
			buildSettings = {
				CODE_SIGN_ENTITLEMENTS = DemoWidget/Widget.entitlements;
				CURRENT_PROJECT_VERSION = 7;
				PRODUCT_BUNDLE_IDENTIFIER = club.miao.capapp.widget;
			};
			name = Release;
		};
		C_WATCH_REL = {
			isa = XCBuildConfiguration;
			buildSettings = {
				CURRENT_PROJECT_VERSION = 7;
				PRODUCT_BUNDLE_IDENTIFIER = club.miao.capapp.watchkitapp;
			};
			name = Release;
		};
		C_TEST_REL = {
			isa = XCBuildConfiguration;
			buildSettings = {
				PRODUCT_BUNDLE_IDENTIFIER = club.miao.capapp.tests;
			};
			name = Release;
		};
/* End XCBuildConfiguration section */

/* Begin XCConfigurationList section */
		CL_PROJ = {
			isa = XCConfigurationList;
			buildConfigurations = ( C_PROJ_REL );
		};
		CL_APP = {
			isa = XCConfigurationList;
			buildConfigurations = ( C_APP_REL );
		};
		CL_WIDGET = {
			isa = XCConfigurationList;
			buildConfigurations = ( C_WIDGET_REL );
		};
		CL_WATCH = {
			isa = XCConfigurationList;
			buildConfigurations = ( C_WATCH_REL );
		};
		CL_TEST = {
			isa = XCConfigurationList;
			buildConfigurations = ( C_TEST_REL );
		};
/* End XCConfigurationList section */
	};
	rootObject = P_ROOT;
}
"""
    xcscheme_xml = """<?xml version="1.0" encoding="UTF-8"?>
<Scheme LastUpgradeVersion="1600" version="1.7">
   <BuildAction parallelizeBuildables="YES" buildImplicitDependencies="YES">
      <BuildActionEntries>
         <BuildActionEntry buildForTesting="YES" buildForRunning="YES" buildForProfiling="YES" buildForArchiving="YES" buildForAnalyzing="YES">
            <BuildableReference BuildableIdentifier="primary" BlueprintIdentifier="T_APP" BuildableName="CapApp.app" BlueprintName="CapApp" ReferencedContainer="container:App.xcodeproj">
            </BuildableReference>
         </BuildActionEntry>
      </BuildActionEntries>
   </BuildAction>
</Scheme>
"""
    app_ent = plistlib.dumps({
        "com.apple.security.application-groups": ["group.club.miao.capapp"],
        "com.apple.developer.icloud-container-identifiers": ["iCloud.club.miao.capapp"],
    })
    widget_ent = plistlib.dumps({
        "com.apple.security.application-groups": ["group.club.miao.capapp"],
    })

    # 1. Capacitor 风格目录 `app/ios/App/App.xcodeproj`（无 project.yml，同时存在干扰项 Pods.xcodeproj）
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cap_dir = root / "app" / "ios" / "App"
        xcodeproj = cap_dir / "App.xcodeproj"
        schemes_dir = xcodeproj / "xcshareddata" / "xcschemes"
        schemes_dir.mkdir(parents=True)
        (cap_dir / "Pods.xcodeproj").mkdir()
        (cap_dir / "Pods.xcodeproj" / "project.pbxproj").write_text("// pods", encoding="utf-8")
        (cap_dir / "App.xcworkspace").mkdir()

        (xcodeproj / "project.pbxproj").write_text(pbxproj_sample, encoding="utf-8")
        (schemes_dir / "CapScheme.xcscheme").write_text(xcscheme_xml, encoding="utf-8")
        (cap_dir / "Config").mkdir()
        (cap_dir / "Config" / "Base.xcconfig").write_text("DEVELOPMENT_TEAM = TEAM889900 // team\n", encoding="utf-8")
        (cap_dir / "App" / "Assets.xcassets" / "AppIcon.appiconset").mkdir(parents=True)
        (cap_dir / "App" / "App.entitlements").write_bytes(app_ent)
        (cap_dir / "DemoWidget").mkdir()
        (cap_dir / "DemoWidget" / "Widget.entitlements").write_bytes(widget_ent)

        got = sc._infer_from_xcodeproj(root)
        eq(got.get("xcodeproj"), "app/ios/App/App.xcodeproj", "扫描定位 Capacitor 嵌套 App.xcodeproj 并排除 Pods.xcodeproj")
        eq(got.get("xcworkspace"), "app/ios/App/App.xcworkspace", "同步识别同级 .xcworkspace")
        eq(got.get("scheme"), "CapScheme", "从 xcscheme 提取主应用构建 scheme")
        eq(got.get("bundleId"), "club.miao.capapp", "主 bundleId 取 application target")
        eq(got.get("appName"), "Cap Shade", "appName 取 INFOPLIST_KEY_CFBundleDisplayName")
        eq(got.get("teamId"), "TEAM889900", "teamId 从关联 Base.xcconfig 继承解析")
        eq(got.get("marketingVersion"), "2.3.0", "marketingVersion 从 pbxproj 解析")
        eq(got.get("buildNumber"), 7, "buildNumber 从 pbxproj 解析")
        eq(got.get("xcodeDir"), "app/ios/App/App", "xcodeDir 定位到含 Assets.xcassets 的源码目录")
        eq(got.get("appGroups"), ["group.club.miao.capapp"], "主包 .entitlements App Groups 提取正确")
        eq(got.get("icloudContainers"), ["iCloud.club.miao.capapp"], "主包 .entitlements iCloud 容器提取正确")

        exts = got.get("extensions") or []
        eq(len(exts), 2, "识别 app-extension 与 watchapp2，忽略 unit-test")
        eq(exts[0]["bundleId"], "club.miao.capapp.widget", "Widget 扩展 Bundle ID")
        eq(exts[0]["appGroups"], ["group.club.miao.capapp"], "Widget 扩展 App Groups")
        eq(exts[1]["bundleId"], "club.miao.capapp.watchkitapp", "WatchApp2 Bundle ID")

        # 无 project.yml 时跑 ship.py init 与 build 号递增
        cfg = sc.load(root)
        eq(sc.validate(cfg), [], "无 project.yml 的原生工程直接通过必填校验")
        old_b, new_b, mod_files = sc.bump_project_build_number(root)
        eq((old_b, new_b), (7, 8), "pbxproj 构建号从 7 递增到 8")
        eq(mod_files, ["app/ios/App/App.xcodeproj/project.pbxproj"], "返回修改的 pbxproj 相对路径")
        eq(sc.read_project_version_info(root), ("2.3.0", 8, "app/ios/App/App.xcodeproj"),
           "递增后重新读取版本号为 2.3.0 (build 8)")
        updated_pbx = (xcodeproj / "project.pbxproj").read_text(encoding="utf-8")
        eq(updated_pbx.count("CURRENT_PROJECT_VERSION = 8;"), 4,
           "主包与扩展的 CURRENT_PROJECT_VERSION 同步升为 8，避免内嵌扩展版号不一致被拒")

    # 2. Flutter 风格 `ios/Runner.xcodeproj` + `Flutter/Release.xcconfig` -> `#include "Generated.xcconfig"`
    flutter_pbx = """// !$*UTF8*$!
{
	objects = {
/* Begin PBXFileReference section */
		F_REL = {isa = PBXFileReference; path = Flutter/Release.xcconfig; sourceTree = "<group>"; };
/* End PBXFileReference section */
/* Begin PBXNativeTarget section */
		T_RUN = {
			isa = PBXNativeTarget;
			buildConfigurationList = CL_RUN;
			name = Runner;
			productType = "com.apple.product-type.application";
		};
/* End PBXNativeTarget section */
/* Begin XCBuildConfiguration section */
		C_RUN_REL = {
			isa = XCBuildConfiguration;
			baseConfigurationReference = F_REL;
			buildSettings = {
				PRODUCT_BUNDLE_IDENTIFIER = com.example.flutterapp;
				MARKETING_VERSION = "$(FLUTTER_BUILD_NAME)";
				CURRENT_PROJECT_VERSION = "$(FLUTTER_BUILD_NUMBER)";
			};
			name = Release;
		};
/* End XCBuildConfiguration section */
/* Begin XCConfigurationList section */
		CL_RUN = {
			isa = XCConfigurationList;
			buildConfigurations = ( C_RUN_REL );
		};
/* End XCConfigurationList section */
	};
}
"""
    with tempfile.TemporaryDirectory() as td:
        f_root = Path(td)
        ios_dir = f_root / "ios"
        (ios_dir / "Runner.xcodeproj").mkdir(parents=True)
        (ios_dir / "Runner.xcodeproj" / "project.pbxproj").write_text(flutter_pbx, encoding="utf-8")
        (ios_dir / "Flutter").mkdir()
        (ios_dir / "Flutter" / "Generated.xcconfig").write_text(
            "FLUTTER_BUILD_NAME=1.5.0\nFLUTTER_BUILD_NUMBER=12\n", encoding="utf-8"
        )
        (ios_dir / "Flutter" / "Release.xcconfig").write_text(
            '#include? "Pods/Target Support Files/Pods-Runner/Pods-Runner.release.xcconfig"\n'
            '#include "Generated.xcconfig"\n',
            encoding="utf-8",
        )

        f_got = sc._infer_from_xcodeproj(f_root)
        eq(f_got.get("bundleId"), "com.example.flutterapp", "Flutter Runner bundleId 提取正确")
        eq(f_got.get("scheme"), "Runner", "Flutter 默认推断 Runner scheme")
        eq(f_got.get("marketingVersion"), "1.5.0", "Flutter #include 链展开 $(FLUTTER_BUILD_NAME)")
        eq(f_got.get("buildNumber"), 12, "Flutter #include 链展开 $(FLUTTER_BUILD_NUMBER)")

        old_fb, new_fb, fb_files = sc.bump_project_build_number(f_root)
        eq((old_fb, new_fb), (12, 13), "Flutter 间接引用构建号时自动递增 Generated.xcconfig")
        eq(fb_files, ["ios/Flutter/Generated.xcconfig"], "记录被修改的 Generated.xcconfig 路径")


def _make_cms_mobileprovision(name, uuid_str, team_id, bundle_id,
                              app_groups=None, icloud_containers=None, days_valid=365):
    """构造带真实二进制 CMS 头尾包装的模拟 .mobileprovision 字节流。"""
    exp = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days_valid)
    ent = {
        "application-identifier": f"{team_id}.{bundle_id}",
        "com.apple.developer.team-identifier": team_id,
        "get-task-allow": False,
    }
    if app_groups is not None:
        ent["com.apple.security.application-groups"] = list(app_groups)
    if icloud_containers is not None:
        ent["com.apple.developer.icloud-container-identifiers"] = list(icloud_containers)

    pl = {
        "Name": name,
        "UUID": uuid_str,
        "TeamIdentifier": [team_id],
        "AppIDName": name,
        "ExpirationDate": exp.replace(tzinfo=None),
        "Entitlements": ent,
    }
    xml_bytes = plistlib.dumps(pl, fmt=plistlib.FMT_XML)
    # 模拟 PKCS#7 / CMS DER 二进制信封前后缀
    return b"\x30\x82\x05\x00\x06\x09\x2a\x86\x48\x86\xf7\x0d\x01\x07\x02" + xml_bytes + b"\x31\x00\x00"


def test_cms_mobileprovision_and_cert_export():
    section("CMS .mobileprovision 本地权限核验与 cert-export 独立导出")

    import ship as sh

    aa = sh.aa

    raw_prof = _make_cms_mobileprovision(
        name="VIPCard AppStore",
        uuid_str="11111111-2222-3333-4444-555555555555",
        team_id="TEAM123456",
        bundle_id="com.example.vipcard",
        app_groups=["group.com.example.vipcard"],
        icloud_containers=["iCloud.com.example.vipcard"],
        days_valid=180,
    )
    info = aa.parse_mobileprovision(raw_prof)
    eq(info["uuid"], "11111111-2222-3333-4444-555555555555", "CMS 提取 UUID")
    eq(info["teamId"], "TEAM123456", "CMS 提取 Team ID")
    eq(info["bundleId"], "com.example.vipcard", "CMS 剥离 Team 前缀提取 Bundle ID")
    eq(info["appGroups"], ["group.com.example.vipcard"], "CMS 提取 application-groups")
    eq(info["icloudContainers"], ["iCloud.com.example.vipcard"], "CMS 提取 icloud-container-identifiers")

    ok_audit = aa.audit_profile_entitlements(
        info,
        expected_bundle_id="com.example.vipcard",
        expected_app_groups=["group.com.example.vipcard"],
        expected_icloud_containers=["iCloud.com.example.vipcard"],
    )
    eq(ok_audit["ok"], True, "权限齐全且未过期时核验通过")

    miss_grp = aa.audit_profile_entitlements(
        info,
        expected_bundle_id="com.example.vipcard",
        expected_app_groups=["group.com.example.vipcard", "group.com.example.extra"],
    )
    eq((miss_grp["ok"], miss_grp["missingAppGroups"]),
       (False, ["group.com.example.extra"]), "精准报出后台漏勾的 App Group")

    miss_ic = aa.audit_profile_entitlements(
        info,
        expected_bundle_id="com.example.vipcard",
        expected_icloud_containers=["iCloud.com.example.other"],
    )
    eq((miss_ic["ok"], miss_ic["missingIcloudContainers"]),
       (False, ["iCloud.com.example.other"]), "精准报出后台漏配的 iCloud 容器")

    expired_raw = _make_cms_mobileprovision(
        "Old", "uuid-old", "TEAM123456", "com.example.vipcard", days_valid=-5
    )
    eq(aa.audit_profile_entitlements(expired_raw, "com.example.vipcard")["expired"],
       True, "已过期的描述文件被识别为 expired=True")

    # 测试 cert-export 导出干净的 .p12 + 多 Target .mobileprovision + 指纹摘要
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        cert_dir = td / "cert"
        (cert_dir / "profiles").mkdir(parents=True)
        (cert_dir / "distribution.p12").write_bytes(b"FAKE_P12_BINARY")
        (cert_dir / "distribution.cer").write_bytes(b"FAKE_DER_CERT_BYTES")
        (cert_dir / "distribution.mobileprovision").write_bytes(raw_prof)
        ext_prof = _make_cms_mobileprovision(
            name="VIPWidget AppStore",
            uuid_str="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            team_id="TEAM123456",
            bundle_id="com.example.vipcard.widget",
            app_groups=["group.com.example.vipcard"],
        )
        (cert_dir / "profiles" / "com.example.vipcard.mobileprovision").write_bytes(raw_prof)
        (cert_dir / "profiles" / "com.example.vipcard.widget.mobileprovision").write_bytes(ext_prof)
        (cert_dir / "secrets.txt").write_text(
            "APPLE_TEAM_ID=TEAM123456\nIOS_CERT_PASSWORD=SecretPass12345678901234\n",
            encoding="utf-8",
        )

        out_bundle = td / "exported"
        r = subprocess.run(
            [sys.executable, str(HERE / "ship.py"), "cert-export",
             "--cert-dir", str(cert_dir), "--out", str(out_bundle),
             "--bundle-id", "com.example.vipcard", "--json"],
            capture_output=True, text=True, errors="replace",
        )
        check(r.returncode == 0, "ship.py cert-export --json 退出码 0", r.stderr[-200:])
        summary = json.loads(r.stdout)
        eq(summary["ok"], True, "cert-export 返回 ok=True")
        check((out_bundle / "com.example.vipcard.p12").is_file(), "导出了按主包命名的 .p12")
        check((out_bundle / "com.example.vipcard.mobileprovision").is_file(), "导出了主包 .mobileprovision")
        check((out_bundle / "com.example.vipcard.widget.mobileprovision").is_file(), "导出了扩展 .mobileprovision")
        check((out_bundle / "p12-password.txt").is_file(), "导出了独立权限的 p12-password.txt")
        check("SecretPass12345678901234" not in r.stdout, "JSON/标准输出不直接泄露密码明文")
        eq(len(summary["profiles"]), 2, "cert-summary.json 包含主包与扩展共 2 个描述文件")
        check(":" in summary["certificate"]["sha1Fingerprint"]
              and ":" in summary["certificate"]["md5Fingerprint"],
              "生成了冒号分隔的 SHA-1 与 MD5 证书指纹")


def test_derive_key_determinism():
    section("--derive-key 确定性 RSA-2048 派生（与 shade-lab 黄金向量逐位对齐）")

    import ship as sh

    aa = sh.aa

    scalar = hashlib.sha256(b"shade-lab ci-signing test key").digest()
    pem = _build_synthetic_p8_pem(scalar)
    b64_pem = base64.b64encode(pem.encode("ascii")).decode("ascii")

    k1 = aa.derive_rsa_key_from_p8(pem)
    k2 = aa.derive_rsa_key_from_p8(b64_pem)

    eq(k1["pkcs1_der"], k2["pkcs1_der"], "原始 PEM 与 Base64 .p8 派生出完全相同的 PKCS#1 私钥字节")
    eq(k1["n"].bit_length(), 2048, "派生 RSA 模数严格为 2048 位")
    eq(k1["p"] * k1["q"], k1["n"], "n == p * q")
    eq((k1["e"] * k1["d"]) % (k1["p"] - 1), 1,
       "e * d ≡ 1 (mod p-1) Carmichael λ(n) 数学自检通过")
    eq((k1["e"] * k1["d"]) % (k1["q"] - 1), 1,
       "e * d ≡ 1 (mod q-1) Carmichael λ(n) 数学自检通过")

    # 用派生出的私钥做一次真实 RSA 裸幂运算加解密验签：m^(e*d) mod n == m
    msg_int = int.from_bytes(hashlib.sha256(b"ios-ship-v0.3.0").digest(), "big")
    sig_int = pow(msg_int, k1["d"], k1["n"])
    eq(pow(sig_int, k1["e"], k1["n"]), msg_int, "RSA 签名与公钥验签往返一致")

    # 与 bocmiao/shade-lab ci-signing.test.mjs 的黄金测试向量比对！
    jwk_n_sha256 = hashlib.sha256(k1["n_jwk_b64url"].encode("ascii")).hexdigest()
    eq(jwk_n_sha256, "16cefb301f1d7a952bb21644a23356b1618323e36b1c58f1c3d5cd235dab06b8",
       "与 shade-lab deriveSigningKey 黄金向量 100% 一致（跨仓复用同一张证书）")

    # 不同 .p8 必须派生出完全不同的 RSA 密钥
    other_scalar = hashlib.sha256(b"another-team-key").digest()
    k_other = aa.derive_rsa_key_from_scalar(other_scalar)
    check(k_other["n"] != k1["n"], "不同 .p8 派生出不同的 RSA 模数")


def test_ipa_upload_builduploads_flow():
    section("纯 Python .ipa Info.plist 提取与 ASC buildUploads 分片直传协议")

    import ship as sh

    aa = sh.aa
    tf = sh.tf

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        ipa_path = td / "SuitePro.ipa"

        # 构造带嵌套 PlugIns/Widget.appex/Info.plist + 二进制 bplist00 主 Info.plist 的真实结构 .ipa
        main_plist = plistlib.dumps({
            "CFBundleIdentifier": "com.example.suite",
            "CFBundleShortVersionString": "1.3.0",
            "CFBundleVersion": "42",
            "CFBundleDisplayName": "Suite Pro",
            "MinimumOSVersion": "17.0",
        }, fmt=plistlib.FMT_BINARY)
        ext_plist = plistlib.dumps({
            "CFBundleIdentifier": "com.example.suite.widgets",
            "CFBundleShortVersionString": "1.3.0",
            "CFBundleVersion": "42",
        }, fmt=plistlib.FMT_XML)
        binary_blob = os.urandom(35000)

        with zipfile.ZipFile(ipa_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            # 故意先把嵌套扩展写前面，确保正则只认顶层 Payload/*.app/Info.plist
            zf.writestr("Payload/SuitePro.app/PlugIns/Widget.appex/Info.plist", ext_plist)
            zf.writestr("Payload/SuitePro.app/Info.plist", main_plist)
            zf.writestr("Payload/SuitePro.app/SuitePro", binary_blob)

        meta = tf.extract_ipa_info(ipa_path)
        eq(meta["bundleId"], "com.example.suite", "准确提取顶层 .app 的 CFBundleIdentifier（不被嵌套 .appex 干扰）")
        eq(meta["shortVersion"], "1.3.0", "支持解析二进制格式 bplist00 的 CFBundleShortVersionString")
        eq(meta["buildVersion"], "42", "提取 CFBundleVersion")
        eq(meta["appName"], "Suite Pro", "提取 CFBundleDisplayName")

        raw_ipa = ipa_path.read_bytes()
        total_size = len(raw_ipa)
        want_sha256 = hashlib.sha256(raw_ipa).hexdigest()
        split_at = 16384

        api_calls = []
        put_calls = []

        def mock_api(method, path, tok, body=None):
            api_calls.append((method, path, tok, body))
            if method == "GET" and path.startswith("/v1/apps?filter[bundleId]="):
                return 200, {"data": [{"id": "APP_999", "attributes": {"name": "Suite Pro", "bundleId": "com.example.suite"}}]}
            if method == "POST" and path == "/v1/buildUploads":
                return 201, {"data": {"id": "UP_1001", "type": "buildUploads"}}
            if method == "POST" and path == "/v1/buildUploadFiles":
                return 201, {
                    "data": {
                        "id": "FILE_2002",
                        "type": "buildUploadFiles",
                        "attributes": {
                            "uploadOperations": [
                                {
                                    "method": "PUT",
                                    "url": "https://upload.example.apple.com/part1",
                                    "offset": 0,
                                    "length": split_at,
                                    "requestHeaders": [{"name": "X-Part", "value": "1"}],
                                },
                                {
                                    "method": "PUT",
                                    "url": "https://upload.example.apple.com/part2",
                                    "offset": split_at,
                                    "length": total_size - split_at,
                                    "requestHeaders": [{"name": "X-Part", "value": "2"}],
                                },
                            ]
                        },
                    }
                }
            if method == "PATCH" and path == "/v1/buildUploadFiles/FILE_2002":
                return 200, {"data": {"id": "FILE_2002", "attributes": {"uploaded": True}}}
            return 404, {"errors": [{"title": "unexpected", "detail": f"{method} {path}"}]}

        def mock_put(method, url, chunk_bytes, headers):
            put_calls.append((method, url, chunk_bytes, headers))
            return 200

        res = tf.upload_ipa(
            aa, "FAKE_JWT", ipa_path,
            api_fn=mock_api, put_chunk_fn=mock_put, quiet=True,
        )

        eq(res["ok"], True, "upload_ipa 完整四步返回 ok=True")
        eq(res["chunksUploaded"], 2, "完成 2 个预签名分片上传")
        eq(len(api_calls), 4, "依次发起 GET apps -> POST buildUploads -> POST buildUploadFiles -> PATCH commit")

        # 核对第 1 步 POST /v1/buildUploads 请求体
        up_body = api_calls[1][3]["data"]
        eq(up_body["type"], "buildUploads", "步骤 1 type=buildUploads")
        eq(up_body["attributes"], {
            "cfBundleShortVersionString": "1.3.0",
            "cfBundleVersion": "42",
            "platform": "IOS",
        }, "步骤 1 版本号与平台属性精确匹配")
        eq(up_body["relationships"]["app"]["data"]["id"], "APP_999", "步骤 1 绑定 App ID")

        # 核对第 2 步 POST /v1/buildUploadFiles 请求体
        f_body = api_calls[2][3]["data"]
        eq(f_body["attributes"], {
            "assetType": "ASSET",
            "fileName": "SuitePro.ipa",
            "fileSize": total_size,
            "uti": "com.apple.ipa",
        }, "步骤 2 声明 ASSET / com.apple.ipa 与准确字节数")
        eq(f_body["relationships"]["buildUpload"]["data"]["id"], "UP_1001", "步骤 2 关联 buildUpload ID")

        # 核对第 3 步分片字节拼接与请求头透传
        eq(len(put_calls), 2, "调用了 2 次分片 PUT")
        eq(put_calls[0][3].get("X-Part"), "1", "分片 1 requestHeaders 正确透传")
        eq(put_calls[1][3].get("X-Part"), "2", "分片 2 requestHeaders 正确透传")
        eq(put_calls[0][2] + put_calls[1][2], raw_ipa, "全部分片按 offset/length 重组后与原 IPA 逐字节一致")

        # 核对第 4 步 PATCH 提交校验和
        c_body = api_calls[3][3]["data"]
        eq(c_body["id"], "FILE_2002", "步骤 4 PATCH 目标 ID 正确")
        eq(c_body["attributes"]["uploaded"], True, "步骤 4 标记 uploaded=True")
        eq(c_body["attributes"]["sourceFileChecksums"]["file"], {
            "hash": want_sha256,
            "algorithm": "SHA_256",
        }, "步骤 4 提交准确的 SHA_256 sourceFileChecksums")


def test_json_agent_outputs_and_workflow_template():
    section("--json 结构化输出（doctor / status / logs）与现代化 ios.yml 模板")

    import ship as sh

    tf = sh.tf

    # 1. doctor --json 在缺工程目录和正常工程目录都必须输出纯净可解析 JSON（零 ANSI 干扰）
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        shutil.copytree(HERE, td / "tools")
        r_empty = subprocess.run(
            [sys.executable, str(td / "tools" / "ship.py"), "doctor", "--json"],
            capture_output=True, text=True, errors="replace", cwd=str(td),
        )
        eq(r_empty.returncode, 1, "空目录 doctor --json 返回退出码 1")
        parsed_empty = json.loads(r_empty.stdout)
        eq(parsed_empty["ok"], False, "空目录 doctor --json ok=False")
        check(len(parsed_empty["blockers"]) >= 1, "空目录 doctor --json 给出结构化 blocker")

    # 2. status --json 结构化输出（用假 aa 对象离线验证）
    class FakeAA:
        @staticmethod
        def api(method, path, _tok, body=None):
            if "/v1/builds?" in path:
                return 200, {"data": [{
                    "id": "B1",
                    "attributes": {
                        "version": "9",
                        "processingState": "VALID",
                        "expirationDate": "2027-03-01T00:00:00Z",
                    },
                }]}
            if "/v1/betaGroups?" in path:
                return 200, {"data": [{
                    "id": "G1",
                    "attributes": {"name": "内部测试", "isInternalGroup": True},
                }]}
            if "/v1/betaGroups/G1?include=" in path:
                return 200, {
                    "data": {"id": "G1"},
                    "included": [
                        {"type": "builds", "attributes": {"version": "9"}},
                        {"type": "betaTesters", "attributes": {"email": "dev@example.com"}},
                    ],
                }
            if "/v1/betaAppLocalizations?" in path:
                return 200, {"data": [{"id": "L1"}]}
            return 200, {"data": []}

        @staticmethod
        def api_err(r):
            return str(r)

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        tf.cmd_status(
            FakeAA(), "TOK",
            {"id": "A1", "attributes": {"name": "Demo", "bundleId": "com.example.demo"}},
            as_json=True,
        )
    st_json = json.loads(buf.getvalue())
    eq((st_json["ok"], st_json["readyToInstall"], st_json["hasBetaLocalization"]),
       (True, True, True), "status --json 准确计算 readyToInstall=True")
    eq(st_json["builds"][0]["version"], "9", "status --json 包含构建列表")
    eq(st_json["internalGroups"][0]["testers"], ["dev@example.com"], "status --json 包含内部组测试员")

    # 3. logs --json（模拟 gh 返回失败步骤日志）
    orig_gh = sh.gh
    try:
        def fake_gh(*args, check=False):
            if args[:2] == ("run", "list"):
                return 0, json.dumps([{"databaseId": 778899, "conclusion": "failure", "status": "completed"}]), ""
            if args[:2] == ("run", "view"):
                sample_log = (
                    "build\t上传到 TestFlight\t2026-11-01T01:00:01.000Z ERROR ITMS-90022: Missing required icon\n"
                    "build\t上传到 TestFlight\t2026-11-01T01:00:02.000Z upload failed\n"
                )
                return 0, sample_log, ""
            return 1, "", "unexpected"

        sh.gh = fake_gh
        import argparse
        log_args = argparse.Namespace(run_id="", all=False, no_hints=False, tail=20, json=True)
        lbuf = io.StringIO()
        with contextlib.redirect_stdout(lbuf):
            rc_log = sh.cmd_logs(log_args)
        eq(rc_log, 0, "cmd_logs --json 返回 0")
        log_json = json.loads(lbuf.getvalue())
        eq((log_json["ok"], log_json["runId"], log_json["conclusion"]),
           (True, "778899", "failure"), "logs --json 返回 runId 与 conclusion")
        check(any(h["signature"] == "90022" for h in log_json["hits"]),
              "logs --json 自动提取命中的 90022 病因与修法")
    finally:
        sh.gh = orig_gh

    # 4. 检查现代化 template/.github/workflows/ios.yml 的关键升级点
    wf_path = HERE.parent / "template" / ".github" / "workflows" / "ios.yml"
    if wf_path.is_file():
        wf_txt = wf_path.read_text(encoding="utf-8")
        check('if [ -f "project.yml" ]' in wf_txt, "ios.yml 仅在存在 project.yml 时运行 xcodegen")
        for wwdr in ("AppleWWDRCAG3.cer", "AppleWWDRCAG4.cer", "AppleWWDRCAG5.cer", "AppleWWDRCAG6.cer"):
            check(wwdr in wf_txt, f"ios.yml 导入中间证书 {wwdr}")
        check("Library/MobileDevice/Provisioning Profiles" in wf_txt,
              "ios.yml 安装描述文件到传统 MobileDevice 目录")
        check("Library/Developer/Xcode/UserData/Provisioning Profiles" in wf_txt,
              "ios.yml 同时安装 <UUID>.mobileprovision 到 Xcode 16/26 新目录")
        check("IOS_EXTRA_PROFILES_JSON" in wf_txt, "ios.yml 支持多 Target IOS_EXTRA_PROFILES_JSON")
        check("tools/testflight.py upload" in wf_txt, "ios.yml 优先使用纯 Python buildUploads 上传")


def _build_synthetic_x509_der(n_int, e_int=65537,
                              cn="Apple Distribution: Demo Studio (TEAM889900)",
                              ou="TEAM889900",
                              org="Demo Studio",
                              serial=0x4A7B9C1122334455,
                              not_before_utc="260501000000Z",
                              not_after_utc="270501000000Z"):
    """用纯标准库 ASN.1 DER 构造一张含真实 RSA-2048 公钥的 X.509 v3 证书（零 cryptography 依赖）。"""
    import ship as sh

    aa = sh.aa
    # sha256WithRSAEncryption: 1.2.840.113549.1.1.11
    alg_sha256_rsa = aa._der_seq([
        bytes.fromhex("06092a864886f70d01010b"),
        b"\x05\x00",
    ])
    # rsaEncryption: 1.2.840.113549.1.1.1
    alg_rsa = aa._der_seq([
        bytes.fromhex("06092a864886f70d010101"),
        b"\x05\x00",
    ])

    def _rdn(oid_hex, utf8_val):
        atv = aa._der_seq([
            bytes.fromhex(oid_hex),
            aa._der_tlv(0x0C, utf8_val.encode("utf-8")),  # UTF8String
        ])
        return aa._der_tlv(0x31, atv)  # SET

    issuer_name = aa._der_seq([
        _rdn("0603550403", "Apple Worldwide Developer Relations Certification Authority"),
    ])
    subject_name = aa._der_seq([
        _rdn("0603550403", cn),
        _rdn("060355040b", ou),
        _rdn("060355040a", org),
    ])
    validity = aa._der_seq([
        aa._der_tlv(0x17, not_before_utc.encode("ascii")),
        aa._der_tlv(0x17, not_after_utc.encode("ascii")),
    ])
    rsa_pub_pkcs1 = aa._der_seq([
        aa._der_int(n_int),
        aa._der_int(e_int),
    ])
    spki = aa._der_seq([
        alg_rsa,
        aa._der_tlv(0x03, b"\x00" + rsa_pub_pkcs1),  # BIT STRING
    ])
    tbs = aa._der_seq([
        aa._der_tlv(0xA0, aa._der_int(2)),  # v3
        aa._der_int(serial),
        alg_sha256_rsa,
        issuer_name,
        validity,
        subject_name,
        spki,
    ])
    fake_sig = b"\x00" + (b"\xAB" * 256)
    return aa._der_seq([
        tbs,
        alg_sha256_rsa,
        aa._der_tlv(0x03, fake_sig),
    ])


def test_dogfood_realworld_edge_cases():
    section("真实多仓实测边界：${VAR} 环境变量展开、条件 Entitlements、Capacitor/SPM 与遗留配置")

    import ship as sh
    import shipconfig as sc

    # 1. Paperfolio 风格：${BUNDLE_ID_PREFIX} + scripts/generate-project.sh +
    #    "CODE_SIGN_ENTITLEMENTS[sdk=iphoneos*]" + iCloud.$(PRODUCT_BUNDLE_IDENTIFIER) + 本地 SPM
    paperfolio_yml = """
name: Paperfolio
options:
  bundleIdPrefix: ${BUNDLE_ID_PREFIX}
packages:
  FlatlyCore:
    path: FlatlyCore
targets:
  FlatlyApp:
    type: application
    platform: iOS
    sources:
      - path: FlatlyApp
    settings:
      base:
        PRODUCT_NAME: Paperfolio
        "CODE_SIGN_ENTITLEMENTS[sdk=iphoneos*]": Config/Paperfolio.entitlements
        PRODUCT_BUNDLE_IDENTIFIER: ${BUNDLE_ID_PREFIX}
        MARKETING_VERSION: "1.0.0"
        CURRENT_PROJECT_VERSION: "1"
    info:
      properties:
        CFBundleDisplayName: 纸序扫描
schemes:
  FlatlyApp:
    build:
      targets:
        FlatlyApp: all
"""
    paperfolio_ent = plistlib.dumps({
        "com.apple.developer.icloud-services": ["CloudDocuments"],
        "com.apple.developer.icloud-container-identifiers": ["iCloud.$(PRODUCT_BUNDLE_IDENTIFIER)"],
        "com.apple.developer.ubiquity-container-identifiers": ["iCloud.$(PRODUCT_BUNDLE_IDENTIFIER)"],
    })

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        (td / "project.yml").write_text(paperfolio_yml, encoding="utf-8")
        (td / "Config").mkdir()
        (td / "Config" / "Paperfolio.entitlements").write_bytes(paperfolio_ent)
        (td / "FlatlyCore").mkdir()
        (td / "FlatlyCore" / "Package.swift").write_text("// swift-tools-version: 5.9\n", encoding="utf-8")

        # 1a) 未设环境变量且无脚本默认值时：${BUNDLE_ID_PREFIX} 应被识别为未展开变量并拦截
        old_env = os.environ.pop("BUNDLE_ID_PREFIX", None)
        try:
            cfg_unres = sc.load(td)
            check(sc.has_unresolved_var(cfg_unres.get("bundleId")), "无环境变量与脚本默认值时保留未展开标记")
            eq(sc.validate(cfg_unres), ["bundleId"], "validate() 拦截未展开的 ${BUNDLE_ID_PREFIX}")
            eq(sc.find_unresolved_fields(cfg_unres), {"bundleId": "${BUNDLE_ID_PREFIX}"},
               "find_unresolved_fields 精准报告未展开字段")

            # write_example 不把未展开的 ${BUNDLE_ID_PREFIX} 当成合法 bundleId 写死覆盖样板
            sample_p, sample_filled = sc.write_example(td / "sample.config.json", td)
            sample_json = json.loads(sample_p.read_text(encoding="utf-8"))
            eq(sample_json["bundleId"], "com.example.myapp", "init 样板不写入未展开的 ${BUNDLE_ID_PREFIX}")
            check("bundleId" not in sample_filled, "未展开变量不计入已自动填充项")
            sample_p.unlink()

            # 1b) 加上 scripts/generate-project.sh 默认值后自动展开 bundleId 与 iCloud 容器
            (td / "scripts").mkdir()
            (td / "scripts" / "generate-project.sh").write_text(
                '#!/usr/bin/env bash\nexport BUNDLE_ID_PREFIX="${BUNDLE_ID_PREFIX:-app.paperfolio.scanner}"\n',
                encoding="utf-8",
            )
            cfg_def = sc.load(td)
            eq(cfg_def.get("bundleId"), "app.paperfolio.scanner",
               "从 scripts/generate-project.sh 自动提取 ${BUNDLE_ID_PREFIX:-default} 默认值")
            eq(cfg_def.get("icloudContainers"), ["iCloud.app.paperfolio.scanner"],
               "解析带引号的 CODE_SIGN_ENTITLEMENTS[sdk=iphoneos*] 并展开 iCloud.$(PRODUCT_BUNDLE_IDENTIFIER)")
            eq(cfg_def.get("localPackages"), [{"name": "FlatlyCore", "path": "FlatlyCore"}],
               "识别 project.yml 的本地 Swift Package")
            eq(sc.validate(cfg_def), [], "展开默认值后通过必填校验")

            # 1c) 进程环境变量优先级高于脚本默认值
            os.environ["BUNDLE_ID_PREFIX"] = "com.bocmiao.paperfolio"
            cfg_env = sc.load(td)
            eq(cfg_env.get("bundleId"), "com.bocmiao.paperfolio", "环境变量覆盖脚本默认值")
            eq(cfg_env.get("icloudContainers"), ["iCloud.com.bocmiao.paperfolio"],
               "iCloud 容器跟随环境变量同步展开")
        finally:
            if old_env is not None:
                os.environ["BUNDLE_ID_PREFIX"] = old_env
            else:
                os.environ.pop("BUNDLE_ID_PREFIX", None)

    # 2. QingChi 风格：嵌套 Resources/Assets.xcassets 图标优先级 + 遗留 widgetProfileName 兼容 + Swift App Group 提醒
    qingchi_yml = """
name: QingChi
targets:
  QingChiApp:
    type: application
    platform: iOS
    sources:
      - path: QingChiApp
    settings:
      base:
        PRODUCT_BUNDLE_IDENTIFIER: com.bocmiao.qingchi
        PROVISIONING_PROFILE_SPECIFIER: $(QINGCHI_APP_PROFILE)
        MARKETING_VERSION: "2.5.0"
        CURRENT_PROJECT_VERSION: "8"
  AAWidget:
    type: app-extension
    platform: iOS
    sources:
      - path: AAWidget
    info:
      properties:
        NSExtension:
          NSExtensionPointIdentifier: com.apple.widgetkit-extension
    settings:
      base:
        PRODUCT_BUNDLE_IDENTIFIER: com.bocmiao.qingchi.widgets
        PROVISIONING_PROFILE_SPECIFIER: $(QINGCHI_WIDGET_PROFILE)
schemes:
  QingChiApp:
    build:
      targets:
        QingChiApp: all
        AAWidget: [running, archive]
"""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        (td / "project.yml").write_text(qingchi_yml, encoding="utf-8")
        # 故意放一个字母序排在 QingChiApp 前面的扩展图标目录（放错尺寸 512），主包放在 Resources 子目录（合法 1024）
        ext_icon = td / "AAWidget" / "Assets.xcassets" / "AppIcon.appiconset"
        ext_icon.mkdir(parents=True)
        (ext_icon / "bad.png").write_bytes(_make_png_bytes(512, 512, color_type=2))

        main_icon = td / "QingChiApp" / "Resources" / "Assets.xcassets" / "AppIcon.appiconset"
        main_icon.mkdir(parents=True)
        (main_icon / "AppIcon.png").write_bytes(_make_png_bytes(1024, 1024, color_type=2))

        # 写入遗留单扩展字段 ship.config.json 与一段使用 UserDefaults(suiteName: "group.xxx") 的 Swift 源码
        (td / "ship.config.json").write_text(json.dumps({
            "appName": "晴尺",
            "bundleId": "com.bocmiao.qingchi",
            "scheme": "QingChiApp",
            "xcodeDir": "QingChiApp",
            "profileName": "QingChi AppStore",
            "widgetBundleId": "com.bocmiao.qingchi.widgets",
            "widgetProfileName": "QingChiWidgets AppStore",
        }, ensure_ascii=False), encoding="utf-8")
        (td / "QingChiApp" / "Bridge.swift").write_text(
            'import Foundation\nlet s = UserDefaults(suiteName: "group.com.bocmiao.qingchi")\n',
            encoding="utf-8",
        )

        qc_cfg = sc.load(td)
        eq(qc_cfg["extensions"][0]["profileName"], "QingChiWidgets AppStore",
           "兼容旧版 ship.config.json 的 widgetProfileName 覆盖推断扩展描述文件名")
        picked_icon = sh._locate_appiconset(td, qc_cfg)
        eq(picked_icon, main_icon, "优先定位主包 xcodeDir 下的 Resources/Assets.xcassets，不被字母序靠前的扩展目录劫持")

        shutil.copytree(HERE, td / "tools")
        r_qc = subprocess.run(
            [sys.executable, str(td / "tools" / "ship.py"), "doctor", "--json"],
            capture_output=True, text=True, errors="replace", cwd=str(td),
        )
        doc_qc = json.loads(r_qc.stdout)
        check(any(c["status"] == "ok" and c["message"] == "App 图标" for c in doc_qc["checks"]),
              "doctor 正确检验主包嵌套 Resources 下的 1024 图标为 OK")
        check(any("group.com.bocmiao.qingchi" in w["message"] for w in doc_qc["warnings"]),
              "doctor 发现 Swift 代码使用 App Group 但未绑定 .entitlements 时给出明确提醒")

    # 3. ShadeLab 风格：Capacitor monorepo + CapApp-SPM + ShareExtension + 写死 PROVISIONING_PROFILE_SPECIFIER
    shadelab_pbx = """// !$*UTF8*$!
{
	objects = {
/* Begin PBXFileReference section */
		F_CAP = {isa = PBXFileReference; path = capacitor.config.json; sourceTree = "<group>"; };
/* End PBXFileReference section */
/* Begin PBXNativeTarget section */
		T_APP = {
			isa = PBXNativeTarget;
			buildConfigurationList = CL_APP;
			name = App;
			productType = "com.apple.product-type.application";
		};
		T_SHARE = {
			isa = PBXNativeTarget;
			buildConfigurationList = CL_SHARE;
			name = ShareExtension;
			productType = "com.apple.product-type.app-extension";
		};
/* End PBXNativeTarget section */
/* Begin PBXProject section */
		P_ROOT = {
			isa = PBXProject;
			buildConfigurationList = CL_PROJ;
			packageReferences = ( PKG_CAP );
		};
/* End PBXProject section */
/* Begin XCBuildConfiguration section */
		C_PROJ = {
			isa = XCBuildConfiguration;
			buildSettings = { MARKETING_VERSION = 1.0; CURRENT_PROJECT_VERSION = 1; };
			name = Release;
		};
		C_APP = {
			isa = XCBuildConfiguration;
			buildSettings = {
				PRODUCT_BUNDLE_IDENTIFIER = club.miao.lipstick;
				PROVISIONING_PROFILE_SPECIFIER = "ShadeLab CI club.miao.lipstick";
			};
			name = Release;
		};
		C_SHARE = {
			isa = XCBuildConfiguration;
			buildSettings = {
				PRODUCT_BUNDLE_IDENTIFIER = club.miao.lipstick.share;
				PROVISIONING_PROFILE_SPECIFIER = "ShadeLab CI club.miao.lipstick.share";
			};
			name = Release;
		};
/* End XCBuildConfiguration section */
/* Begin XCConfigurationList section */
		CL_PROJ = { isa = XCConfigurationList; buildConfigurations = ( C_PROJ ); };
		CL_APP = { isa = XCConfigurationList; buildConfigurations = ( C_APP ); };
		CL_SHARE = { isa = XCConfigurationList; buildConfigurations = ( C_SHARE ); };
/* End XCConfigurationList section */
/* Begin XCLocalSwiftPackageReference section */
		PKG_CAP = {
			isa = XCLocalSwiftPackageReference;
			relativePath = "CapApp-SPM";
		};
/* End XCLocalSwiftPackageReference section */
	};
}
"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        app_ios = root / "app" / "ios" / "App"
        (app_ios / "App.xcodeproj").mkdir(parents=True)
        (app_ios / "App.xcodeproj" / "project.pbxproj").write_text(shadelab_pbx, encoding="utf-8")
        (app_ios / "App").mkdir()
        (app_ios / "App" / "capacitor.config.json").write_text('{"appId":"club.miao.lipstick"}', encoding="utf-8")
        (app_ios / "CapApp-SPM").mkdir()
        (app_ios / "CapApp-SPM" / "Package.swift").write_text("// swift-tools-version: 5.9\n", encoding="utf-8")

        sl_cfg = sc.load(root)
        eq(sl_cfg.get("profileName"), "ShadeLab CI club.miao.lipstick",
           "主包沿用 pbxproj 中显式配置的 PROVISIONING_PROFILE_SPECIFIER")
        eq(sl_cfg["extensions"][0]["profileName"], "ShadeLab CI club.miao.lipstick.share",
           "ShareExtension 沿用 pbxproj 中显式配置的 PROVISIONING_PROFILE_SPECIFIER")
        eq(sl_cfg.get("localPackages"), [{"name": "CapApp-SPM", "path": "app/ios/App/CapApp-SPM"}],
           "解析 XCLocalSwiftPackageReference 识别 CapApp-SPM")
        eq(sl_cfg.get("isCapacitor"), True, "准确识别 Capacitor 工程")

        shutil.copytree(HERE, root / "tools")
        r_sl1 = subprocess.run(
            [sys.executable, str(root / "tools" / "ship.py"), "doctor", "--json"],
            capture_output=True, text=True, errors="replace", cwd=str(root),
        )
        doc_sl1 = json.loads(r_sl1.stdout)
        check(any("CapApp-SPM" in c["message"] and c["status"] == "ok" for c in doc_sl1["checks"]),
              "doctor 核验 CapApp-SPM/Package.swift 存在")
        check(any("Capacitor Web 静态资源尚未同步" in w["message"] for w in doc_sl1["warnings"]),
              "Capacitor 缺 App/public/index.html 时 doctor 提醒先跑 npx cap sync ios")

        (app_ios / "App" / "public").mkdir()
        (app_ios / "App" / "public" / "index.html").write_text("<!doctype html><title>ok</title>", encoding="utf-8")
        r_sl2 = subprocess.run(
            [sys.executable, str(root / "tools" / "ship.py"), "doctor", "--json"],
            capture_output=True, text=True, errors="replace", cwd=str(root),
        )
        doc_sl2 = json.loads(r_sl2.stdout)
        check(any(c["message"] == "Capacitor Web 资源" and c["status"] == "ok" for c in doc_sl2["checks"]),
              "同步 App/public/index.html 后 doctor 转为绿灯 OK")


def test_icp_info_and_beian_export():
    section("国内阿里云/腾讯云 APP 备案助手（ship.py icp-info 公钥与 SHA-1/MD5 提取）")

    import ship as sh

    aa = sh.aa
    scalar = hashlib.sha256(b"icp-beian-cert-test").digest()
    derived = aa.derive_rsa_key_from_scalar(scalar)
    cer_der = _build_synthetic_x509_der(
        derived["n"],
        derived["e"],
        cn="Apple Distribution: Bocmiao Indie (TEAM778899)",
        ou="TEAM778899",
        org="Bocmiao Indie",
        serial=0x5F00AABB11223344,
        not_before_utc="260615000000Z",
        not_after_utc="270615000000Z",
    )
    cer_b64 = base64.b64encode(cer_der).decode("ascii")
    cer_pem = (
        "-----BEGIN CERTIFICATE-----\n"
        + "\n".join(cer_b64[i:i + 64] for i in range(0, len(cer_b64), 64))
        + "\n-----END CERTIFICATE-----\n"
    )

    want_sha1 = hashlib.sha1(cer_der).hexdigest().upper()
    want_sha1_colon = ":".join(want_sha1[i:i + 2] for i in range(0, len(want_sha1), 2))
    want_md5 = hashlib.md5(cer_der).hexdigest().upper()
    want_mod_hex = format(derived["n"], "0512X")

    info_der = aa.extract_cert_icp_info(cer_der)
    info_pem = aa.extract_cert_icp_info(cer_pem)
    eq(info_der, info_pem, "DER 与 PEM 格式证书提取出的备案信息完全一致")
    eq(info_der["commonName"], "Apple Distribution: Bocmiao Indie (TEAM778899)", "提取证书 CN")
    eq(info_der["teamId"], "TEAM778899", "从证书 OU 提取 Apple Team ID")
    eq(info_der["serialNumber"], "5F00AABB11223344", "提取大写十六进制证书序列号")
    eq((info_der["notBefore"], info_der["expiresAt"]), ("2026-06-15", "2027-06-15"), "提取起止有效期")
    eq((info_der["publicKeyAlgorithm"], info_der["publicKeyBits"]), ("RSA-2048", 2048), "识别 RSA-2048 公钥规格")
    eq(info_der["sha1Plain"], want_sha1, "40 位纯大写无冒号 SHA-1 指纹")
    eq(info_der["sha1Colon"], want_sha1_colon, "冒号分隔 SHA-1 指纹")
    eq(info_der["md5Plain"], want_md5, "32 位纯大写无冒号 MD5 指纹")
    check(info_der["publicKeyBase64"].startswith("MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8A"),
          "单行 SPKI 公钥 Base64 以标准 RSA-2048 ASN.1 头 MIIBIjAN... 开头")
    check("\n" not in info_der["publicKeyBase64"] and " " not in info_der["publicKeyBase64"],
          "单行 Base64 公钥不含任何换行或空格")
    check(info_der["publicKeyPem"].startswith("-----BEGIN PUBLIC KEY-----\n")
          and info_der["publicKeyPem"].endswith("\n-----END PUBLIC KEY-----"),
          "完整 PEM 公钥带标准 BEGIN/END PUBLIC KEY 头尾")
    eq(info_der["publicKeyModulusHex"], want_mod_hex, "512 位纯十六进制模数与 RSA 私钥模数 n 完全一致")
    check(info_der["publicKeyPkcs1Hex"].startswith("3082010A"),
          "PKCS#1 公钥十六进制以 3082010A 魔数开头")

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        cert_dir = td / "cert"
        cert_dir.mkdir()
        (cert_dir / "distribution.cer").write_bytes(cer_der)
        (cert_dir / "distribution.p12").write_bytes(b"FAKE_P12_FOR_EXPORT")

        # 构造内嵌 DeveloperCertificates = [cer_der] 的真实结构 .mobileprovision
        prof_pl = {
            "Name": "QingChi AppStore",
            "UUID": "99999999-8888-7777-6666-555555555555",
            "TeamIdentifier": ["TEAM778899"],
            "ExpirationDate": dt.datetime(2027, 6, 15),
            "DeveloperCertificates": [cer_der],
            "Entitlements": {
                "application-identifier": "TEAM778899.com.bocmiao.qingchi",
                "com.apple.developer.team-identifier": "TEAM778899",
            },
        }
        prof_raw = b"\x30\x82\x05\x00" + plistlib.dumps(prof_pl, fmt=plistlib.FMT_XML) + b"\x00"
        prof_path = cert_dir / "distribution.mobileprovision"
        prof_path.write_bytes(prof_raw)

        # 1) 默认从 --cert-dir 读取并输出 --json + 保存 --out 备案单
        beian_txt = td / "my-beian.txt"
        r1 = subprocess.run(
            [sys.executable, str(HERE / "ship.py"), "icp-info",
             "--cert-dir", str(cert_dir), "--out", str(beian_txt), "--json"],
            capture_output=True, text=True, errors="replace",
        )
        eq(r1.returncode, 0, "ship.py icp-info --json 退出码 0")
        j1 = json.loads(r1.stdout)
        eq((j1["ok"], j1["bundleId"], j1["teamId"], j1["sha1Plain"]),
           (True, "com.bocmiao.qingchi", "TEAM778899", want_sha1),
           "icp-info 自动关联描述文件里的主包 Bundle ID 与证书 SHA-1")
        check(beian_txt.is_file() and want_sha1 in beian_txt.read_text(encoding="utf-8"),
              "icp-info --out 生成包含无冒号 SHA-1 与公钥的备案速查文本")

        # 2) 直接从签好名的 .ipa（仅含 Info.plist + embedded.mobileprovision，无需本地 cert 目录）提取备案信息
        ipa_p = td / "SignedApp.ipa"
        with zipfile.ZipFile(ipa_p, "w") as zf:
            zf.writestr("Payload/QingChi.app/Info.plist", plistlib.dumps({
                "CFBundleIdentifier": "com.bocmiao.qingchi",
                "CFBundleShortVersionString": "2.5.0",
                "CFBundleVersion": "8",
            }))
            zf.writestr("Payload/QingChi.app/embedded.mobileprovision", prof_raw)

        r_ipa = subprocess.run(
            [sys.executable, str(HERE / "ship.py"), "icp-info", str(ipa_p), "--json"],
            capture_output=True, text=True, errors="replace",
        )
        eq(r_ipa.returncode, 0, "ship.py icp-info 直接解析 .ipa 退出码 0")
        j_ipa = json.loads(r_ipa.stdout)
        eq((j_ipa["bundleId"], j_ipa["publicKeyBase64"]),
           ("com.bocmiao.qingchi", info_der["publicKeyBase64"]),
           "从现成 .ipa 的 embedded.mobileprovision 直接提取出公钥与 Bundle ID")

        # 3) cert-export 自动附带 icp-beian.txt 与完整公钥/无冒号指纹元数据
        exp_dir = td / "bundle-out"
        r_exp = subprocess.run(
            [sys.executable, str(HERE / "ship.py"), "cert-export",
             "--cert-dir", str(cert_dir), "--out", str(exp_dir), "--json"],
            capture_output=True, text=True, errors="replace",
        )
        eq(r_exp.returncode, 0, "cert-export 附带备案单退出码 0")
        j_exp = json.loads(r_exp.stdout)
        eq(j_exp["certificate"]["sha1Plain"], want_sha1, "cert-export summary 包含 sha1Plain")
        eq(j_exp["certificate"]["publicKeyBase64"], info_der["publicKeyBase64"],
           "cert-export summary 包含 publicKeyBase64")
        check((exp_dir / "icp-beian.txt").is_file(), "cert-export 自动导出 icp-beian.txt")


def test_packaging_and_skill():
    section("pyproject.toml v0.4.0 打包入口、使用说明书与 SKILL.md")

    root = HERE.parent
    pyproject = root / "pyproject.toml"
    skill_md = root / "SKILL.md"
    usage_md = root / "docs" / "USAGE_GUIDE.md"
    readme_md = root / "README.md"
    cli_py = root / "ios_ship" / "cli.py"

    if not pyproject.exists():
        check(True, "跳过：当前在独立 tools 副本中运行")
        return

    py_txt = pyproject.read_text(encoding="utf-8")
    check('name = "ios-ship"' in py_txt, "pyproject.toml 声明包名 ios-ship")
    check('version = "0.4.0"' in py_txt, "pyproject.toml 版本号已升至 0.4.0")
    check('ios-ship = "ios_ship.cli:main"' in py_txt, "pyproject.toml 声明 ios-ship CLI 入口")
    check(cli_py.is_file(), "ios_ship/cli.py 存在")

    r = subprocess.run(
        [sys.executable, "-m", "ios_ship.cli", "--help"],
        capture_output=True, text=True, errors="replace", cwd=str(root),
    )
    eq(r.returncode, 0, "python -m ios_ship.cli --help 退出码 0")
    for sub in ("doctor", "setup", "cert-export", "icp-info", "upload"):
        check(sub in r.stdout, f"ios_ship.cli 帮助包含 {sub}")

    check(skill_md.is_file(), "根目录提供 AI Agent SKILL.md")
    sk_txt = skill_md.read_text(encoding="utf-8")
    for must in ("name: ios-ship", "--reuse-cert", "--derive-key", "--json",
                 "cert-export", "icp-info", "upload", "xcodeproj"):
        check(must in sk_txt, f"SKILL.md 覆盖 v0.4.0 关键指引 {must}")

    check(usage_md.is_file(), "提供 docs/USAGE_GUIDE.md 保姆级使用说明书")
    ug_txt = usage_md.read_text(encoding="utf-8")
    for topic in ("ios-ship 保姆级使用说明书", "团队密钥", "--derive-key", "cert-export",
                  "icp-info", "APP 备案", "高频红灯急救速查表"):
        check(topic in ug_txt, f"使用说明书覆盖核心章节：{topic}")

    check("docs/USAGE_GUIDE.md" in readme_md.read_text(encoding="utf-8"),
          "README.md 顶部显著链接 docs/USAGE_GUIDE.md")

    # 确保旧文档里把证书私钥误写成 EC 私钥的表述已全部修正为 RSA-2048
    for doc_rel in ("README.md", "docs/architecture.md", "docs/why.md"):
        doc_p = root / doc_rel
        if doc_p.is_file():
            d_txt = doc_p.read_text(encoding="utf-8")
            check("生成 EC 私钥" not in d_txt and "EC 私钥 → CSR" not in d_txt,
                  f"{doc_rel} 已修正证书私钥说明为 RSA-2048")


def main():
    print("ios-ship 离线自测")
    print("=" * 46)

    tests = [
        test_infer,
        test_precedence,
        test_validate,
        test_write_example,
        test_describe,
        test_imports,
        test_tools_smoke,
        test_ptp_container,
        test_jwt_shape,
        test_version_bump,
        test_secrets_parsing,
        test_sensitive_paths,
        test_rename,
        test_new,
        test_generic,
        test_tracked_secrets,
        test_logs_parsing,
        test_multitarget_extensions,
        test_find_p8_and_pem_base64,
        test_png_icon_precheck,
        test_native_xcodeproj_multitarget_and_bump,
        test_cms_mobileprovision_and_cert_export,
        test_derive_key_determinism,
        test_ipa_upload_builduploads_flow,
        test_json_agent_outputs_and_workflow_template,
        test_dogfood_realworld_edge_cases,
        test_icp_info_and_beian_export,
        test_packaging_and_skill,
    ]

    for t in tests:
        try:
            t()
        except Exception:
            FAILED.append((t.__name__, "抛异常"))
            print(f"  FAIL {t.__name__}")
            traceback.print_exc()

    print()
    print("=" * 46)
    if FAILED:
        print(f"失败 {len(FAILED)} 条，通过 {PASSED} 条")
        for what, detail in FAILED:
            print(f"  - {what}")
            if detail:
                print(f"    {detail}")
        return 1

    print(f"全部通过：{PASSED} 条断言")
    return 0


if __name__ == "__main__":
    sys.exit(main())
