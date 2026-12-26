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
3. 从 `project.yml` 推断（XcodeGen 工程里这些都写着，没必要重复填）
4. 内置默认值 / 报错

绝大多数情况只需要第 3 条——工程里已经有 BUNDLE ID 和 scheme 名了。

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
import plistlib
import re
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
}

# 这些缺了就没法跑
REQUIRED = ("bundleId", "scheme")


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"  [警告] {path.name} 解析失败（{e}），忽略它改用推断值。")
        return {}


def _strip_scalar(val):
    """剥掉 YAML 标量两侧的空白、行尾注释与引号。"""
    val = re.sub(r"\s+#.*$", "", val.strip())
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        return val[1:-1].strip()
    return val.strip()


def _expand_prefix(val, prefix):
    """展开 XcodeGen 常见的 ${bundleIdPrefix} / $(bundleIdPrefix) 占位。"""
    if not val or not prefix:
        return val
    return (val.replace("${bundleIdPrefix}", prefix)
               .replace("$(bundleIdPrefix)", prefix))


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


def _extract_app_groups(block, ios_dir):
    """提取单个 target 的 com.apple.security.application-groups 列表。

    兼容三种常见写法：
      1. project.yml 内联列表（多行 `- group.xxx`）
      2. project.yml 行内数组（`[group.xxx, group.yyy]`）
      3. 引用外部 .entitlements XML plist（`entitlements.path` 或 `CODE_SIGN_ENTITLEMENTS`）
    """
    groups = []

    def _add(g):
        g = _strip_scalar(g)
        if g and g not in groups:
            groups.append(g)

    for m in re.finditer(r"^[ \t]*com\.apple\.security\.application-groups:[ \t]*(.*)$",
                         block, re.M):
        tail = m.group(1).strip()
        if tail.startswith("[") and "]" in tail:
            inner = tail[1:tail.index("]")]
            for item in inner.split(","):
                _add(item)
        elif tail and not tail.startswith("#"):
            _add(tail)
        else:
            # 读取紧随其后的 `- group.xxx` 列表项
            rest = block[m.end():].splitlines()
            for ln in rest:
                if not ln.strip() or ln.lstrip().startswith("#"):
                    continue
                item_m = re.match(r"^[ \t]+-\s*(.+)$", ln)
                if item_m:
                    _add(item_m.group(1))
                else:
                    break

    # 外部 .entitlements 文件兜底
    ent_paths = []
    m_ent = re.search(r"^[ \t]*entitlements:\s*\n(?:[ \t]+.*\n)*?[ \t]+path:\s*([^\s#]+)",
                      block, re.M)
    if m_ent:
        ent_paths.append(_strip_scalar(m_ent.group(1)))
    m_cs = re.search(r"CODE_SIGN_ENTITLEMENTS:\s*([^\s#]+)", block)
    if m_cs:
        ent_paths.append(_strip_scalar(m_cs.group(1)))

    for rel in ent_paths:
        ent_file = Path(ios_dir) / rel
        if ent_file.is_file():
            try:
                pl = plistlib.loads(ent_file.read_bytes())
                for g in (pl.get("com.apple.security.application-groups") or []):
                    if isinstance(g, str):
                        _add(g)
            except Exception:
                pass

    return groups


