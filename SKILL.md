---
name: ios-ship
description: Ship iOS apps to TestFlight from Windows or Linux without a Mac using App Store Connect API + GitHub Actions (`ship.py` / `ios-ship`). Use whenever checking iOS signing readiness, generating certificates/profiles, syncing GitHub Actions secrets, diagnosing failed iOS build logs, or checking TestFlight build status on non-macOS hosts.
---

# ios-ship — AI Agent Playbook (No-Mac iOS Signing & TestFlight Toolchain)

`ios-ship` lets developers and AI coding agents (Claude Code, Cursor, Antigravity, Codex) manage Apple Distribution certificates, provisioning profiles, GitHub Actions secrets, and TestFlight internal group distribution directly from **Windows or Linux** using only Python 3.9+ (`cryptography`), `git`, and `gh`.

## 1. Hard Rules for AI Agents (Zero Hallucination Policy)

1. **NEVER invoke macOS-only tools locally on Windows or Linux**:
   - Do **not** run `xcodebuild`, `xcrun`, `altool`, `security`, `codesign`, `xcodegen`, or `fastlane` locally on a non-macOS host.
   - Local machines handle **CSR generation, ES256 JWT signing, App Store Connect REST API calls, and GitHub Secrets**. Compilation and IPA signing happen exclusively on GitHub Actions `macos-latest` runners.
2. **NEVER trigger `release` or upload to TestFlight without explicit user approval**:
   - Every App Store Connect upload permanently consumes a `CURRENT_PROJECT_VERSION` build number and burns macOS CI minutes.
   - Always stop after `doctor` / `secrets` unless the user explicitly asks to publish/upload a TestFlight build.
3. **ALWAYS reuse existing Distribution certificates (`--reuse-cert`)**:
   - Apple restricts each Developer Team to **at most 2 Apple Distribution certificates** across all apps, and one certificate can sign unlimited apps.
   - Before running `setup`, check if another project on disk already has `tools/cert/distribution.key` + `distribution.cer`. If so, pass `--reuse-cert <existing_cert_dir>` so you never exhaust the team's 2-certificate quota.
4. **NEVER print or commit secret contents**:
   - Never print `secrets.txt`, `.p8`, `.p12`, `.key`, or base64 secret values into chat logs.
   - Always run `doctor` to verify sensitive files are excluded from `git ls-files`.

## 2. How to Invoke `ios-ship`

Depending on how the repository is set up, invoke via either:

- **Vendored in project (`tools/ship.py`)**:
  ```bash
  python tools/ship.py <subcommand> [options]
  ```
  *(On Windows `cmd.exe` or PowerShell where `python` may point to the Microsoft Store stub, run `tools\ship.cmd <subcommand>` or locate real CPython / `uv` first.)*
- **Installed globally via `pipx install .` / `pip install .`**:
  ```bash
  ios-ship <subcommand> [options]
  ```

## 3. Command Reference & Standard Workflow

Run commands from the directory containing `project.yml` (or pass `--project-dir <dir>` to `ios-ship`):

| Step | Command | Side Effects | Purpose |
|---|---|---|---|
| 1 | `python tools/ship.py deps` | Installs `cryptography` (prompts unless `--yes`) | Verify Python dependencies (`--dry-run` for read-only check). |
| 2 | `python tools/ship.py init` | Writes `ship.config.json` | Infer `bundleId`, `scheme`, `xcodeDir`, `profileName`, and `extensions` from `project.yml`. |
| 3 | `python tools/ship.py doctor` | **Read-only** | 7-stage preflight check: local cert files, git secret leak scan, version/icon check, extension targets, ASC JWT auth, Bundle IDs, App record, certs, profiles, builds, and GitHub secrets. |
| 4 | `python tools/ship.py setup --reuse-cert <old_cert_dir>` | Calls ASC API & writes `tools/cert/` | Reuse existing team Distribution cert (or omit `--reuse-cert` only on the very first app), register Bundle ID, download `.mobileprovision`, and write `secrets.txt`. |
| 5 | `python tools/ship.py secrets` | Calls `gh secret set` | Push all 8 signing & ASC API secrets from `secrets.txt` to GitHub Actions (`--dry-run` to preview key names & lengths). |
| 6 | `python tools/ship.py status` | **Read-only** (ASC API) | Fast check of latest TestFlight builds (`PROCESSING` / `VALID`), internal beta group attachment, and testers. |
| 7 | `python tools/ship.py logs` | **Read-only** (`gh run view`) | Fetch and condense the latest failed `ios.yml` workflow log, strip timestamps/ANSI noise, and highlight actionable fix hints. |
| 8 | `python tools/ship.py release` | **Irreversible build bump + upload** | *(Requires explicit user confirmation)* Bumps `CURRENT_PROJECT_VERSION`, pushes `project.yml`, dispatches `ios.yml`, waits for `VALID`, and attaches to internal TestFlight group. |

