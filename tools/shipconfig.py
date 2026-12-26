#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""shipconfig.py —— 项目配置的单一来源。

---

## 为什么要有这一层

这套工具最早是为一个具体项目写的，Bundle ID、scheme、描述文件名都硬编码在
三个脚本里。换一个项目就得改十几个地方，改漏一处就报一个莫名其妙的错。

所以把它抽出来：**所有项目相关的值只在这一个地方定义**。

## 配置从哪来（优先级从高到低）

1. 命令行参数（`--bundle-id` 之类，临时覆盖用）
2. `ship.config.json`（项目根目录，显式声明）
3. 从 `project.yml` 推断（XcodeGen 工程）
4. 从现成 `*.xcodeproj/project.pbxproj` 推断（原生 Xcode / Capacitor / Flutter / React Native）
5. 内置默认值 / 报错

绝大多数情况只需要第 3 或第 4 条——工程里已经有 BUNDLE ID 和 scheme 名了。

## ship.config.json 长什么样

全部字段都可选，能给就给，不能给就推断：

```json
{
  "appName": "取景助手",
  "bundleId": "com.example.myapp",
  "scheme": "MyApp",
  "xcodeDir": "MyApp",
  "teamId": "ABCDE12345",
  "profileName": "MyApp AppStore",
  "feedbackEmail": "you@example.com",
  "testflightDescription": "一句话说明这个 App 做什么",
  "testflightWhatsNew": "本次要测什么"
}
```