def _infer_from_project_yml(ios_dir):
    """从 XcodeGen 的 project.yml 里把能推断的都推断出来。

    这里用正则与缩进分块而不是解析 YAML，因为不引入额外依赖——
    project.yml 只是我们自己的配置文件，格式稳定。
    同时识别多 target 工程里的 app-extension（WidgetKit / ShareExtension 等）
    及其 PRODUCT_BUNDLE_IDENTIFIER 与 App Groups。
    """
    p = Path(ios_dir) / "project.yml"
    if not p.exists():
        return {}
    txt = p.read_text(encoding="utf-8", errors="replace")
    out = {}

    m_prefix = re.search(r"^\s*bundleIdPrefix:\s*([\w.\-]+)", txt, re.M)
    prefix = m_prefix.group(1) if m_prefix else ""

    target_blocks = _split_target_blocks(txt)
    app_block = ""
    app_target_name = ""
    extensions = []

    for t_name, block in target_blocks:
        m_type = re.search(r"^\s*type:\s*([^\s#]+)", block, re.M)
        t_type = _strip_scalar(m_type.group(1)) if m_type else ""

        if not app_block and (t_type == "application" or t_type.endswith(".application")):
            app_block = block
            app_target_name = t_name
        elif t_type == "app-extension" or t_type.endswith(".app-extension"):
            m_bid = re.search(r"PRODUCT_BUNDLE_IDENTIFIER:\s*([^\s#]+)", block)
            ext_bid = _expand_prefix(_strip_scalar(m_bid.group(1)), prefix) if m_bid else ""
            m_pt = re.search(r"NSExtensionPointIdentifier:\s*([^\s#]+)", block)
            ext_pt = _strip_scalar(m_pt.group(1)) if m_pt else ""
            ext_groups = _extract_app_groups(block, ios_dir)

            ext_info = {
                "name": t_name,
                "bundleId": ext_bid,
                "profileName": f"{t_name} AppStore",
                "appGroups": ext_groups,
            }
            if ext_pt:
                ext_info["extensionPoint"] = ext_pt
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

    # xcodeDir 是**源码目录**，不是 target 名——两者经常不同名。
    # （模板里 target 叫 MyApp，但源码放在 App/ 下。）
    # 优先从主 application target 的 sources 取，避免排在前面的扩展 target 抢走。
    m = re.search(r"sources:\s*\n\s*-\s*path:\s*([^\s#]+)", primary_txt)
    if not m:
        m = re.search(r"sources:\s*\n\s*-\s*path:\s*([^\s#]+)", txt)
    if m:
        out["xcodeDir"] = _strip_scalar(m.group(1)).rstrip("/")
    elif "scheme" in out:
        out["xcodeDir"] = out["scheme"]

    m = re.search(r"PRODUCT_BUNDLE_IDENTIFIER:\s*([^\s#]+)", primary_txt)
    if not m:
        m = re.search(r"PRODUCT_BUNDLE_IDENTIFIER:\s*([^\s#]+)", txt)
    if m:
        out["bundleId"] = _expand_prefix(_strip_scalar(m.group(1)), prefix)

    m = re.search(r"CFBundleDisplayName:\s*(.+)", primary_txt)
    if not m:
        m = re.search(r"CFBundleDisplayName:\s*(.+)", txt)
    if m:
        out["appName"] = _strip_scalar(m.group(1))

    m = re.search(r"DEVELOPMENT_TEAM:\s*([A-Z0-9]+)", primary_txt)
    if not m:
        m = re.search(r"DEVELOPMENT_TEAM:\s*([A-Z0-9]+)", txt)
    if m:
        out["teamId"] = m.group(1)

    if extensions:
        out["extensions"] = extensions

    return out


def load(ios_dir, overrides=None):
    """读配置，返回一个 dict。

    ios_dir 是项目的 ios/ 目录（含 project.yml 的那层）。
    overrides 是命令行传进来的值，优先级最高，None 的项会被忽略。
    """
    ios_dir = Path(ios_dir)
    cfg = dict(DEFAULTS)

    # 2. ship.config.json：先找 ios/，再找项目根
    for cand in (ios_dir / CONFIG_NAME, ios_dir.parent / CONFIG_NAME):
        if cand.exists():
            cfg.update({k: v for k, v in _read_json(cand).items() if k in DEFAULTS})
            cfg["_source"] = str(cand)
            break

    # 3. 从 project.yml 补空
    inferred = _infer_from_project_yml(ios_dir)
    for k, v in inferred.items():
        if not cfg.get(k) and v:
            cfg[k] = v
            cfg.setdefault("_inferred", []).append(k)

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


def validate(cfg):
    """返回缺失的必填项名字列表。"""
    return [k for k in REQUIRED if not cfg.get(k)]


def describe(cfg):
    """给 doctor 用的一小段说明：这些值是从哪来的。"""
    src = cfg.get("_source")
    inferred = cfg.get("_inferred") or []
    if src:
        return f"配置来自 {Path(src).name}"
    if inferred:
        return f"从 project.yml 推断出：{', '.join(inferred)}"
    return "全部使用命令行参数"


def write_example(path, ios_dir=None):
    """生成一份样板配置。

    已经从 project.yml 推断出来的值直接填进去（省得用户改一遍还改错），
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
    filled = []
    for k, v in inferred.items():
        if k in sample and v:
            sample[k] = v
            filled.append(k)

    if sample["scheme"] and not sample["profileName"]:
        sample["profileName"] = f"{sample['scheme']} AppStore"

    # 多 target 工程：检测到 app-extension 时写入 extensions；单 target 保持原样不加空字段
    if inferred.get("extensions"):
        sample["extensions"] = inferred["extensions"]
        filled.append("extensions")

    path.write_text(json.dumps(sample, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    return path, filled
