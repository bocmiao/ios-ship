#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Thin CLI wrapper exposing `tools/ship.py` as the `ios-ship` console command.

Allows installing via `pipx install .` or `pip install .` while keeping
`python tools/ship.py` 100% standalone when `tools/` is copied into a project.
"""

import importlib.util
import os
import sys
from pathlib import Path


def _has_xcodeproj(d):
    if not d.is_dir():
        return False
    return any(
        p.is_dir() and p.name.lower() != "pods.xcodeproj" and (p / "project.pbxproj").is_file()
        for p in d.glob("*.xcodeproj")
    )


def _detect_project_dir(cwd):
    """Resolve the target iOS directory (containing project.yml, ship.config.json, or *.xcodeproj)."""
    cwd = Path(cwd).resolve()
    if (cwd / "project.yml").exists() or (cwd / "ship.config.json").exists() or _has_xcodeproj(cwd):
        return cwd
    if (cwd / "ios" / "project.yml").exists() or (cwd / "ios" / "ship.config.json").exists():
        return cwd / "ios"
    # Native .xcodeproj in ios/, ios/App/ (Capacitor), app/ios/App/ (Capacitor monorepo):
    # keep cwd as IOS_DIR so relative xcodeproj paths & root git commands resolve cleanly!
    for sub in (cwd / "ios", cwd / "ios" / "App", cwd / "app" / "ios", cwd / "app" / "ios" / "App"):
        if _has_xcodeproj(sub):
            return cwd
    return cwd


def _locate_ship_script():
    """Find tools/ship.py in editable checkout first, then packaged _tools/."""
    pkg_dir = Path(__file__).resolve().parent
    candidates = [
        pkg_dir.parent / "tools" / "ship.py",
        pkg_dir / "_tools" / "ship.py",
    ]
    for cand in candidates:
        if cand.exists():
            return cand
    sys.exit("ios-ship: 找不到内置 ship.py 脚本，请重新安装软件包。")


def main(argv=None):
    if argv is not None:
        sys.argv = [sys.argv[0]] + list(argv)

    args = list(sys.argv[1:])
    project_override = ""
    cleaned = []
    i = 0
    while i < len(args):
        if args[i] in ("--project-dir", "-C") and i + 1 < len(args):
            project_override = args[i + 1]
            i += 2
            continue
        if args[i].startswith("--project-dir="):
            project_override = args[i].split("=", 1)[1]
            i += 1
            continue
        cleaned.append(args[i])
        i += 1
    sys.argv = [sys.argv[0]] + cleaned

    if project_override:
        os.environ["IOS_SHIP_PROJECT_DIR"] = str(Path(project_override).expanduser().resolve())
    elif not os.environ.get("IOS_SHIP_PROJECT_DIR"):
        os.environ["IOS_SHIP_PROJECT_DIR"] = str(_detect_project_dir(Path.cwd()))

    ship_path = _locate_ship_script()
    tpl_candidate = ship_path.parent.parent / "template"
    if tpl_candidate.is_dir() and not os.environ.get("IOS_SHIP_TEMPLATE_DIR"):
        os.environ["IOS_SHIP_TEMPLATE_DIR"] = str(tpl_candidate)

    tools_dir = str(ship_path.parent)
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)

    spec = importlib.util.spec_from_file_location("ios_ship_entry", str(ship_path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ios_ship_entry"] = mod
    spec.loader.exec_module(mod)
    return mod.main()


if __name__ == "__main__":
    sys.exit(main())
