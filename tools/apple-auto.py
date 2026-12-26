#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""用 App Store Connect API Key 自动搞定 iOS 发布证书、App ID、描述文件。

你手动只需做一件事：建 API Key。
（Apple 刻意不允许用 API 建 API Key，这一步没有绕过的办法。）

拿到 .p8 + Key ID + Issuer ID 之后，剩下全部由这个脚本完成：

  1. 本地生成（或从 .p8 确定性派生）RSA 2048 私钥 + CSR
  2. 上传 CSR 让 Apple 签成发布证书（或按公钥自动复用线上已有证书），下载 .cer
  3. 合成 .p12（3DES + SHA1，密码自动生成，随 secret 一起给你）
  4. 建 Bundle ID（已存在就复用）
  5. 建 App Store 描述文件，下载 .mobileprovision 并用 plistlib 本地核验内嵌权限
  6. 把 GitHub Secrets 打印出来并写进 cert/secrets.txt

用法：
  python apple-auto.py --p8 AuthKey_ABC12345.p8 --key-id ABC12345 --issuer-id 69a6de7c-xxxx-xxxx-xxxx-xxxxxxxxxxxx

可选参数：
  --bundle-id   不给就从 ship.config.json / project.yml / *.xcodeproj 推断
  --profile     描述文件名（不给就用 <app-name> AppStore）
  --out         默认 ./cert
  --derive-key  从 .p8 密钥通过 HMAC-DRBG(SHA-256) 确定性派生固定 RSA-2048 私钥，换机零备份复用既有证书
  --reuse-cert  复用已有目录里的 distribution.key + distribution.cer
  --check       只验证 API Key 是否有效，不创建任何东西
  --force       强制重新签证书（默认会复用 cert/ 里已有的）

不需要 openssl（仅在导出老 macOS 钥匙串兼容的 3DES .p12 时优先调用），不需要 Mac，不需要钥匙串访问。
"""

import argparse
import base64
import datetime as _dt
import hashlib
import hmac
import json
import os
import plistlib
import re
import secrets
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# 项目名。只影响显示文案和证书/p12 的友好名——Apple 签发时不看这些，
# 真正决定归属的是 Team ID。main() 一开始会按 --app-name 或工程文件重新赋值。
APP_NAME = "iOS App"

# Windows 控制台默认 GBK，中文会炸。强制 UTF-8。
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

API = os.environ.get("ASC_API_BASE") or "https://api.appstoreconnect.apple.com"
JWT_TTL = 900  # Apple 上限 20 分钟，留足余量取 15 分钟


# ---------------------------------------------------------------- 小工具

def die(msg, hint=None):
    print()
    print("  [X] " + msg)
    if hint:
        print()
        for line in hint.split("\n"):
            print("      " + line)
    print()
    sys.exit(1)


def ok(msg):
    print("  [OK] " + msg)


def info(msg):
    print("       " + msg)


def step(n, total, msg):
    print()
    print("  [" + str(n) + "/" + str(total) + "] " + msg)


def b64url(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def require_crypto():
    try:
        import cryptography  # noqa: F401
        return True
    except ImportError:
        die(
            "缺少 cryptography 这个库。",
            "装一下就好（只需一次）：\n"
            "  " + sys.executable + " -m pip install cryptography\n\n"
            "如果提示 pip 不存在，改用：\n"
            "  " + sys.executable + " -m ensurepip --upgrade",
        )


# ---------------------------------------------------------------- .p8 读取与标准化（兼容 PEM 原文 / \n 转义 / Base64）

def decode_p8_text(raw_input):
    """把各种形态的 .p8 输入（原始 PEM、单行 \\n 转义 PEM、整份 Base64 编码）还原为标准 PEM bytes。

    无效时返回 None，不抛异常，方便 resolve_p8 逐级兜底。
    """
    if raw_input is None:
        return None
    if isinstance(raw_input, bytes):
        try:
            text = raw_input.decode("utf-8")
        except UnicodeDecodeError:
            try:
                text = raw_input.decode("latin1")
            except Exception:
                return None
    else:
        text = str(raw_input)

    text = text.strip().replace("\\n", "\n").replace("\r\n", "\n").replace("\r", "\n")
    if not text:
        return None

    m = re.search(
        r"-----BEGIN ([A-Z ]*PRIVATE KEY)-----([\s\S]*?)-----END \1-----",
        text,
    )
    if m:
        label = m.group(1)
        body_b64 = re.sub(r"[^A-Za-z0-9+/=]", "", m.group(2))
        if not body_b64:
            return None
        try:
            der = base64.b64decode(body_b64, validate=True)
        except Exception:
            return None
        if len(der) < 32:
            return None
        wrapped = "\n".join(body_b64[i:i + 64] for i in range(0, len(body_b64), 64))
        return f"-----BEGIN {label}-----\n{wrapped}\n-----END {label}-----\n".encode("ascii")

    # 没有 PEM 头：可能是整份 .p8 文件的 Base64，或者裸 PKCS#8 DER 的 Base64
    compact = re.sub(r"\s+", "", text)
    if not compact or not re.match(r"^[A-Za-z0-9+/=]+$", compact):
        return None
    # 补齐可能缺失的 = 号
    padded = compact + ("=" * ((-len(compact)) % 4))
    try:
        decoded = base64.b64decode(padded, validate=False)
    except Exception:
        return None

    if b"BEGIN " in decoded and b"PRIVATE KEY" in decoded:
        return decode_p8_text(decoded)

    # 裸 PKCS#8 DER（以 SEQUENCE 0x30 开头且长度合理）
    if len(decoded) >= 64 and decoded[0] == 0x30:
        b64 = base64.b64encode(decoded).decode("ascii")
        wrapped = "\n".join(b64[i:i + 64] for i in range(0, len(b64), 64))
        return f"-----BEGIN PRIVATE KEY-----\n{wrapped}\n-----END PRIVATE KEY-----\n".encode("ascii")

    return None


def read_p8_pem_bytes(p8_path):
    """读取磁盘上的 .p8 文件（兼容文件里存了原始 PEM 或 Base64 编码的 .p8）。"""
    with open(p8_path, "rb") as f:
        raw = f.read()
    norm = decode_p8_text(raw)
    return norm if norm is not None else raw


# ---------------------------------------------------------------- 确定性派生 RSA-2048 私钥（源自 shade-lab HMAC-DRBG 算法）
# 注意：以下常数与步骤与 bocmiao/shade-lab 的 deriveSigningKey 逐字节对齐。
# 同一把 .p8 在任何平台、任何机器推导出的 RSA-2048 模数完全相同，切勿改动算法细节。

class HmacDrbg:
    """NIST SP 800-90A HMAC_DRBG (SHA-256)。"""

    def __init__(self, seed):
        self.K = b"\x00" * 32
        self.V = b"\x01" * 32
        self.update(seed)

    @staticmethod
    def _hmac(key, *parts):
        h = hmac.new(key, digestmod=hashlib.sha256)
        for p in parts:
            h.update(p)
        return h.digest()

    def update(self, data=b""):
        self.K = self._hmac(self.K, self.V, b"\x00", data)
        self.V = self._hmac(self.K, self.V)
        if data:
            self.K = self._hmac(self.K, self.V, b"\x01", data)
            self.V = self._hmac(self.K, self.V)

    def bytes(self, n):
        out = bytearray()
        while len(out) < n:
            self.V = self._hmac(self.K, self.V)
            out.extend(self.V)
        self.update()
        return bytes(out[:n])


_RSA_E = 65537


def _odd_primes_under(lim=20000):
    sieve = bytearray(lim)
    out = []
    for i in range(3, lim, 2):
        if not sieve[i]:
            out.append(i)
            for j in range(i * i, lim, 2 * i):
                sieve[j] = 1
    return out


_ODD_PRIMES = _odd_primes_under(20000)
_MR_BASES = (2,) + tuple(_ODD_PRIMES[:39])


def _mod_inv(a, m):
    r0, r1 = a % m, m
    s0, s1 = 1, 0
    while r1:
        q = r0 // r1
        r0, r1 = r1, r0 - q * r1
        s0, s1 = s1, s0 - q * s1
    if r0 != 1:
        raise ValueError("不可逆")
    return s0 % m


def _is_probable_prime(n):
    d = n - 1
    s = 0
    while (d & 1) == 0:
        d >>= 1
        s += 1
    for a in _MR_BASES:
        x = pow(a, d, n)
        if x == 1 or x == n - 1:
            continue
        for _ in range(1, s):
            x = (x * x) % n
            if x == n - 1:
                break
        else:
            return False
    return True


def _gen_prime(drbg, bits):
    nbytes = bits // 8
    while True:
        buf = bytearray(drbg.bytes(nbytes))
        buf[0] |= 0xC0
        buf[-1] |= 1
        base = int.from_bytes(buf, "big")
        rems = [base % p for p in _ODD_PRIMES]
        for delta in range(0, 1 << 16, 2):
            composite = False
            for idx, p in enumerate(_ODD_PRIMES):
                if (rems[idx] + delta) % p == 0:
                    composite = True
                    break
            if composite:
                continue
            c = base + delta
            if c.bit_length() != bits:
                break
            if (c - 1) % _RSA_E == 0:
                continue
            if _is_probable_prime(c):
                return c


def _der_len(n):
    if n < 128:
        return bytes([n])
    b = []
    while n:
        b.insert(0, n & 0xFF)
        n >>= 8
    return bytes([0x80 | len(b)] + b)


def _der_tlv(tag, body):
    return bytes([tag]) + _der_len(len(body)) + body


def _der_seq(parts):
    return _der_tlv(0x30, b"".join(parts))


def _der_int(v):
    if v == 0:
        return _der_tlv(0x02, b"\x00")
    length = (v.bit_length() + 7) // 8
    b = v.to_bytes(length, "big")
    if b[0] & 0x80:
        b = b"\x00" + b
    return _der_tlv(0x02, b)


def _read_asn1_tlv(buf, off):
    if off + 2 > len(buf):
        raise ValueError("ASN.1 截断")
    tag = buf[off]
    length = buf[off + 1]
    hl = 2
    if length & 0x80:
        nbytes = length & 0x7F
        if off + 2 + nbytes > len(buf):
            raise ValueError("ASN.1 长度截断")
        length = int.from_bytes(buf[off + 2:off + 2 + nbytes], "big")
        hl = 2 + nbytes
    end = off + hl + length
    if end > len(buf):
        raise ValueError("ASN.1 内容越界")
    return tag, off + hl, end


def extract_p8_ec_scalar(p8_pem_or_text):
    """纯标准库从 PKCS#8 (.p8) PEM/Base64 中提取 32 字节 P-256 私钥标量 d。"""
    pem = decode_p8_text(p8_pem_or_text)
    if not pem:
        raise ValueError("无效的 .p8 私钥文本")
    lines = [ln.strip() for ln in pem.decode("ascii").splitlines() if not ln.startswith("-----")]
    der = base64.b64decode("".join(lines))

    # PKCS#8 PrivateKeyInfo ::= SEQUENCE { version INTEGER, alg SEQUENCE, privateKey OCTET STRING }
    tag, body_off, end = _read_asn1_tlv(der, 0)
    if tag != 0x30:
        raise ValueError("PKCS#8 顶层不是 SEQUENCE")
    cur = body_off
    # version
    t_ver, _, cur = _read_asn1_tlv(der, cur)
    # algorithm identifier
    t_alg, _, cur = _read_asn1_tlv(der, cur)
    if t_ver == 0x02 and t_alg == 0x30 and cur < end:
        # PKCS#8: privateKey OCTET STRING 内含 SEC1 ECPrivateKey
        t_oct, oct_off, _ = _read_asn1_tlv(der, cur)
        if t_oct != 0x04:
            raise ValueError("PKCS#8 缺少 privateKey OCTET STRING")
        sec1 = der[oct_off:_]
    else:
        # 直接是 SEC1 ECPrivateKey
        sec1 = der

    # SEC1 ECPrivateKey ::= SEQUENCE { version INTEGER(1), privateKey OCTET STRING (32B), ... }
    t_seq, s_off, _ = _read_asn1_tlv(sec1, 0)
    if t_seq != 0x30:
        raise ValueError("ECPrivateKey 不是 SEQUENCE")
    _, _, next_off = _read_asn1_tlv(sec1, s_off)  # skip version
    t_key, k_off, k_end = _read_asn1_tlv(sec1, next_off)
    if t_key != 0x04:
        raise ValueError("ECPrivateKey 缺少标量 OCTET STRING")
    raw_d = sec1[k_off:k_end]
    if len(raw_d) > 32:
        raw_d = raw_d[-32:]
    elif len(raw_d) < 32:
        raw_d = (b"\x00" * (32 - len(raw_d))) + raw_d
    return raw_d


