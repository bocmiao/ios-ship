#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""ship.py —— 没有 Mac 也能把 iOS App 发到 TestFlight 的统一入口。

---

## 这东西解决什么问题

把一个 iOS App 从「代码写好」送到「手机上能装」，中间有一长串 Apple 后台操作：
申请证书、生成 p12、建 Bundle ID、建描述文件、写 CI secrets、上传构建、
建测试组、分配 build、加测试员、补 TestFlight 文案……

其中大部分只能靠点后台，而且每一步都在不同的页面、用不同的术语。
做过一遍之后全忘光，下次换项目再来一遍。

这个脚本把整条链路固化下来，一条命令跑完。同时原生支持 XcodeGen `project.yml`
与现成 `.xcodeproj`（原生 Xcode / Capacitor / Flutter / React Native），支持多 Target
扩展自动签名与 CMS 描述文件权限本地核验，并内置跨平台纯 Python `.ipa` 直传。

## 十三个子命令

    ship.py new          从 template 建一个新项目（复制 + 改名一次做完）
    ship.py rename       一次改完工程名与 Bundle ID（11 处，手工改必漏）
    ship.py doctor       全面体检，只读，不改变任何东西（支持 --json）
    ship.py setup        首次配置：证书 + p12 + 主包/扩展描述文件 + 权限核验 + secrets.txt
    ship.py cert-export  导出干净的 .p12 + .mobileprovision 证书包（供 uni-app / Flutter / rcodesign 用）
    ship.py icp-info     提取国内阿里云/腾讯云 APP 备案所需的公钥与 SHA-1/MD5 指纹（支持 --json）
    ship.py secrets      把 secrets.txt 里的值写进 GitHub 仓库
    ship.py upload       纯 Python 跨平台直传 .ipa 到 TestFlight（无需 Mac / Fastlane，可选 --attach）
    ship.py release      发版：build 号 +1 → 推送 → 触发构建 → 等 VALID → 挂进测试组
    ship.py logs         把失败流水线的日志压到能读的长度（支持 --json）
    ship.py status       分发状态速查（支持 --json）
    ship.py init         生成 ship.config.json（可从 project.yml 或 *.xcodeproj 推断）
    ship.py deps         检查/安装依赖