`xcodeDir` 是源码目录名（含 Assets.xcassets 的那个），用于找 App 图标。
`testflightDescription` / `testflightWhatsNew` 是 TestFlight 里显示的两段文字，
不填就用通用文案，不会写死某个项目的业务描述。
"""

import json
import os
import plistlib
import re
import xml.etree.ElementTree as ET
from pathlib import Path

CONFIG_NAME = "ship.config.json"

DEFAULTS = {
    "appName": None,
    "bundleId": None,
    "scheme": None,
    "xcodeDir": None,
    "teamId": None,
    "profileName": None,
    "feedbackEmail": None,
    "testflightDescription": None,
    "testflightWhatsNew": None,
    "extensions": None,
    "appGroups": None,
    "icloudContainers": None,
    "xcodeproj": None,
    "xcworkspace": None,
    "marketingVersion": None,
    "buildNumber": None,
    "localPackages": None,
    "isCapacitor": None,
}

# 这些缺了就没法跑
REQUIRED = ("bundleId", "scheme")

# 扩展 / Watch 目标的 productType 集合
_APP_PRODUCT_TYPES = (
    "com.apple.product-type.application",
)
_EXTENSION_PRODUCT_TYPES = (
    "com.apple.product-type.app-extension",
    "com.apple.product-type.app-extension.widgets-extension",
    "com.apple.product-type.app-extension.intents-service",
    "com.apple.product-type.app-extension.messages",
    "com.apple.product-type.extensionkit-extension",
    "com.apple.product-type.application.watchapp2",
    "com.apple.product-type.watchkit2-extension",
)


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"  [警告] {path.name} 解析失败（{e}），忽略它改用推断值。")
        return {}


def _strip_scalar(val):
    """剥掉 YAML / pbxproj 标量两侧的空白、行尾注释与引号。"""
    val = re.sub(r"\s+#.*$", "", val.strip())
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        return val[1:-1].strip()
    return val.strip()


_UNRESOLVED_VAR_RE = re.compile(r"\$\{[^}]+\}|\$\([^)]+\)")


def has_unresolved_var(val):
    """判断字符串中是否仍含有未展开的 ${VAR} 或 $(VAR) 占位符。"""
    return bool(isinstance(val, str) and _UNRESOLVED_VAR_RE.search(val))


def _collect_project_env(ios_dir):
    """收集用于展开 project.yml 中 ${VAR} 占位符的变量表。

    优先级（由高到低）：
      1. 当前进程环境变量 os.environ（显式传入永远最高优先）
      2. 项目目录或上级目录的 .env 文件
      3. scripts/*.sh（如 scripts/generate-project.sh）中的默认值声明，
         例如 `export BUNDLE_ID_PREFIX="${BUNDLE_ID_PREFIX:-app.paperfolio.scanner}"`
    """
    env_map = {}
    base = Path(ios_dir)

    # 3. 从常见生成脚本提取 `${VAR:-default}` 或字面常量兜底（如 Paperfolio-iOS/scripts/generate-project.sh）
    sh_candidates = []
    for d in (base, base / "scripts", base.parent / "scripts"):
        if d.is_dir():
            sh_candidates.extend(sorted(d.glob("*.sh")))
    for sh_file in sh_candidates:
        try:
            sh_txt = sh_file.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        # 匹配: export FOO="${FOO:-default_val}" 或 FOO=${FOO:=default_val}
        for m in re.finditer(
            r'^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=["\']?\$\{\1:[-=]([^}"\']+)\}["\']?',
            sh_txt,
            re.M,
        ):
            env_map.setdefault(m.group(1), m.group(2).strip())
        # 匹配纯字面量: export BUNDLE_ID_PREFIX="com.example.app"
        for m in re.finditer(
            r'^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=["\']([^$"\'\n]+)["\']\s*(?:#.*)?$',
            sh_txt,
            re.M,
        ):
            env_map.setdefault(m.group(1), m.group(2).strip())

    # 2. .env 文件（若存在）
    for dotenv in (base.parent / ".env", base / ".env"):
        if not dotenv.is_file():
            continue
        try:
            for raw in dotenv.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[7:].strip()
                k, v = line.split("=", 1)
                k = k.strip()
                v = _strip_scalar(v)
                if k and v and "$" not in v:
                    env_map[k] = v
        except Exception:
            pass

    # 1. os.environ 最高优先
    for k, v in os.environ.items():
        if v:
            env_map[k] = v

    return env_map


def _expand_yml_vars(val, env_map):
    """展开 project.yml / entitlements 中的 `${VAR}`、`$(VAR)` 与 `${VAR:-default}`。"""
    if not isinstance(val, str) or "$" not in val:
        return val
    cur = val
    pattern = re.compile(
        r"\$\{([A-Za-z0-9_]+)(?::-([^}]*))?\}|\$\(([A-Za-z0-9_]+)(?::-([^)]*))?\)"
    )
    for _ in range(4):
        def _repl(m):
            key = m.group(1) or m.group(3)
            default_val = m.group(2) if m.group(1) else m.group(4)
            if env_map and key in env_map and env_map[key] != "" and env_map[key] != cur:
                return str(env_map[key])
            if default_val is not None:
                return default_val
            return m.group(0)

        nxt = pattern.sub(_repl, cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def _expand_prefix(val, prefix, env_map=None):
    """展开 XcodeGen 常见的 ${bundleIdPrefix} / $(bundleIdPrefix) 及环境变量占位。"""
    if not val:
        return val
    merged = dict(env_map or {})
    if prefix and not has_unresolved_var(prefix):
        merged.setdefault("bundleIdPrefix", prefix)
    return _expand_yml_vars(val, merged)


def _split_target_blocks(txt):
    """把 project.yml 的 targets 段按二级缩进拆成 [(target_name, block_text)]。

    只用标准库逐行切，不依赖 PyYAML，保持零第三方依赖。
    """
    lines = txt.splitlines()
    in_targets = False
    blocks = []
    cur_name = None
    cur_lines = []

    for raw in lines:
        stripped = raw.strip()
        if not in_targets:
            if re.match(r"^targets:\s*(?:#.*)?$", raw):
                in_targets = True
            continue

        # 遇到下一个顶层键（0 缩进非空非注释行），结束 targets 段
        if stripped and not stripped.startswith("#") and not raw.startswith(" "):
            break

        m = re.match(r"^  ([A-Za-z0-9_.\-]+):\s*(?:#.*)?$", raw)
        if m:
            if cur_name is not None:
                blocks.append((cur_name, "\n".join(cur_lines)))
            cur_name = m.group(1)
            cur_lines = []
        elif cur_name is not None:
            cur_lines.append(raw)

    if cur_name is not None:
        blocks.append((cur_name, "\n".join(cur_lines)))
    return blocks


def _read_entitlements_plist(ent_file, env=None):
    """从 .entitlements XML plist 提取 (app_groups, icloud_containers)，并展开构建变量。"""
    groups = []
    icloud = []
    if not ent_file or not Path(ent_file).is_file():
        return groups, icloud
    try:
        pl = plistlib.loads(Path(ent_file).read_bytes())
    except Exception:
        return groups, icloud
    if not isinstance(pl, dict):
        return groups, icloud

    def _clean_item(raw):
        s = _expand_yml_vars(raw.strip(), env) if env else raw.strip()
        if s.startswith("$(AppIdentifierPrefix)"):
            s = s[len("$(AppIdentifierPrefix)"):]
        elif s.startswith("${AppIdentifierPrefix}"):
            s = s[len("${AppIdentifierPrefix}"):]
        return s.strip()

    for g in (pl.get("com.apple.security.application-groups") or []):
        if isinstance(g, str) and g.strip():
            cg = _clean_item(g)
            if cg and not has_unresolved_var(cg) and cg not in groups:
                groups.append(cg)

    for key in ("com.apple.developer.icloud-container-identifiers",
                "com.apple.developer.ubiquity-container-identifiers"):
        for c in (pl.get(key) or []):
            if isinstance(c, str) and c.strip():
                cc = _clean_item(c)
                if cc and not has_unresolved_var(cc) and cc not in icloud:
                    icloud.append(cc)
    return groups, icloud


def _extract_yaml_string_list(block, key_regex):
    """从 project.yml target 块提取指定键的字符串列表。"""
    items = []

    def _add(v):
        v = _strip_scalar(v)
        if v and v not in items:
            items.append(v)

    for m in re.finditer(rf"^[ \t]*{key_regex}:[ \t]*(.*)$", block, re.M):
        tail = m.group(1).strip()
        if tail.startswith("[") and "]" in tail:
            inner = tail[1:tail.index("]")]
            for item in inner.split(","):
                _add(item)
        elif tail and not tail.startswith("#"):
            _add(tail)
        else:
            rest = block[m.end():].splitlines()
            for ln in rest:
                if not ln.strip() or ln.lstrip().startswith("#"):
                    continue
                item_m = re.match(r"^[ \t]+-\s*(.+)$", ln)
                if item_m:
                    _add(item_m.group(1))
                else:
                    break
    return items


def _extract_target_entitlements(block, ios_dir, env=None):
    """提取 project.yml target 的 (app_groups, icloud_containers)。

    兼容：
      - entitlements.properties 内联声明
      - entitlements.path 外部文件
      - CODE_SIGN_ENTITLEMENTS 与带条件键 "CODE_SIGN_ENTITLEMENTS[sdk=iphoneos*]"
      - 容器名内的 $(PRODUCT_BUNDLE_IDENTIFIER) / ${BUNDLE_ID_PREFIX} 变量展开
    """
    raw_groups = _extract_yaml_string_list(block, r"com\.apple\.security\.application-groups")
    raw_icloud = _extract_yaml_string_list(
        block,
        r"com\.apple\.developer\.(?:icloud-container-identifiers|ubiquity-container-identifiers)",
    )
    groups = []
    for g in raw_groups:
        eg = _expand_yml_vars(g, env) if env else g
        if eg and not has_unresolved_var(eg) and eg not in groups:
            groups.append(eg)
    icloud = []
    for c in raw_icloud:
        ec = _expand_yml_vars(c, env) if env else c
        if ec and not has_unresolved_var(ec) and ec not in icloud:
            icloud.append(ec)

    ent_paths = []
    m_ent = re.search(r"^[ \t]*entitlements:\s*\n(?:[ \t]+.*\n)*?[ \t]+path:\s*([^\s#]+)",
                      block, re.M)
    if m_ent:
        ent_paths.append(_strip_scalar(m_ent.group(1)))
    for m_cs in re.finditer(
        r'["\']?CODE_SIGN_ENTITLEMENTS(?:\[[^\]]*\])?["\']?:\s*([^\n#]+)',
        block,
    ):
        cand_p = _strip_scalar(m_cs.group(1))
        if cand_p and cand_p not in ent_paths:
            ent_paths.append(cand_p)

    for rel in ent_paths:
        rel_exp = _expand_yml_vars(rel, env) if env else rel
        f_groups, f_icloud = _read_entitlements_plist(Path(ios_dir) / rel_exp, env=env)
        for g in f_groups:
            if g not in groups:
                groups.append(g)
        for c in f_icloud:
            if c not in icloud:
                icloud.append(c)

    return groups, icloud


def _extract_app_groups(block, ios_dir):
    """提取单个 target 的 com.apple.security.application-groups 列表。"""
    groups, _ = _extract_target_entitlements(block, ios_dir)
    return groups


def _is_extension_type(t_type):
    if not t_type:
        return False
    if t_type in ("app-extension", "watchapp2", "watchkit2-extension"):
        return True
    if t_type in _EXTENSION_PRODUCT_TYPES:
        return True
    return (t_type.endswith(".app-extension")
            or ".app-extension." in t_type
            or t_type.endswith(".watchapp2")
            or t_type.endswith(".watchkit2-extension"))


def _extract_project_yml_packages(txt):
    """提取 project.yml 顶层 packages 段的本地 Swift Package 列表 [{name, path}]。"""
    lines = txt.splitlines()
    in_pkgs = False
    cur_pkg = None
    pkgs = []
    for raw in lines:
        stripped = raw.strip()
        if not in_pkgs:
            if re.match(r"^packages:\s*(?:#.*)?$", raw):
                in_pkgs = True
            continue
        if stripped and not stripped.startswith("#") and not raw.startswith(" "):
            break
        m_pkg = re.match(r"^  ([A-Za-z0-9_.\-]+):\s*(?:#.*)?$", raw)
        if m_pkg:
            cur_pkg = m_pkg.group(1)
            continue
        if cur_pkg:
            m_path = re.match(r"^\s{4,}path:\s*(.+)$", raw)
            if m_path:
                rel_p = _strip_scalar(m_path.group(1)).rstrip("/")
                if rel_p:
                    pkgs.append({"name": cur_pkg, "path": rel_p})
    return pkgs


def _infer_from_project_yml(ios_dir):
    """从 XcodeGen 的 project.yml 里把能推断的都推断出来。

    同时支持：
      - `${BUNDLE_ID_PREFIX}` / `${VAR:-default}` 等环境变量与脚本默认值展开
      - 多 target 工程里的 app-extension / watchapp2
      - `"CODE_SIGN_ENTITLEMENTS[sdk=iphoneos*]"` 条件权限文件与 `$(PRODUCT_BUNDLE_IDENTIFIER)` 展开
      - 字面量 `PROVISIONING_PROFILE_SPECIFIER` 与本地 Swift Package (`packages:`) 识别
    """
    p = Path(ios_dir) / "project.yml"
    if not p.exists():
        return {}
    txt = p.read_text(encoding="utf-8", errors="replace")
    out = {}

    env_map = _collect_project_env(ios_dir)
    m_prefix = re.search(r"^\s*bundleIdPrefix:\s*([^\n#]+)", txt, re.M)
    raw_prefix = _strip_scalar(m_prefix.group(1)) if m_prefix else ""
    prefix = _expand_yml_vars(raw_prefix, env_map) if raw_prefix else ""
    if prefix and not has_unresolved_var(prefix):
        env_map.setdefault("bundleIdPrefix", prefix)

    local_pkgs = _extract_project_yml_packages(txt)
    if local_pkgs:
        out["localPackages"] = local_pkgs

    target_blocks = _split_target_blocks(txt)
    app_block = ""
    app_target_name = ""
    extensions = []

    for t_name, block in target_blocks:
        m_type = re.search(r"^\s*type:\s*([^\s#]+)", block, re.M)
        t_type = _strip_scalar(m_type.group(1)) if m_type else ""

        if not app_block and (t_type == "application" or t_type == "com.apple.product-type.application"):
            app_block = block
            app_target_name = t_name
        elif _is_extension_type(t_type):
            m_bid = re.search(r"PRODUCT_BUNDLE_IDENTIFIER:\s*([^\n#]+)", block)
            ext_bid = _expand_prefix(_strip_scalar(m_bid.group(1)), prefix, env_map) if m_bid else ""
            ext_env = dict(env_map)
            ext_env["TARGET_NAME"] = t_name
            if ext_bid and not has_unresolved_var(ext_bid):
                ext_env["PRODUCT_BUNDLE_IDENTIFIER"] = ext_bid

            m_pt = re.search(r"NSExtensionPointIdentifier:\s*([^\s#]+)", block)
            ext_pt = _strip_scalar(m_pt.group(1)) if m_pt else ""
            ext_groups, ext_icloud = _extract_target_entitlements(block, ios_dir, env=ext_env)

            ext_prof = f"{t_name} AppStore"
            m_ep = re.search(r'["\']?PROVISIONING_PROFILE_SPECIFIER(?:\[[^\]]*\])?["\']?:\s*([^\n#]+)', block)
            if m_ep:
                cand_ep = _expand_yml_vars(_strip_scalar(m_ep.group(1)), ext_env)
                if cand_ep and not has_unresolved_var(cand_ep):
                    ext_prof = cand_ep

            ext_info = {
                "name": t_name,
                "bundleId": ext_bid,
                "profileName": ext_prof,
                "appGroups": ext_groups,
            }
            if ext_icloud:
                ext_info["icloudContainers"] = ext_icloud
            if ext_pt:
                ext_info["extensionPoint"] = ext_pt
            if "watch" in t_type:
                ext_info["productType"] = t_type
            extensions.append(ext_info)

    if not app_block and target_blocks:
        app_target_name, app_block = target_blocks[0]

    primary_txt = app_block or txt

    # scheme：优先 schemes 段的第一个 key，其次主 application target 名
    m = re.search(r"^schemes:\s*$\s*^  ([\w.\-]+):", txt, re.M)
    if m:
        out["scheme"] = m.group(1)
    elif app_target_name:
        out["scheme"] = app_target_name

    # xcodeDir 是源码目录，优先从主 application target 的 sources 取
    m = re.search(r"sources:\s*\n\s*-\s*path:\s*([^\s#]+)", primary_txt)
    if not m:
        m = re.search(r"sources:\s*\n\s*-\s*path:\s*([^\s#]+)", txt)
    if m:
        out["xcodeDir"] = _strip_scalar(m.group(1)).rstrip("/")
    elif "scheme" in out:
        out["xcodeDir"] = out["scheme"]

    m = re.search(r"PRODUCT_BUNDLE_IDENTIFIER:\s*([^\n#]+)", primary_txt)
    if not m:
        m = re.search(r"PRODUCT_BUNDLE_IDENTIFIER:\s*([^\n#]+)", txt)
    if m:
        out["bundleId"] = _expand_prefix(_strip_scalar(m.group(1)), prefix, env_map)

    app_env = dict(env_map)
    if app_target_name:
        app_env["TARGET_NAME"] = app_target_name
    if out.get("bundleId") and not has_unresolved_var(out["bundleId"]):
        app_env["PRODUCT_BUNDLE_IDENTIFIER"] = out["bundleId"]

    m_prof = re.search(r'["\']?PROVISIONING_PROFILE_SPECIFIER(?:\[[^\]]*\])?["\']?:\s*([^\n#]+)', primary_txt)
    if m_prof:
        cand_prof = _expand_yml_vars(_strip_scalar(m_prof.group(1)), app_env)
        if cand_prof and not has_unresolved_var(cand_prof):
            out["profileName"] = cand_prof

    m = re.search(r"CFBundleDisplayName:\s*(.+)", primary_txt)
    if not m:
        m = re.search(r"CFBundleDisplayName:\s*(.+)", txt)
    if m:
        out["appName"] = _strip_scalar(m.group(1))

    m = re.search(r"DEVELOPMENT_TEAM:\s*([^\n#]+)", primary_txt)
    if not m:
        m = re.search(r"DEVELOPMENT_TEAM:\s*([^\n#]+)", txt)
    if m:
        cand_team = _expand_yml_vars(_strip_scalar(m.group(1)), app_env)
        if cand_team and re.match(r"^[A-Z0-9]{10}$", cand_team):
            out["teamId"] = cand_team

    m_mv = re.search(r'MARKETING_VERSION:\s*"?([\w.\-]+)"?', primary_txt) or re.search(
        r'MARKETING_VERSION:\s*"?([\w.\-]+)"?', txt
    )
    if m_mv:
        out["marketingVersion"] = m_mv.group(1)

    m_bv = re.search(r'CURRENT_PROJECT_VERSION:\s*"?(\d+)"?', primary_txt) or re.search(
        r'CURRENT_PROJECT_VERSION:\s*"?(\d+)"?', txt
    )
    if m_bv:
        out["buildNumber"] = int(m_bv.group(1))

    app_groups, app_icloud = _extract_target_entitlements(primary_txt, ios_dir, env=app_env)
    if app_groups:
        out["appGroups"] = app_groups
    if app_icloud:
        out["icloudContainers"] = app_icloud

    if extensions:
        out["extensions"] = extensions

    return out


# ------------------------------------------------------------------ 原生 .xcodeproj 解析

def find_xcodeproj(search_dir):
    """在常见跨端与原生目录层级中定位主 *.xcodeproj（排除 Pods.xcodeproj）。

    扫描优先级：
      1. <search_dir>/*.xcodeproj（原生 iOS 工程根目录）
      2. <search_dir>/ios/*.xcodeproj（Flutter Runner.xcodeproj / React Native）
      3. <search_dir>/ios/App/*.xcodeproj（Capacitor 标准结构）
      4. <search_dir>/app/ios/*.xcodeproj 与 <search_dir>/app/ios/App/*.xcodeproj（Capacitor monorepo）
    """
    base = Path(search_dir)
    if not base.is_dir():
        return None
    if base.suffix == ".xcodeproj" and (base / "project.pbxproj").is_file():
        return base

    search_tiers = [
        base,
        base / "ios",
        base / "ios" / "App",
        base / "app" / "ios",
        base / "app" / "ios" / "App",
    ]
    for tier in search_tiers:
        if not tier.is_dir():
            continue
        cands = sorted(
            p for p in tier.glob("*.xcodeproj")
            if p.is_dir()
            and p.name.lower() != "pods.xcodeproj"
            and (p / "project.pbxproj").is_file()
        )
        if cands:
            # 若同目录既有 Runner.xcodeproj / App.xcodeproj 又有别的辅助工程，优先常见主工程名
            for preferred in ("App.xcodeproj", "Runner.xcodeproj"):
                for c in cands:
                    if c.name == preferred:
                        return c
            return cands[0]
    return None


def _unquote_pbx(val):
    """去掉 pbxproj 标量的首尾引号与转义。"""
    val = (val or "").strip()
    if val.endswith(";"):
        val = val[:-1].strip()
    val = re.sub(r"/\*.*?\*/", "", val).strip()
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        val = val[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return val.strip()


def _iter_pbx_objects(section_txt):
    """用括号配对遍历 pbxproj 某个 section 内的顶层 `ID /* comment */ = { ... };` 对象。"""
    header_re = re.compile(r"^\s*([A-Za-z0-9_.\-]+)(?:\s*/\*.*?\*/)?\s*=\s*\{", re.M)
    pos = 0
    n = len(section_txt)
    while pos < n:
        m = header_re.search(section_txt, pos)
        if not m:
            break
        obj_id = m.group(1)
        brace_start = m.end() - 1
        depth = 0
        in_str = False
        esc = False
        i = brace_start
        while i < n:
            ch = section_txt[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        body = section_txt[brace_start + 1:i]
                        yield obj_id, body
                        pos = i + 1
                        break
            i += 1
        else:
            break


def _extract_pbx_section(pbx_txt, isa_name):
    """截取 `/* Begin <isa_name> section */ ... /* End <isa_name> section */`。"""
    start_tag = f"/* Begin {isa_name} section */"
    end_tag = f"/* End {isa_name} section */"
    s = pbx_txt.find(start_tag)
    if s < 0:
        return ""
    e = pbx_txt.find(end_tag, s)
    if e < 0:
        return pbx_txt[s + len(start_tag):]
    return pbx_txt[s + len(start_tag):e]


def _parse_pbx_build_settings(body):
    """解析 XCBuildConfiguration 对象里的 `buildSettings = { ... };` 键值对。"""
    m = re.search(r"\bbuildSettings\s*=\s*\{", body)
    if not m:
        return {}
    brace_start = m.end() - 1
    depth = 0
    in_str = False
    esc = False
    end_idx = len(body)
    for i in range(brace_start, len(body)):
        ch = body[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end_idx = i
                    break
    inner = body[brace_start + 1:end_idx]
    settings = {}
    # 标量键值：KEY = "value"; 或 KEY = value;
    for km in re.finditer(
        r'^\s*("?[A-Za-z0-9_.\[\]=*]+"?)\s*=\s*("(?:\\.|[^"\\])*"|[^;()\n]+)\s*;',
        inner,
        re.M,
    ):
        k = _unquote_pbx(km.group(1))
        v = _unquote_pbx(km.group(2))
        settings[k] = v
    return settings


def _parse_xcconfig_file(path, seen=None):
    """递归读取 .xcconfig（支持 `#include` / `#include?`）。"""
    path = Path(path)
    if seen is None:
        seen = set()
    try:
        real = path.resolve()
    except Exception:
        real = path
    if real in seen or not path.is_file():
        return {}
    seen.add(real)

    out = {}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return out

    for raw in lines:
        # 去掉 // 行注释（注意不要误切 https://，但 xcconfig 配置行一般无 URL 或在引号内）
        line = re.sub(r"(?<!:)//.*$", "", raw).strip()
        if not line:
            continue
        inc = re.match(r'^#include\??\s+"([^"]+)"', line)
        if inc:
            inc_rel = inc.group(1)
            for cand in (path.parent / inc_rel, path.parent.parent / inc_rel):
                if cand.is_file():
                    out.update(_parse_xcconfig_file(cand, seen))
                    break
            continue
        m = re.match(r"^([A-Za-z0-9_]+)(?:\[[^\]]*\])?\s*=\s*(.*)$", line)
        if m:
            k = m.group(1).strip()
            v = m.group(2).strip().rstrip(";").strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
                v = v[1:-1]
            out[k] = v
    return out


def _expand_build_vars(val, env):
    """展开 `$(VAR)` 与 `${VAR}` 占位符（例如 `$(FLUTTER_BUILD_NAME)`、`$(TARGET_NAME)`）。"""
    if not isinstance(val, str) or "$" not in val:
        return val
    cur = val
    var_re = re.compile(r"\$\(([A-Za-z0-9_]+)(?::[^)]+)?\)|\$\{([A-Za-z0-9_]+)(?::[^}]+)?\}")
    for _ in range(4):
        def _repl(m):
            key = m.group(1) or m.group(2)
            if key in env and env[key] != cur:
                return str(env[key])
            return m.group(0)
        nxt = var_re.sub(_repl, cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def _resolve_pbx_file_paths(pbx_txt, proj_root):
    """建立 PBXFileReference id -> Path 映射，用于在磁碟上定位 .xcconfig / Info.plist / .entitlements。"""
    sec = _extract_pbx_section(pbx_txt, "PBXFileReference")
    if not sec:
        sec = pbx_txt
    refs = {}
    for obj_id, body in _iter_pbx_objects(sec):
        m_path = re.search(r'\bpath\s*=\s*("(?:\\.|[^"\\])*"|[^;\n]+)\s*;', body)
        if m_path:
            refs[obj_id] = _unquote_pbx(m_path.group(1))

    # 同时扫描 proj_root 下实际存在的文件，按文件名兜底（PBXGroup 经常带多级相对 path）
    by_name = {}
    try:
        for p in proj_root.rglob("*"):
            if not p.is_file():
                continue
            parts_low = {pt.lower() for pt in p.parts}
            if parts_low & {"pods", "build", "deriveddata", ".git", "node_modules"}:
                continue
            if p.suffix in (".xcconfig", ".plist", ".entitlements"):
                by_name.setdefault(p.name, []).append(p)
    except Exception:
        pass

    resolved = {}
    for obj_id, rel in refs.items():
        direct = proj_root / rel
        if direct.is_file():
            resolved[obj_id] = direct
            continue
        name = Path(rel).name
        hits = by_name.get(name) or []
        if len(hits) == 1:
            resolved[obj_id] = hits[0]
        elif hits:
            # 选路径尾部最匹配的
            norm_rel = rel.replace("\\", "/").lstrip("./")
            matched = [h for h in hits if h.as_posix().endswith(norm_rel)]
            resolved[obj_id] = matched[0] if matched else hits[0]
    return resolved, by_name


def _detect_xcscheme(xcodeproj, workspace, primary_target_name):
    """从 xcshareddata/xcschemes/*.xcscheme 提取与主应用关联的 scheme 名。"""
    scheme_dirs = []
    if workspace and Path(workspace).is_dir():
        scheme_dirs.append(Path(workspace) / "xcshareddata" / "xcschemes")
    scheme_dirs.append(Path(xcodeproj) / "xcshareddata" / "xcschemes")

    # xcuserdata 仅在没有 shared scheme 时做兜底
    user_dirs = list((Path(xcodeproj) / "xcuserdata").glob("*/xcschemes")) if (Path(xcodeproj) / "xcuserdata").is_dir() else []

    for dirs in (scheme_dirs, user_dirs):
        candidates = []
        for d in dirs:
            if d.is_dir():
                for f in sorted(d.glob("*.xcscheme")):
                    if not f.name.startswith("Pods-"):
                        candidates.append(f)
        if not candidates:
            continue

        # 优先选 BuildAction 里包含主 target 的 scheme
        if primary_target_name:
            for f in candidates:
                if f.stem == primary_target_name:
                    return f.stem
            for f in candidates:
                try:
                    root = ET.fromstring(f.read_text(encoding="utf-8", errors="replace"))
                    for ref in root.iter("BuildableReference"):
                        bp_name = ref.attrib.get("BlueprintName", "")
                        b_name = ref.attrib.get("BuildableName", "")
                        if bp_name == primary_target_name or b_name == f"{primary_target_name}.app":
                            return f.stem
                except Exception:
                    pass
        return candidates[0].stem

    return primary_target_name or Path(xcodeproj).stem


def _read_info_plist(plist_path, env):
    """读取 Info.plist 的常用字段并展开构建变量。"""
    if not plist_path or not Path(plist_path).is_file():
        return {}
    try:
        pl = plistlib.loads(Path(plist_path).read_bytes())
    except Exception:
        return {}
    if not isinstance(pl, dict):
        return {}
    out = {}
    for k in ("CFBundleDisplayName", "CFBundleName", "CFBundleIdentifier",
              "CFBundleShortVersionString", "CFBundleVersion"):
        v = pl.get(k)
        if isinstance(v, str) and v.strip():
            expanded = _expand_build_vars(v.strip(), env)
            if "$" not in expanded:
                out[k] = expanded
    # NSExtensionPointIdentifier
    ns_ext = pl.get("NSExtension")
    if isinstance(ns_ext, dict):
        pt = ns_ext.get("NSExtensionPointIdentifier")
        if isinstance(pt, str) and pt.strip():
            out["NSExtensionPointIdentifier"] = pt.strip()
    return out


def _locate_rel_file(rel_path, proj_root, search_dir, by_name):
    """把 buildSettings 里的相对路径（INFOPLIST_FILE / CODE_SIGN_ENTITLEMENTS）定位到真实文件。"""
    if not rel_path:
        return None
    clean = rel_path.replace("$(SRCROOT)/", "").replace("${SRCROOT}/", "").replace("$(PROJECT_DIR)/", "").strip()
    for base in (proj_root, Path(search_dir)):
        cand = base / clean
        if cand.is_file():
            return cand
    hits = by_name.get(Path(clean).name) or []
    if len(hits) == 1:
        return hits[0]
    norm = clean.replace("\\", "/").lstrip("./")
    for h in hits:
        if h.as_posix().endswith(norm):
            return h
    return hits[0] if hits else None


def _infer_from_xcodeproj(search_dir):
    """从现成 *.xcodeproj/project.pbxproj（含关联 .xcconfig / .xcscheme / .entitlements）推断完整配置。

    零第三方依赖，支持：
      - 原生 Xcode 单 Target / 多 Target（Widget / ShareExtension / Watch）工程（如 VIPCARD）
      - Capacitor 工程（`ios/App/App.xcodeproj` 或 `app/ios/App/App.xcodeproj`，如 shade-lab）
      - Flutter 工程（`ios/Runner.xcodeproj` + `Flutter/Generated.xcconfig`）
    """
    xcodeproj = find_xcodeproj(search_dir)
    if not xcodeproj:
        return {}

    search_path = Path(search_dir).resolve()
    xcodeproj = xcodeproj.resolve()
    proj_root = xcodeproj.parent
    pbx_path = xcodeproj / "project.pbxproj"
    try:
        pbx_txt = pbx_path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return {}

    file_refs, by_name = _resolve_pbx_file_paths(pbx_txt, proj_root)

    # 1. 解析所有 XCBuildConfiguration
    build_configs = {}
    for cfg_id, body in _iter_pbx_objects(_extract_pbx_section(pbx_txt, "XCBuildConfiguration")):
        m_name = re.search(r'\bname\s*=\s*("(?:\\.|[^"\\])*"|[^;\n]+)\s*;', body)
        cfg_name = _unquote_pbx(m_name.group(1)) if m_name else ""
        m_base = re.search(r"\bbaseConfigurationReference\s*=\s*([A-Za-z0-9_.\-]+)", body)
        base_ref = m_base.group(1) if m_base else ""
        base_settings = {}
        if base_ref and base_ref in file_refs:
            base_settings = _parse_xcconfig_file(file_refs[base_ref])
        inline_settings = _parse_pbx_build_settings(body)
        build_configs[cfg_id] = {
            "name": cfg_name,
            "base_settings": base_settings,
            "settings": inline_settings,
        }

    # 兜底收集目录里的常见全局 .xcconfig（如 Flutter/Generated.xcconfig）
    fallback_xcconfig = {}
    for xc_list in by_name.values():
        for xc_file in xc_list:
            if xc_file.suffix == ".xcconfig" and xc_file.name.lower() in (
                "generated.xcconfig", "release.xcconfig", "common.xcconfig", "base.xcconfig", "shared.xcconfig"
            ):
                for k, v in _parse_xcconfig_file(xc_file).items():
                    fallback_xcconfig.setdefault(k, v)

    # 2. 解析 XCConfigurationList -> [cfg_id, ...]
    config_lists = {}
    for list_id, body in _iter_pbx_objects(_extract_pbx_section(pbx_txt, "XCConfigurationList")):
        m_arr = re.search(r"\bbuildConfigurations\s*=\s*\((.*?)\)\s*;", body, re.S)
        ids = []
        if m_arr:
            for item_m in re.finditer(r"([A-Za-z0-9_.\-]+)(?:\s*/\*.*?\*/)?", m_arr.group(1)):
                cid = item_m.group(1)
                if cid in build_configs:
                    ids.append(cid)
        config_lists[list_id] = ids

    def _merge_config_list(list_id):
        """合并某 ConfigurationList 的设置，Release / Profile 优先于 Debug。"""
        cids = config_lists.get(list_id) or []
        ordered = sorted(
            cids,
            key=lambda cid: (
                2 if build_configs[cid]["name"].lower() == "release"
                else (1 if "release" in build_configs[cid]["name"].lower() or build_configs[cid]["name"].lower() == "profile"
                      else 0)
            ),
        )
        merged = {}
        for cid in ordered:
            bc = build_configs[cid]
            for k, v in bc["base_settings"].items():
                if v != "":
                    merged[k] = v
            for k, v in bc["settings"].items():
                if v != "":
                    merged[k] = v
        return merged

    # 3. Project 级默认 buildSettings
    project_settings = dict(fallback_xcconfig)
    for _pid, body in _iter_pbx_objects(_extract_pbx_section(pbx_txt, "PBXProject")):
        m_cl = re.search(r"\bbuildConfigurationList\s*=\s*([A-Za-z0-9_.\-]+)", body)
        if m_cl:
            project_settings.update(_merge_config_list(m_cl.group(1)))
            break

    # 4. 解析所有 PBXNativeTarget
    raw_targets = []
    for tid, body in _iter_pbx_objects(_extract_pbx_section(pbx_txt, "PBXNativeTarget")):
        m_name = re.search(r'\bname\s*=\s*("(?:\\.|[^"\\])*"|[^;\n]+)\s*;', body)
        t_name = _unquote_pbx(m_name.group(1)) if m_name else ""
        m_pt = re.search(r'\bproductType\s*=\s*("(?:\\.|[^"\\])*"|[^;\n]+)\s*;', body)
        p_type = _unquote_pbx(m_pt.group(1)) if m_pt else ""
        m_cl = re.search(r"\bbuildConfigurationList\s*=\s*([A-Za-z0-9_.\-]+)", body)
        cl_id = m_cl.group(1) if m_cl else ""

        env = dict(project_settings)
        env["TARGET_NAME"] = t_name
        env.setdefault("PRODUCT_NAME", t_name)
        env.update(_merge_config_list(cl_id))
        if env.get("PRODUCT_NAME") in ("$(TARGET_NAME)", "${TARGET_NAME}"):
            env["PRODUCT_NAME"] = t_name

        # 展开所有环境变量
        expanded_env = {k: _expand_build_vars(v, env) for k, v in env.items()}
        raw_targets.append({
            "id": tid,
            "name": t_name,
            "productType": p_type,
            "settings": expanded_env,
        })

    # 选主 application target（排除 watchapp2 与测试 bundle）
    app_target = None
    ext_targets = []
    for t in raw_targets:
        pt = t["productType"]
        if pt in _APP_PRODUCT_TYPES and app_target is None:
            app_target = t
        elif _is_extension_type(pt):
            ext_targets.append(t)

    if app_target is None and raw_targets:
        # 兜底：排除 test target 后取第一个
        non_tests = [t for t in raw_targets if "test" not in t["productType"].lower()]
        app_target = non_tests[0] if non_tests else raw_targets[0]

    if app_target is None:
        return {}

    out = {}
    try:
        out["xcodeproj"] = xcodeproj.relative_to(search_path).as_posix()
    except ValueError:
        out["xcodeproj"] = xcodeproj.as_posix()

    # 检查同级 .xcworkspace（排除 Pods.xcworkspace 与 .xcodeproj 内部的 project.xcworkspace）
    workspaces = sorted(
        w for w in proj_root.glob("*.xcworkspace")
        if w.is_dir() and w.name.lower() != "pods.xcworkspace"
    )
    if workspaces:
        pref_ws = next((w for w in workspaces if w.stem == xcodeproj.stem), workspaces[0])
        try:
            out["xcworkspace"] = pref_ws.relative_to(search_path).as_posix()
        except ValueError:
            out["xcworkspace"] = pref_ws.as_posix()
    else:
        pref_ws = None

    s = app_target["settings"]
    t_name = app_target["name"]

    info_file = _locate_rel_file(s.get("INFOPLIST_FILE"), proj_root, search_path, by_name)
    info_pl = _read_info_plist(info_file, s)

    # scheme
    out["scheme"] = _detect_xcscheme(xcodeproj, pref_ws, t_name)

    # bundleId
    bid = s.get("PRODUCT_BUNDLE_IDENTIFIER") or info_pl.get("CFBundleIdentifier") or ""
    if bid and "$" not in bid:
        out["bundleId"] = bid

    # appName
    app_name = (
        s.get("INFOPLIST_KEY_CFBundleDisplayName")
        or info_pl.get("CFBundleDisplayName")
        or s.get("INFOPLIST_KEY_CFBundleName")
        or info_pl.get("CFBundleName")
        or s.get("PRODUCT_NAME")
        or t_name
    )
    if app_name and "$" not in app_name:
        out["appName"] = app_name

    # teamId
    team_id = s.get("DEVELOPMENT_TEAM") or ""
    if team_id and "$" not in team_id:
        out["teamId"] = team_id

    # marketingVersion & buildNumber
    mv = (
        s.get("MARKETING_VERSION")
        or info_pl.get("CFBundleShortVersionString")
        or s.get("FLUTTER_BUILD_NAME")
        or ""
    )
    if mv and "$" not in mv:
        out["marketingVersion"] = mv

    bv_raw = (
        s.get("CURRENT_PROJECT_VERSION")
        or info_pl.get("CFBundleVersion")
        or s.get("FLUTTER_BUILD_NUMBER")
        or ""
    )
    if bv_raw and re.match(r"^\d+$", str(bv_raw).strip()):
        out["buildNumber"] = int(str(bv_raw).strip())

    # xcodeDir（用于找 Assets.xcassets/AppIcon.appiconset）
    xcode_dir = None
    cands_for_assets = []
    if info_file:
        cands_for_assets.append(info_file.parent)
    cands_for_assets.extend([
        proj_root / t_name,
        proj_root / "App",
        proj_root / "Runner",
        proj_root,
    ])
    for cand in cands_for_assets:
        if (cand / "Assets.xcassets").is_dir():
            xcode_dir = cand
            break
    if xcode_dir is None:
        # 在 proj_root 下搜第一个非 Pods 的 Assets.xcassets
        for ac in sorted(proj_root.rglob("Assets.xcassets")):
            if ac.is_dir() and "pods" not in {pt.lower() for pt in ac.parts}:
                xcode_dir = ac.parent
                break
    if xcode_dir is None:
        xcode_dir = (proj_root / t_name) if (proj_root / t_name).is_dir() else proj_root

    try:
        rel_xdir = xcode_dir.resolve().relative_to(search_path).as_posix()
        out["xcodeDir"] = rel_xdir if rel_xdir else "."
    except ValueError:
        out["xcodeDir"] = xcode_dir.name

    def _pick_setting(settings_dict, base_key):
        if base_key in settings_dict and settings_dict[base_key]:
            return settings_dict[base_key]
        prefix_k = base_key + "["
        for k_item, v_item in settings_dict.items():
            if k_item.startswith(prefix_k) and v_item:
                return v_item
        return ""

    # 主应用 PROVISIONING_PROFILE_SPECIFIER（如 shade-lab 中已显式写死的描述文件名）
    main_prof_spec = _pick_setting(s, "PROVISIONING_PROFILE_SPECIFIER")
    if main_prof_spec and "$" not in main_prof_spec:
        out["profileName"] = main_prof_spec

    # 主应用 entitlements（兼容 CODE_SIGN_ENTITLEMENTS 与 CODE_SIGN_ENTITLEMENTS[sdk=iphoneos*]）
    ent_rel = _pick_setting(s, "CODE_SIGN_ENTITLEMENTS")
    ent_file = _locate_rel_file(ent_rel, proj_root, search_path, by_name)
    app_groups, app_icloud = _read_entitlements_plist(ent_file, env=s)
    if app_groups:
        out["appGroups"] = app_groups
    if app_icloud:
        out["icloudContainers"] = app_icloud

    # 本地 Swift Package 依赖（XCLocalSwiftPackageReference，例如 Capacitor 8 的 CapApp-SPM）
    local_packages = []
    for _pkg_id, pkg_body in _iter_pbx_objects(_extract_pbx_section(pbx_txt, "XCLocalSwiftPackageReference")):
        m_rp = re.search(r'\brelativePath\s*=\s*("(?:\\.|[^"\\])*"|[^;\n]+)\s*;', pkg_body)
        if not m_rp:
            continue
        rp = _unquote_pbx(m_rp.group(1)).rstrip("/")
        if not rp:
            continue
        abs_pkg = (proj_root / rp).resolve()
        try:
            rel_pkg = abs_pkg.relative_to(search_path).as_posix()
        except ValueError:
            rel_pkg = rp
        local_packages.append({
            "name": Path(rp).name,
            "path": rel_pkg,
        })
    if local_packages:
        out["localPackages"] = local_packages

    # 检测是否为 Capacitor 工程（含 capacitor.config.json / CapApp-SPM）
    is_cap = (
        (proj_root / "App" / "capacitor.config.json").is_file()
        or (proj_root / "capacitor.config.json").is_file()
        or any(p["name"] == "CapApp-SPM" for p in local_packages)
        or any(
            (search_path / rel_c).is_file()
            for rel_c in ("capacitor.config.ts", "capacitor.config.js", "capacitor.config.json",
                          "app/capacitor.config.ts", "app/capacitor.config.js", "app/capacitor.config.json")
        )
    )
    if is_cap:
        out["isCapacitor"] = True

    # 扩展与 Watch targets
    extensions = []
    for et in ext_targets:
        es = et["settings"]
        ename = et["name"]
        e_info_file = _locate_rel_file(es.get("INFOPLIST_FILE"), proj_root, search_path, by_name)
        e_info_pl = _read_info_plist(e_info_file, es)
        ebid = es.get("PRODUCT_BUNDLE_IDENTIFIER") or e_info_pl.get("CFBundleIdentifier") or ""
        if "$" in ebid:
            ebid = ""
        e_ent_rel = _pick_setting(es, "CODE_SIGN_ENTITLEMENTS")
        e_ent_file = _locate_rel_file(e_ent_rel, proj_root, search_path, by_name)
        e_groups, e_icloud = _read_entitlements_plist(e_ent_file, env=es)
        e_prof_spec = _pick_setting(es, "PROVISIONING_PROFILE_SPECIFIER")
        e_prof_name = e_prof_spec if (e_prof_spec and "$" not in e_prof_spec) else f"{ename} AppStore"
        ext_item = {
            "name": ename,
            "bundleId": ebid,
            "profileName": e_prof_name,
            "appGroups": e_groups,
        }
        if e_icloud:
            ext_item["icloudContainers"] = e_icloud
        pt_id = e_info_pl.get("NSExtensionPointIdentifier") or es.get("INFOPLIST_KEY_NSExtensionPointIdentifier")
        if pt_id:
            ext_item["extensionPoint"] = pt_id
        if et["productType"]:
            ext_item["productType"] = et["productType"]
        extensions.append(ext_item)

    if extensions:
        out["extensions"] = extensions

    return out


# ------------------------------------------------------------------ 版本读写（同时支持 project.yml 与 .xcodeproj）

def read_project_version_info(ios_dir):
    """读取项目版本号，返回 (marketing_version, build_number_int, source_label)。

    优先读 project.yml；不存在时回退到 *.xcodeproj/project.pbxproj（及关联 .xcconfig / Info.plist）。
    """
    ios_dir = Path(ios_dir)
    yml = ios_dir / "project.yml"
    if yml.is_file():
        txt = yml.read_text(encoding="utf-8", errors="replace")
        m = re.search(r'MARKETING_VERSION:\s*"?([\w.\-]+)"?', txt)
        b = re.search(r'CURRENT_PROJECT_VERSION:\s*"?(\d+)"?', txt)
        return (
            m.group(1) if m else None,
            int(b.group(1)) if b else None,
            "project.yml",
        )

    info = _infer_from_xcodeproj(ios_dir)
    if info:
        src = info.get("xcodeproj") or "project.pbxproj"
        return info.get("marketingVersion"), info.get("buildNumber"), src

    return None, None, None


def bump_project_build_number(ios_dir):
    """将项目的构建号（CURRENT_PROJECT_VERSION）递增 1。

    返回 (old_int, new_int, [modified_relative_paths])。
    支持：
      1. project.yml（同步更新所有同旧号 target，避免主包与内嵌扩展 CFBundleVersion 不一致被拒）
      2. *.xcodeproj/project.pbxproj（同步更新所有同旧号配置）
      3. 若 pbxproj 通过 $(FLUTTER_BUILD_NUMBER) 或 .xcconfig 注入构建号，则更新对应 .xcconfig
    """
    ios_dir = Path(ios_dir).resolve()
    yml = ios_dir / "project.yml"
    if yml.is_file():
        txt = yml.read_text(encoding="utf-8")
        m = re.search(r'(CURRENT_PROJECT_VERSION:\s*"?)(\d+)("?)', txt)
        if not m:
            raise RuntimeError("project.yml 里没找到 CURRENT_PROJECT_VERSION。")
        old = int(m.group(2))
        new = old + 1
        new_txt = re.sub(
            rf'(CURRENT_PROJECT_VERSION:\s*"?){old}\b("?)',
            lambda mm: f"{mm.group(1)}{new}{mm.group(2)}",
            txt,
        )
        yml.write_text(new_txt, encoding="utf-8")
        return old, new, ["project.yml"]

    xcodeproj = find_xcodeproj(ios_dir)
    if not xcodeproj:
        raise RuntimeError("当前目录既没有 project.yml，也没有 *.xcodeproj。")

    xcodeproj = xcodeproj.resolve()
    pbx_path = xcodeproj / "project.pbxproj"
    pbx_txt = pbx_path.read_text(encoding="utf-8", errors="replace")

    # 优先取推断出的主应用当前构建号，确保多 target 文件里精准替换该号
    inferred = _infer_from_xcodeproj(ios_dir)
    target_old = inferred.get("buildNumber")

    lit_matches = list(re.finditer(r'(\bCURRENT_PROJECT_VERSION\s*=\s*"?)(\d+)("?\s*;)', pbx_txt))
    if lit_matches:
        old = target_old if (target_old is not None and any(int(m.group(2)) == target_old for m in lit_matches)) else int(lit_matches[0].group(2))
        new = old + 1
        new_pbx = re.sub(
            rf'(\bCURRENT_PROJECT_VERSION\s*=\s*"?){old}("?\s*;)',
            lambda mm: f"{mm.group(1)}{new}{mm.group(2)}",
            pbx_txt,
        )
        pbx_path.write_text(new_pbx, encoding="utf-8")
        try:
            rel = pbx_path.relative_to(ios_dir).as_posix()
        except ValueError:
            rel = pbx_path.as_posix()
        return old, new, [rel]

    # 回退：检查关联 .xcconfig 里的 CURRENT_PROJECT_VERSION 或 FLUTTER_BUILD_NUMBER
    for xc in sorted(xcodeproj.parent.rglob("*.xcconfig")):
        if "pods" in {pt.lower() for pt in xc.parts}:
            continue
        xc_txt = xc.read_text(encoding="utf-8", errors="replace")
        for key in ("CURRENT_PROJECT_VERSION", "FLUTTER_BUILD_NUMBER"):
            m_xc = re.search(rf"^(\s*{key}\s*=\s*\"?)(\d+)(\"?\s*)$", xc_txt, re.M)
            if m_xc:
                old = int(m_xc.group(2))
                new = old + 1
                new_xc = (
                    xc_txt[:m_xc.start()]
                    + f"{m_xc.group(1)}{new}{m_xc.group(3)}"
                    + xc_txt[m_xc.end():]
                )
                xc.write_text(new_xc, encoding="utf-8")
                try:
                    rel = xc.relative_to(ios_dir).as_posix()
                except ValueError:
                    rel = xc.as_posix()
                return old, new, [rel]

    raise RuntimeError(f"{xcodeproj.name}/project.pbxproj 里没找到可递增的整数 CURRENT_PROJECT_VERSION。")


# ------------------------------------------------------------------ 统一加载与写出

def load(ios_dir, overrides=None):
    """读配置，返回一个 dict。

    优先级：命令行 overrides > ship.config.json > project.yml 推断 > *.xcodeproj 推断。
    """
    ios_dir = Path(ios_dir)
    cfg = dict(DEFAULTS)

    # 2. ship.config.json：先找 ios/，再找项目根
    raw_json = {}
    for cand in (ios_dir / CONFIG_NAME, ios_dir.parent / CONFIG_NAME):
        if cand.exists():
            raw_json = _read_json(cand)
            cfg.update({k: v for k, v in raw_json.items() if k in DEFAULTS})
            cfg["_source"] = str(cand)
            break

    # 3. 从 project.yml 补空；没有 project.yml 时从 *.xcodeproj 补空
    yml_inferred = _infer_from_project_yml(ios_dir)
    if yml_inferred:
        for k, v in yml_inferred.items():
            if not cfg.get(k) and v is not None and v != "":
                cfg[k] = v
                cfg.setdefault("_inferred", []).append(k)
        cfg.setdefault("_inferred_from", "project.yml")
    else:
        pbx_inferred = _infer_from_xcodeproj(ios_dir)
        if pbx_inferred:
            for k, v in pbx_inferred.items():
                if not cfg.get(k) and v is not None and v != "":
                    cfg[k] = v
                    cfg.setdefault("_inferred", []).append(k)
            cfg.setdefault("_inferred_from", pbx_inferred.get("xcodeproj") or "project.pbxproj")

    # 兼容早期单扩展配置键 widgetBundleId / widgetProfileName（如 qingchi-ios/ship.config.json）
    legacy_w_bid = (raw_json.get("widgetBundleId") or "").strip() if isinstance(raw_json, dict) else ""
    legacy_w_prof = (raw_json.get("widgetProfileName") or "").strip() if isinstance(raw_json, dict) else ""
    if (legacy_w_bid or legacy_w_prof) and not (isinstance(raw_json, dict) and raw_json.get("extensions")):
        exts = list(cfg.get("extensions") or [])
        matched_ext = False
        for ext in exts:
            if not isinstance(ext, dict):
                continue
            if (legacy_w_bid and ext.get("bundleId") == legacy_w_bid) or (
                not legacy_w_bid and ("widget" in (ext.get("name") or "").lower()
                                      or "widget" in (ext.get("extensionPoint") or "").lower())
            ):
                if legacy_w_bid and not ext.get("bundleId"):
                    ext["bundleId"] = legacy_w_bid
                if legacy_w_prof:
                    ext["profileName"] = legacy_w_prof
                matched_ext = True
                break
        if not matched_ext and legacy_w_bid:
            exts.append({
                "name": "WidgetExtension",
                "bundleId": legacy_w_bid,
                "profileName": legacy_w_prof or "WidgetExtension AppStore",
                "appGroups": [],
            })
        if exts:
            cfg["extensions"] = exts

    # 1. 命令行覆盖
    for k, v in (overrides or {}).items():
        if k in DEFAULTS and v:
            cfg[k] = v

    # scheme 推断出来了，profileName 跟着派生
    if not cfg.get("profileName") and cfg.get("scheme"):
        cfg["profileName"] = f"{cfg['scheme']} AppStore"

    # teamId 兜底：从 secrets.txt 里捞
    if not cfg.get("teamId"):
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "tf_cfg", Path(__file__).resolve().parent / "testflight.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            sec = mod.read_secrets()
            if sec.get("APPLE_TEAM_ID"):
                cfg["teamId"] = sec["APPLE_TEAM_ID"]
        except Exception:
            pass

    return cfg


def find_unresolved_fields(cfg):
    """返回仍含未展开 ${VAR} / $(VAR) 占位符的关键字段 dict {field: raw_value}。"""
    bad_vars = {}
    for k in ("bundleId", "scheme", "profileName"):
        v = (cfg or {}).get(k)
        if has_unresolved_var(v):
            bad_vars[k] = v
    return bad_vars


def validate(cfg):
    """返回缺失或仍含未展开变量占位符的必填项名字列表。"""
    return [k for k in REQUIRED if not cfg.get(k) or has_unresolved_var(cfg.get(k))]


def describe(cfg):
    """给 doctor 用的一小段说明：这些值是从哪来的。"""
    src = cfg.get("_source")
    inferred = cfg.get("_inferred") or []
    if src:
        return f"配置来自 {Path(src).name}"
    if inferred:
        where = cfg.get("_inferred_from") or "project.yml"
        return f"从 {where} 推断出：{', '.join(inferred)}"
    return "全部使用命令行参数"


def write_example(path, ios_dir=None):
    """生成一份样板配置。

    已经从 project.yml 或 *.xcodeproj 推断出来的值直接填进去（省得用户改一遍还改错），
    推断不出来的留占位，并在返回时告诉调用方哪些还要手填。
    """
    path = Path(path)
    ios_dir = Path(ios_dir) if ios_dir else path.parent

    sample = {
        "appName": "MyApp",
        "bundleId": "com.example.myapp",
        "scheme": "MyApp",
        "xcodeDir": "App",
        "teamId": "",
        "profileName": "",
        "feedbackEmail": "",
        "testflightDescription": "",
        "testflightWhatsNew": "",
    }

    inferred = _infer_from_project_yml(ios_dir)
    if not inferred:
        inferred = _infer_from_xcodeproj(ios_dir)

    filled = []
    for k, v in inferred.items():
        if k in sample and v and not has_unresolved_var(v):
            sample[k] = v
            filled.append(k)

    if sample["scheme"] and not sample["profileName"]:
        sample["profileName"] = f"{sample['scheme']} AppStore"

    # 原生 .xcodeproj 工程记录工程相对路径与权限容器
    for opt_key in ("xcodeproj", "xcworkspace", "appGroups", "icloudContainers"):
        if inferred.get(opt_key):
            sample[opt_key] = inferred[opt_key]
            filled.append(opt_key)

    # 多 target 工程：检测到 app-extension / watchapp2 时写入 extensions；单 target 保持原样不加空字段
    if inferred.get("extensions"):
        sample["extensions"] = inferred["extensions"]
        filled.append("extensions")

    path.write_text(json.dumps(sample, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    return path, filled