def derive_rsa_key_from_scalar(scalar_32b):
    """由 32 字节 EC 标量确定性推导 RSA-2048 私钥（纯标准库）。

    返回 dict: {
      "pkcs1_der": bytes,
      "pem": bytes,
      "n": int, "e": int, "d": int, "p": int, "q": int,
      "dmp1": int, "dmq1": int, "iqmp": int,
      "n_jwk_b64url": str,
    }
    """
    if len(scalar_32b) != 32:
        raise ValueError("EC P-256 标量必须为 32 字节")
    seed = hmac.new(
        scalar_32b,
        b"shade-lab/apple-distribution/rsa-2048/v1",
        hashlib.sha256,
    ).digest()
    p = _gen_prime(HmacDrbg(seed + b"p"), 1024)
    q = _gen_prime(HmacDrbg(seed + b"q"), 1024)
    if p == q:
        raise RuntimeError("派生失败：p == q")
    if p < q:
        p, q = q, p
    n = p * q
    if n.bit_length() != 2048:
        raise RuntimeError("派生模数位数异常")
    p1 = p - 1
    q1 = q - 1
    # gcd(p-1, q-1)
    a, b = p1, q1
    while b:
        a, b = b, a % b
    lam = (p1 // a) * q1
    d = _mod_inv(_RSA_E, lam)
    dmp1 = d % p1
    dmq1 = d % q1
    iqmp = _mod_inv(q, p)

    pkcs1_der = _der_seq([
        _der_int(0),
        _der_int(n),
        _der_int(_RSA_E),
        _der_int(d),
        _der_int(p),
        _der_int(q),
        _der_int(dmp1),
        _der_int(dmq1),
        _der_int(iqmp),
    ])
    b64 = base64.b64encode(pkcs1_der).decode("ascii")
    wrapped = "\n".join(b64[i:i + 64] for i in range(0, len(b64), 64))
    pem = f"-----BEGIN RSA PRIVATE KEY-----\n{wrapped}\n-----END RSA PRIVATE KEY-----\n".encode("ascii")
    n_jwk = base64.urlsafe_b64encode(n.to_bytes(256, "big")).rstrip(b"=").decode("ascii")
    return {
        "pkcs1_der": pkcs1_der,
        "pem": pem,
        "n": n,
        "e": _RSA_E,
        "d": d,
        "p": p,
        "q": q,
        "dmp1": dmp1,
        "dmq1": dmq1,
        "iqmp": iqmp,
        "n_jwk_b64url": n_jwk,
    }


def derive_rsa_key_from_p8(p8_pem_or_text):
    """直接从 .p8 文本或 PEM bytes 派生固定 RSA-2048 私钥材料（纯标准库）。"""
    scalar = extract_p8_ec_scalar(p8_pem_or_text)
    return derive_rsa_key_from_scalar(scalar)


def derive_key_and_csr(p8_path, app_name="iOS App"):
    """从 .p8 文件确定性派生 cryptography RSA-2048 私钥并生成 CSR。"""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.x509.oid import NameOID

    pem_bytes = read_p8_pem_bytes(p8_path)
    derived = derive_rsa_key_from_p8(pem_bytes)
    key = serialization.load_der_private_key(derived["pkcs1_der"], password=None)
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(
            x509.Name(
                [
                    x509.NameAttribute(NameOID.COMMON_NAME, f"{app_name} Distribution"),
                    x509.NameAttribute(NameOID.ORGANIZATION_NAME, app_name),
                    x509.NameAttribute(NameOID.COUNTRY_NAME, "CN"),
                ]
            )
        )
        .sign(key, hashes.SHA256())
    )
    csr_pem = csr.public_bytes(serialization.Encoding.PEM)
    return key, derived["pem"], csr_pem


# ---------------------------------------------------------------- CMS .mobileprovision 解析与权限核验（纯标准库）

