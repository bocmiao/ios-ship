#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""TestFlight 分发与纯 Python IPA 直传收尾：确保二进制上传后手机真的能装上。

---

## 为什么需要这个

1. **跨平台直传 `.ipa`（ASC REST API v4.1+ `buildUploads`）**：
   不需要 Mac、不需要 Xcode / Transporter / Fastlane / Ruby，在 Windows / Linux / macOS
   上仅靠 Python 标准库 + `.p8` JWT 即可把任意已签名的 `.ipa` 分片直传到 App Store Connect：
     `POST /v1/buildUploads` → `POST /v1/buildUploadFiles` → 分片 `PUT` → `PATCH uploaded=true`

2. **TestFlight 内部组分发闭环**：
   上传到 TestFlight 成功、build 状态 `VALID`，**不代表手机上能看到它**。
   中间还差三步，全都在 App Store Connect 里，缺任何一步 TestFlight 里都是空的：
     - App 要有一个**内部测试组**（`betaGroup`，`isInternalGroup = true`）
     - 这个 build 要**分配进**那个组
     - 你自己的 Apple ID 要**在组里**

## 用法

    python testflight.py status                  # 只读，看现在到底缺哪一环（支持 --json）
    python testflight.py attach                  # 补齐：建组 / 挂 build / 加自己
    python testflight.py upload MyApp.ipa        # 纯 Python 直传 .ipa（加 --attach 自动等 VALID 并入组）