"""

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

# Windows 控制台默认按 GBK(cp936) 解码管道输出，而 Python 3 往管道写 UTF-8，
# 结果中文全变乱码。这里强制 stdout/stderr 走 UTF-8，配合 ship.cmd 里的 `chcp 65001` 一起用。
if sys.platform == "win32":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

HERE = Path(__file__).resolve().parent
_ENV_IOS_DIR = os.environ.get("IOS_SHIP_PROJECT_DIR", "").strip()
IOS_DIR = Path(_ENV_IOS_DIR).resolve() if _ENV_IOS_DIR else HERE.parent  # ios/ 项目根目录


def _default_cert_dir():
    """默认证书目录：直接跑 tools/ship.py 时为 tools/cert；通过 ios-ship 包命令调用时落在目标项目下。"""
    if not _ENV_IOS_DIR:
        return HERE / "cert"
    if (IOS_DIR / "cert").is_dir() and not (IOS_DIR / "tools" / "cert").is_dir():
        return IOS_DIR / "cert"
    return IOS_DIR / "tools" / "cert"


# ------------------------------------------------------------------ 模块加载

def _load_module(alias, filename):
    """加载同目录下的脚本（文件名里有连字符 apple-auto.py，走 spec）。"""
    import importlib.util
    path = HERE / filename
    if not path.exists():
        sys.exit(f"缺少 {filename}，它必须和 ship.py 放在同一目录。")
    spec = importlib.util.spec_from_file_location(alias, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[alias] = mod
    spec.loader.exec_module(mod)
    return mod


aa = _load_module("apple_auto", "apple-auto.py")      # JWT / HTTP / p8 / CMS
tf = _load_module("testflight_tools", "testflight.py")  # 测试组 / 分发 / buildUploads
sc = _load_module("ship_config", "shipconfig.py")     # 项目配置（project.yml + .xcodeproj）


# ------------------------------------------------------------------ 终端输出

class C:
    """终端配色。Windows 的 Git Bash 和现代 cmd 都支持 ANSI。"""
    G = "\033[32m"
    Y = "\033[33m"
    R = "\033[31m"
    B = "\033[36m"
    D = "\033[90m"
    X = "\033[0m"

    @classmethod
    def off(cls):
        for k in ("G", "Y", "R", "B", "D", "X"):
            setattr(cls, k, "")


if os.name == "nt" and not os.environ.get("WT_SESSION"):
    if not os.environ.get("TERM"):
        C.off()


def h(title):
    print(f"\n{C.B}[{title}]{C.X}")


def ok(msg, detail=""):
    print(f"  {C.G}OK{C.X}   {msg}" + (f"  {C.D}{detail}{C.X}" if detail else ""))


def warn(msg, detail=""):
    print(f"  {C.Y}!!{C.X}   {msg}" + (f"  {C.D}{detail}{C.X}" if detail else ""))


def bad(msg, detail=""):
    print(f"  {C.R}XX{C.X}   {msg}" + (f"  {C.D}{detail}{C.X}" if detail else ""))


def note(msg):
    print(f"       {C.D}{msg}{C.X}")


# ------------------------------------------------------------------ 小工具

def gh(*args, check=False):
    """调 gh CLI。返回 (returncode, stdout, stderr)。"""
    try:
        r = subprocess.run(["gh"] + list(args), capture_output=True, text=True,
                           errors="replace", cwd=str(IOS_DIR))
        if check and r.returncode != 0:
            sys.exit(f"gh 命令失败：gh {' '.join(args)}\n{r.stderr}")
        return r.returncode, r.stdout, r.stderr
    except FileNotFoundError:
        return 127, "", "找不到 gh 命令（GitHub CLI 没装或不在 PATH 里）"


def git(*args):
    """调 git。返回 (returncode, stdout, stderr)。"""
    try:
        r = subprocess.run(["git"] + list(args), capture_output=True, text=True,
                           errors="replace", cwd=str(IOS_DIR))
        return r.returncode, r.stdout, r.stderr
    except FileNotFoundError:
        return 127, "", "找不到 git 命令"


# 哪些文件名一旦被 git 跟踪就必须立刻处理。
SENSITIVE_SUFFIX = (".p8", ".p12", ".key", ".mobileprovision", ".cer")
SENSITIVE_NAME = ("secrets.txt", "AuthKey.p8")


def is_sensitive_path(path):
    name = path.rsplit("/", 1)[-1]
    if name in SENSITIVE_NAME:
        return True
    if name.startswith("AuthKey_") and name.endswith(".p8"):
        return True
    return path.lower().endswith(SENSITIVE_SUFFIX)


def find_tracked_secrets():
    """返回被 git 跟踪的敏感文件列表；不是 git 仓库时返回 None。"""
    rc, out, _ = git("ls-files")
    if rc != 0:
        return None
    return [line for line in out.splitlines()
            if line.strip() and is_sensitive_path(line.strip())]


def _has_ios_project(ios_dir=None):
    """判断目录内是否存在可识别的 iOS 工程（project.yml、*.xcodeproj 或 ship.config.json）。"""
    d = Path(ios_dir) if ios_dir else IOS_DIR
    if (d / "project.yml").is_file() or (d / "ship.config.json").is_file():
        return True
    if sc.find_xcodeproj(d) is not None:
        return True
    return False


def read_project_version(ios_dir=None):
    """读取项目版本信息，返回 (marketing, build, source_label)。"""
    d = Path(ios_dir) if ios_dir else IOS_DIR
    return sc.read_project_version_info(d)


def read_pyproject_version():
    """向后兼容别名：返回 (marketing, build)。"""
    mv, bv, _src = read_project_version(IOS_DIR)
    return mv, bv


def bump_build_number(ios_dir=None):
    """把构建号（CURRENT_PROJECT_VERSION）加一，返回 (old, new)。同时支持 project.yml 与 *.xcodeproj。"""
    d = Path(ios_dir) if ios_dir else IOS_DIR
    try:
        old, new, _files = sc.bump_project_build_number(d)
        return old, new
    except RuntimeError as e:
        sys.exit(str(e))


# ------------------------------------------------------------------ 零依赖 PNG 图标字节头检测

def _inspect_png_icon(png_path):
    """用 Python 标准库直接解析 PNG 头部（IHDR 与 tRNS chunk），零 Pillow 依赖。

    提前在本地 1 毫秒抓出导致云端最后一秒 `ITMS-90022` 失败的隐患：
      - `color_type in (4, 6)`（Grayscale+Alpha 或 RGBA）或含 `tRNS` 透明块 → 带透明通道
      - 尺寸不是 `1024×1024`
    """
    p = Path(png_path)
    try:
        with open(p, "rb") as f:
            sig = f.read(8)
            if sig != b"\x89PNG\r\n\x1a\n":
                return {"valid": False, "error": "不是有效的 PNG 文件头"}
            ihdr_hdr = f.read(8)
            if len(ihdr_hdr) < 8:
                return {"valid": False, "error": "PNG IHDR 头截断"}
            ihdr_len, ihdr_type = struct.unpack(">I4s", ihdr_hdr)
            if ihdr_type != b"IHDR" or ihdr_len < 13:
                return {"valid": False, "error": "首块不是合法的 IHDR"}
            ihdr_data = f.read(ihdr_len)
            if len(ihdr_data) < 13:
                return {"valid": False, "error": "IHDR 数据截断"}
            width, height, bit_depth, color_type = struct.unpack(">IIBB", ihdr_data[:10])
            f.seek(4, os.SEEK_CUR)  # skip IHDR CRC

            has_trns = False
            # 逐块跳过数据区，只看 8 字节 chunk 头是否出现 tRNS（微秒级，不读像素进内存）
            for _ in range(4096):
                ch_hdr = f.read(8)
                if len(ch_hdr) < 8:
                    break
                c_len, c_type = struct.unpack(">I4s", ch_hdr)
                if c_type == b"tRNS":
                    has_trns = True
                    break
                if c_type in (b"IDAT", b"IEND"):
                    # PNG 规范要求 tRNS 必须出现在首个 IDAT 之前
                    break
                f.seek(c_len + 4, os.SEEK_CUR)

            has_alpha = (color_type in (4, 6)) or has_trns
            return {
                "valid": True,
                "width": width,
                "height": height,
                "bit_depth": bit_depth,
                "color_type": color_type,
                "has_trns": has_trns,
                "has_alpha": has_alpha,
            }
    except OSError as e:
        return {"valid": False, "error": str(e)}


def _locate_appiconset(ios_dir, cfg):
    """定位主应用的 Assets.xcassets/AppIcon.appiconset 目录。

    优先在主应用源码目录（含 Resources/Assets.xcassets 等子层级）内查找，
    避免多 Target 工程被排在字母序前面的扩展目录阴影覆盖。
    """
    ios_dir = Path(ios_dir)
    xcode_dir = cfg.get("xcodeDir") or cfg.get("scheme")
    if xcode_dir:
        xroot = ios_dir / xcode_dir
        for direct in (
            xroot / "Assets.xcassets" / "AppIcon.appiconset",
            xroot / "Resources" / "Assets.xcassets" / "AppIcon.appiconset",
        ):
            if direct.is_dir():
                return direct
        if xroot.is_dir():
            try:
                for hit in sorted(xroot.rglob("AppIcon.appiconset")):
                    if hit.is_dir() and "pods" not in {pt.lower() for pt in hit.parts}:
                        return hit
            except Exception:
                pass

    # 针对 Capacitor / Flutter / 原生嵌套目录做兜底搜索（排除 Pods / build / DerivedData / 扩展与测试目录）
    ext_names_low = {
        str(e.get("name") or "").lower()
        for e in (cfg.get("extensions") or [])
        if isinstance(e, dict) and e.get("name")
    }
    skip_tokens = {"pods", "build", "deriveddata", ".git", "node_modules", "watch", "tests", "uitests"} | ext_names_low
    try:
        for hit in sorted(ios_dir.rglob("AppIcon.appiconset")):
            if not hit.is_dir():
                continue
            low_parts = {pt.lower() for pt in hit.parts}
            if low_parts & skip_tokens:
                continue
            return hit
    except Exception:
        pass
    if xcode_dir:
        return ios_dir / xcode_dir / "Assets.xcassets" / "AppIcon.appiconset"
    return None


def _scan_unconfigured_swift_app_groups(ios_dir):
    """在 Swift 源码中扫描疑似使用了 UserDefaults(suiteName: "group.xxx") 的 App Group 标识。"""
    found = []
    skip_dirs = {"pods", "build", "deriveddata", ".git", "node_modules", "evidence", "tools"}
    group_lit_re = re.compile(r'"(group\.[A-Za-z0-9_.\-]+)"')
    scanned = 0
    try:
        for sf in sorted(Path(ios_dir).rglob("*.swift")):
            low_parts = {pt.lower() for pt in sf.parts}
            if low_parts & skip_dirs or any(pt.lower().endswith("tests") for pt in sf.parts):
                continue
            scanned += 1
            if scanned > 250:
                break
            txt = sf.read_text(encoding="utf-8", errors="replace")
            if "UserDefaults(suiteName:" not in txt and "containerURL(forSecurityApplicationGroupIdentifier:" not in txt:
                continue
            for m in group_lit_re.finditer(txt):
                gid = m.group(1)
                if gid not in found:
                    found.append(gid)
    except Exception:
        pass
    return found


# ------------------------------------------------------------------ p8 与 JWT 解析

def resolve_p8(args, secrets, cert_dir):
    """找一个能用的 .p8，返回 (路径str, None) 或 (None, 原因)。

    四级兜底：
      1. 命令行 --p8
      2. cert_dir 及其上一级目录里的 AuthKey_*.p8
      3. apple-auto.py 的常规搜索（正确取列表第一项 found[0]！）
      4. 环境变量或 secrets.txt 里的 ASC_KEY_CONTENT / ASC_KEY_P8（同时兼容原始 PEM 与 Base64）
    """
    p8_arg = getattr(args, "p8", "") or ""
    if p8_arg:
        p = Path(p8_arg)
        return (str(p), None) if p.exists() else (None, f"--p8 指向的文件不存在：{p}")

    if cert_dir:
        for d in (Path(cert_dir), Path(cert_dir).parent):
            if d.is_dir():
                hits = sorted(d.glob("AuthKey_*.p8"), key=lambda x: x.stat().st_mtime, reverse=True)
                if hits:
                    return str(hits[0]), None

    found = aa.find_p8()
    if found:
        picked = found[0] if isinstance(found, (list, tuple)) else str(found)
        return str(picked), None

    raw_key = (
        os.environ.get("ASC_KEY_CONTENT")
        or os.environ.get("ASC_KEY_P8")
        or (secrets or {}).get("ASC_KEY_CONTENT")
        or (secrets or {}).get("ASC_KEY_P8")
        or ""
    )
    if raw_key:
        pem_bytes = aa.decode_p8_text(raw_key)
        if pem_bytes:
            fd, tmp = tempfile.mkstemp(prefix="AuthKey_", suffix=".p8")
            with os.fdopen(fd, "wb") as f:
                f.write(pem_bytes)
            try:
                os.chmod(tmp, 0o600)
            except Exception:
                pass
            return tmp, None

    return None, "找不到 AuthKey_*.p8，secrets.txt 里也没有可用的 ASC_KEY_CONTENT"


def api_token(args):
    """签一个 JWT。凭据来源优先级：参数 > 环境变量 > cert_dir 里的 secrets.txt。"""
    cert_dir = args.cert_dir or (str(_default_cert_dir()) if _ENV_IOS_DIR else None)
    secrets = tf.read_secrets(cert_dir)
    p8, why = resolve_p8(args, secrets, cert_dir)
    issuer = args.issuer or os.environ.get("ASC_ISSUER_ID", "").strip() or secrets.get("ASC_ISSUER_ID")
    key_id = args.key_id or os.environ.get("ASC_KEY_ID", "").strip() or secrets.get("ASC_KEY_ID")
    if not p8:
        return None, secrets, why
    if not issuer:
        return None, secrets, "缺 Issuer ID（cert/secrets.txt 里没有 ASC_ISSUER_ID，也没传 --issuer）"
    if not key_id:
        key_id = aa.infer_key_id(str(p8))
    if not key_id:
        return None, secrets, "缺 Key ID"
    return aa.make_jwt(str(p8), key_id, issuer), secrets, None


# ------------------------------------------------------------------ doctor

class Report:
    """收集体检结果，同时支持人类可读配色终端输出与 `--json` 结构化输出。"""

    def __init__(self, json_mode=False):
        self.json_mode = bool(json_mode)
        self.blocks = 0
        self.current_title = ""
        self.warnings = []
        self.blockers = []
        self.warning_items = []
        self.blocker_items = []
        self.checks = []

    def start(self, title):
        self.blocks += 1
        self.current_title = title
        if not self.json_mode:
            h(f"{self.blocks}. {title}")

    def note(self, msg):
        if not self.json_mode:
            note(msg)

    def ok(self, msg, detail=""):
        if not self.json_mode:
            ok(msg, detail)
        self.checks.append({
            "group": self.blocks,
            "groupTitle": self.current_title,
            "status": "ok",
            "message": msg,
            "detail": detail,
        })

    def warn(self, msg, detail="", fix=""):
        if not self.json_mode:
            warn(msg, detail)
        self.checks.append({
            "group": self.blocks,
            "groupTitle": self.current_title,
            "status": "warn",
            "message": msg,
            "detail": detail,
            "fix": fix,
        })
        if not any(m == msg for m, _ in self.warnings):
            self.warnings.append((msg, fix))
            self.warning_items.append({
                "group": self.blocks,
                "message": msg,
                "detail": detail,
                "fix": fix,
            })

    def bad(self, msg, detail="", fix=""):
        if not self.json_mode:
            bad(msg, detail)
        self.checks.append({
            "group": self.blocks,
            "groupTitle": self.current_title,
            "status": "bad",
            "message": msg,
            "detail": detail,
            "fix": fix,
        })
        if not any(m == msg for m, _ in self.blockers):
            self.blockers.append((msg, fix))
            self.blocker_items.append({
                "group": self.blocks,
                "message": msg,
                "detail": detail,
                "fix": fix,
            })

    def summary(self, extra=None):
        exit_code = 1 if self.blockers else 0
        if self.json_mode:
            payload = {
                "ok": exit_code == 0,
                "exitCode": exit_code,
                "blockers": self.blocker_items,
                "warnings": self.warning_items,
                "checks": self.checks,
            }
            if extra:
                payload.update(extra)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return exit_code

        print()
        if not self.blockers and not self.warnings:
            print(f"{C.G}全部通过，可以直接发版。{C.X}")
            return 0
        if self.blockers:
            print(f"{C.R}阻塞项 {len(self.blockers)} 个（不修就跑不通）：{C.X}")
            for i, (msg, fix) in enumerate(self.blockers, 1):
                print(f"  {i}. {msg}")
                if fix:
                    for line in fix.splitlines():
                        print(f"     {C.Y}→ {line}{C.X}")
        if self.warnings:
            print(f"{C.Y}提醒 {len(self.warnings)} 个（能跑，但迟早出事）：{C.X}")
            for i, (msg, fix) in enumerate(self.warnings, 1):
                print(f"  {i}. {msg}")
                if fix:
                    for line in fix.splitlines():
                        print(f"     {C.D}→ {line}{C.X}")
        return exit_code


def _audit_local_profile_on_report(rep, prof_path, label, expected_bid, want_groups, want_icloud):
    """用标准库 plistlib 检查本地 .mobileprovision 的过期时间、Bundle ID 与 App Groups / iCloud 容器。"""
    try:
        p_info = aa.parse_mobileprovision(prof_path)
        audit = aa.audit_profile_entitlements(
            p_info,
            expected_bundle_id=expected_bid,
            expected_app_groups=want_groups,
            expected_icloud_containers=want_icloud,
        )
    except Exception as e:
        rep.bad(f"{label} 解析失败：{e}", fix="重跑 `ship.py setup` 重新下载描述文件")
        return

    if audit["expired"]:
        exp_str = p_info["expirationDate"].date().isoformat() if p_info.get("expirationDate") else "?"
        rep.bad(f"{label} 已过期（{exp_str}）", fix="重跑 `ship.py setup` 重新签发描述文件")
        return
    if not audit["bundleMatch"]:
        rep.bad(
            f"{label} 的 Bundle ID（{audit['profileBundleId']}）与工程（{expected_bid}）不匹配",
            fix="重跑 `ship.py setup` 生成对应当前 Bundle ID 的描述文件",
        )
        return
    if audit["missingAppGroups"]:
        rep.bad(
            f"{label} 缺少本地 .entitlements 声明的 App Groups：{', '.join(audit['missingAppGroups'])}",
            fix=f"到 developer.apple.com/account/resources/identifiers/list 点开 {expected_bid}，\n"
                f"勾选 App Groups 并关联上述容器后，重跑 `ship.py setup` 刷新描述文件",
        )
        return
    if audit["missingIcloudContainers"]:
        rep.bad(
            f"{label} 缺少本地 .entitlements 声明的 iCloud 容器：{', '.join(audit['missingIcloudContainers'])}",
            fix=f"到 developer.apple.com/account/resources/identifiers/list 点开 {expected_bid}，\n"
                f"开启 iCloud (CloudKit) 并勾选上述容器后，重跑 `ship.py setup` 刷新描述文件",
        )
        return

    exp_s = p_info["expirationDate"].date().isoformat() if p_info.get("expirationDate") else ""
    extra_parts = [f"UUID {p_info.get('uuid') or '?'}"]
    if exp_s:
        extra_parts.append(f"到期 {exp_s}")
    if want_groups:
        extra_parts.append(f"App Groups 已核验 ({len(want_groups)})")
    if want_icloud:
        extra_parts.append(f"iCloud 容器已核验 ({len(want_icloud)})")
    rep.ok(label, " · ".join(extra_parts))


def _public_cfg_snapshot(cfg):
    return {
        k: v for k, v in (cfg or {}).items()
        if not str(k).startswith("_") and v is not None
    }


def cmd_doctor(args):
    rep = Report(json_mode=getattr(args, "json", False))
    state = {}

    def _finish():
        return rep.summary({
            "config": _public_cfg_snapshot(args.cfg),
            "version": state.get("version"),
        })

    # ---------- 1. 本地材料
    rep.start("本地材料")
    cert_dir = Path(args.cert_dir) if args.cert_dir else _default_cert_dir()
    secrets = tf.read_secrets(args.cert_dir or (str(cert_dir) if _ENV_IOS_DIR else None))
    rep.note(f"证书材料查找位置：{cert_dir}")

    p8, p8_why = resolve_p8(args, secrets, cert_dir)
    if p8:
        rep.ok("API Key", Path(p8).name)
        state["p8"] = str(p8)
    else:
        rep.bad(p8_why or "找不到 AuthKey_*.p8",
                fix="去 appstoreconnect.apple.com → 用户和访问 → 集成 → App Store Connect API → 团队密钥\n"
                    "建完立刻下载 .p8（离开页面就再也下不了），放到 cert 目录或 --p8 指定")

    chain_files = [("distribution.key", "私钥"),
                   ("distribution.cer", "证书"),
                   ("distribution.p12", "p12")]
    missing_chain = []
    for f, label in chain_files:
        p = cert_dir / f
        if p.exists():
            rep.ok(label, f"{f}  {p.stat().st_size} 字节")
        else:
            missing_chain.append(f)
    if missing_chain:
        rep.bad(f"证书链没生成（缺 {' / '.join(missing_chain)}）",
                fix="跑 `ship.py setup`（建议已有证书时带 `--reuse-cert` 或 `--derive-key`）")

    # 本地描述文件 CMS 内嵌权限核验（若已存在）
    local_main_prof = cert_dir / "distribution.mobileprovision"
    if local_main_prof.is_file():
        _audit_local_profile_on_report(
            rep,
            local_main_prof,
            "主包本地描述文件",
            args.bundle_id,
            args.cfg.get("appGroups"),
            args.cfg.get("icloudContainers"),
        )

    if secrets:
        rep.ok("secrets.txt", f"{len(secrets)} 个键")
    else:
        rep.warn("没有 cert/secrets.txt", fix="跑 `ship.py setup` 生成")

    tracked = find_tracked_secrets()
    if tracked is None:
        rep.warn("这个目录不是 git 仓库", "跳过「凭据是否误提交」检查",
                 fix="`release` 要 commit + push，得先 git init 或 clone")
    elif tracked:
        rep.bad(f"{len(tracked)} 个凭据文件已经被 git 跟踪",
                fix="\n".join(tracked[:5])
                    + ("\n..." if len(tracked) > 5 else "")
                    + "\n立刻执行：git rm --cached <上面这些路径>"
                    + "\n然后确认 .gitignore 里有 cert/ 、*.p8 、*.p12 、secrets.txt"
                    + "\n如果推过公共仓库，按 docs/pitfalls.md 第 17 条评估要不要轮换密码")
    else:
        rep.ok("凭据没有进 Git")

    mv, bv, ver_src = read_project_version()
    if mv and bv is not None:
        rep.ok(f"{ver_src or '工程'} 版本", f"{mv} (build {bv})")
        state["marketing"], state["build"] = mv, bv
        state["version"] = {"marketing": mv, "build": bv, "source": ver_src}
    else:
        rep.bad(f"{ver_src or 'project.yml / project.pbxproj'} 读不出版本号",
                fix="确认 project.yml 或 *.xcodeproj 中配置了 MARKETING_VERSION 与 CURRENT_PROJECT_VERSION")

    # 图标尺寸与 Alpha 透明通道字节头预检（提前拦截云端最后一步 ITMS-90022 / 90713）
    icon = _locate_appiconset(IOS_DIR, args.cfg)
    png_files = sorted(icon.glob("*.png")) if (icon and icon.is_dir()) else []
    if png_files:
        alpha_bad = []
        corrupt_bad = []
        has_1024 = False
        dims_seen = []
        for pf in png_files:
            info = _inspect_png_icon(pf)
            if not info.get("valid"):
                corrupt_bad.append(f"{pf.name}（{info.get('error')}）")
                continue
            w, h_px = info["width"], info["height"]
            dims_seen.append(f"{pf.name}:{w}×{h_px}")
            if w == 1024 and h_px == 1024:
                has_1024 = True
            if info["has_alpha"]:
                why_alpha = "tRNS 透明块" if info.get("has_trns") else f"color_type={info['color_type']}"
                alpha_bad.append(f"{pf.name}（{why_alpha}）")

        if corrupt_bad:
            rep.bad(f"App 图标文件损坏：{', '.join(corrupt_bad)}",
                    fix="重新导出合法的不透明 1024×1024 PNG，或跑 `python tools/make-icon.py`")
        elif alpha_bad:
            rep.bad(f"App 图标含 Alpha 透明通道：{', '.join(alpha_bad)}",
                    detail="上传会触发 ITMS-90022 被拒",
                    fix="App Store 要求图标完全不透明（RGB 无 alpha 通道、无 tRNS 块）。\n"
                        "跑 `python tools/make-icon.py <原图> --out "
                        + (str(icon) if icon else "App/Assets.xcassets/AppIcon.appiconset")
                        + "` 一键去透明并生成 1024×1024 图标")
        elif not has_1024:
            rep.bad(f"AppIcon.appiconset 缺少 1024×1024 图标（当前：{', '.join(dims_seen[:3])}）",
                    detail="上传会触发 ITMS-90022 / 90704 被拒",
                    fix="放入 1024×1024 无 alpha 的 PNG，或跑 `python tools/make-icon.py`")
        else:
            rep.ok("App 图标", "1024×1024 · 无 Alpha 透明通道")
    elif icon and icon.is_dir():
        rep.warn("AppIcon.appiconset 目录是空的",
                 fix="放一张 1024×1024 无 alpha 的 png 进去，或跑 `python tools/make-icon.py`")
    else:
        rep.warn("没找到 App 图标",
                 fix="上传时才会报 90713 Missing CFBundleIconName / 90022 Missing 120x120\n"
                     "需要 <源码目录>/Assets.xcassets/AppIcon.appiconset/ 和\n"
                     "ASSETCATALOG_COMPILER_APPICON_NAME = AppIcon")

    # 本地 Swift Package（例如 Capacitor CapApp-SPM、Paperfolio FlatlyCore、QingChiCore）
    for pkg in (args.cfg.get("localPackages") or []):
        if not isinstance(pkg, dict):
            continue
        p_name = pkg.get("name") or pkg.get("path") or "LocalPackage"
        p_rel = pkg.get("path") or p_name
        pkg_manifest = IOS_DIR / p_rel / "Package.swift"
        if pkg_manifest.is_file():
            rep.ok(f"本地 Swift Package：{p_name}", f"{p_rel}/Package.swift")
        else:
            rep.bad(
                f"本地 Swift Package 缺失：{p_name}（未找到 {p_rel}/Package.swift）",
                fix="确认本地 Package 目录已提交进仓库；若是 Capacitor 工程请先运行 `npx cap sync ios`",
            )

    # Capacitor 工程 Web 静态资源同步检查（避免 App/public 未同步导致云端构建找不到资源或白屏）
    if args.cfg.get("isCapacitor"):
        cap_proj_rel = args.cfg.get("xcodeproj") or ""
        cap_base = (IOS_DIR / cap_proj_rel).parent if cap_proj_rel else IOS_DIR
        cap_public_idx = cap_base / "App" / "public" / "index.html"
        if cap_public_idx.is_file():
            rep.ok("Capacitor Web 资源", str(cap_public_idx.relative_to(IOS_DIR)).replace("\\", "/"))
        else:
            rep.warn(
                "Capacitor Web 静态资源尚未同步（缺 App/public/index.html）",
                fix="云端 Xcode 归档需要 Web 产物：本地先跑 `npm run build && npx cap sync ios`，\n"
                    "或在 .github/workflows/ios.yml 编译前加上前端构建与 `npx cap sync ios` 步骤",
            )

    # 多 Target 扩展（WidgetKit / ShareExtension / WatchApp2 等）
    extensions = args.cfg.get("extensions") or []
    any_configured_groups = bool(args.cfg.get("appGroups"))
    for ext in extensions:
        if not isinstance(ext, dict):
            continue
        ext_name = ext.get("name") or "Extension"
        ext_bid = (ext.get("bundleId") or "").strip()
        ext_prof = (ext.get("profileName") or f"{ext_name} AppStore").strip()
        ext_groups = [g for g in (ext.get("appGroups") or []) if g]
        ext_icloud = [c for c in (ext.get("icloudContainers") or []) if c]
        if ext_groups:
            any_configured_groups = True
        if not ext_bid:
            rep.bad(f"扩展 Target「{ext_name}」缺少 PRODUCT_BUNDLE_IDENTIFIER",
                    fix="在工程配置对应扩展 target 下补上 PRODUCT_BUNDLE_IDENTIFIER")
        elif sc.has_unresolved_var(ext_bid):
            rep.bad(f"扩展「{ext_name}」的 Bundle ID 含未展开变量：{ext_bid}",
                    fix="请设置对应环境变量，或在 ship.config.json 的 extensions 中填入真实 Bundle ID")
        elif args.bundle_id and not ext_bid.startswith(args.bundle_id + "."):
            rep.bad(f"扩展「{ext_name}」的 Bundle ID（{ext_bid}）不是主包 {args.bundle_id}.* 的子前缀",
                    fix=f"Apple 要求内嵌扩展的 Bundle ID 必须以 {args.bundle_id}. 开头")
        else:
            detail = f"{ext_bid} · 需独立描述文件「{ext_prof}」"
            if ext_groups:
                detail += f" · App Groups: {', '.join(ext_groups)}"
            if ext_icloud:
                detail += f" · iCloud: {', '.join(ext_icloud)}"
            rep.ok(f"扩展 Target：{ext_name}", detail)

            local_ext_prof = cert_dir / "profiles" / f"{ext_bid}.mobileprovision"
            if local_ext_prof.is_file():
                _audit_local_profile_on_report(
                    rep,
                    local_ext_prof,
                    f"扩展本地描述文件（{ext_name}）",
                    ext_bid,
                    ext_groups,
                    ext_icloud,
                )

    if extensions and not any_configured_groups:
        code_groups = _scan_unconfigured_swift_app_groups(IOS_DIR)
        if code_groups:
            rep.warn(
                f"Swift 代码使用了 App Group（{', '.join(code_groups)}），但工程未绑定 .entitlements",
                fix="未在 .entitlements 声明 com.apple.security.application-groups 时，真机沙盒会阻止主包与小组件/扩展共享数据。\n"
                    "如需真机跨进程同步，请为主包与扩展补上 .entitlements 并在 Apple 后台勾选 App Groups。",
            )

    # ---------- 2. 凭据与账号
    rep.start("凭据与账号")
    if not check_dep("import cryptography"):
        rep.bad("缺 python 包 cryptography",
                fix="跑 `python tools/ship.py deps`\n"
                    "它负责证书申请与 API 鉴权（生成 CSR、签 ES256 JWT），\n"
                    "缺了它第 2 组之后的检查都跑不了")
        return _finish()
    token, secrets, err = api_token(args)
    if err:
        rep.bad(err, fix="确认 cert/secrets.txt 里有 ASC_KEY_ID / ASC_ISSUER_ID")
        return _finish()

    st, r = aa.api("GET", "/v1/bundleIds?limit=1", token)
    if st == 401:
        rep.bad("API Key 被拒（401）",
                fix="可能用了推送密钥；或 Key ID / Issuer ID 抄错；或密钥已吊销")
        return _finish()
    if st == 403:
        rep.bad("API Key 权限不足（403）",
                fix="建密钥时 Access 要选 App Manager 或 Admin；且必须是团队密钥，不是个人密钥")
        return _finish()
    if st != 200:
        rep.bad(f"鉴权请求失败 HTTP {st}", aa.api_err(r))
        return _finish()
    rep.ok("JWT 签名与鉴权")

    bundle_id = args.bundle_id
    st, r = aa.api("GET", f"/v1/bundleIds?filter[identifier]={bundle_id}", token)
    ids = [
        it for it in (r.get("data", []) if st < 300 else [])
        if (it.get("attributes") or {}).get("identifier") == bundle_id
    ]
    bundle_ok = bool(ids)
    if bundle_ok:
        rep.ok("Bundle ID 已注册", bundle_id)
    else:
        rep.bad(f"Bundle ID 未注册：{bundle_id}",
                fix="跑 `ship.py setup` 会自动建；或先在后台 Identifiers 里建一个")

    for ext in extensions:
        if not isinstance(ext, dict):
            continue
        ext_name = ext.get("name") or "Extension"
        ext_bid = (ext.get("bundleId") or "").strip()
        if not ext_bid:
            continue
        st_e, r_e = aa.api("GET", f"/v1/bundleIds?filter[identifier]={ext_bid}", token)
        exact_ext = [
            it for it in (r_e.get("data") or [])
            if (it.get("attributes") or {}).get("identifier") == ext_bid
        ] if st_e < 300 else []
        if exact_ext:
            rep.ok(f"扩展 Bundle ID 已注册（{ext_name}）", ext_bid)
        else:
            rep.bad(f"扩展 Bundle ID 未注册：{ext_bid}（{ext_name}）",
                    fix="跑 `ship.py setup` 会自动为主包和全部扩展注册 Bundle ID 与描述文件")

    # ---------- 3. App 记录
    rep.start("App 记录")
    app = None
    if not bundle_ok:
        rep.note("跳过：Bundle ID 还没注册，不会有 App 记录")
    else:
        st, r = aa.api("GET", f"/v1/apps?filter[bundleId]={bundle_id}", token)
        apps = r.get("data", []) if st < 300 else []
        if apps:
            app = apps[0]
            app_name = app["attributes"]["name"]
            state["app"] = app
            rep.ok("App 记录存在", f"{app_name}  App ID {app['id']}")

            if re.search(r"\b(sony|canon|nikon|fujifilm|panasonic|leica|apple)\b",
                         app_name, re.I):
                rep.warn(f"App 名含第三方商标：{app_name}",
                         fix="内部 TestFlight 不受影响，但外部测试和上架会被 App Review 拒（指南 5.2.1）。\n"
                             "只需在后台改「App 信息 → 名称」，不耗 build 号、不用重新构建。")
        else:
            rep.bad("App Store Connect 里没有这个 App 的记录",
                    fix="Apple 没有开放创建 App 记录的 API，只能手动建一次：\n"
                        "appstoreconnect.apple.com → 我的 App → + → 新建 App\n"
                        "名称 / 主要语言 / Bundle ID 选上面那个 / SKU 随便填一个唯一值")

    # ---------- 4. 证书
    rep.start("证书")
    st, r = aa.api("GET", "/v1/certificates?limit=50", token)
    certs = r.get("data", []) if st < 300 else []
    dist = [c for c in certs if "DISTRIBUTION" in (c["attributes"].get("certificateType") or "")]
    if not dist:
        rep.bad("账号下没有 Distribution 证书", fix="跑 `ship.py setup` 申请一张")
    else:
        for c in dist:
            exp = (c["attributes"].get("expirationDate") or "")[:10]
            rep.ok(c["attributes"].get("displayName") or c["attributes"].get("name"),
                   f"到期 {exp}")
        if len(dist) >= 2:
            rep.warn(f"已有 {len(dist)} 张 Distribution 证书（团队上限 2 张）",
                     fix="新项目请用 --reuse-cert 或 --derive-key 复用，别再随机新申请")

    # ---------- 5. 描述文件与远端 CMS 权限核验
    rep.start("描述文件")
    st, r = aa.api("GET", "/v1/profiles?filter[profileType]=IOS_APP_STORE&limit=50", token)
    profs = r.get("data", []) if st < 300 else []
    prof_prefix = args.profile.split()[0] if args.profile else ""
    mine = [
        p for p in profs
        if (p["attributes"].get("name") or "") == args.profile
        or (prof_prefix and (p["attributes"].get("name") or "").startswith(prof_prefix))
    ]
    if mine:
        for p in mine:
            p_attrs = p["attributes"]
            exp = (p_attrs.get("expirationDate") or "")[:10]
            rep.ok(p_attrs["name"], f"到期 {exp}")
            if p_attrs.get("profileContent") and (args.cfg.get("appGroups") or args.cfg.get("icloudContainers")):
                try:
                    raw_p = base64.b64decode(p_attrs["profileContent"])
                    if p_attrs.get("name") == args.profile or len(mine) == 1:
                        _audit_local_profile_on_report(
                            rep,
                            raw_p,
                            f"远端描述文件权限（{p_attrs['name']}）",
                            bundle_id,
                            args.cfg.get("appGroups"),
                            args.cfg.get("icloudContainers"),
                        )
                except Exception:
                    pass
    else:
        rep.warn(f"没找到匹配「{args.profile}」的描述文件",
                 fix="跑 `ship.py setup` 生成；若 CI 里用的是别的名字，用 --profile 指定")

    for ext in extensions:
        if not isinstance(ext, dict):
            continue
        ext_name = ext.get("name") or "Extension"
        ext_bid = (ext.get("bundleId") or "").strip()
        ext_prof = (ext.get("profileName") or f"{ext_name} AppStore").strip()
        ext_prefix = ext_prof.split()[0] if ext_prof else ext_name
        ext_matches = [
            p for p in profs
            if (p["attributes"].get("name") or "") == ext_prof
            or (p["attributes"].get("name") or "").startswith(ext_prefix)
        ]
        if ext_matches:
            for p in ext_matches:
                p_attrs = p["attributes"]
                exp = (p_attrs.get("expirationDate") or "")[:10]
                rep.ok(f"扩展描述文件：{p_attrs['name']}", f"到期 {exp}")
                if p_attrs.get("profileContent") and (ext.get("appGroups") or ext.get("icloudContainers")):
                    try:
                        raw_ep = base64.b64decode(p_attrs["profileContent"])
                        if p_attrs.get("name") == ext_prof or len(ext_matches) == 1:
                            _audit_local_profile_on_report(
                                rep,
                                raw_ep,
                                f"远端扩展权限（{p_attrs['name']}）",
                                ext_bid,
                                ext.get("appGroups"),
                                ext.get("icloudContainers"),
                            )
                    except Exception:
                        pass
        else:
            rep.warn(f"没找到扩展「{ext_name}」的描述文件「{ext_prof}」",
                     fix=f"跑 `ship.py setup` 会自动为扩展生成描述文件（Bundle ID: {ext_bid or '?'}）")

    # ---------- 6. 构建与分发
    rep.start("构建与分发")
    if app is None:
        rep.note("跳过：这一组依赖 App 记录，上面那条建完再跑一次")
    else:
        st, r = aa.api("GET", f"/v1/builds?filter[app]={app['id']}&sort=-version&limit=5", token)
        builds = r.get("data", []) if st < 300 else []
        if not builds:
            rep.warn("还没有任何构建", fix="跑 `ship.py release` 或 `ship.py upload <file.ipa>`")
        else:
            latest = builds[0]
            ver = latest["attributes"]["version"]
            ps = latest["attributes"]["processingState"]
            rep.ok(f"最新 build {ver}", ps) if ps == "VALID" else rep.warn(f"最新 build {ver}", ps)

            if bv is not None and ver == str(bv):
                rep.ok("build 号已用掉", f"{ver_src or '工程'} 现在是 {bv}，就是这一个")
                rep.warn(f"下次发版会撞号：build {bv} 已经上传过，且上传不可撤销",
                         fix="跑 `ship.py release`，它会自动 +1")
            elif bv is not None and str(ver).isdigit() and int(ver) > bv:
                rep.bad(f"{ver_src or '工程'} 的 build 号（{bv}）比线上最新的（{ver}）还小",
                        fix="上传会被拒：bundle version must be higher than previously uploaded")
            else:
                rep.ok("build 号可用", f"下一个将是 {bv + 1 if bv else '?'}")

            st, g = aa.api("GET", f"/v1/betaGroups?filter[app]={app['id']}&limit=20", token)
            groups = g.get("data", []) if st < 300 else []
            internal = [x for x in groups if x["attributes"].get("isInternalGroup")]
            if not internal:
                rep.bad("没有任何内部测试组 —— TestFlight 里会是空的",
                        fix="跑 `ship.py release`，或 `testflight.py attach`")
            else:
                for grp in internal:
                    _gd, gb, gt = tf.group_detail(aa, token, grp["id"])
                    vers = [x["attributes"]["version"] for x in gb]
                    mails = [x["attributes"].get("email") for x in gt]
                    if vers:
                        rep.ok(f"内部组「{grp['attributes']['name']}」", f"含 build {vers}")
                    else:
                        rep.warn(f"内部组「{grp['attributes']['name']}」是空的",
                                 fix="跑 `ship.py release` 把 build 挂进去")
                    if mails:
                        rep.ok("测试员", str(mails))
                    else:
                        rep.warn("内部组里没有测试员",
                                 fix="`testflight.py attach` 会把你自己的账号加进去")

            st, bl = aa.api("GET", f"/v1/betaBuildLocalizations?filter[build]={latest['id']}", token)
            if st < 300 and bl.get("data"):
                rep.ok("TestFlight 测试文案", f"{len(bl['data'])} 条")
            else:
                rep.warn("build 没有「本次测试内容」",
                         fix="TestFlight 里会显示空白，不影响安装；`testflight.py attach` 会补")

    # ---------- 7. GitHub
    rep.start("GitHub 仓库")
    rc, out, err = gh("secret", "list")
    if rc == 127:
        rep.warn("没装 gh CLI", fix="或者跳过——不影响构建，只影响从命令行写 secrets")
    elif "not a git repository" in err.lower():
        rep.warn("这个目录不是 git 仓库",
                 fix="跳过 secrets 检查；`release` 要 commit + push，得先 git init 或 clone")
    elif rc != 0:
        rep.warn("读不到仓库 secrets", err.strip()[:120])
    else:
        have = {line.split()[0] for line in out.splitlines() if line.strip()}
        need = ["IOS_CERT_P12_BASE64", "IOS_CERT_PASSWORD", "IOS_PROFILE_BASE64",
                "IOS_PROFILE_NAME", "APPLE_TEAM_ID", "ASC_KEY_ID", "ASC_ISSUER_ID",
                "ASC_KEY_CONTENT"]
        miss = [x for x in need if x not in have]
        if miss:
            rep.bad(f"缺 {len(miss)} 个 secrets：{', '.join(miss)}",
                    fix="跑 `ship.py secrets`")
        else:
            rep.ok(f"{len(need)} 个基础 secrets 都在")
        if extensions and "IOS_EXTRA_PROFILES_JSON" not in have:
            rep.warn("多 Target 工程缺少仓库 Secret：IOS_EXTRA_PROFILES_JSON",
                     fix="跑 `ship.py setup` 生成全部扩展描述文件后，再跑 `ship.py secrets` 同步")

    rc, out, _ = gh("run", "list", "--workflow=ios.yml", "--limit", "1",
                    "--json", "databaseId,status,conclusion")
    if rc == 0 and out.strip():
        try:
            last = json.loads(out)[0]
            rep.ok("最近一次上传流水线", f"{last['status']} / {last.get('conclusion') or '-'}")
        except Exception:
            pass

    return _finish()


# ------------------------------------------------------------------ setup（含多 Target 循环与 CMS 权限核验）

def _print_profile_audit(label, prof_bytes, expected_bid, want_groups, want_icloud):
    """在 setup 阶段当场核验刚下载的 .mobileprovision 内嵌权限并打印结果。"""
    try:
        p_info = aa.parse_mobileprovision(prof_bytes)
        audit = aa.audit_profile_entitlements(
            p_info,
            expected_bundle_id=expected_bid,
            expected_app_groups=want_groups,
            expected_icloud_containers=want_icloud,
        )
    except Exception as e:
        warn(f"{label} CMS 解析失败：{e}")
        return False

    if audit["missingAppGroups"]:
        warn(
            f"{label} 缺少本地 .entitlements 声明的 App Groups：{', '.join(audit['missingAppGroups'])}",
            f"去 developer.apple.com → Identifiers → {expected_bid} 勾选并配置 App Groups 后重跑 setup",
        )
        return False
    if audit["missingIcloudContainers"]:
        warn(
            f"{label} 缺少本地 .entitlements 声明的 iCloud 容器：{', '.join(audit['missingIcloudContainers'])}",
            f"去 developer.apple.com → Identifiers → {expected_bid} 配置 iCloud 容器后重跑 setup",
        )
        return False

    notes = [f"UUID={p_info.get('uuid') or '?'}"]
    if want_groups:
        notes.append(f"App Groups={want_groups}")
    if want_icloud:
        notes.append(f"iCloud={want_icloud}")
    ok(f"{label} 权限核验通过", " · ".join(notes))
    return True


def cmd_setup(args):
    """首次配置或刷新签名：主包证书链 + 所有扩展描述文件 + 本地 CMS 权限核验 + secrets.txt。"""
    out_dir = Path(args.cert_dir) if args.cert_dir else _default_cert_dir()
    argv = [
        sys.executable, str(HERE / "apple-auto.py"),
        "--bundle-id", args.bundle_id,
        "--profile", args.profile,
        "--out", str(out_dir),
    ]
    if args.cfg.get("appName"):
        argv += ["--app-name", args.cfg["appName"]]
    if args.p8:
        argv += ["--p8", args.p8]
    if args.key_id:
        argv += ["--key-id", args.key_id]
    if args.issuer:
        argv += ["--issuer-id", args.issuer]
    if getattr(args, "derive_key", False):
        argv += ["--derive-key"]
    if args.reuse_cert:
        argv += ["--reuse-cert", args.reuse_cert]
    if args.force:
        argv += ["--force"]

    print(f"{C.D}→ {' '.join(argv[1:])}{C.X}")
    rc = subprocess.call(argv, cwd=str(IOS_DIR))
    if rc != 0:
        return rc

    # 1. 核验主包刚下载的 .mobileprovision
    main_prof_path = out_dir / "distribution.mobileprovision"
    if main_prof_path.is_file():
        h("描述文件 CMS 权限核验")
        _print_profile_audit(
            f"主包（{args.bundle_id}）",
            main_prof_path.read_bytes(),
            args.bundle_id,
            args.cfg.get("appGroups"),
            args.cfg.get("icloudContainers"),
        )

    # 2. 多 Target 扩展自动循环签发描述文件（复用同一张 cert_id，绝不重签证书）
    extensions = [e for e in (args.cfg.get("extensions") or []) if isinstance(e, dict) and e.get("bundleId")]
    if not extensions:
        return 0

    h(f"多 Target 扩展签名（共 {len(extensions)} 个扩展）")
    cid_file = out_dir / "cert-id.txt"
    cert_id = cid_file.read_text(encoding="utf-8").strip() if cid_file.is_file() else ""
    args_for_tok = argparse.Namespace(
        cert_dir=str(out_dir),
        p8=args.p8,
        key_id=args.key_id,
        issuer=args.issuer,
    )
    token, secrets_map, tok_err = api_token(args_for_tok)
    if tok_err or not token:
        bad(f"无法为扩展签发 JWT：{tok_err or '未知错误'}")
        return 1
    if not cert_id:
        bad("缺少 cert-id.txt，无法绑定团队证书签发扩展描述文件")
        return 1

    profiles_dir = out_dir / "profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)
    extra_profiles = []

    for ext in extensions:
        ext_name = ext.get("name") or "Extension"
        ext_bid = ext["bundleId"].strip()
        ext_prof = (ext.get("profileName") or f"{ext_name} AppStore").strip()
        try:
            res = aa.provision_bundle_and_profile(token, ext_bid, ext_name, ext_prof, cert_id)
        except Exception as e:
            bad(f"扩展「{ext_name}」（{ext_bid}）配置失败", str(e))
            return 1

        ext_bytes = res["profile_bytes"]
        ext_file = profiles_dir / f"{ext_bid}.mobileprovision"
        ext_file.write_bytes(ext_bytes)
        ok(f"扩展描述文件已保存：profiles/{ext_file.name}", f"「{ext_prof}」")

        _print_profile_audit(
            f"扩展「{ext_name}」（{ext_bid}）",
            ext_bytes,
            ext_bid,
            ext.get("appGroups"),
            ext.get("icloudContainers"),
        )
        extra_profiles.append({
            "name": ext_prof,
            "bundleId": ext_bid,
            "uuid": res.get("profile_uuid") or "",
            "profileBase64": base64.b64encode(ext_bytes).decode("ascii"),
        })

    # 将 IOS_EXTRA_PROFILES_JSON 写入 secrets.txt（保持单行 JSON，与 `ship.py secrets` 100% 兼容）
    sec_path = out_dir / "secrets.txt"
    if sec_path.is_file() and extra_profiles:
        extra_json = json.dumps(extra_profiles, ensure_ascii=False, separators=(",", ":"))
        lines = [
            ln for ln in sec_path.read_text(encoding="utf-8").splitlines()
            if not ln.startswith("IOS_EXTRA_PROFILES_JSON=")
        ]
        lines.append(f"IOS_EXTRA_PROFILES_JSON={extra_json}")
        sec_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        ok("已写入多 Target 扩展密钥", f"IOS_EXTRA_PROFILES_JSON（含 {len(extra_profiles)} 个扩展描述文件）")

    return 0


# ------------------------------------------------------------------ cert-export（独立办证导出模式）

def cmd_cert_export(args):
    """导出干净的 .p12 + .mobileprovision 证书包与指纹摘要（供 uni-app / HBuilderX / Flutter / rcodesign 使用）。"""
    cert_dir = Path(args.cert_dir) if args.cert_dir else _default_cert_dir()
    p12_src = cert_dir / "distribution.p12"
    cer_src = cert_dir / "distribution.cer"
    prof_src = cert_dir / "distribution.mobileprovision"

    if not p12_src.is_file() or not prof_src.is_file():
        msg = f"在 {cert_dir} 里还没找到生成好的 distribution.p12 或 distribution.mobileprovision"
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": msg, "fix": "先跑 `ship.py setup`"}, ensure_ascii=False, indent=2))
            return 1
        bad(msg)
        note("请先运行 `python tools/ship.py setup` 生成证书链，再运行 `cert-export`。")
        return 1

    export_dir = Path(args.export_out or args.target or (IOS_DIR / "cert-export")).expanduser()
    if not export_dir.is_absolute():
        export_dir = (Path.cwd() / export_dir).resolve()
    export_dir.mkdir(parents=True, exist_ok=True)

    secrets_map = tf.read_secrets(str(cert_dir))
    team_id = secrets_map.get("APPLE_TEAM_ID") or args.cfg.get("teamId") or ""
    p12_password = secrets_map.get("IOS_CERT_PASSWORD") or ""

    # 解析主描述文件与全部扩展描述文件
    exported_profiles = []
    candidates = []
    profiles_subdir = cert_dir / "profiles"
    if profiles_subdir.is_dir():
        candidates.extend(sorted(profiles_subdir.glob("*.mobileprovision")))
    if not candidates:
        candidates.append(prof_src)
    elif prof_src.is_file():
        # 确保主包描述文件也在列表内
        try:
            main_bid = aa.parse_mobileprovision(prof_src).get("bundleId") or ""
        except Exception:
            main_bid = ""
        if main_bid and not any(p.stem == main_bid for p in candidates):
            candidates.insert(0, prof_src)

    for pf in candidates:
        raw = pf.read_bytes()
        try:
            p_info = aa.parse_mobileprovision(raw)
            bid = p_info.get("bundleId") or pf.stem
            if not team_id and p_info.get("teamId"):
                team_id = p_info["teamId"]
            exp_iso = p_info["expirationDate"].date().isoformat() if p_info.get("expirationDate") else ""
            dest_pf = export_dir / f"{bid}.mobileprovision"
            dest_pf.write_bytes(raw)
            exported_profiles.append({
                "bundleId": bid,
                "name": p_info.get("name") or "",
                "uuid": p_info.get("uuid") or "",
                "expiresAt": exp_iso,
                "appGroups": p_info.get("appGroups") or [],
                "icloudContainers": p_info.get("icloudContainers") or [],
                "path": str(dest_pf),
            })
        except Exception:
            dest_pf = export_dir / pf.name
            dest_pf.write_bytes(raw)
            exported_profiles.append({
                "bundleId": pf.stem,
                "name": pf.stem,
                "uuid": "",
                "expiresAt": "",
                "appGroups": [],
                "icloudContainers": [],
                "path": str(dest_pf),
            })

    primary_bid = args.bundle_id or (exported_profiles[0]["bundleId"] if exported_profiles else "distribution")
    dest_p12 = export_dir / f"{primary_bid}.p12"
    shutil.copyfile(p12_src, dest_p12)

    # 密码单独写入受限权限文件，绝不在日志中明文回显密码片段（遵守 pitfalls 第 17 条）
    pw_file = None
    if p12_password:
        pw_path = export_dir / "p12-password.txt"
        pw_path.write_text(p12_password + "\n", encoding="utf-8")
        try:
            os.chmod(pw_path, 0o600)
        except Exception:
            pass
        pw_file = str(pw_path)

    # 提取证书公钥与指纹（国内阿里云 / 腾讯云 APP 备案及跨端云打包即拷即用）
    cert_meta = {
        "teamId": team_id,
        "commonName": "",
        "serialNumber": "",
        "notBefore": "",
        "expiresAt": "",
        "sha1Plain": "",
        "sha1Fingerprint": "",
        "md5Plain": "",
        "md5Fingerprint": "",
        "sha256Plain": "",
        "publicKeyAlgorithm": "",
        "publicKeyBits": 0,
        "publicKeyBase64": "",
        "publicKeyPem": "",
        "publicKeyModulusHex": "",
    }
    cer_bytes_for_meta = None
    if cer_src.is_file():
        cer_bytes_for_meta = cer_src.read_bytes()
    elif prof_src.is_file():
        try:
            dev_certs = aa.parse_mobileprovision(prof_src).get("developerCertificates") or []
            if dev_certs:
                cer_bytes_for_meta = dev_certs[0]
        except Exception:
            pass
    if cer_bytes_for_meta is None and p12_src.is_file() and check_dep("import cryptography"):
        try:
            cer_bytes_for_meta = aa.extract_cer_der_from_p12(p12_src.read_bytes(), p12_password)
        except Exception:
            pass

    if cer_bytes_for_meta:
        try:
            icp = aa.extract_cert_icp_info(cer_bytes_for_meta)
            cert_meta.update({
                "teamId": team_id or icp.get("teamId") or "",
                "commonName": icp.get("commonName") or "",
                "serialNumber": icp.get("serialNumber") or "",
                "notBefore": icp.get("notBefore") or "",
                "expiresAt": icp.get("expiresAt") or "",
                "sha1Plain": icp.get("sha1Plain") or "",
                "sha1Fingerprint": icp.get("sha1Colon") or "",
                "md5Plain": icp.get("md5Plain") or "",
                "md5Fingerprint": icp.get("md5Colon") or "",
                "sha256Plain": icp.get("sha256Plain") or "",
                "publicKeyAlgorithm": icp.get("publicKeyAlgorithm") or "",
                "publicKeyBits": icp.get("publicKeyBits") or 0,
                "publicKeyBase64": icp.get("publicKeyBase64") or "",
                "publicKeyPem": icp.get("publicKeyPem") or "",
                "publicKeyModulusHex": icp.get("publicKeyModulusHex") or "",
            })
        except Exception:
            sha1_hex = hashlib.sha1(cer_bytes_for_meta).hexdigest().upper()
            md5_hex = hashlib.md5(cer_bytes_for_meta).hexdigest().upper()
            cert_meta["sha1Plain"] = sha1_hex
            cert_meta["sha1Fingerprint"] = ":".join(sha1_hex[i:i + 2] for i in range(0, len(sha1_hex), 2))
            cert_meta["md5Plain"] = md5_hex
            cert_meta["md5Fingerprint"] = ":".join(md5_hex[i:i + 2] for i in range(0, len(md5_hex), 2))

    icp_txt_file = None
    if cert_meta.get("publicKeyBase64") or cert_meta.get("sha1Plain"):
        icp_path = export_dir / "icp-beian.txt"
        icp_path.write_text(
            _format_icp_beian_text({
                "bundleId": primary_bid,
                "teamId": cert_meta.get("teamId") or team_id,
                "source": str(cer_src if cer_src.is_file() else p12_src),
                **cert_meta,
            }),
            encoding="utf-8",
        )
        icp_txt_file = str(icp_path)

    summary = {
        "ok": True,
        "exportDir": str(export_dir),
        "p12Path": str(dest_p12),
        "p12PasswordFile": pw_file,
        "icpBeianFile": icp_txt_file,
        "certificate": cert_meta,
        "profiles": exported_profiles,
    }
    (export_dir / "cert-summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    if getattr(args, "json", False):
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    h("证书包导出完成")
    ok("导出目录", str(export_dir))
    ok("打包证书 (.p12)", dest_p12.name)
    if pw_file:
        ok("p12 密码文件", pw_file)
    if icp_txt_file:
        ok("国内 APP 备案速查单", Path(icp_txt_file).name)
    if cert_meta["sha1Fingerprint"]:
        note(f"Team ID: {cert_meta['teamId'] or '?'}  到期: {cert_meta['expiresAt'] or '?'}")
        note(f"SHA-1（无冒号）: {cert_meta['sha1Plain']}")
        note(f"SHA-1（带冒号）: {cert_meta['sha1Fingerprint']}")
        note(f"MD5 指纹      : {cert_meta['md5Fingerprint']}")
    for pf_item in exported_profiles:
        ok(f"描述文件 ({pf_item['bundleId']})",
           f"{Path(pf_item['path']).name} · UUID {pf_item['uuid'] or '?'}")
    note("可直接用于 HBuilderX/uni-app 云打包、Flutter、Codemagic、rcodesign 或国内 APP 备案。")
    return 0


# ------------------------------------------------------------------ icp-info（国内阿里云 / 腾讯云 APP 备案提取助手）

def _format_icp_beian_text(info):
    """格式化一份可直接复制粘贴进阿里云 / 腾讯云 / 工信部 APP 备案后台的纯文本清单。"""
    lines = [
        "# iOS APP 备案信息速查单（阿里云 / 腾讯云 / 华为云 / 工信部 ICP 备案即拷即用）",
        "",
        f"Bundle ID（包名，填主应用勿填扩展）: {info.get('bundleId') or '(未指定，请核对工程 Bundle ID)'}",
        f"Team ID（苹果开发者团队号）        : {info.get('teamId') or ''}",
        f"证书名称                           : {info.get('commonName') or ''}",
        f"证书序列号 (Hex)                   : {info.get('serialNumber') or ''}",
        f"证书有效期                         : {info.get('notBefore') or '?'} 至 {info.get('expiresAt') or '?'}",
        "",
        "# 1. 证书签名指纹（阿里云/腾讯云输入框若提示「不能含冒号」，复制纯大写无冒号那行）",
        f"SHA-1（纯大写无冒号 40 位）: {info.get('sha1Plain') or ''}",
        f"SHA-1（冒号分隔）          : {info.get('sha1Colon') or info.get('sha1Fingerprint') or ''}",
        f"MD5（纯大写无冒号 32 位）  : {info.get('md5Plain') or ''}",
        f"MD5（冒号分隔）            : {info.get('md5Colon') or info.get('md5Fingerprint') or ''}",
        "",
        "# 2. 公钥 Public Key —— [格式 A] 单行 Base64（无头尾无换行，绝大多数云平台直接填这串）",
        info.get("publicKeyBase64") or "",
        "",
        "# 3. 公钥 Public Key —— [格式 B] 完整 PEM（若云平台要求保留 BEGIN/END 头尾则整块复制）",
        info.get("publicKeyPem") or "",
        "",
        "# 4. 公钥 Public Key —— [格式 C] RSA 模数纯十六进制（Windows 双击 .cer「详细信息→公钥」同款）",
        info.get("publicKeyModulusHex") or "",
        "",
    ]
    return "\n".join(lines)


def _extract_cert_from_file(target_path, p12_password=""):
    """从单个 .cer / .p12 / .mobileprovision / .ipa 文件中提取 (cer_bytes, discovered_bundle_id, discovered_team_id)。"""
    p = Path(target_path)
    if not p.is_file():
        raise FileNotFoundError(f"找不到证书或安装包文件：{p}")

    suf = p.suffix.lower()
    if suf in (".cer", ".crt", ".der", ".pem"):
        return p.read_bytes(), "", ""

    if suf in (".p12", ".pfx"):
        if not check_dep("import cryptography"):
            raise RuntimeError("读取 .p12 需要 cryptography 库，请先运行 `python tools/ship.py deps`，或改传 .cer / .mobileprovision")
        return aa.extract_cer_der_from_p12(p.read_bytes(), p12_password), "", ""

    if suf == ".mobileprovision":
        p_info = aa.parse_mobileprovision(p.read_bytes())
        certs = p_info.get("developerCertificates") or []
        if not certs:
            raise ValueError(f"{p.name} 内没有嵌入 DeveloperCertificates 证书数据")
        return certs[0], (p_info.get("bundleId") or ""), (p_info.get("teamId") or "")

    if suf == ".ipa":
        ipa_meta = tf.extract_ipa_info(p)
        emb_re = re.compile(r"^Payload/[^/]+\.app/embedded\.mobileprovision$")
        with zipfile.ZipFile(p, "r") as zf:
            for name in zf.namelist():
                if emb_re.match(name.replace("\\", "/")):
                    p_info = aa.parse_mobileprovision(zf.read(name))
                    certs = p_info.get("developerCertificates") or []
                    if not certs:
                        raise ValueError(f"{p.name} 的 embedded.mobileprovision 中缺少证书数据")
                    return certs[0], (ipa_meta.get("bundleId") or p_info.get("bundleId") or ""), (p_info.get("teamId") or "")
        raise ValueError(f"{p.name} 内未找到 Payload/*.app/embedded.mobileprovision，无法提取发布证书")

    # 未知后缀：尝试按 X.509 .cer 解析
    return p.read_bytes(), "", ""


def cmd_icp_info(args):
    """本地读取 Apple 发布证书（.cer / .p12 / .mobileprovision / .ipa），一键输出国内 APP 备案所需的公钥与 SHA-1 指纹。"""
    as_json = getattr(args, "json", False)
    cert_dir = Path(args.cert_dir) if args.cert_dir else _default_cert_dir()
    secrets_map = tf.read_secrets(str(cert_dir))
    p12_pw = (
        getattr(args, "p12_password", "")
        or secrets_map.get("IOS_CERT_PASSWORD")
        or ""
    )

    explicit_file = (
        getattr(args, "cer", "")
        or getattr(args, "p12", "")
        or (args.target if getattr(args, "target", "") else "")
    ).strip()

    cer_bytes = None
    source_path = ""
    disc_bid = ""
    disc_team = ""

    try:
        if explicit_file:
            cer_bytes, disc_bid, disc_team = _extract_cert_from_file(explicit_file, p12_pw)
            source_path = str(Path(explicit_file).resolve())
        else:
            # 默认在 cert_dir 中按 distribution.cer -> distribution.p12 -> distribution.mobileprovision 顺序寻找
            prof_cand = cert_dir / "distribution.mobileprovision"
            if prof_cand.is_file():
                try:
                    pi = aa.parse_mobileprovision(prof_cand.read_bytes())
                    disc_bid = pi.get("bundleId") or ""
                    disc_team = pi.get("teamId") or ""
                except Exception:
                    pass

            for cand in (
                cert_dir / "distribution.cer",
                cert_dir / "distribution.p12",
                prof_cand,
            ):
                if cand.is_file():
                    cer_bytes, b2, t2 = _extract_cert_from_file(cand, p12_pw)
                    source_path = str(cand.resolve())
                    disc_bid = disc_bid or b2
                    disc_team = disc_team or t2
                    break

        if not cer_bytes:
            msg = f"在 {cert_dir} 里没找到 distribution.cer / distribution.p12 / distribution.mobileprovision"
            fix = "先运行 `python tools/ship.py setup --derive-key` 生成发布证书，或直接传入现成文件：`python tools/ship.py icp-info 你的证书.cer`（支持 .cer / .p12 / .mobileprovision / .ipa）"
            if as_json:
                print(json.dumps({"ok": False, "error": msg, "fix": fix}, ensure_ascii=False, indent=2))
                return 1
            bad(msg)
            note(fix)
            return 1

        icp = aa.extract_cert_icp_info(cer_bytes)
    except Exception as e:
        if as_json:
            print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False, indent=2))
            return 1
        bad("提取证书备案信息失败", str(e))
        return 1

    cfg_bid = args.bundle_id or ""
    if sc.has_unresolved_var(cfg_bid):
        cfg_bid = ""
    eff_bid = (getattr(args, "_raw_cli_bundle_id", "") or disc_bid or cfg_bid).strip()
    eff_team = (icp.get("teamId") or disc_team or secrets_map.get("APPLE_TEAM_ID") or args.cfg.get("teamId") or "").strip()

    payload = {
        "ok": True,
        "bundleId": eff_bid,
        "teamId": eff_team,
        "source": source_path,
        **icp,
    }
    if eff_team:
        payload["teamId"] = eff_team

    out_txt_arg = (getattr(args, "export_out", "") or "").strip()
    if out_txt_arg:
        out_p = Path(out_txt_arg).expanduser()
        if out_p.is_dir():
            out_p = out_p / "icp-beian.txt"
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(_format_icp_beian_text(payload), encoding="utf-8")
        payload["savedTo"] = str(out_p.resolve())

    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    h("iOS APP 备案信息提取（阿里云 / 腾讯云 / 工信部 ICP 备案即拷即用）")
    ok("证书来源", source_path)
    if payload["commonName"]:
        ok("证书名称", payload["commonName"])
    ok("序列号 / 有效期",
       f"{payload['serialNumber'] or '?'} · {payload['notBefore'] or '?'} 至 {payload['expiresAt'] or '?'}"
       + (f" · {payload['publicKeyAlgorithm']}" if payload.get("publicKeyAlgorithm") else ""))

    if "distribution" not in (payload["commonName"] or "").lower() and "development" in (payload["commonName"] or "").lower():
        warn("当前读取的是开发调试证书（Development）！", "国内管局 APP 备案必须使用正式发布证书（Apple Distribution）")

    print()
    print(f"  {C.B}── 1. 应用标识（备案填主包 Bundle ID，勿填小组件/扩展） ──{C.X}")
    print(f"  Bundle ID             : {C.G}{eff_bid or '(未检测到，请填主应用 Bundle ID)'}{C.X}")
    if eff_team:
        print(f"  Team ID               : {eff_team}")

    print()
    print(f"  {C.B}── 2. 证书签名指纹（阿里云/腾讯云通常填「纯大写无冒号」40 位） ──{C.X}")
    print(f"  SHA-1（纯大写无冒号） : {C.G}{payload['sha1Plain']}{C.X}")
    print(f"  SHA-1（冒号分隔）     : {payload['sha1Colon']}")
    print(f"  MD5（纯大写无冒号）   : {payload['md5Plain']}")
    print(f"  MD5（冒号分隔）       : {payload['md5Colon']}")

    print()
    print(f"  {C.B}── 3. 公钥 Public Key（按备案后台输入框提示复制对应格式） ──{C.X}")
    print(f"  {C.Y}[格式 A] 单行 Base64（无头尾无换行，阿里云/腾讯云大多数页面直接粘这串）：{C.X}")
    print(f"  {payload['publicKeyBase64']}")
    print()
    print(f"  {C.Y}[格式 B] 完整 PEM（若输入框要求保留 BEGIN/END PUBLIC KEY 头尾则整块复制）：{C.X}")
    for ln in payload["publicKeyPem"].splitlines():
        print(f"  {ln}")
    print()
    print(f"  {C.Y}[格式 C] 十六进制模数 Modulus（Windows 双击 .cer「详细信息→公钥」同款，512 位 Hex）：{C.X}")
    print(f"  {payload['publicKeyModulusHex']}")
    print()
    if payload.get("savedTo"):
        ok("已同步保存至文本文件", payload["savedTo"])
    else:
        note("提示：粘贴时注意前后不要多带空格；加 `--out icp-beian.txt` 可直接保存为文本文件。")
    return 0


# ------------------------------------------------------------------ upload（纯 Python 直传 .ipa）

def cmd_upload(args):
    """纯 Python 跨平台直传 .ipa 到 App Store Connect（可选 --attach 自动等待 VALID 并入内部测试组）。"""
    ipa_path = (args.ipa or args.target or "").strip()
    if not ipa_path:
        msg = "需要指定要上传的 .ipa 文件路径，例如：python tools/ship.py upload MyApp.ipa"
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False, indent=2))
            return 1
        bad(msg)
        return 1

    try:
        ipa_meta = tf.extract_ipa_info(ipa_path)
    except Exception as e:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False, indent=2))
            return 1
        bad("读取 IPA 失败", str(e))
        return 1

    token, _secrets, err = api_token(args)
    if err:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": err}, ensure_ascii=False, indent=2))
            return 1
        bad(err)
        return 1

    eff_bid = args.bundle_id or ipa_meta["bundleId"]
    if not getattr(args, "json", False):
        h("上传 IPA 到 App Store Connect (buildUploads REST API)")

    try:
        res = tf.upload_ipa(
            aa,
            token,
            ipa_path,
            bundle_id=eff_bid,
            quiet=getattr(args, "json", False),
        )
    except Exception as e:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False, indent=2))
            return 1
        bad("上传失败", str(e))
        return 1

    if getattr(args, "attach", False):
        app = tf.get_app(aa, token, res["bundleId"])
        if not getattr(args, "json", False):
            h("分发到内部测试组")
        gid, gname = tf.ensure_internal_group(aa, token, app["id"])
        target = tf.wait_for_build(aa, token, app["id"], want=res["buildVersion"])
        ver = target["attributes"]["version"]
        tf.ensure_build_attached(aa, token, gid, app["id"], want=ver)
        tf.ensure_self_in_group(aa, token, gid)
        tf.ensure_localizations(
            aa, token, app["id"], target["id"], args.feedback_email,
            args.cfg.get("testflightDescription"),
            args.cfg.get("testflightWhatsNew"),
        )
        res["attached"] = True
        res["internalGroup"] = gname

    if getattr(args, "json", False):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print()
        ok(f"IPA 上传完成：{res['appName']} {res['shortVersion']} (build {res['buildVersion']})")
        if not getattr(args, "attach", False):
            note("等 Apple 处理完（约 1–3 分钟）后跑 `ship.py status` 或加 `--attach` 自动挂进内部测试组。")
    return 0


# ------------------------------------------------------------------ secrets

def cmd_secrets(args):
    """把 cert/secrets.txt 写进 GitHub 仓库 secrets。"""
    secrets = tf.read_secrets(args.cert_dir or (str(_default_cert_dir()) if _ENV_IOS_DIR else None))
    if not secrets:
        bad("没有 cert/secrets.txt，先跑 `ship.py setup`")
        return 1

    rc, out, _ = gh("repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner")
    if rc != 0:
        bad("当前目录不是 GitHub 仓库，或 gh 没登录")
        note("先 `gh auth login`，并确认 remote 指向正确仓库")
        return 1
    repo = out.strip()
    print(f"\n目标仓库：{repo}\n")

    failed = []
    for key, val in secrets.items():
        if args.dry_run:
            print(f"  {C.D}(dry-run){C.X} {key}  {len(val)} 字符")
            continue
        rc, _, err = gh("secret", "set", key, "--body", val)
        if rc == 0:
            ok(key, f"{len(val)} 字符")
        else:
            bad(key, err.strip()[:100])
            failed.append(key)

    if args.dry_run:
        print(f"\n{C.D}dry-run，没有真的写入。{C.X}")
        return 0
    if failed:
        bad(f"{len(failed)} 个写入失败：{', '.join(failed)}")
        return 1
    print(f"\n{C.G}全部写入完成。{C.X} 去 Actions 页面手动跑一次 `ios.yml` 验证。")
    return 0


# ------------------------------------------------------------------ rename

_PROJECT_YML_RULES = [
    (r"^(name:\s*)\S+", "name"),
    (r"(bundleIdPrefix:\s*)\S+", "prefix"),
    (r"(PRODUCT_BUNDLE_IDENTIFIER:\s*)\S+", "bundle"),
    (r"(CFBundleDisplayName:\s*)\S+", "name"),
]
_WORKFLOW_RULES = [
    (r"(\bPROJECT:\s*)\S+", "name"),
    (r"(\bSCHEME:\s*)\S+", "name"),
    (r"(\bAPP_NAME:\s*)\S+", "name"),
    (r"(\bBUNDLE_ID:\s*)\S+", "bundle"),
]


def _rewrite_names(ios_dir, old, new, new_bundle, dry_run=False):
    """改 project.yml 与两个 workflow 里的名字。"""
    ios_dir = Path(ios_dir)
    prefix = ".".join(new_bundle.split(".")[:-1]) or new_bundle
    result = []

    for rel in ("project.yml", ".github/workflows/ios.yml", ".github/workflows/validate.yml"):
        path = ios_dir / rel
        if not path.exists():
            continue
        rules = _PROJECT_YML_RULES if path.name == "project.yml" else _WORKFLOW_RULES
        lines = path.read_text(encoding="utf-8").splitlines()
        hits, out = [], []
        for i, ln in enumerate(lines, 1):
            if ln.lstrip().startswith("#"):
                out.append(ln)
                continue
            before = ln
            for pattern, kind in rules:
                if not re.search(pattern, ln):
                    continue
                val = {"name": new, "bundle": new_bundle, "prefix": prefix}[kind]
                ln = re.sub(pattern, lambda mm: mm.group(1) + val, ln, count=1)
            if old and old != new and old in ln:
                ln = ln.replace(old, new)
            if ln != before:
                hits.append((i, before.strip(), ln.strip()))
            out.append(ln)

        if not hits:
            continue

        result.append((rel, hits))
        if not dry_run:
            path.write_text("\n".join(out) + "\n", encoding="utf-8")

    return result


def cmd_new(args):
    """从仓库里的 template 建一个新项目：复制 + 改名，一条命令。"""
    _env_tpl = os.environ.get("IOS_SHIP_TEMPLATE_DIR", "").strip()
    tpl = Path(_env_tpl) if _env_tpl else (HERE.parent / "template")
    if not tpl.is_dir():
        bad("找不到 template 目录", str(tpl))
        note("`new` 要在 clone 下来的仓库里跑：")
        note("  git clone https://github.com/bocmiao/ios-ship")
        note("  python ios-ship/tools/ship.py new PhotoHelper --bundle-id com.you.photohelper")
        return 1

    if not args.target:
        bad("要给一个目标目录名", "例如：ship.py new PhotoHelper --bundle-id com.you.photohelper")
        return 1

    dest = Path(args.target).expanduser()
    if not dest.is_absolute():
        dest = (Path.cwd() / dest).resolve()
    ios = dest / "ios"

    if ios.exists() and any(ios.iterdir()) and not args.force:
        bad(f"{ios} 已经存在且不是空的", "换个目录名，或加 --force 覆盖同名文件")
        return 1

    name = (args.app_name or dest.name).strip()
    if not re.match(r"^[A-Za-z0-9_]+$", name):
        bad("工程名只能用字母、数字、下划线", f"收到：{name}")
        note("可以显式指定：--app-name PhotoHelper")
        return 1

    bundle = (args.bundle_id or "").strip()
    if not bundle:
        bad("要给 --bundle-id", "格式是反域名，例如 com.yourname.photohelper")
        note("它会成为 App 的唯一标识，上架后不能改")
        return 1
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9.\-]+$", bundle) or "." not in bundle:
        bad("Bundle ID 格式不对", f"收到：{bundle}")
        return 1

    ios.mkdir(parents=True, exist_ok=True)
    ignore = shutil.ignore_patterns("__pycache__", "cert", "ship.config.json", "*.pyc")
    shutil.copytree(HERE, ios / "tools", ignore=ignore, dirs_exist_ok=True)
    shutil.copytree(tpl, ios, dirs_exist_ok=True)

    m = re.search(r"^name:\s*(\S+)", (ios / "project.yml").read_text(encoding="utf-8"), re.M)
    old = m.group(1) if m else ""
    result = _rewrite_names(ios, old, name, bundle)
    changed = sum(len(h) for _, h in result)

    print(f"\n  已创建 {dest}")
    print(f"  工程名    {old}  →  {name}")
    print(f"  Bundle ID →  {bundle}")
    print(f"  改写了 {changed} 处（project.yml 与两个 workflow）")
    print()
    print("  里面是一个能编译的最小 SwiftUI 工程：")
    print(f"    {ios / 'App' / 'ContentView.swift'}   改这个文件写你的界面")
    print()
    print("  下一步：")
    print(f"    cd {ios}")
    print("    python tools/ship.py deps")
    print("    python tools/ship.py init")
    print("    python tools/ship.py doctor")
    return 0


def cmd_rename(args):
    """把工程名与 Bundle ID 改到所有出现的位置。"""
    yml = IOS_DIR / "project.yml"
    if not yml.exists():
        bad("当前目录没有 project.yml", str(IOS_DIR))
        return 1

    txt = yml.read_text(encoding="utf-8")
    m = re.search(r"^name:\s*(\S+)", txt, re.M)
    old = m.group(1) if m else ""
    mb = re.search(r"PRODUCT_BUNDLE_IDENTIFIER:\s*(\S+)", txt)
    old_bundle = mb.group(1) if mb else ""

    new = (args.app_name or "").strip()
    if not new:
        bad("要给 --app-name", f"当前工程名：{old or '(读不到)'}")
        return 1
    if not re.match(r"^[A-Za-z0-9_]+$", new):
        bad("工程名只能用字母、数字、下划线", f"收到：{new}")
        note("它会变成 target 名和 scheme 名，不能有空格、连字符、中文")
        return 1

    new_bundle = (args.bundle_id or old_bundle).strip()
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9.\-]+$", new_bundle):
        bad("Bundle ID 格式不对", f"收到：{new_bundle}")
        return 1

    print(f"\n  工程名    {old or '(空)'}  →  {new}")
    print(f"  Bundle ID {old_bundle or '(空)'}  →  {new_bundle}")
    print()

    result = _rewrite_names(IOS_DIR, old, new, new_bundle, dry_run=args.dry_run)
    changed = sum(len(h) for _, h in result)
    for rel, hits in result:
        print(f"  {rel}  {len(hits)} 处")
        for i, before, after in hits:
            print(f"    {i:3d}  {before}")
            print(f"         {after}")

    if not changed:
        print(f"  没有可改的行。工程名可能已经是 {new}。")
        return 0
    if args.dry_run:
        print(f"\n{C.D}dry-run，{changed} 处未写入。去掉 --dry-run 执行。{C.X}")
        return 0

    print(f"\n{C.G}改了 {changed} 处。{C.X}")
    if old and old != new and (IOS_DIR / old).is_dir():
        print(f"  源码目录 {old}/ 还在：可以改名并同步 project.yml 的 sources，也可以不改")
    print("  下一步：python tools/ship.py init（重建配置）→ doctor")
    return 0


# ------------------------------------------------------------------ release

def cmd_release(args):
    """发版全流程：+build 号 → 推送 → 触发构建 → 等 → 挂进测试组。"""
    token, secrets, err = api_token(args)
    if err:
        bad(err)
        return 1
    app = tf.get_app(aa, token, args.bundle_id)

    if not args.yes:
        _mv, bv, ver_src = read_project_version()
        print(f"\n即将：\n  · build 号 {bv} → {bv + 1 if bv else '?'}（{ver_src or '工程配置'}）")
        print("  · 推送 main，触发 ios.yml")
        print("  · 等构建完成后，把新 build 挂进内部测试组")
        print(f"\n{C.Y}上传不可撤销，占掉的 build 号拿不回来。{C.X}")
        if input("继续？[y/N] ").strip().lower() not in ("y", "yes"):
            print("已取消。")
            return 0

    # 1. 版本号（自动适配 project.yml 或 *.xcodeproj/project.pbxproj / .xcconfig）
    try:
        old, new, bumped_files = sc.bump_project_build_number(IOS_DIR)
    except RuntimeError as e:
        bad(str(e))
        return 1
    ok(f"build 号 {old} → {new}")

    # 2. 只提交本次被递增了版本号的配置文件，绝不把工作区未完成的其他代码一起塞进去
    st_ver = subprocess.run(["git", "status", "--porcelain", "--"] + bumped_files,
                            capture_output=True, text=True, errors="replace", cwd=str(IOS_DIR))
    if st_ver.stdout.strip():
        subprocess.run(["git", "add", "--"] + bumped_files, cwd=str(IOS_DIR))
        subprocess.run(["git", "commit", "-m", f"release: build {new}"], cwd=str(IOS_DIR))
        ok(f"已提交 {', '.join(bumped_files)}")
    else:
        note(f"{', '.join(bumped_files)} 没有改动，直接推送当前 HEAD")

    st_all = subprocess.run(["git", "status", "--porcelain"],
                            capture_output=True, text=True, errors="replace", cwd=str(IOS_DIR))
    others = [
        x for x in st_all.stdout.splitlines()
        if x.strip() and not any(bf in x for bf in bumped_files)
    ]
    if others:
        warn(f"工作区还有 {len(others)} 个文件没提交",
             f"本次只提交 {', '.join(bumped_files)}，这些留在工作区，不影响构建")

    r = subprocess.run(["git", "push", "origin", "HEAD"], capture_output=True,
                       text=True, errors="replace", cwd=str(IOS_DIR))
    if r.returncode != 0:
        bad("推送失败", r.stderr.strip()[:200])
        return 1
    ok("已推送")

    # 3. 触发（ios.yml 只手动触发，push 不会自动上传）
    rc, out, err = gh("workflow", "run", "ios.yml", "--ref", "main")
    if rc != 0:
        bad("触发流水线失败", err.strip()[:200])
        return 1
    ok("流水线已触发")

    run_id = None
    for _ in range(20):
        time.sleep(3)
        rc, out, _ = gh("run", "list", "--workflow=ios.yml", "--limit", "1",
                        "--json", "databaseId,status")
        if rc == 0 and out.strip():
            try:
                run_id = json.loads(out)[0]["databaseId"]
                break
            except Exception:
                pass
    if not run_id:
        warn("没拿到 run id，去网页看进度", "Actions → iOS 构建并上传 TestFlight")
        return 1

    # 4. 等结果：交给 gh 自己盯
    note(f"run {run_id}，约 4 分钟")
    print()
    wr = subprocess.run(["gh", "run", "watch", str(run_id), "--exit-status", "--interval", "15"],
                        cwd=str(IOS_DIR))
    if wr.returncode != 0:
        bad("构建失败或被取消")
        note(f"看日志：gh run view {run_id} --log-failed")
        return 1
    ok("构建并上传成功")

    # 5. 挂进内部测试组
    print()
    h("分发")
    gid, gname = tf.ensure_internal_group(aa, token, app["id"])
    target = tf.wait_for_build(aa, token, app["id"], want=new)
    ver = target["attributes"]["version"]
    tf.ensure_build_attached(aa, token, gid, app["id"], want=ver)
    tf.ensure_self_in_group(aa, token, gid)
    tf.ensure_localizations(aa, token, app["id"], target["id"], args.feedback_email,
                            args.cfg.get("testflightDescription"),
                            args.cfg.get("testflightWhatsNew"))

    print(f"\n{C.G}完成。{C.X} build {ver} 已进入内部组「{gname}」。")
    print("iPhone 打开 TestFlight 就能装，通常几分钟内可见。")
    return 0


# ------------------------------------------------------------------ 依赖

DEPS = [
    ("cryptography", "import cryptography", True,
     "证书申请与 API 鉴权（CSR / ES256 JWT）"),
    ("pillow", "from PIL import Image", False,
     "生成 App 图标（可选，你有自己的 PNG 就不用装）"),
]


def check_dep(import_stmt):
    try:
        exec(import_stmt, {})
        return True
    except Exception:
        return False


def cmd_deps(args):
    """检查并安装依赖。"""
    print()
    missing = []
    for name, stmt, required, why in DEPS:
        has = check_dep(stmt)
        tag = "必需" if required else "可选"
        if has:
            ok(f"{name}（{tag}）", why)
        else:
            warn(f"{name} 没装（{tag}）", why)
            missing.append((name, required))

    print()
    if not missing:
        print(f"{C.G}依赖齐了。{C.X}")
        return 0

    to_install = [n for n, req in missing if req or args.install_optional]
    if not to_install:
        print(f"{C.Y}只是缺可选的包，不影响发版。{C.X}")
        print(f"  要装的话：{sys.executable} -m pip install pillow")
        return 0

    cmd = [sys.executable, "-m", "pip", "install"] + to_install
    print(f"{C.D}将执行：{' '.join(cmd)}{C.X}")

    if args.dry_run:
        print(f"{C.D}dry-run，没有真的装。{C.X}")
        return 0

    if not args.yes:
        if not sys.stdin.isatty():
            print(f"\n{C.Y}非交互环境，没有自动安装。请手动执行上面的命令。{C.X}")
            return 1
        ans = input("现在安装吗？[Y/n] ").strip().lower()
        if ans not in ("", "y", "yes"):
            print(f"\n{C.Y}没装。需要的时候跑 `ship.py deps --yes`。{C.X}")
            return 1

    rc = subprocess.call(cmd)
    if rc != 0:
        bad("安装失败")
        note("常见原因：没联网、公司代理、或 pip 版本太旧")
        note(f"可以先试 {sys.executable} -m ensurepip --upgrade")
        return 1

    print()
    still = [name for name, stmt, _req, _why in DEPS
             if name in to_install and not check_dep(stmt)]
    if still:
        bad(f"装完了还是找不到：{', '.join(still)}")
        note(f"确认装的时候用的是这个解释器：{sys.executable}")
        return 1
    print(f"{C.G}装好了，现在可以跑 `ship.py setup`。{C.X}")
    return 0


# ------------------------------------------------------------------ logs

LOG_HINTS = [
    ("CFBundleIconName",
     "asset catalog 没编进包：工程里要有 ASSETCATALOG_COMPILER_APPICON_NAME = AppIcon"),
    ("90713", "同上，最终原因是 Info.plist 里没有 CFBundleIconName"),
    ("90022", "缺 1024×1024 / 120×120 图标，或者图标带 alpha 透明通道（png 必须不透明）"),
    ("MAC verification failed",
     "p12 的加密算法 macOS 不认，得用 3DES + SHA1（docs/pitfalls.md 第 1 条）"),
    ("bundle version must be higher",
     "build 号撞了：CURRENT_PROJECT_VERSION 要大于线上已有的最新号"),
    ("No profiles for", "描述文件没匹配上这个 Bundle ID，重跑 `ship.py setup`"),
    ("doesn't include signing certificate", "描述文件里缺这张证书，得重新生成 profile"),
    ("Couldn't find app", "ASC 里没有这个 Bundle ID 对应的 App 记录，先手工建一个"),
    ("INVALID_STATE",
     "CFBundleShortVersionString 与 ASC 里已有的版本对不上（看 MARKETING_VERSION）"),
    ("Authentication failed", "API Key 被拒：确认是团队密钥，且 Key ID / Issuer ID 没抄错"),
]


def _strip_ansi(s):
    """去掉 ANSI 颜色码（含真实 ESC 字节与字面 ^[ 转义序列）。"""
    s = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", s)
    s = re.sub(r"\^\[\[[0-9;?]*[ -/]*[@-~]", "", s)
    return s


def _strip_ts(rest):
    """gh 日志每行是 `<ISO 时间戳> <内容>`，时间戳固定以 Z + 空格结束。"""
    m = re.match(r"\d{4}-\d{2}-\d{2}T[\d:.]+Z\s(.*)$", rest)
    return m.group(1) if m else rest


def _parse_run_log(text):
    """切成 [(job, step, 内容)]。"""
    rows = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 2)
        if len(parts) == 3:
            job, step, body = parts[0].strip(), parts[1].strip(), parts[2]
        elif len(parts) == 2:
            job, step, body = parts[0].strip(), "", parts[1]
        else:
            job, step, body = "", "", line
        body = _strip_ansi(_strip_ts(body)).rstrip()
        if not body.strip():
            continue
        rows.append((job, step, body))
    return rows


def cmd_logs(args):
    """把一次失败的日志从几百行里挑出有用的部分（支持 --json 结构化输出）。"""
    as_json = getattr(args, "json", False)
    want_run = (args.run_id or "").strip()
    runs = []

    if not want_run:
        rc, out, err = gh("run", "list", "--workflow=ios.yml", "--limit", "10",
                          "--json", "databaseId,conclusion,status,createdAt")
        if rc == 127:
            if as_json:
                print(json.dumps({"ok": False, "error": "没装 gh CLI"}, ensure_ascii=False, indent=2))
                return 1
            bad("没装 gh CLI", "从 https://cli.github.com 装一个，然后 gh auth login")
            return 1
        if rc != 0:
            err_txt = (err or out).strip()[:200]
            if as_json:
                print(json.dumps({"ok": False, "error": f"读不到流水线列表：{err_txt}"}, ensure_ascii=False, indent=2))
                return 1
            bad("读不到流水线列表", err_txt)
            return 1
        try:
            runs = json.loads(out or "[]")
        except Exception:
            runs = []
        if not runs:
            if as_json:
                print(json.dumps({"ok": True, "runId": None, "conclusion": None, "totalLines": 0, "hits": [], "lines": []}, ensure_ascii=False, indent=2))
                return 0
            note("还没有 ios.yml 的运行记录。第一次发版跑 `ship.py release`。")
            return 0
        failed = [r for r in runs if r.get("conclusion") == "failure"]
        target = failed[0] if failed else runs[0]
        run_id = str(target["databaseId"])
        conclusion = target.get("conclusion") or target.get("status") or "?"
    else:
        run_id = want_run
        conclusion = "?"

    if not as_json:
        h(f"流水线 {run_id}（{conclusion}）")

    if conclusion == "success" and not args.all:
        if as_json:
            print(json.dumps({"ok": True, "runId": run_id, "conclusion": conclusion, "totalLines": 0, "hits": [], "lines": []}, ensure_ascii=False, indent=2))
            return 0
        ok("这次是成功的，没有失败日志")
        note("想看完整输出加 --all；指定某一次用 --run <id>")
        return 0

    if args.all:
        rc, out, err = gh("run", "view", run_id, "--log")
    else:
        rc, out, err = gh("run", "view", run_id, "--log-failed")
    if rc != 0:
        err_txt = (err or out).strip()[:200]
        if as_json:
            print(json.dumps({"ok": False, "runId": run_id, "error": f"取不到日志（gh 返回 {rc}）：{err_txt}"}, ensure_ascii=False, indent=2))
            return 1
        bad(f"取不到日志（gh 返回 {rc}）", err_txt)
        note("运行还没结束的话，用 `gh run watch <id>` 盯着，结束后再跑这条")
        return 1

    rows = _parse_run_log(out)
    if not rows:
        if as_json:
            print(json.dumps({"ok": True, "runId": run_id, "conclusion": conclusion, "totalLines": 0, "hits": [], "lines": []}, ensure_ascii=False, indent=2))
            return 0
        note("这次运行没有输出。")
        return 0

    hits = []
    hit_span = []
    seen_hint = set()
    seen_idx = set()
    for idx, (_job, step, text) in enumerate(rows if not args.no_hints else []):
        low = text.lower()
        for sig, hint in LOG_HINTS:
            if sig.lower() in low:
                if hint not in seen_hint:
                    seen_hint.add(hint)
                    hits.append((sig, hint, step))
                for k in range(max(0, idx - 6), min(len(rows), idx + 4)):
                    if k not in seen_idx:
                        seen_idx.add(k)
                        hit_span.append(k)
                break

    if hit_span:
        hit_span.sort()
        if len(hit_span) > 80:
            hit_span = hit_span[:80]
        show_idx = hit_span
        shown = [rows[k] for k in hit_span]
    else:
        total = len(rows)
        tail_n = total if args.tail <= 0 else min(args.tail, total)
        show_idx = list(range(total - len(rows[-tail_n:]), total)) if tail_n else []
        shown = rows[-tail_n:]

    if as_json:
        payload = {
            "ok": True,
            "runId": run_id,
            "conclusion": conclusion,
            "totalLines": len(rows),
            "hits": [
                {"signature": sig, "hint": hint, "step": step}
                for sig, hint, step in hits
            ],
            "lines": [
                {"index": show_idx[i], "job": job, "step": step, "text": text}
                for i, (job, step, text) in enumerate(shown)
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if hits:
        print()
        for sig, hint, step in hits:
            print(f"  {C.Y}>>{C.X} 命中 {C.B}{sig}{C.X}：{hint}")
            if step:
                print(f"     {C.D}在步骤「{step}」{C.X}")

    steps = {step for _j, step, _t in shown if step}
    single_step = steps.pop() if len(steps) == 1 else ""

    print()
    if hit_span:
        h(f"命中位置附近 {len(shown)} 行" + (f"（「{single_step}」）" if single_step else ""))
    else:
        h(f"最后 {len(shown)} 行" + (f"（全部来自「{single_step}」）" if single_step else ""))

    prev = None
    for i, (_job, step, text) in enumerate(shown):
        if prev is not None and show_idx[i] != prev + 1:
            print(f"  {C.D}...{C.X}")
        prev = show_idx[i]
        prefix = ""
        if step and not single_step and not text.startswith(step):
            prefix = f"{C.D}{step[:14]:<14}{C.X} "
        print(f"  {prefix}{text}")

    print()
    if hit_span:
        note(f"共 {len(rows)} 行，只显示命中的那几处。看全末尾 60 行：ship.py logs --tail 60 --no-hints")
    else:
        note(f"共 {len(rows)} 行，只显示末尾 {len(shown)} 行。看全部：ship.py logs --tail 0")
    return 0


# ------------------------------------------------------------------ 入口

def main():
    ap = argparse.ArgumentParser(
        description="没有 Mac 也能把 iOS App 发到 TestFlight",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""示例：
  ship.py rename --app-name PhotoHelper --bundle-id com.you.photohelper
  ship.py doctor
  ship.py doctor --json
  ship.py setup --derive-key
  ship.py setup --reuse-cert ../old/cert
  ship.py cert-export --out ./cert-bundle
  ship.py icp-info
  ship.py secrets
  ship.py upload ./MyApp.ipa --attach
  ship.py release
""",
    )
    ap.add_argument("action",
                    choices=["new", "doctor", "setup", "cert-export", "icp-info", "secrets",
                             "upload", "release", "status", "init", "deps", "rename", "logs"],
                    help="要做什么")
    ap.add_argument("target", nargs="?", default="",
                    help="new 的目标目录名 / upload 的 .ipa 路径 / cert-export 的导出目录 / icp-info 的证书或 IPA 路径")
    ap.add_argument("--app-name", default="", help="工程名（rename / new 用，字母数字下划线）")
    ap.add_argument("--bundle-id", default="", help="不填就从 project.yml / *.xcodeproj / ship.config.json 推断")
    ap.add_argument("--profile", default="", help="描述文件名，默认 <scheme> AppStore")
    ap.add_argument("--p8", default="")
    ap.add_argument("--key-id", default="")
    ap.add_argument("--issuer", default="")
    ap.add_argument("--cert-dir", default="", metavar="DIR",
                    help="证书材料目录（含 secrets.txt / distribution.*），默认 tools/cert")
    ap.add_argument("--cer", default="", metavar="FILE",
                    help="icp-info 时指定 .cer 证书文件路径")
    ap.add_argument("--p12", default="", metavar="FILE",
                    help="icp-info 时指定 .p12 证书文件路径")
    ap.add_argument("--p12-password", dest="p12_password", default="", metavar="PASS",
                    help="icp-info 读取外部 .p12 时的密码（默认自动读 secrets.txt）")
    ap.add_argument("--reuse-cert", default="", metavar="DIR",
                    help="复用已有证书目录（含 distribution.key / distribution.cer）")
    ap.add_argument("--derive-key", action="store_true",
                    help="setup 时从 .p8 通过 HMAC-DRBG(SHA-256) 确定性派生 RSA-2048 私钥并自动匹配线上证书")
    ap.add_argument("--out", dest="export_out", default="", metavar="DIR",
                    help="cert-export 的输出目录（默认 ./cert-export）或 icp-info 保存文本路径")
    ap.add_argument("--ipa", default="", metavar="FILE",
                    help="upload 时的 .ipa 文件路径（也可直接作为位置参数传入）")
    ap.add_argument("--attach", action="store_true",
                    help="upload 完成后自动等待 VALID 并挂入内部测试组")
    ap.add_argument("--json", action="store_true",
                    help="doctor / status / logs / cert-export / icp-info / upload 输出结构化 JSON")
    ap.add_argument("--force", action="store_true", help="setup / init / new 时强制重新生成或覆盖")
    ap.add_argument("--yes", "-y", action="store_true", help="release / deps 时跳过确认")
    ap.add_argument("--dry-run", action="store_true", help="secrets / deps / rename 时只打印不执行")
    ap.add_argument("--install-optional", action="store_true",
                    help="deps 时连可选的 Pillow 一起装")
    ap.add_argument("--feedback-email", default="",
                    help="TestFlight 反馈邮箱，默认取 ship.config.json 或 noreply@example.com")
    ap.add_argument("--run", dest="run_id", default="", metavar="ID",
                    help="logs 时指定 run id，默认看最近一次失败")
    ap.add_argument("--tail", type=int, default=60, metavar="N",
                    help="logs 显示末尾多少行，0 表示全部（默认 60）")
    ap.add_argument("--all", action="store_true",
                    help="logs 时取完整日志，而不只是失败步骤")
    ap.add_argument("--no-hints", dest="no_hints", action="store_true",
                    help="logs 时不按已知报错挑行，直接输末尾 N 行")
    args = ap.parse_args()

    # ---------- new：从 template 建一个新项目，只在仓库里跑
    if args.action == "new":
        return cmd_new(args)

    # ---------- deps：查/装依赖，不碰项目配置
    if args.action == "deps":
        return cmd_deps(args)

    # ---------- logs：只读流水线日志，不碰本地配置
    if args.action == "logs":
        return cmd_logs(args)

    # ---------- init：生成样板配置（同时支持 project.yml 与 *.xcodeproj）
    if args.action == "init":
        target = IOS_DIR / "ship.config.json"
        if target.exists() and not args.force:
            warn(f"{target} 已存在", "要覆盖加 --force")
            return 1
        _, filled = sc.write_example(target, IOS_DIR)
        ok(f"已生成 {target}")
        if filled:
            src_hint = "project.yml" if (IOS_DIR / "project.yml").exists() else "*.xcodeproj"
            note(f"已从 {src_hint} 自动填好：{', '.join(filled)}")
        note("其余字段可留空：teamId 从 secrets.txt 兜底，TestFlight 文案有通用默认值")
        note("改完跑 `ship.py doctor` 看还缺什么")
        return 0

    # rename 专门改模板生成的 project.yml + workflow
    if args.action == "rename":
        if not (IOS_DIR / "project.yml").exists():
            print(f"\n{C.R}rename 需要当前目录下有 project.yml。{C.X}\n")
            print(f"  当前位置：{HERE}")
            print(f"  期望有：  {IOS_DIR / 'project.yml'}")
            return 1

    # doctor / release 支持 project.yml、现成 *.xcodeproj（含 ios/、app/ios/App/ 等）或 ship.config.json
    if args.action in ("doctor", "release"):
        if not _has_ios_project(IOS_DIR):
            if args.action == "doctor" and args.json:
                print(json.dumps({
                    "ok": False,
                    "exitCode": 1,
                    "blockers": [{
                        "group": 0,
                        "message": f"未找到 iOS 工程文件（期望有 {IOS_DIR / 'project.yml'} 或 *.xcodeproj）",
                        "detail": str(IOS_DIR),
                        "fix": "把 tools/ 放进含 project.yml 或 *.xcodeproj 的工程目录下运行，或先跑 `ship.py init`",
                    }],
                    "warnings": [],
                    "checks": [],
                }, ensure_ascii=False, indent=2))
                return 1
            print(f"\n{C.R}这个脚本得放在 iOS 项目的 tools/ 目录下（或在工程目录调用 ios-ship）。{C.X}\n")
            print(f"  当前位置：{HERE}")
            print(f"  期望有：  {IOS_DIR / 'project.yml'}（或现成 *.xcodeproj）")
            print()
            print("  正确用法是把 tools/ 整个复制进项目：")
            print("    <你的iOS项目>/")
            print("      project.yml（或 *.xcodeproj / ios/Runner.xcodeproj / app/ios/App/App.xcodeproj）")
            print("      .github/workflows/ios.yml")
            print("      tools/          ← 这些脚本放这儿")
            print()
            print("  只是想配置证书或直传 IPA 的话，`setup`、`secrets`、`upload` 不需要工程文件，可以直接跑。")
            return 1

    # ---------- 统一加载配置：命令行 > ship.config.json > project.yml > *.xcodeproj 推断
    args._raw_cli_bundle_id = args.bundle_id
    cfg = sc.load(IOS_DIR, {"bundleId": args.bundle_id, "profileName": args.profile})

    if args.action in ("doctor", "release", "status"):
        missing = sc.validate(cfg)
    elif args.action == "setup":
        missing = [] if (cfg.get("bundleId") and not sc.has_unresolved_var(cfg.get("bundleId"))) else ["bundleId"]
    else:
        # secrets / cert-export / icp-info / upload 都不强制要求本地工程配置
        missing = []

    if missing:
        unresolved = sc.find_unresolved_fields(cfg)
        err_msg = f"缺关键配置：{', '.join(missing)}"
        fix_msg = "跑 `ship.py init` 生成 ship.config.json，或传 --bundle-id com.example.myapp"
        if unresolved:
            pairs = ", ".join(f"{k}={v}" for k, v in unresolved.items())
            err_msg = f"关键配置含未展开的环境变量占位符：{pairs}"
            fix_msg = (
                "工程文件使用了环境变量占位（如 ${BUNDLE_ID_PREFIX}），任选一种方式补齐：\n"
                "  1. 在 ship.config.json 中填入真实的 bundleId\n"
                "  2. 设置环境变量（例如 BUNDLE_ID_PREFIX=com.yourname.app）或在 .env 中定义\n"
                "  3. 命令行直接传：--bundle-id com.yourname.app"
            )
        if args.json:
            print(json.dumps({
                "ok": False,
                "exitCode": 1,
                "error": err_msg,
                "missing": missing,
                "unresolved": unresolved,
                "blockers": [{
                    "group": 0,
                    "message": err_msg,
                    "detail": sc.describe(cfg),
                    "fix": fix_msg,
                }],
                "warnings": [],
                "checks": [],
            }, ensure_ascii=False, indent=2))
            return 1
        print(f"\n{C.R}{err_msg}{C.X}\n")
        for ln in fix_msg.splitlines():
            print(f"  {ln}")
        print()
        print(f"  当前的推断结果：{sc.describe(cfg)}")
        return 1

    args.bundle_id = cfg.get("bundleId") or ""
    args.profile = cfg.get("profileName") or ""
    args.cfg = cfg
    args.feedback_email = (args.feedback_email or cfg.get("feedbackEmail")
                           or "noreply@example.com")

    if args.action in ("setup", "release", "status", "upload") and not check_dep("import cryptography"):
        if args.json:
            print(json.dumps({
                "ok": False,
                "exitCode": 1,
                "error": "缺 python 包 cryptography（请先运行 `python tools/ship.py deps`）",
            }, ensure_ascii=False, indent=2))
            return 1
        print(f"\n{C.R}缺 python 包 cryptography{C.X}\n")
        print("  跑 `python tools/ship.py deps` 装上。")
        print("  它负责生成 CSR 和签 ES256 JWT，这几条命令都要用。")
        return 1

    if args.action == "doctor":
        return cmd_doctor(args)
    if args.action == "rename":
        return cmd_rename(args)
    if args.action == "setup":
        return cmd_setup(args)
    if args.action == "cert-export":
        return cmd_cert_export(args)
    if args.action == "icp-info":
        return cmd_icp_info(args)
    if args.action == "secrets":
        return cmd_secrets(args)
    if args.action == "upload":
        return cmd_upload(args)
    if args.action == "release":
        return cmd_release(args)
    if args.action == "status":
        token, _, err = api_token(args)
        if err:
            if args.json:
                print(json.dumps({"ok": False, "error": err}, ensure_ascii=False, indent=2))
                return 1
            bad(err)
            return 1
        tf.cmd_status(aa, token, tf.get_app(aa, token, args.bundle_id), as_json=args.json)
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