def parse_mobileprovision(raw_bytes):
    """从 .mobileprovision (CMS / PKCS#7 信封) 中提取并解析内嵌 XML plist。

    无需 openssl 或 macOS `security cms -D`，Windows / Linux 纯标准库直接可用。
    返回结构化 dict；解析失败抛出 ValueError。
    """
    if isinstance(raw_bytes, (str, os.PathLike)):
        with open(raw_bytes, "rb") as f:
            raw_bytes = f.read()

    start = raw_bytes.find(b"<?xml")
    end_tag = b"</plist>"
    end = raw_bytes.find(end_tag, start) if start >= 0 else -1
    if start < 0 or end < 0:
        raise ValueError("不是有效的 .mobileprovision 文件（未找到内嵌 XML plist）")

    xml_bytes = raw_bytes[start:end + len(end_tag)]
    pl = plistlib.loads(xml_bytes)
    if not isinstance(pl, dict):
        raise ValueError("内嵌 plist 顶层不是字典")

    ent = pl.get("Entitlements") or {}
    team_list = pl.get("TeamIdentifier") or []
    team_id = team_list[0] if team_list else (ent.get("com.apple.developer.team-identifier") or "")
    app_ident = ent.get("application-identifier") or ""
    bundle_id = app_ident
    if team_id and app_ident.startswith(team_id + "."):
        bundle_id = app_ident[len(team_id) + 1:]
    elif "." in app_ident:
        bundle_id = app_ident.split(".", 1)[1]

    app_groups = [
        g for g in (ent.get("com.apple.security.application-groups") or [])
        if isinstance(g, str) and g.strip()
    ]
    icloud_containers = []
    for k in ("com.apple.developer.icloud-container-identifiers",
              "com.apple.developer.ubiquity-container-identifiers"):
        for c in (ent.get(k) or []):
            if isinstance(c, str) and c.strip() and c.strip() not in icloud_containers:
                icloud_containers.append(c.strip())

    exp = pl.get("ExpirationDate")
    if isinstance(exp, _dt.datetime) and exp.tzinfo is None:
        exp = exp.replace(tzinfo=_dt.timezone.utc)

    return {
        "name": pl.get("Name") or "",
        "uuid": pl.get("UUID") or "",
        "teamId": team_id,
        "appIdName": pl.get("AppIDName") or "",
        "applicationIdentifier": app_ident,
        "bundleId": bundle_id,
        "expirationDate": exp,
        "entitlements": ent,
        "appGroups": app_groups,
        "icloudContainers": icloud_containers,
        "developerCertificates": pl.get("DeveloperCertificates") or [],
        "provisionsAllDevices": bool(pl.get("ProvisionsAllDevices")),
        "provisionedDevices": pl.get("ProvisionedDevices") or [],
    }


def audit_profile_entitlements(profile_info, expected_bundle_id="",
                               expected_app_groups=None,
                               expected_icloud_containers=None,
                               now=None):
    """核对 .mobileprovision 内嵌权限是否满足本地工程声明的 Bundle ID / App Groups / iCloud 容器。"""
    if isinstance(profile_info, (bytes, bytearray)):
        profile_info = parse_mobileprovision(profile_info)

    now = now or _dt.datetime.now(_dt.timezone.utc)
    exp = profile_info.get("expirationDate")
    expired = False
    if isinstance(exp, _dt.datetime):
        exp_utc = exp if exp.tzinfo else exp.replace(tzinfo=_dt.timezone.utc)
        expired = exp_utc <= now

    prof_bid = profile_info.get("bundleId") or ""
    bundle_match = True
    if expected_bundle_id:
        if prof_bid == "*":
            bundle_match = True
        elif prof_bid.endswith(".*"):
            prefix = prof_bid[:-1]
            bundle_match = expected_bundle_id.startswith(prefix)
        else:
            bundle_match = (prof_bid == expected_bundle_id)

    have_groups = set(profile_info.get("appGroups") or [])
    want_groups = [g for g in (expected_app_groups or []) if g]
    missing_groups = [g for g in want_groups if g not in have_groups]

    have_icloud = set(profile_info.get("icloudContainers") or [])
    want_icloud = [c for c in (expected_icloud_containers or []) if c]
    missing_icloud = [c for c in want_icloud if c not in have_icloud]

    ok_flag = bundle_match and (not expired) and (not missing_groups) and (not missing_icloud)
    return {
        "ok": ok_flag,
        "bundleMatch": bundle_match,
        "profileBundleId": prof_bid,
        "expired": expired,
        "missingAppGroups": missing_groups,
        "missingIcloudContainers": missing_icloud,
    }


# ---------------------------------------------------------------- X.509 证书公钥与指纹提取（国内阿里云/腾讯云 APP 备案即拷即用）

def _parse_asn1_time_date(tag, raw_bytes):
    """把 ASN.1 UTCTime (0x17) 或 GeneralizedTime (0x18) 转为 YYYY-MM-DD。"""
    s = raw_bytes.decode("ascii", "replace").strip()
    if tag == 0x17 and len(s) >= 6 and s[:6].isdigit():
        yy = int(s[:2])
        yyyy = (2000 + yy) if yy < 50 else (1900 + yy)
        return f"{yyyy:04d}-{s[2:4]}-{s[4:6]}"
    if tag == 0x18 and len(s) >= 8 and s[:8].isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return ""