"""

import argparse
import hashlib
import importlib.util
import json
import os
import plistlib
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


# ---------------------------------------------------------------- 借 apple-auto

def load_apple_auto():
    """把 apple-auto.py 当模块加载，复用它的 JWT / HTTP / p8 查找。"""
    path = HERE / "apple-auto.py"
    if not path.exists():
        sys.exit(f"找不到 {path}，它和本脚本必须在同一目录。")
    spec = importlib.util.spec_from_file_location("apple_auto", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["apple_auto"] = mod
    spec.loader.exec_module(mod)
    return mod


def read_secrets(cert_dir=None):
    """读 secrets.txt。找不到就返回空字典，让参数兜底。"""
    cands = []
    if cert_dir:
        cands.append(Path(cert_dir) / "secrets.txt")
    cands += [
        HERE / "cert" / "secrets.txt",        # apple-auto.py 默认输出位置
        HERE.parent / "cert" / "secrets.txt",  # ios/cert
        HERE / "secrets.txt",
    ]
    for cand in cands:
        if cand.exists():
            out = {}
            for line in cand.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
            return out
    return {}


def resolve_p8_path(aa, p8_arg="", secrets=None, cert_dir=None):
    """统一解析可用的 .p8 路径，返回 (p8_path_str, error_reason)。

    正确解包 aa.find_p8() 返回的 list[str]，并同时兼容环境变量 / secrets.txt
    中的原始 PEM 文本与 Base64 编码字符串（ASC_KEY_CONTENT / ASC_KEY_P8）。
    """
    secrets = secrets or {}
    if p8_arg:
        p = Path(p8_arg)
        return (str(p), None) if p.is_file() else (None, f"--p8 指向的文件不存在：{p}")

    search_dirs = []
    if cert_dir:
        search_dirs.extend([Path(cert_dir), Path(cert_dir).parent])
    search_dirs.extend([HERE / "cert", HERE.parent / "cert"])
    for d in search_dirs:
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
        or secrets.get("ASC_KEY_CONTENT")
        or secrets.get("ASC_KEY_P8")
        or ""
    )
    if raw_key:
        decode_fn = getattr(aa, "decode_p8_text", None)
        pem_bytes = decode_fn(raw_key) if decode_fn else None
        if pem_bytes is None:
            import base64
            try:
                cand = base64.b64decode(raw_key)
                if b"PRIVATE KEY" in cand:
                    pem_bytes = cand
            except Exception:
                if "PRIVATE KEY" in raw_key:
                    pem_bytes = raw_key.encode("utf-8")
        if pem_bytes:
            fd, tmp = tempfile.mkstemp(prefix="AuthKey_", suffix=".p8")
            with os.fdopen(fd, "wb") as f:
                f.write(pem_bytes)
            try:
                os.chmod(tmp, 0o600)
            except Exception:
                pass
            return tmp, None

    return None, "找不到 AuthKey_*.p8，环境变量与 secrets.txt 里也没有可用的 ASC_KEY_CONTENT"


# ---------------------------------------------------------------- .ipa 解析与 buildUploads 纯 Python 直传

def extract_ipa_info(ipa_path):
    """从 .ipa 压缩包内的 Payload/<App>.app/Info.plist 提取构建元数据。

    兼容 XML 与二进制 bplist00 格式（Python 3.9+ 标准库 plistlib 原生支持）。
    返回 dict: {
      "bundleId", "shortVersion", "buildVersion", "appName", "appBundleName", "minOSVersion"
    }
    """
    ipa_file = Path(ipa_path)
    if not ipa_file.is_file():
        raise FileNotFoundError(f"找不到 IPA 文件：{ipa_file}")

    top_info_re = re.compile(r"^Payload/([^/]+\.app)/Info\.plist$")
    try:
        with zipfile.ZipFile(ipa_file, "r") as zf:
            matched_entry = None
            app_bundle_name = ""
            for name in zf.namelist():
                norm = name.replace("\\", "/")
                m = top_info_re.match(norm)
                if m:
                    matched_entry = name
                    app_bundle_name = m.group(1)
                    break
            if not matched_entry:
                raise ValueError(f"{ipa_file.name} 不是标准 IPA：未找到 Payload/*.app/Info.plist")
            raw_plist = zf.read(matched_entry)
    except zipfile.BadZipFile as e:
        raise ValueError(f"{ipa_file.name} 不是有效的 ZIP/IPA 压缩包：{e}") from e

    pl = plistlib.loads(raw_plist)
    if not isinstance(pl, dict):
        raise ValueError("Payload/*.app/Info.plist 内容格式异常")

    bundle_id = str(pl.get("CFBundleIdentifier") or "").strip()
    short_ver = str(pl.get("CFBundleShortVersionString") or "").strip()
    build_ver = str(pl.get("CFBundleVersion") or "").strip()
    app_name = str(pl.get("CFBundleDisplayName") or pl.get("CFBundleName") or "").strip()
    min_os = str(pl.get("MinimumOSVersion") or "").strip()

    missing = []
    if not bundle_id:
        missing.append("CFBundleIdentifier")
    if not short_ver:
        missing.append("CFBundleShortVersionString")
    if not build_ver:
        missing.append("CFBundleVersion")
    if missing:
        raise ValueError(f"IPA 内 Info.plist 缺少关键字段：{', '.join(missing)}")

    return {
        "bundleId": bundle_id,
        "shortVersion": short_ver,
        "buildVersion": build_ver,
        "appName": app_name or app_bundle_name.rsplit(".app", 1)[0],
        "appBundleName": app_bundle_name,
        "minOSVersion": min_os,
    }


def _compute_file_hashes(path):
    """流式计算文件的大小与 SHA-256 / MD5 校验和。"""
    sha256 = hashlib.sha256()
    md5 = hashlib.md5()
    size = 0
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            sha256.update(chunk)
            md5.update(chunk)
    return size, sha256.hexdigest(), md5.hexdigest()


def _default_put_chunk(method, url, data_bytes, headers):
    """向 Apple 预签名 uploadOperation URL 上传单个二进制分片（带 3 次瞬态重试）。"""
    req_headers = dict(headers or {})
    req_headers.setdefault("Content-Length", str(len(data_bytes)))
    last_err = None
    for attempt in range(3):
        req = urllib.request.Request(url, data=data_bytes, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                resp.read()
                return resp.status
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            last_err = RuntimeError(f"分片上传失败 HTTP {e.code}：{body}")
            if e.code < 500 and e.code != 429:
                raise last_err from e
        except urllib.error.URLError as e:
            last_err = RuntimeError(f"分片上传网络错误：{e.reason}")
        if attempt < 2:
            time.sleep(2 * (attempt + 1))
    raise last_err


def upload_ipa(aa, token, ipa_path, bundle_id="", platform="IOS",
               api_fn=None, put_chunk_fn=None, quiet=False):
    """使用 Apple App Store Connect REST API v4.1+ `buildUploads` 上传 .ipa。

    完整四步：
      1. POST /v1/buildUploads          创建上传会话
      2. POST /v1/buildUploadFiles      声明文件字节数，获取预签名分片 uploadOperations
      3. PUT  <uploadOperation.url>     按 offset/length 上传全部分片
      4. PATCH /v1/buildUploadFiles/{id} 提交 uploaded=true 与 SHA_256 校验和

    api_fn / put_chunk_fn 支持依赖注入，便于离线单元测试完整模拟多段分片协议。
    """
    call_api = api_fn or (lambda method, path, tok, body=None: aa.api(method, path, tok, body))
    send_chunk = put_chunk_fn or _default_put_chunk

    ipa_file = Path(ipa_path)
    meta = extract_ipa_info(ipa_file)
    effective_bundle_id = (bundle_id or meta["bundleId"]).strip()
    short_ver = meta["shortVersion"]
    build_ver = meta["buildVersion"]
    file_size, sha256_hex, md5_hex = _compute_file_hashes(ipa_file)

    def _log(msg):
        if not quiet:
            print(msg)

    _log(f"  IPA 解析：{meta['appName']} ({effective_bundle_id}) "
         f"版本 {short_ver} (build {build_ver}) · {file_size:,} 字节")

    # 0. 查找 App 记录 ID
    st, app_resp = call_api("GET", f"/v1/apps?filter[bundleId]={effective_bundle_id}", token, None)
    if st >= 300:
        raise RuntimeError(f"查询 App 记录失败（HTTP {st}）：{aa.api_err(app_resp)}")
    apps = app_resp.get("data") or []
    if not apps:
        raise RuntimeError(
            f"App Store Connect 里没有 Bundle ID 为 {effective_bundle_id} 的 App 记录；"
            f"请先在 appstoreconnect.apple.com 手动新建一次 App。"
        )
    app_obj = apps[0]
    app_id = app_obj["id"]

    # 1. POST /v1/buildUploads
    upload_req = {
        "data": {
            "type": "buildUploads",
            "attributes": {
                "cfBundleShortVersionString": short_ver,
                "cfBundleVersion": build_ver,
                "platform": platform,
            },
            "relationships": {
                "app": {
                    "data": {"type": "apps", "id": app_id}
                }
            },
        }
    }
    st, up_resp = call_api("POST", "/v1/buildUploads", token, upload_req)
    if st >= 300:
        err_msg = aa.api_err(up_resp)
        if st == 409 and "DUPLICATE" in json.dumps(up_resp):
            raise RuntimeError(
                f"build 号冲突（409）：版本 {short_ver} (build {build_ver}) 已经上传过，构建号不可重复使用。({err_msg})"
            )
        raise RuntimeError(f"创建 buildUpload 会话失败（HTTP {st}）：{err_msg}")

    upload_id = (up_resp.get("data") or {}).get("id")
    if not upload_id:
        raise RuntimeError("创建 buildUpload 成功但返回缺少 data.id")
    _log(f"  [1/4] 已创建上传会话 buildUpload={upload_id}")

    # 2. POST /v1/buildUploadFiles
    file_req = {
        "data": {
            "type": "buildUploadFiles",
            "attributes": {
                "assetType": "ASSET",
                "fileName": ipa_file.name,
                "fileSize": file_size,
                "uti": "com.apple.ipa",
            },
            "relationships": {
                "buildUpload": {
                    "data": {"type": "buildUploads", "id": upload_id}
                }
            },
        }
    }
    st, file_resp = call_api("POST", "/v1/buildUploadFiles", token, file_req)
    if st >= 300:
        raise RuntimeError(f"预约上传文件失败（HTTP {st}）：{aa.api_err(file_resp)}")

    file_data = file_resp.get("data") or {}
    file_id = file_data.get("id")
    operations = (file_data.get("attributes") or {}).get("uploadOperations") or []
    if not file_id or not operations:
        raise RuntimeError("预约 buildUploadFiles 返回缺少 id 或 uploadOperations")
    _log(f"  [2/4] 获得 {len(operations)} 个预签名上传分片（fileId={file_id}）")

    # 3. 逐片 PUT 上传二进制内容
    uploaded_bytes = 0
    with open(ipa_file, "rb") as fp:
        for idx, op in enumerate(operations, 1):
            method = (op.get("method") or "PUT").upper()
            url = op["url"]
            offset = int(op.get("offset", 0))
            length = int(op.get("length", file_size - offset))
            headers = {}
            for h_item in (op.get("requestHeaders") or []):
                h_name = h_item.get("name")
                h_val = h_item.get("value")
                if h_name and h_val is not None:
                    headers[h_name] = str(h_val)

            fp.seek(offset)
            chunk = fp.read(length)
            if len(chunk) != length:
                raise RuntimeError(
                    f"读取分片 {idx} 字节数不符：期望 {length} 字节，实际 {len(chunk)} 字节（offset={offset}）"
                )
            send_chunk(method, url, chunk, headers)
            uploaded_bytes += len(chunk)
            _log(f"  [3/4] 已上传分片 {idx}/{len(operations)}（{uploaded_bytes:,}/{file_size:,} 字节）")

    # 4. PATCH /v1/buildUploadFiles/{id} 确认完成并提交 SHA-256 校验和
    commit_req = {
        "data": {
            "type": "buildUploadFiles",
            "id": file_id,
            "attributes": {
                "uploaded": True,
                "sourceFileChecksums": {
                    "file": {
                        "hash": sha256_hex,
                        "algorithm": "SHA_256",
                    }
                },
            },
        }
    }
    st, commit_resp = call_api("PATCH", f"/v1/buildUploadFiles/{file_id}", token, commit_req)
    if st >= 300:
        raise RuntimeError(f"确认上传完成失败（HTTP {st}）：{aa.api_err(commit_resp)}")

    _log(f"  [4/4] 上传已提交 Apple 处理（SHA-256: {sha256_hex[:16]}…）")
    return {
        "ok": True,
        "appId": app_id,
        "bundleId": effective_bundle_id,
        "appName": meta["appName"],
        "shortVersion": short_ver,
        "buildVersion": build_ver,
        "fileSize": file_size,
        "sha256": sha256_hex,
        "md5": md5_hex,
        "buildUploadId": upload_id,
        "buildUploadFileId": file_id,
        "chunksUploaded": len(operations),
    }


# ---------------------------------------------------------------- 读状态

def get_app(aa, token, bundle_id):
    st, r = aa.api("GET", f"/v1/apps?filter[bundleId]={bundle_id}", token)
    if st >= 300:
        sys.exit(f"查 App 失败：{aa.api_err(r)}")
    data = r.get("data", [])
    if not data:
        sys.exit(f"账号下没有 bundle id 为 {bundle_id} 的 App。")
    return data[0]


def list_builds(aa, token, app_id, limit=5):
    st, r = aa.api("GET", f"/v1/builds?filter[app]={app_id}&sort=-version&limit={limit}", token)
    if st >= 300:
        sys.exit(f"查 build 失败：{aa.api_err(r)}")
    return r.get("data", [])


def list_groups(aa, token, app_id):
    st, r = aa.api("GET", f"/v1/betaGroups?filter[app]={app_id}&limit=50", token)
    if st >= 300:
        sys.exit(f"查测试组失败：{aa.api_err(r)}")
    return r.get("data", [])


def group_detail(aa, token, group_id):
    st, r = aa.api("GET", f"/v1/betaGroups/{group_id}?include=builds,betaTesters", token)
    if st >= 300:
        return None, [], []
    builds = [x for x in r.get("included", []) if x["type"] == "builds"]
    testers = [x for x in r.get("included", []) if x["type"] == "betaTesters"]
    return r["data"], builds, testers


# ---------------------------------------------------------------- 补齐

def ensure_internal_group(aa, token, app_id):
    """返回内部组的 id。没有就建一个（显式带 isInternalGroup=true）。"""
    for g in list_groups(aa, token, app_id):
        if g["attributes"].get("isInternalGroup"):
            return g["id"], g["attributes"].get("name")

    body = {"data": {
        "type": "betaGroups",
        "attributes": {"name": "内部测试", "isInternalGroup": True},
        "relationships": {"app": {"data": {"type": "apps", "id": app_id}}},
    }}
    st, r = aa.api("POST", "/v1/betaGroups", token, body)
    if st >= 300:
        sys.exit(f"建内部组失败：{aa.api_err(r)}")
    g = r["data"]
    print(f"  已建内部组「{g['attributes']['name']}」id={g['id']}")
    return g["id"], g["attributes"]["name"]


def wait_for_build(aa, token, app_id, want=None, timeout=900, interval=15):
    """等 build 出现在列表里并变成 VALID，返回那条 build。"""
    deadline = time.time() + timeout
    last = None
    while True:
        builds = list_builds(aa, token, app_id, limit=10)
        target = None
        for b in builds:
            if want and b["attributes"]["version"] == str(want):
                target = b
                break
        if want is None:
            target = next((b for b in builds
                           if b["attributes"]["processingState"] == "VALID"), None)

        if target:
            ps = target["attributes"]["processingState"]
            if ps == "VALID":
                return target
            if ps in ("INVALID", "FAILED"):
                sys.exit(f"build {target['attributes']['version']} 处理失败：{ps}\n"
                         f"原因多半是图标缺失或 Info.plist 有问题，"
                         f"Apple 会给账号发一封说明邮件。")
            last = ps
        if time.time() >= deadline:
            sys.exit(f"等了 {timeout // 60} 分钟，build {want or '(最新)'} 仍未到 VALID"
                     f"（当前 {last or '列表里还没有'}）。\n"
                     f"过几分钟用 `testflight.py attach --build N` 补挂即可。")
        print(f"  等待 Apple 处理（{last or '尚未出现在 build 列表'}）…")
        time.sleep(interval)


def ensure_build_attached(aa, token, group_id, app_id, want=None):
    """把 build 挂到组里。want 是版本号字符串，None 表示最新的 VALID。"""
    builds = list_builds(aa, token, app_id, limit=10)
    if not builds:
        sys.exit("这个 App 一个 build 都没有，先把上传跑通。")

    target = None
    for b in builds:
        if want and b["attributes"]["version"] == str(want):
            target = b
            break
    if target is None:
        if want:
            sys.exit(f"找不到 build {want}。现有：{[b['attributes']['version'] for b in builds]}")
        target = next((b for b in builds if b["attributes"]["processingState"] == "VALID"), None)
        if target is None:
            sys.exit("没有处于 VALID 状态的 build（可能还在处理中，等几分钟再跑）。")

    ver = target["attributes"]["version"]
    st, r = aa.api("POST", f"/v1/betaGroups/{group_id}/relationships/builds", token,
                   {"data": [{"type": "builds", "id": target["id"]}]})
    if st >= 300 and st != 409:
        sys.exit(f"挂 build 失败：{aa.api_err(r)}")
    print(f"  build {ver} 已在组内" if st == 409 else f"  已把 build {ver} 挂进组")
    return ver


def ensure_self_in_group(aa, token, group_id):
    """把 Account Holder 加成内部测试员。"""
    st, r = aa.api("GET", "/v1/users?limit=20", token)
    if st >= 300:
        print(f"  查团队成员失败（{aa.api_err(r)}），跳过加测试员")
        return
    holder = None
    for u in r.get("data", []):
        if "ACCOUNT_HOLDER" in (u["attributes"].get("roles") or []):
            holder = u
            break
    if holder is None:
        print("  团队里没有 Account Holder，跳过")
        return

    a = holder["attributes"]
    my_email = a.get("username")

    _, _, testers = group_detail(aa, token, group_id)
    emails = [t["attributes"].get("email") for t in testers if t["attributes"].get("email")]
    if my_email and my_email in emails:
        print(f"  组内已有你（{my_email}）")
        return
    if emails:
        print(f"  组内有 {len(emails)} 个测试员但没有你（{my_email}），补上")

    body = {"data": {
        "type": "betaTesters",
        "attributes": {
            "email": my_email,
            "firstName": a.get("firstName") or "Test",
            "lastName": a.get("lastName") or "User",
        },
        "relationships": {"betaGroups": {"data": [{"type": "betaGroups", "id": group_id}]}},
    }}
    st, r = aa.api("POST", "/v1/betaTesters", token, body)
    if st >= 300:
        print(f"  加测试员失败：{aa.api_err(r)}")
        return
    print(f"  已把 {my_email} 加进内部组")


def ensure_localizations(aa, token, app_id, build_id, feedback_email,
                         description=None, whats_new=None):
    """补 TestFlight 里显示的两段文字（locale 固定使用 zh-Hans）。"""
    st, r = aa.api("GET", f"/v1/betaAppLocalizations?filter[app]={app_id}", token)
    if st < 300 and not r.get("data"):
        body = {"data": {
            "type": "betaAppLocalizations",
            "attributes": {
                "locale": "zh-Hans",
                "description": description or "内部测试版本，用于验证构建与安装流程。",
                "feedbackEmail": feedback_email,
            },
            "relationships": {"app": {"data": {"type": "apps", "id": app_id}}},
        }}
        st, r = aa.api("POST", "/v1/betaAppLocalizations", token, body)
        print("  已补 App 测试信息" + ("" if st < 300 else f"（失败：{aa.api_err(r)}）"))

    st, r = aa.api("GET", f"/v1/betaBuildLocalizations?filter[build]={build_id}", token)
    if st < 300 and not r.get("data"):
        body = {"data": {
            "type": "betaBuildLocalizations",
            "attributes": {
                "locale": "zh-Hans",
                "whatsNew": whats_new or "本次改动见仓库提交记录。",
            },
            "relationships": {"build": {"data": {"type": "builds", "id": build_id}}},
        }}
        st, r = aa.api("POST", "/v1/betaBuildLocalizations", token, body)
        print("  已补本次测试内容" + ("" if st < 300 else f"（失败：{aa.api_err(r)}）"))


# ---------------------------------------------------------------- 状态查询与动作

def collect_status(aa, token, app):
    """收集 TestFlight 状态为结构化 dict，供人类文本输出与 `--json` 共用。"""
    app_id = app["id"]
    a = app["attributes"]
    builds = list_builds(aa, token, app_id)
    build_items = []
    for b in builds[:5]:
        at = b["attributes"]
        build_items.append({
            "id": b.get("id"),
            "version": at.get("version"),
            "processingState": at.get("processingState"),
            "expirationDate": str(at.get("expirationDate") or "")[:10],
        })

    groups = list_groups(aa, token, app_id)
    internal = [g for g in groups if g["attributes"].get("isInternalGroup")]
    external = [g for g in groups if not g["attributes"].get("isInternalGroup")]

    internal_items = []
    for g in internal:
        _gd, gb, gt = group_detail(aa, token, g["id"])
        vers = [x["attributes"]["version"] for x in gb]
        mails = [x["attributes"].get("email") for x in gt if x["attributes"].get("email")]
        internal_items.append({
            "id": g["id"],
            "name": g["attributes"].get("name"),
            "builds": vers,
            "testers": mails,
        })

    external_items = [
        {"id": g["id"], "name": g["attributes"].get("name")}
        for g in external
    ]

    st, r = aa.api("GET", f"/v1/betaAppLocalizations?filter[app]={app_id}", token)
    has_loc = bool(r.get("data")) if st < 300 else False

    has_valid_attached = any(
        bool(grp["builds"]) and bool(grp["testers"])
        for grp in internal_items
    ) and any(b["processingState"] == "VALID" for b in build_items)

    return {
        "ok": True,
        "readyToInstall": has_valid_attached,
        "app": {
            "id": app_id,
            "name": a.get("name"),
            "bundleId": a.get("bundleId"),
        },
        "builds": build_items,
        "internalGroups": internal_items,
        "externalGroups": external_items,
        "hasBetaLocalization": has_loc,
    }


def cmd_status(aa, token, app, as_json=False):
    data = collect_status(aa, token, app)
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return data

    ok_tag = lambda b: "OK  " if b else "缺!!"
    a = data["app"]
    print(f"App：{a['name']}  ({a['bundleId']})\n")

    builds = data["builds"]
    print(f"[{ok_tag(bool(builds))}] build 数量 {len(builds)}")
    for b in builds:
        print(f"        build {str(b['version']):<4} {str(b['processingState']):<10} 过期 {b['expirationDate']}")

    internal = data["internalGroups"]
    external = data["externalGroups"]
    print(f"[{ok_tag(bool(internal))}] 内部测试组 {len(internal)} 个" +
          ("" if internal else "  ← 没有它，TestFlight 里什么都看不到"))
    for g in internal:
        print(f"        「{g['name']}」build={g['builds'] or '空'} 测试员={g['testers'] or '空'}")

    if external:
        print(f"[--] 外部测试组 {len(external)} 个（第一个 build 要过 Beta App Review）")
        for g in external:
            print(f"        「{g['name']}」")

    has_loc = data["hasBetaLocalization"]
    print(f"[{ok_tag(has_loc)}] TestFlight 测试信息{'：有' if has_loc else '  ← TestFlight 里会是空白'}")

    if internal and builds:
        print("\n结论：内部组齐了，打开 TestFlight 就能看到。")
    return data


def cmd_attach(aa, token, app, args):
    app_id = app["id"]
    print("1. 内部测试组")
    gid, gname = ensure_internal_group(aa, token, app_id)

    print("2. 等 Apple 处理 build")
    target = wait_for_build(aa, token, app_id, want=args.build)
    ver = target["attributes"]["version"]

    print("3. 挂 build")
    ensure_build_attached(aa, token, gid, app_id, want=ver)

    print("4. 测试员")
    ensure_self_in_group(aa, token, gid)

    print("5. TestFlight 文案")
    ensure_localizations(aa, token, app_id, target["id"], args.feedback_email,
                         args.description, args.whats_new)

    print(f"\n完成：build {ver} 已分配给内部组「{gname}」。")
    print("iPhone 打开 TestFlight，用同一个 Apple ID 登录，几分钟内应该能看到。")


def load_cfg():
    """读 shipconfig.load()。读不到就返回空字典，让参数兜底。"""
    try:
        spec = importlib.util.spec_from_file_location("sc_for_tf", HERE / "shipconfig.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        env_dir = os.environ.get("IOS_SHIP_PROJECT_DIR", "").strip()
        target_dir = Path(env_dir) if env_dir else HERE.parent
        return mod.load(target_dir)
    except Exception:
        return {}


def main():
    p = argparse.ArgumentParser(description="TestFlight 分发收尾与纯 Python IPA 直传")
    p.add_argument("action", choices=["status", "attach", "upload"])
    p.add_argument("ipa", nargs="?", default="", help="upload 时的 .ipa 文件路径")
    p.add_argument("--ipa", dest="ipa_opt", default="", help="upload 时的 .ipa 文件路径")
    p.add_argument("--attach", action="store_true", help="upload 完成后自动等待 VALID 并挂进内部测试组")
    p.add_argument("--json", action="store_true", help="输出结构化 JSON")
    p.add_argument("--bundle-id", default="",
                   help="不填就从 IPA / project.yml / *.xcodeproj / ship.config.json 推断")
    p.add_argument("--build", default=None, help="指定 build 号，默认取最新 VALID")
    p.add_argument("--p8", default=None, help="AuthKey_XXX.p8 路径，默认自动找")
    p.add_argument("--key-id", default=None)
    p.add_argument("--issuer", default=None)
    p.add_argument("--feedback-email", default=None)
    p.add_argument("--description", default="", help="TestFlight App 简介，默认取 ship.config.json")
    p.add_argument("--whats-new", default="", help="本次测试内容，默认取 ship.config.json")
    args = p.parse_args()

    aa = load_apple_auto()
    secrets = read_secrets()
    cfg = load_cfg()

    ipa_target = (args.ipa_opt or args.ipa or "").strip()
    if args.action == "upload":
        if not ipa_target:
            sys.exit("upload 需要指定 .ipa 文件路径，例如：python tools/testflight.py upload MyApp.ipa")
        if not args.bundle_id:
            try:
                args.bundle_id = extract_ipa_info(ipa_target)["bundleId"]
            except Exception as e:
                sys.exit(str(e))

    if not args.bundle_id:
        args.bundle_id = cfg.get("bundleId") or ""
    if not args.bundle_id:
        sys.exit("缺 --bundle-id；项目里也没有 project.yml / *.xcodeproj / ship.config.json 可推断。")

    issuer = args.issuer or os.environ.get("ASC_ISSUER_ID", "").strip() or secrets.get("ASC_ISSUER_ID")
    key_id = args.key_id or os.environ.get("ASC_KEY_ID", "").strip() or secrets.get("ASC_KEY_ID")
    p8_path, p8_err = resolve_p8_path(aa, args.p8, secrets)

    if not issuer:
        sys.exit("缺 Issuer ID。用 --issuer 传，或确认 cert/secrets.txt 里有 ASC_ISSUER_ID。")
    if not p8_path:
        sys.exit(p8_err or "找不到 .p8。用 --p8 指定，或放进 tools/cert 目录。")
    if not key_id:
        key_id = aa.infer_key_id(p8_path)
    if not key_id:
        sys.exit("缺 Key ID。用 --key-id 传，或把密钥命名为 AuthKey_XXXXXXXXXX.p8。")

    if not args.feedback_email:
        args.feedback_email = (cfg.get("feedbackEmail")
                               or secrets.get("ASC_FEEDBACK_EMAIL")
                               or "noreply@example.com")
    args.description = args.description or cfg.get("testflightDescription") or ""
    args.whats_new = args.whats_new or cfg.get("testflightWhatsNew") or ""

    token = aa.make_jwt(str(p8_path), key_id, issuer)

    if args.action == "upload":
        try:
            up_res = upload_ipa(aa, token, ipa_target, bundle_id=args.bundle_id, quiet=args.json)
        except Exception as e:
            if args.json:
                print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False, indent=2))
                sys.exit(1)
            sys.exit(f"上传失败：{e}")
        if args.attach:
            args.build = up_res["buildVersion"]
            app = get_app(aa, token, up_res["bundleId"])
            cmd_attach(aa, token, app, args)
            up_res["attached"] = True
        if args.json:
            print(json.dumps(up_res, ensure_ascii=False, indent=2))
        return

    app = get_app(aa, token, args.bundle_id)
    if args.action == "status":
        cmd_status(aa, token, app, as_json=args.json)
    else:
        cmd_attach(aa, token, app, args)


if __name__ == "__main__":
    main()