For bootstrapping a brand-new minimal SwiftUI project from `ios-ship`:
```bash
python ios-ship/tools/ship.py new MyApp --bundle-id com.example.myapp
```
For renaming an existing template-based project across `project.yml` and workflows:
```bash
python tools/ship.py rename --app-name MyApp --bundle-id com.example.myapp
```

## 4. Multi-Target Apps (`app-extension`, WidgetKit, ShareExtension & App Groups)

When `project.yml` defines secondary `type: app-extension` targets (e.g., WidgetKit widgets, Live Activities, Share Extensions):

1. `ship.py init` automatically detects every `app-extension` target, its `PRODUCT_BUNDLE_IDENTIFIER`, and any `com.apple.security.application-groups` entitlements (inline in `project.yml` or in referenced `.entitlements` plist files), recording them under `"extensions"` in `ship.config.json`.
2. **Bundle ID Prefix Rule**: Every embedded extension's Bundle ID **must** be prefixed with `<main_app_bundle_id>.` (for example, main app `com.example.demo` → widget `com.example.demo.widgets`). `ship.py doctor` enforces this check offline.
3. **Per-Target Provisioning Profiles**: Xcode manual signing (`method: app-store-connect`) requires a separate `IOS_APP_STORE` provisioning profile for **each** `app-extension` target in addition to the main app profile, and `ExportOptions.plist` must map every target's Bundle ID to its corresponding profile name.
4. **Provisioning Extension Profiles without Burning Cert Quota**: Always generate extension profiles with `--reuse-cert`:
   ```bash
   python tools/apple-auto.py --bundle-id com.example.demo.widgets --profile "DemoWidget AppStore" --reuse-cert tools/cert --out tools/cert-widget
   ```

## 5. Fast Troubleshooting Lookup

- **Exit code 1 on `doctor`**: Fix blockers (`XX`) in order from Group 1 to Group 7; earlier blockers invalidate downstream cloud checks.
- **`MAC verification failed (wrong password?)` in macOS CI**: The password is usually right; macOS `security import` rejects AES-256 PKCS#12 MACs and requires `-certpbe PBE-SHA1-3DES -keypbe PBE-SHA1-3DES -macalg sha1` (handled automatically by `apple-auto.py` when `openssl` is present).
- **HTTP 409 during TestFlight upload**: Check `python tools/ship.py status` before retrying — Apple often accepted the binary and is indexing it (`PROCESSING`), or `CURRENT_PROJECT_VERSION` collided with a previously uploaded build.
- **90713 / 90022 Missing Icon on upload**: Ensure `<xcodeDir>/Assets.xcassets/AppIcon.appiconset/` contains an opaque (no-alpha) 1024×1024 PNG **and** `project.yml` includes `ASSETCATALOG_COMPILER_APPICON_NAME: AppIcon`.

Further architectural and error details:
- User guide: [README.md](README.md)
- 18 real-world signing & CI pitfalls: [docs/pitfalls.md](docs/pitfalls.md)
- Data flow & release sequence: [docs/architecture.md](docs/architecture.md)
- App Store Connect REST API notes: [docs/asc-api.md](docs/asc-api.md)