def extract_cert_icp_info(raw_cert):
    """从 Apple Distribution .cer（DER 或 PEM 字节流）提取国内 APP 备案所需的全部密码学字段。

    纯 Python 标准库 ASN.1 解析，无需安装 OpenSSL 或 AppUploader，甚至无 cryptography 也能运行。
    返回 dict 包含：
      - commonName, teamId, orgName, serialNumber, notBefore, expiresAt
      - sha1Plain (40位纯大写无冒号), sha1Colon / sha1Fingerprint (冒号分隔)
      - md5Plain (32位纯大写无冒号), md5Colon / md5Fingerprint (冒号分隔)
      - sha256Plain, sha256Colon
      - publicKeyAlgorithm, publicKeyBits
      - publicKeyBase64 (单行 SPKI Base64，以 MIIBIjAN... 开头)
      - publicKeyPem (带 -----BEGIN PUBLIC KEY----- 头尾的完整 PEM)
      - publicKeyModulusHex (RSA 模数纯大写十六进制，512 字符)
      - publicKeyPkcs1Hex (PKCS#1 RSAPublicKey DER 纯大写十六进制，以 3082010A... 开头)
    """
    if isinstance(raw_cert, (str, os.PathLike)) and not isinstance(raw_cert, bytes):
        text_cand = str(raw_cert)
        if "-----BEGIN" in text_cand:
            raw_bytes = text_cand.encode("utf-8")
        elif os.path.isfile(text_cand):
            with open(text_cand, "rb") as f:
                raw_bytes = f.read()
        else:
            raw_bytes = text_cand.encode("utf-8")
    else:
        raw_bytes = bytes(raw_cert)

    if b"-----BEGIN" in raw_bytes:
        m = re.search(
            rb"-----BEGIN [A-Z0-9 ]*CERTIFICATE-----([\s\S]*?)-----END [A-Z0-9 ]*CERTIFICATE-----",
            raw_bytes,
        )
        if not m:
            raise ValueError("PEM 证书缺少有效的 CERTIFICATE 头尾")
        b64_clean = re.sub(rb"[^A-Za-z0-9+/=]", b"", m.group(1))
        cer_der = base64.b64decode(b64_clean)
    else:
        cer_der = raw_bytes

    if len(cer_der) < 64 or cer_der[0] != 0x30:
        raise ValueError("不是有效的 X.509 DER/PEM 证书文件")

    sha1_plain = hashlib.sha1(cer_der).hexdigest().upper()
    sha1_colon = ":".join(sha1_plain[i:i + 2] for i in range(0, len(sha1_plain), 2))
    md5_plain = hashlib.md5(cer_der).hexdigest().upper()
    md5_colon = ":".join(md5_plain[i:i + 2] for i in range(0, len(md5_plain), 2))
    sha256_plain = hashlib.sha256(cer_der).hexdigest().upper()
    sha256_colon = ":".join(sha256_plain[i:i + 2] for i in range(0, len(sha256_plain), 2))

    t_top, top_b, _ = _read_asn1_tlv(cer_der, 0)
    if t_top != 0x30:
        raise ValueError("X.509 顶层不是 ASN.1 SEQUENCE")
    t_tbs, tbs_b, tbs_end = _read_asn1_tlv(cer_der, top_b)
    if t_tbs != 0x30:
        raise ValueError("X.509 缺少 TBSCertificate SEQUENCE")

    cur = tbs_b
    tag, b_off, e_off = _read_asn1_tlv(cer_der, cur)
    if tag == 0xA0:  # [0] EXPLICIT Version
        cur = e_off
        tag, b_off, e_off = _read_asn1_tlv(cer_der, cur)

    if tag != 0x02:
        raise ValueError("TBSCertificate 缺少 serialNumber")
    serial_int = int.from_bytes(cer_der[b_off:e_off], "big")
    serial_hex = format(serial_int, "X")
    cur = e_off

    # skip signature AlgorithmIdentifier & issuer Name
    _, _, cur = _read_asn1_tlv(cer_der, cur)
    _, _, cur = _read_asn1_tlv(cer_der, cur)

    # validity ::= SEQUENCE { notBefore, notAfter }
    t_val, val_b, cur = _read_asn1_tlv(cer_der, cur)
    not_before = ""
    expires_at = ""
    if t_val == 0x30 and val_b < cur:
        t_nb, nb_b, nb_e = _read_asn1_tlv(cer_der, val_b)
        not_before = _parse_asn1_time_date(t_nb, cer_der[nb_b:nb_e])
        if nb_e < cur:
            t_na, na_b, na_e = _read_asn1_tlv(cer_der, nb_e)
            expires_at = _parse_asn1_time_date(t_na, cer_der[na_b:na_e])

    # subject ::= SEQUENCE of RelativeDistinguishedName (SET of AttributeTypeAndValue)
    t_sub, sub_b, cur = _read_asn1_tlv(cer_der, cur)
    common_name = ""
    team_id = ""
    org_name = ""
    if t_sub == 0x30:
        p_rdn = sub_b
        while p_rdn < cur:
            t_set, set_b, set_e = _read_asn1_tlv(cer_der, p_rdn)
            p_rdn = set_e
            if t_set != 0x31:
                continue
            p_atv = set_b
            while p_atv < set_e:
                t_seq, seq_b, seq_e = _read_asn1_tlv(cer_der, p_atv)
                p_atv = seq_e
                if t_seq != 0x30:
                    continue
                t_oid, oid_b, oid_e = _read_asn1_tlv(cer_der, seq_b)
                if t_oid != 0x06 or oid_e >= seq_e:
                    continue
                oid_raw = cer_der[oid_b:oid_e]
                _, val_b2, val_e2 = _read_asn1_tlv(cer_der, oid_e)
                val_str = cer_der[val_b2:val_e2].decode("utf-8", "replace").strip()
                if oid_raw == b"\x55\x04\x03" and not common_name:       # 2.5.4.3 CN
                    common_name = val_str
                elif oid_raw == b"\x55\x04\x0b" and not team_id:         # 2.5.4.11 OU (Apple Team ID)
                    team_id = val_str
                elif oid_raw == b"\x55\x04\x0a" and not org_name:        # 2.5.4.10 O
                    org_name = val_str

    # subjectPublicKeyInfo ::= SEQUENCE { algorithm, subjectPublicKey BIT STRING }
    if cur >= tbs_end:
        raise ValueError("TBSCertificate 缺少 SubjectPublicKeyInfo")
    spki_start = cur
    t_spki, spki_b, spki_end = _read_asn1_tlv(cer_der, cur)
    if t_spki != 0x30:
        raise ValueError("SubjectPublicKeyInfo 不是 SEQUENCE")
    spki_der = cer_der[spki_start:spki_end]
    pub_b64 = base64.b64encode(spki_der).decode("ascii")
    wrapped_pub = "\n".join(pub_b64[i:i + 64] for i in range(0, len(pub_b64), 64))
    pub_pem = f"-----BEGIN PUBLIC KEY-----\n{wrapped_pub}\n-----END PUBLIC KEY-----"

    t_alg, alg_b, alg_e = _read_asn1_tlv(cer_der, spki_b)
    t_bit, bit_b, bit_e = _read_asn1_tlv(cer_der, alg_e)
    if t_bit != 0x03 or bit_b >= bit_e:
        raise ValueError("SubjectPublicKeyInfo 缺少公钥 BIT STRING")

    bit_payload = cer_der[bit_b + 1:bit_e]  # 跳过首字节 unused bits (0x00)
    pkcs1_hex = bit_payload.hex().upper()
    modulus_hex = pkcs1_hex
    pub_bits = len(bit_payload) * 8
    pub_alg = "PublicKey"

    # RSA OID: 1.2.840.113549.1.1.1 -> 06 09 2a 86 48 86 f7 0d 01 01 01
    if t_alg == 0x30 and b"\x06\x09\x2a\x86\x48\x86\xf7\x0d\x01\x01\x01" in cer_der[alg_b:alg_e]:
        t_rs, rs_b, _ = _read_asn1_tlv(bit_payload, 0)
        if t_rs == 0x30:
            t_mod, mod_b, mod_e = _read_asn1_tlv(bit_payload, rs_b)
            if t_mod == 0x02:
                mod_int = int.from_bytes(bit_payload[mod_b:mod_e], "big")
                pub_bits = mod_int.bit_length()
                mod_bytes = mod_int.to_bytes((pub_bits + 7) // 8, "big")
                modulus_hex = mod_bytes.hex().upper()
                pub_alg = f"RSA-{pub_bits}"
    elif t_alg == 0x30 and b"\x06\x07\x2a\x86\x48\xce\x3d\x02\x01" in cer_der[alg_b:alg_e]:
        pub_alg = "EC"

    return {
        "commonName": common_name,
        "teamId": team_id,
        "orgName": org_name,
        "serialNumber": serial_hex,
        "notBefore": not_before,
        "expiresAt": expires_at,
        "sha1Plain": sha1_plain,
        "sha1Colon": sha1_colon,
        "sha1Fingerprint": sha1_colon,
        "md5Plain": md5_plain,
        "md5Colon": md5_colon,
        "md5Fingerprint": md5_colon,
        "sha256Plain": sha256_plain,
        "sha256Colon": sha256_colon,
        "publicKeyAlgorithm": pub_alg,
        "publicKeyBits": pub_bits,
        "publicKeyBase64": pub_b64,
        "publicKeyPem": pub_pem,
        "publicKeyModulusHex": modulus_hex,
        "publicKeyPkcs1Hex": pkcs1_hex,
    }


def extract_cer_der_from_p12(p12_bytes, password=""):
    """从 .p12 / .pfx 二进制包中提取主签名证书的 DER 字节流（依赖 cryptography）。"""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.serialization import pkcs12

    pw_candidates = []
    if password:
        pw_candidates.append(password.encode("utf-8") if isinstance(password, str) else password)
    pw_candidates.extend([None, b""])

    last_err = None
    for pw in pw_candidates:
        try:
            _key, cert, _cas = pkcs12.load_key_and_certificates(p12_bytes, pw)
            if cert is None:
                raise ValueError(".p12 文件中未包含 X.509 证书")
            return cert.public_bytes(serialization.Encoding.DER)
        except Exception as e:
            last_err = e
    raise ValueError(f"无法解开 .p12 证书（请检查 --p12-password 或 secrets.txt 中的 IOS_CERT_PASSWORD）：{last_err}")


# ---------------------------------------------------------------- JWT

def make_jwt(p8_path, key_id, issuer_id):
    """用 ES256 手签 JWT。不依赖 pyjwt，只依赖 cryptography。"""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    try:
        pem = read_p8_pem_bytes(p8_path)
    except FileNotFoundError:
        die(
            "找不到私钥文件：" + str(p8_path),
            "确认文件名是 AuthKey_XXXXXXXX.p8 这种，且和你放脚本的目录对上。\n"
            "注意这个文件 Apple 只让下载一次，丢了只能吊销重建。",
        )

    try:
        priv = serialization.load_pem_private_key(pem, password=None)
    except Exception as e:
        die("这个 .p8 文件读不了：" + str(e), "确认下载完整，且是 App Store Connect API 的密钥（不是推送密钥）。")

    if not isinstance(priv, ec.EllipticCurvePrivateKey):
        die("这个 .p8 不是 EC 私钥，Apple 的 API Key 应该是 ES256。")

    now = int(time.time())
    header = {"alg": "ES256", "kid": key_id, "typ": "JWT"}
    payload = {
        "iss": issuer_id,
        "iat": now,
        "exp": now + JWT_TTL,
        "aud": "appstoreconnect-v1",
    }

    h = b64url(json.dumps(header, separators=(",", ":")).encode())
    p = b64url(json.dumps(payload, separators=(",", ":")).encode())
    signing_input = (h + "." + p).encode("ascii")

    der = priv.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")

    return h + "." + p + "." + b64url(sig)


# ---------------------------------------------------------------- HTTP

def api(method, path, token, body=None):
    """返回 (status, dict)。不抛异常，交给调用方判断。"""
    url = path if path.startswith("http") else API + path
    data = None
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": "application/json",
    }
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"raw": raw.decode("utf-8", "replace")}
        return e.code, parsed
    except urllib.error.URLError as e:
        die(
            "连不上 Apple 的 API：" + str(e.reason),
            "检查网络/代理。公司网络如果拦了 api.appstoreconnect.apple.com 会让这一步失败。",
        )


def api_err(payload):
    """把 Apple 的错误 JSON 摊平成一句话。"""
    errs = payload.get("errors") or []
    if not errs:
        return json.dumps(payload, ensure_ascii=False)[:400]
    parts = []
    for e in errs:
        t = e.get("title") or ""
        d = e.get("detail") or ""
        parts.append((t + " / " + d).strip(" /"))
    return "; ".join(parts)


# ---------------------------------------------------------------- 证书

def gen_key_and_csr(app_name="iOS App"):
    """生成 RSA-2048 私钥和 CSR。"""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(
            x509.Name(
                [
                    x509.NameAttribute(NameOID.COMMON_NAME, f"{app_name} Distribution"),
                    x509.NameAttribute(NameOID.ORGANIZATION_NAME, app_name),
                    x509.NameAttribute(NameOID.COUNTRY_NAME, "CN"),
                ]
            )
        )
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )
    csr_pem = csr.public_bytes(serialization.Encoding.PEM)
    return key, key_pem, csr_pem


def find_matching_remote_cert(token, pub_key):
    """在 Apple 账号现有的 DISTRIBUTION 证书中按公钥（SPKI）查找匹配且未过期的那一张。

    返回 (cert_id, cer_der_bytes, cert_x509) 或 (None, None, None)。
    """
    from cryptography import x509 as _x509
    from cryptography.hazmat.primitives import serialization as _ser

    want_spki = pub_key.public_bytes(_ser.Encoding.DER, _ser.PublicFormat.SubjectPublicKeyInfo)
    next_url = "/v1/certificates?filter[certificateType]=DISTRIBUTION&limit=200"
    now = _dt.datetime.now(_dt.timezone.utc)

    while next_url:
        st, payload = api("GET", next_url, token)
        if st != 200:
            break
        for it in (payload.get("data") or []):
            content = (it.get("attributes") or {}).get("certificateContent")
            if not content:
                continue
            try:
                der = base64.b64decode(content)
                cert = _x509.load_der_x509_certificate(der)
                spki = cert.public_key().public_bytes(
                    _ser.Encoding.DER, _ser.PublicFormat.SubjectPublicKeyInfo
                )
                end_utc = getattr(cert, "not_valid_after_utc", None)
                if end_utc is None:
                    end_utc = cert.not_valid_after.replace(tzinfo=_dt.timezone.utc)
                if spki == want_spki and end_utc > (now + _dt.timedelta(days=1)):
                    return it.get("id"), der, cert
            except Exception:
                continue
        next_url = ((payload.get("links") or {}).get("next")) or None
    return None, None, None


def provision_bundle_and_profile(token, identifier, display_name, profile_name, cert_id):
    """幂等注册 Bundle ID 并使用指定 cert_id 重新签发 IOS_APP_STORE 描述文件。

    供主包与所有 app-extension / watchapp2 扩展复用同一张证书循环调用。
    返回 dict: {"bundle_resource_id", "team_id", "profile_id", "profile_uuid", "profile_name", "profile_bytes"}。
    失败时抛出 RuntimeError。
    """
    st, payload = api("GET", "/v1/bundleIds?filter[identifier]=" + urllib.parse.quote(identifier), token)
    bundle_res_id = None
    team_id = ""
    if st == 200:
        for it in (payload.get("data") or []):
            if (it.get("attributes") or {}).get("identifier") == identifier:
                bundle_res_id = it.get("id")
                team_id = (it.get("attributes") or {}).get("seedId") or ""
                break

    if not bundle_res_id:
        clean_name = re.sub(r"[^A-Za-z0-9 ]+", " ", display_name or identifier).strip() or "iOS App"
        body = {
            "data": {
                "type": "bundleIds",
                "attributes": {
                    "identifier": identifier,
                    "name": clean_name,
                    "platform": "UNIVERSAL",
                },
            }
        }
        st, payload = api("POST", "/v1/bundleIds", token, body)
        if st not in (200, 201):
            body["data"]["attributes"]["platform"] = "IOS"
            st, payload = api("POST", "/v1/bundleIds", token, body)
        if st not in (200, 201):
            raise RuntimeError(f"建 Bundle ID {identifier} 失败（HTTP {st}）：{api_err(payload)}")
        bundle_res_id = (payload.get("data") or {}).get("id")
        team_id = ((payload.get("data") or {}).get("attributes") or {}).get("seedId") or ""

    # 清理同名旧描述文件，保证幂等并拉取最新关联的 Capabilities（App Groups / iCloud）
    st_p, payload_p = api(
        "GET",
        "/v1/profiles?filter[name]=" + urllib.parse.quote(profile_name) + "&limit=200",
        token,
    )
    if st_p == 200:
        for it in (payload_p.get("data") or []):
            if (it.get("attributes") or {}).get("name") == profile_name:
                api("DELETE", "/v1/profiles/" + it.get("id"), token)

    body_prof = {
        "data": {
            "type": "profiles",
            "attributes": {
                "name": profile_name,
                "profileType": "IOS_APP_STORE",
            },
            "relationships": {
                "bundleId": {"data": {"type": "bundleIds", "id": bundle_res_id}},
                "certificates": {"data": [{"type": "certificates", "id": cert_id}]},
            },
        }
    }
    st_c, payload_c = api("POST", "/v1/profiles", token, body_prof)
    if st_c not in (200, 201):
        raise RuntimeError(f"建描述文件「{profile_name}」失败（HTTP {st_c}）：{api_err(payload_c)}")

    prof = payload_c.get("data") or {}
    attrs = prof.get("attributes") or {}
    content = attrs.get("profileContent")
    if not content:
        raise RuntimeError(f"Apple 返回的描述文件「{profile_name}」没有内容")
    prof_bytes = base64.b64decode(content)
    uuid_val = attrs.get("uuid") or ""
    if not uuid_val:
        try:
            uuid_val = parse_mobileprovision(prof_bytes).get("uuid") or ""
        except Exception:
            pass
    return {
        "bundle_resource_id": bundle_res_id,
        "team_id": team_id,
        "profile_id": prof.get("id") or "",
        "profile_uuid": uuid_val,
        "profile_name": profile_name,
        "profile_bytes": prof_bytes,
    }


def build_p12(key, cer_der, password, warn=True, friendly_name=None):
    """合成 .p12（优先走 openssl 3DES + SHA1 MAC 以兼容 macOS Security.framework）。"""
    import shutil
    import subprocess
    import tempfile

    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    cert = x509.load_der_x509_certificate(cer_der)
    key_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)

    tmpdir = tempfile.mkdtemp(prefix="ship-p12-")
    try:
        kp = os.path.join(tmpdir, "k.pem")
        cp = os.path.join(tmpdir, "c.pem")
        op = os.path.join(tmpdir, "o.p12")
        with open(kp, "wb") as f:
            f.write(key_pem)
        with open(cp, "wb") as f:
            f.write(cert_pem)

        base = [
            "openssl", "pkcs12", "-export",
            "-inkey", kp, "-in", cp, "-out", op,
            "-passout", "pass:" + password,
            "-certpbe", "PBE-SHA1-3DES",
            "-keypbe", "PBE-SHA1-3DES",
            "-name", friendly_name or (APP_NAME + " Distribution"),
        ]

        for cmd in (base + ["-macalg", "sha1"], base):
            try:
                r = subprocess.run(cmd, capture_output=True, text=True)
            except FileNotFoundError:
                break
            if r.returncode == 0 and os.path.exists(op):
                with open(op, "rb") as f:
                    return f.read()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    if warn:
        info("提示：本机没有可用的 openssl，.p12 用默认算法生成")
        info("      如果要拿去 macOS 的 CI 签名，建议装 openssl 后重跑")

    from cryptography.hazmat.primitives.serialization import BestAvailableEncryption, pkcs12

    return pkcs12.serialize_key_and_certificates(
        name=(friendly_name or (APP_NAME + " Distribution")).encode(),
        key=key,
        cert=cert,
        cas=None,
        encryption_algorithm=BestAvailableEncryption(password.encode()),
    )


def rand_password(n=24):
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(n))


def _load_shipconfig():
    try:
        import importlib.util
        here = os.path.dirname(os.path.abspath(__file__))
        sc_path = os.path.join(here, "shipconfig.py")
        if os.path.exists(sc_path):
            spec = importlib.util.spec_from_file_location("_sc_aa", sc_path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    except Exception:
        pass
    return None


def infer_app_name():
    """猜个项目名，支持 ship.config.json / project.yml / *.xcodeproj。"""
    here = os.path.dirname(os.path.abspath(__file__))
    parent = os.path.dirname(here)
    env_dir = os.environ.get("IOS_SHIP_PROJECT_DIR", "").strip()
    target_dir = env_dir or parent

    sc_mod = _load_shipconfig()
    if sc_mod:
        try:
            cfg = sc_mod.load(target_dir)
            if cfg.get("appName"):
                return cfg["appName"]
            if cfg.get("scheme"):
                return cfg["scheme"]
        except Exception:
            pass

    for d in (here, parent):
        cfg = os.path.join(d, "ship.config.json")
        if os.path.exists(cfg):
            try:
                with open(cfg, encoding="utf-8") as f:
                    data = json.load(f)
                if data.get("appName"):
                    return data["appName"]
                if data.get("scheme"):
                    return data["scheme"]
            except Exception:
                pass

    return "iOS App"


def infer_bundle_id():
    """猜 Bundle ID，支持 ship.config.json / project.yml / *.xcodeproj。"""
    here = os.path.dirname(os.path.abspath(__file__))
    parent = os.path.dirname(here)
    env_dir = os.environ.get("IOS_SHIP_PROJECT_DIR", "").strip()
    target_dir = env_dir or parent

    sc_mod = _load_shipconfig()
    if sc_mod:
        try:
            cfg = sc_mod.load(target_dir)
            if cfg.get("bundleId"):
                return cfg["bundleId"]
        except Exception:
            pass

    return ""


def detect_repo():
    """猜当前仓库的 owner/name，纯为了打印一个能点的链接。"""
    import subprocess

    try:
        p = subprocess.run(["gh", "repo", "view", "--json", "nameWithOwner",
                            "-q", ".nameWithOwner"],
                           capture_output=True, text=True, timeout=15)
        if p.returncode == 0 and p.stdout.strip():
            return p.stdout.strip()
    except Exception:
        pass

    try:
        p = subprocess.run(["git", "remote", "get-url", "origin"],
                           capture_output=True, text=True, timeout=15)
        if p.returncode == 0:
            url = p.stdout.strip()
            m = re.search(r"github\.com[:/]+(.+?)(?:\.git)?$", url)
            if m:
                return m.group(1)
    except Exception:
        pass

    return ""


def find_p8():
    """在几个最可能的位置找 AuthKey_*.p8，省得让人手打路径。返回按修改时间降序的 list[str]。"""
    import glob

    here = os.path.dirname(os.path.abspath(__file__))
    patterns = [
        os.path.join(os.getcwd(), "AuthKey_*.p8"),
        os.path.join(here, "AuthKey_*.p8"),
        os.path.join(os.path.expanduser("~"), "Downloads", "AuthKey_*.p8"),
        os.path.join(os.path.expanduser("~"), "Desktop", "AuthKey_*.p8"),
    ]
    hits = []
    for p in patterns:
        hits.extend(glob.glob(p))
    hits = list(dict.fromkeys(hits))
    hits.sort(key=lambda x: os.path.getmtime(x), reverse=True)
    return hits


def infer_key_id(p8_path):
    """Apple 的文件名就是 AuthKey_<KeyID>.p8，Key ID 不用手抄。"""
    if isinstance(p8_path, (list, tuple)):
        p8_path = p8_path[0] if p8_path else ""
    if not p8_path:
        return ""
    m = re.search(r"AuthKey_([A-Z0-9]{10})\.p8$", os.path.basename(str(p8_path)))
    return m.group(1) if m else ""


def ask(prompt, default="", validator=None):
    """交互输入。stdin 不是终端时（比如 CI）直接返回默认值，不卡住。"""
    if not sys.stdin.isatty():
        return default
    while True:
        suffix = (" [" + default + "]") if default else ""
        try:
            val = input("  " + prompt + suffix + ": ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            sys.exit(1)
        if not val:
            val = default
        if not val:
            print("    这个不能空，再填一次")
            continue
        if validator and not validator(val):
            print("    格式看起来不对，再填一次")
            continue
        return val


# ---------------------------------------------------------------- 主流程

def main():
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--p8", default="", help="AuthKey_XXXX.p8 的路径（不填就自动找）")
    ap.add_argument("--key-id", default="", help="Key ID（不填就从文件名推）")
    ap.add_argument("--issuer-id", default="", help="Issuer ID（UUID 形式）")
    ap.add_argument("--app-name", default="", help="项目显示名，不填就从工程文件推断")
    ap.add_argument("--bundle-id", default="", help="不给就从 ship.config.json / project.yml / *.xcodeproj 推断")
    ap.add_argument("--profile", default="")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "cert"))
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument(
        "--derive-key",
        action="store_true",
        help="从 .p8 通过 HMAC-DRBG(SHA-256) 确定性派生固定 RSA-2048 私钥，并自动匹配复用线上既有证书",
    )
    ap.add_argument(
        "--reuse-cert",
        default="",
        metavar="DIR",
        help="复用已有的一套私钥+证书（目录里要有 distribution.key 和 distribution.cer），不重新签发",
    )
    args = ap.parse_args()

    global APP_NAME
    APP_NAME = args.app_name or infer_app_name()
    if not args.profile:
        args.profile = APP_NAME + " AppStore"

    if not args.bundle_id:
        args.bundle_id = infer_bundle_id()
        if args.bundle_id:
            print("  Bundle ID 推断为: " + args.bundle_id)
    if not args.bundle_id and not args.check:
        print()
        print("  不知道该建哪个 Bundle ID（工程目录里没有 ship.config.json / project.yml / *.xcodeproj）。")
        print("  格式是反域名，比如 com.yourname.myapp —— 全球唯一，被占了就换一个。")
        args.bundle_id = ask("Bundle ID")
    if args.bundle_id and not re.match(r"^[A-Za-z0-9][A-Za-z0-9.\-]+$", args.bundle_id):
        die("Bundle ID 格式不对: " + args.bundle_id,
            "只能有字母、数字、点、短横线，且以字母或数字开头。")

    require_crypto()

    print()
    print("  " + APP_NAME + " 证书自动化")
    print("  " + "-" * 52)

    # ---- 0. 补全三个必填项
    if not args.p8:
        # 支持环境变量 ASC_KEY_CONTENT / ASC_KEY_P8（PEM 原文或 Base64）
        env_p8 = os.environ.get("ASC_KEY_CONTENT") or os.environ.get("ASC_KEY_P8") or ""
        if env_p8:
            pem_bytes = decode_p8_text(env_p8)
            if pem_bytes:
                import tempfile
                fd, tmp_p8 = tempfile.mkstemp(prefix="AuthKey_", suffix=".p8")
                with os.fdopen(fd, "wb") as f:
                    f.write(pem_bytes)
                args.p8 = tmp_p8
                print("  从环境变量加载了 API 密钥 (.p8)")

    if not args.p8:
        hits = find_p8()
        if len(hits) == 1:
            args.p8 = hits[0]
            print("  自动找到密钥文件: " + os.path.basename(args.p8))
        elif len(hits) > 1:
            print()
            print("  找到多个 AuthKey_*.p8，用哪个？")
            for i, h in enumerate(hits[:5]):
                print("    " + str(i + 1) + ") " + h)
            pick = ask("输入序号", "1")
            try:
                args.p8 = hits[max(0, min(len(hits), int(pick)) - 1)]
            except ValueError:
                args.p8 = hits[0]
            print("  用: " + args.p8)
        else:
            print()
            print("  没找到 AuthKey_*.p8。")
            print("  这个文件要先去 App Store Connect 生成，建完能下载一次。")
            print("  详见 docs 里的《证书指南》。")
            print()
            args.p8 = ask("把 .p8 拖进来或输入完整路径")

    if not args.p8 or not os.path.exists(args.p8):
        die(
            "没拿到 API Key 文件（AuthKey_XXXXXXXXXX.p8）。",
            "生成入口（注意是 appstoreconnect 那个站，不是 developer 站）：\n"
            "  appstoreconnect.apple.com\n"
            "  -> 用户和访问 -> 集成 -> App Store Connect API -> 团队密钥 -> 生成 API 密钥\n"
            "  Access 选 App Manager；建完立刻下载 .p8，离开页面就再也下不了了。\n\n"
            "把这个文件放到当前目录，再跑一次。",
        )

    if not args.key_id:
        args.key_id = os.environ.get("ASC_KEY_ID", "").strip() or infer_key_id(args.p8)
        if args.key_id:
            print("  Key ID: " + args.key_id)
        else:
            args.key_id = ask("Key ID（10 位大写字母数字）")

    if not args.issuer_id:
        args.issuer_id = os.environ.get("ASC_ISSUER_ID", "").strip()
    if not args.issuer_id:
        print()
        print("  还差 Issuer ID。这个是一长串 UUID，在同一个页面上方，")
        print("  形如 69a6de7c-1234-5678-9abc-def012345678")
        print()
        args.issuer_id = ask(
            "Issuer ID",
            validator=lambda v: len(v) >= 20 and "-" in v,
        )

    out = os.path.abspath(args.out)
    os.makedirs(out, exist_ok=True)

    total = 1 if args.check else 6

    # ---- 1. 鉴权
    step(1, total, "验证 API Key")
    token = make_jwt(args.p8, args.key_id, args.issuer_id)
    info("JWT 已签（有效期 15 分钟）")

    status, payload = api("GET", "/v1/bundleIds?limit=1", token)
    if status == 401:
        die(
            "API Key 被拒（401）",
            "四个可能，按可能性排序：\n"
            "  1. 这个 .p8 是「推送密钥」不是「API 密钥」\n"
            "  2. Key ID 或 Issuer ID 抄错了（Issuer ID 是 UUID，带横杠，别只抄前半段）\n"
            "  3. 这个 .p8 属于另一个开发者账号，Issuer ID 却是这个账号的——两者必须同属一个 Team\n"
            "  4. 密钥已被吊销（后台能看到状态变成 Revoked）",
        )
    if status == 403:
        die(
            "API Key 有效，但没有权限（403）",
            "建密钥时 Access 要选 App Manager 或 Admin。\n"
            "另外确认你用的是「团队密钥」（Team Key），不是「个人密钥」（Individual Key）。",
        )
    if status != 200:
        die("鉴权请求失败（HTTP " + str(status) + "）", api_err(payload))

    ok("API Key 有效")

    team_id = ""
    for item in (payload.get("data") or []):
        sid = (item.get("attributes") or {}).get("seedId")
        if sid:
            team_id = sid
            break
    if team_id:
        info("Team ID: " + team_id)
    else:
        info("Team ID: 暂未取到（不影响后续步骤）")

    if args.check:
        print()
        print("  " + "=" * 54)
        print("  这个密钥能用")
        print("  " + "=" * 54)
        print()
        print("  它属于这个开发者账号，Team ID：")
        print("      " + (team_id if team_id else "（取不到，不影响使用）"))
        print()
        print("  确认没问题就去掉 --check 再跑一次，会开始签证书。")
        print()
        return

    # ---- 2. 本地生成（或确定性派生）私钥和 CSR
    step(2, total, "准备 RSA-2048 私钥和 CSR" + ("（--derive-key 确定性派生）" if args.derive_key else ""))
    key_path = os.path.join(out, "distribution.key")
    csr_path = os.path.join(out, "distribution.certSigningRequest")
    cer_path = os.path.join(out, "distribution.cer")
    p12_path = os.path.join(out, "distribution.p12")

    cert_id = None
    p12_password = ""
    reuse = (not args.force) and (not args.derive_key) and os.path.exists(key_path) and os.path.exists(p12_path)

    if args.reuse_cert and not reuse:
        from cryptography import x509 as _x509
        from cryptography.hazmat.primitives import serialization as _ser

        src_dir = os.path.abspath(args.reuse_cert)
        src_key = os.path.join(src_dir, "distribution.key")
        src_cer = os.path.join(src_dir, "distribution.cer")
        for p_ in (src_key, src_cer):
            if not os.path.exists(p_):
                die(
                    "复用目录里缺文件：" + p_,
                    "这个目录要同时有 distribution.key 和 distribution.cer。",
                )

        with open(src_key, "rb") as f:
            _key_pem = f.read()
        try:
            _key = _ser.load_pem_private_key(_key_pem, password=None)
        except Exception as e:
            die("读不了私钥：" + str(e), "私钥可能加了密码，先解开再放进来。")

        with open(src_cer, "rb") as f:
            _cer_raw = f.read()
        try:
            _cert = _x509.load_der_x509_certificate(_cer_raw)
        except Exception:
            try:
                _cert = _x509.load_pem_x509_certificate(_cer_raw)
            except Exception as e:
                die("读不了证书：" + str(e))

        def _spki(pub):
            return pub.public_bytes(_ser.Encoding.DER, _ser.PublicFormat.SubjectPublicKeyInfo)

        if _spki(_cert.public_key()) != _spki(_key.public_key()):
            die(
                "这套私钥和证书不是一对，配不上。",
                "用不配对的材料签出来的包，装机会报签名无效。\n"
                "去掉 --reuse-cert，让脚本重新签一张。",
            )

        cer_der = _cert.public_bytes(_ser.Encoding.DER)
        with open(key_path, "wb") as f:
            f.write(_key_pem)
        with open(cer_path, "wb") as f:
            f.write(cer_der)

        ok("复用已有私钥和证书（没重新签发，不占证书名额）")
        try:
            _cn = _cert.subject.get_attributes_for_oid(_x509.oid.NameOID.COMMON_NAME)[0].value
            info("证书：" + _cn)
        except Exception:
            pass
        try:
            _ou = _cert.subject.get_attributes_for_oid(_x509.oid.NameOID.ORGANIZATIONAL_UNIT_NAME)[0].value
            info("Team ID：" + _ou)
            if not team_id and _ou:
                team_id = _ou
        except Exception:
            pass
        _end = getattr(_cert, "not_valid_after_utc", None)
        if _end is not None:
            _days = (_end - _dt.datetime.now(_dt.timezone.utc)).days
            info("到期：" + _end.date().isoformat() + "（还剩 " + str(_days) + " 天）")
            if _days < 30:
                info("快过期了，建议改成 --force 重签一张")

        p12_password = rand_password()
        with open(p12_path, "wb") as f:
            f.write(build_p12(_key, cer_der, p12_password))
        ok(".p12 已用新密码重新合成")
        reuse = True

    if reuse:
        if not p12_password:
            ok("cert/ 里已有证书和私钥，跳过重新签发")
            info("（想强制重签就加 --force）")
            sec_path = os.path.join(out, "secrets.txt")
            if os.path.exists(sec_path):
                with open(sec_path, encoding="utf-8") as f:
                    for line in f:
                        if line.startswith("IOS_CERT_PASSWORD="):
                            p12_password = line.split("=", 1)[1].strip()
        cid_path = os.path.join(out, "cert-id.txt")
        if os.path.exists(cid_path):
            with open(cid_path, encoding="utf-8") as f:
                cert_id = f.read().strip() or None
            if cert_id:
                info("复用上次的证书 ID: " + cert_id)
    else:
        if args.derive_key:
            key, key_pem, csr_pem = derive_key_and_csr(args.p8, APP_NAME)
            ok("已从 .p8 确定性派生固定 2048 位 RSA 私钥（HMAC-DRBG/SHA-256）")
        else:
            key, key_pem, csr_pem = gen_key_and_csr(APP_NAME)
            ok("私钥 " + os.path.basename(key_path) + " 已生成（2048 位 RSA）")

        with open(key_path, "wb") as f:
            f.write(key_pem)
        with open(csr_path, "wb") as f:
            f.write(csr_pem)
        ok("CSR " + os.path.basename(csr_path) + " 已生成")

        cer_der = None
        if args.derive_key and not args.force:
            step(3, total, "查询线上是否已有匹配派生公钥的发布证书")
            matched_id, matched_der, matched_cert = find_matching_remote_cert(token, key.public_key())
            if matched_id and matched_der:
                cert_id = matched_id
                cer_der = matched_der
                with open(cer_path, "wb") as f:
                    f.write(cer_der)
                with open(os.path.join(out, "cert-id.txt"), "w", encoding="utf-8") as f:
                    f.write(cert_id)
                ok("命中并复用线上已有 Apple Distribution 证书（0 新占证书名额）：ID=" + cert_id)
                try:
                    from cryptography import x509 as _x509
                    _ou = matched_cert.subject.get_attributes_for_oid(
                        _x509.oid.NameOID.ORGANIZATIONAL_UNIT_NAME
                    )[0].value
                    if not team_id and _ou:
                        team_id = _ou
                except Exception:
                    pass

        if cer_der is None:
            # ---- 3. 让 Apple 签证书
            step(3, total, "上传 CSR，让 Apple 签成发布证书")
            csr_b64 = base64.b64encode(csr_pem).decode("ascii")
            body = {
                "data": {
                    "type": "certificates",
                    "attributes": {
                        "certificateType": "DISTRIBUTION",
                        "csrContent": csr_b64,
                    },
                }
            }
            status, payload = api("POST", "/v1/certificates", token, body)

            if status == 409:
                st2, p2 = api("GET", "/v1/certificates?filter[certificateType]=DISTRIBUTION&limit=200", token)
                names = []
                for it in (p2.get("data") or []):
                    names.append((it.get("attributes") or {}).get("name") or it.get("id"))
                die(
                    "证书数量到上限了（Apple 一般只给 2 张发布证书）",
                    "已存在的证书：\n  " + ("\n  ".join(names) if names else "（读不到列表）") + "\n\n"
                    "建议优先用 `--reuse-cert` 指向已有项目的 cert/，或统一用 `--derive-key`。\n"
                    "若旧私钥已彻底丢失，去后台吊销一张不用的：\n"
                    "  developer.apple.com/account -> Certificates -> 勾选旧的 Distribution 证书 -> Revoke",
                )
            if status not in (200, 201):
                die("签发证书失败（HTTP " + str(status) + "）", api_err(payload))

            cert = payload.get("data") or {}
            cert_id = cert.get("id")
            content = (cert.get("attributes") or {}).get("certificateContent")
            if not content:
                die("Apple 返回里没有证书内容，可能是 API 版本变动。", json.dumps(payload)[:600])
            cer_der = base64.b64decode(content)
            with open(cer_path, "wb") as f:
                f.write(cer_der)
            ok("证书已签发并保存 " + os.path.basename(cer_path))
            if cert_id:
                with open(os.path.join(out, "cert-id.txt"), "w", encoding="utf-8") as f:
                    f.write(cert_id)

        # ---- 4. 合成 p12
        step(4, total, "合成 .p12（CI 导入用）")
        # 若已有 secrets.txt 密码且未 --force，复用既有密码减少仓库 secrets 抖动；否则新生成
        sec_existing = os.path.join(out, "secrets.txt")
        if os.path.exists(sec_existing) and not args.force:
            with open(sec_existing, encoding="utf-8") as f:
                for line in f:
                    if line.startswith("IOS_CERT_PASSWORD="):
                        p12_password = line.split("=", 1)[1].strip()
        if not p12_password:
            p12_password = rand_password()
        p12_bytes = build_p12(key, cer_der, p12_password)
        with open(p12_path, "wb") as f:
            f.write(p12_bytes)
        ok(".p12 已生成（密码见最后输出）")

    # 匹配 cert_id（复用模式下若没有 cert-id.txt）
    if not cert_id:
        local_der = None
        if os.path.exists(cer_path):
            with open(cer_path, "rb") as f:
                local_der = f.read()
        status, payload = api(
            "GET", "/v1/certificates?filter[certificateType]=DISTRIBUTION&limit=200", token
        )
        if status == 200:
            for it in (payload.get("data") or []):
                c = (it.get("attributes") or {}).get("certificateContent")
                if c and local_der and base64.b64decode(c) == local_der:
                    cert_id = it.get("id")
                    info("按证书内容匹配到本地私钥对应的那张")
                    try:
                        with open(os.path.join(out, "cert-id.txt"), "w", encoding="utf-8") as f:
                            f.write(cert_id)
                    except Exception:
                        pass
                    break
    if not cert_id:
        die(
            "找不到和本地私钥配对的发布证书。",
            "cert/ 里的私钥和 Apple 上的证书对不上，说明私钥被删过或证书被吊销过。\n"
            "加 --force 重跑一次，或使用 --derive-key。",
        )

    # ---- 5 & 6. Bundle ID + 描述文件
    step(5, total, "准备 Bundle ID: " + args.bundle_id)
    step(6, total, "准备描述文件: " + args.profile)
    try:
        res = provision_bundle_and_profile(token, args.bundle_id, APP_NAME, args.profile, cert_id)
    except RuntimeError as e:
        die(str(e))

    if not team_id and res.get("team_id"):
        team_id = res["team_id"]

    prof_bytes = res["profile_bytes"]
    prof_path = os.path.join(out, "distribution.mobileprovision")
    with open(prof_path, "wb") as f:
        f.write(prof_bytes)

    # 同时按 bundle_id 归档一份到 cert/profiles/<bundle_id>.mobileprovision
    profiles_dir = os.path.join(out, "profiles")
    os.makedirs(profiles_dir, exist_ok=True)
    with open(os.path.join(profiles_dir, args.bundle_id + ".mobileprovision"), "wb") as f:
        f.write(prof_bytes)

    try:
        p_info = parse_mobileprovision(prof_bytes)
        if not team_id and p_info.get("teamId"):
            team_id = p_info["teamId"]
        ok(f"描述文件已保存 {os.path.basename(prof_path)}（UUID: {p_info.get('uuid') or '?'}）")
    except Exception:
        ok("描述文件已保存 " + os.path.basename(prof_path))

    # ---- 汇总
    if not team_id:
        team_id = "<去 developer.apple.com/account 右上角看 Team ID>"

    def b64_of_bytes(raw):
        return base64.b64encode(raw).decode("ascii")

    def b64_of(path):
        with open(path, "rb") as f:
            return b64_of_bytes(f.read())

    p8_norm_bytes = read_p8_pem_bytes(os.path.abspath(args.p8))

    short = [
        ("APPLE_TEAM_ID", team_id),
        ("ASC_KEY_ID", args.key_id),
        ("ASC_ISSUER_ID", args.issuer_id),
        ("IOS_CERT_PASSWORD", p12_password),
        ("IOS_PROFILE_NAME", args.profile),
    ]
    long_vals = [
        ("ASC_KEY_CONTENT", b64_of_bytes(p8_norm_bytes), "AuthKey .p8 的 base64"),
        ("IOS_CERT_P12_BASE64", b64_of(p12_path), "distribution.p12 的 base64"),
        ("IOS_PROFILE_BASE64", b64_of(prof_path), "distribution.mobileprovision 的 base64"),
    ]

    sec_path = os.path.join(out, "secrets.txt")
    with open(sec_path, "w", encoding="utf-8") as f:
        f.write("# GitHub 仓库 -> Settings -> Secrets and variables -> Actions -> New repository secret\n")
        f.write("# 一条一个，名字照抄等号左边，值照抄等号右边（含 base64 长串，已转好，直接贴）\n")
        f.write("# 这个文件含私钥材料，.gitignore 已排除，别提交、别外传\n\n")
        for k, v in short:
            f.write(k + "=" + v + "\n")
        for k, v, _ in long_vals:
            f.write(k + "=" + v + "\n")

    print()
    print("  " + "=" * 54)
    print("  全部完成")
    print("  " + "=" * 54)
    print()
    print("  产物都在：" + out)
    print("    distribution.key              私钥（别外传）")
    print("    distribution.cer              Apple 签发的证书")
    print("    distribution.p12              CI 导入用的打包证书")
    print("    distribution.mobileprovision  描述文件")
    print("    secrets.txt                   GitHub Secrets 成品")
    print()
    print("  短值（可以直接抄）：")
    print("  " + "-" * 54)
    for k, v in short:
        print("  " + k + "=" + v)
    print("  " + "-" * 54)
    print()
    print("  长值（base64，太长了不在这儿刷屏）：")
    for k, v, desc in long_vals:
        print("    " + k + "  <- " + desc + "，" + str(len(v)) + " 字符")
    print()
    print("  已全部写进下面的文件：")
    print("    " + sec_path)
    print()
    repo = detect_repo()
    if repo:
        print("  仓库地址：https://github.com/" + repo + "/settings/secrets/actions")
    else:
        print("  仓库地址：https://github.com/<你的账号>/<你的仓库>/settings/secrets/actions")
    print()


if __name__ == "__main__":
    main()
