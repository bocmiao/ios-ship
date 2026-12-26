---
name: ios-ship
description: Ship iOS apps to TestFlight from Windows or Linux without a Mac using App Store Connect API + GitHub Actions (`ship.py` / `ios-ship` v0.4.0). Supports both XcodeGen (`project.yml` with `${VAR}` env/script interpolation) and native `.xcodeproj` / Capacitor / Flutter projects, multi-target extensions, deterministic `--derive-key` signing, CMS `.mobileprovision` entitlement audits, pure-Python `.ipa` uploads (`buildUploads`), `cert-export`, domestic MIIT `icp-info` (public key & SHA-1 extractor), and `--json` agent output.
---

# ios-ship — AI Agent Playbook (No-Mac iOS Signing & TestFlight Toolchain)

`ios-ship` (`v0.4.0`) lets developers and AI coding agents (Claude Code, Cursor, Antigravity, Codex) manage Apple Distribution certificates, multi-target provisioning profiles, entitlement audits, domestic MIIT ICP filing metadata (`icp-info`), GitHub Actions secrets, cross-platform `.ipa` uploads, and TestFlight internal group distribution directly from **Windows or Linux** using only Python 3.9+ (`cryptography`), `git`, and `gh`.

## 1. Hard Rules for AI Agents (Zero Hallucination Policy)

1. **NEVER invoke macOS-only tools locally on Windows or Linux**:
   - Do **not** run `xcodebuild`, `xcrun`, `altool`, `security`, `codesign`, `xcodegen`, or `fastlane` locally on a non-macOS host.
   - Local machines handle **RSA-2048 CSR generation (or deterministic `--derive-key`), ES256 JWT signing, App Store Connect REST API calls (including pure-Python `.ipa` `buildUploads`), CMS `.mobileprovision` entitlement parsing (`plistlib`), PNG icon `IHDR`/`tRNS` alpha prechecks, and GitHub Secrets**. Compilation and Xcode archiving happen on GitHub Actions `macos-latest` runners.
2. **NEVER trigger `release` or `upload` to TestFlight without explicit user approval**:
   - Every App Store Connect upload permanently consumes a `CURRENT_PROJECT_VERSION` build number and/or burns macOS CI minutes.
   - Always stop after `doctor` / `secrets` unless the user explicitly asks to publish or upload a TestFlight build.
3. **ALWAYS reuse existing Distribution certificates (`--reuse-cert` or `--derive-key`)**:
   - Apple restricts each Developer Team to **2–3 Apple Distribution certificates** across all apps, and one certificate can sign unlimited apps and extensions.
   - Pass `--derive-key` (deterministically derives a fixed RSA-2048 key from the `.p8` EC key via `HMAC-DRBG(SHA-256)` and automatically matches/reuses the existing certificate on Apple's servers) **or** pass `--reuse-cert <existing_cert_dir>`.
4. **PREFER `--json` when parsing `doctor`, `status`, `logs`, `cert-export`, or `upload` programmatically**:
   - `ios-ship doctor --json`, `ios-ship status --json`, and `ios-ship logs --json` emit clean, ANSI-free JSON schemas for zero-hallucination decision making.
5. **NEVER print or commit secret contents**:
   - Never print `secrets.txt`, `.p8`, `.p12`, `.key`, `p12-password.txt`, or base64 secret values into chat logs.
   - Always run `doctor` to verify sensitive files are excluded from `git ls-files`.

## 2. Supported Project Structures (Zero XcodeGen Lock-in)

`ios-ship` natively auto-detects **both** XcodeGen and existing `.xcodeproj` projects:

- **XcodeGen**: `project.yml` in current directory or `ios/project.yml`
- **Native Xcode**: `*.xcodeproj/project.pbxproj` (+ `.xcconfig`, `xcshareddata/xcschemes/*.xcscheme`, `.entitlements`)
- **Capacitor**: `ios/App/App.xcodeproj` or `app/ios/App/App.xcodeproj`
- **Flutter / React Native**: `ios/Runner.xcodeproj` (+ `Flutter/Generated.xcconfig`) or `ios/*.xcodeproj`

Do **not** rewrite an existing `.xcodeproj` / Capacitor / Flutter project into `project.yml` — `init`, `doctor`, `setup`, and `release` read and bump `project.pbxproj` (or `.xcconfig`) directly!

## 3. Command Reference & Standard Workflow

Invoke via `python tools/ship.py <subcommand>` (or `tools\ship.cmd <subcommand>` on Windows, or `ios-ship <subcommand>` when installed via `pipx`/`pip`):

| Step | Command | Side Effects | Purpose |
|---|---|---|---|
| 1 | `python tools/ship.py deps` | Installs `cryptography` (prompts unless `--yes`) | Verify Python dependencies (`--dry-run` for read-only check). |
| 2 | `python tools/ship.py init` | Writes `ship.config.json` | Infer `bundleId`, `scheme`, `xcodeDir`, `appName`, `teamId`, `appGroups`, `icloudContainers`, and `extensions` from `project.yml` or `*.xcodeproj`. |
| 3 | `python tools/ship.py doctor --json` | **Read-only** | 7-stage preflight: `.p8`/cert files, git secret leak scan, version check, **PNG 1024×1024 & alpha/tRNS check (`ITMS-90022`)**, **CMS `.mobileprovision` App Groups / iCloud audit**, ASC JWT auth, Bundle IDs, App record, cert quota, profiles, builds, and GitHub secrets. |
| 4 | `python tools/ship.py setup --derive-key` | Calls ASC API & writes `tools/cert/` | Derive deterministic RSA-2048 key from `.p8` (or use `--reuse-cert <dir>`), reuse/issue team Distribution cert, register main **and all extension** Bundle IDs, download all `.mobileprovision` files, audit embedded CMS entitlements, and write `secrets.txt` (+ `IOS_EXTRA_PROFILES_JSON` for multi-target apps). |
| 5 | `python tools/ship.py cert-export --out ./cert-bundle` | Writes clean `.p12` + `.mobileprovision` bundle | Export clean `.p12`, `.mobileprovision` files, `p12-password.txt`, `icp-beian.txt`, and SHA-1/MD5/public-key summary (`cert-summary.json`) for uni-app / HBuilderX / Flutter / `rcodesign`. |
| 6 | `python tools/ship.py icp-info [--json]` | **Read-only** (unless `--out`) | Offline extraction of Bundle ID, SubjectPublicKeyInfo Base64 / PEM / RSA Modulus Hex, SHA-1 & MD5 fingerprints (plain uppercase & colon-separated), serial number, and validity from `.cer` / `.p12` / `.mobileprovision` / `.ipa` for Chinese MIIT APP备案 (Aliyun / Tencent Cloud). |
| 7 | `python tools/ship.py secrets` | Calls `gh secret set` | Push all signing & ASC API secrets (8 keys for single-target, + `IOS_EXTRA_PROFILES_JSON` for multi-target) to GitHub Actions (`--dry-run` to preview). |
| 8 | `python tools/ship.py upload <file.ipa> [--attach]` | **Uploads IPA via ASC REST `buildUploads`** | *(Requires user approval)* Pure-Python chunked upload of any signed `.ipa` from Windows/Linux/macOS without Xcode or Fastlane; `--attach` waits for `VALID` and attaches to internal TestFlight group. |
| 9 | `python tools/ship.py status --json` | **Read-only** (ASC API) | Check latest TestFlight builds (`PROCESSING` / `VALID`), internal beta group attachment, and testers. |
| 10 | `python tools/ship.py logs --json` | **Read-only** (`gh run view`) | Fetch and condense the latest failed `ios.yml` workflow log and match actionable error hints. |
| 11 | `python tools/ship.py release` | **Irreversible build bump + CI upload** | *(Requires user approval)* Bumps `CURRENT_PROJECT_VERSION` in `project.yml` or `project.pbxproj`, pushes only the version file, dispatches `ios.yml`, waits for `VALID`, and attaches to internal TestFlight group. |

## 4. Multi-Target Apps & Entitlement Verification (`WidgetKit`, `ShareExtension`, `WatchApp2`)

1. `shipconfig.py` automatically detects secondary `app-extension` and `watchapp2` targets from either `project.yml` or `*.xcodeproj/project.pbxproj`, along with `com.apple.security.application-groups` and `com.apple.developer.icloud-container-identifiers` from `.entitlements`.
2. **Automatic Multi-Target Provisioning**: Running `python tools/ship.py setup` automatically loops over `cfg["extensions"]`, registering every extension Bundle ID and creating its `IOS_APP_STORE` profile bound to the same `cert_id`, saving profiles to `cert/profiles/<bundleId>.mobileprovision`, and appending `IOS_EXTRA_PROFILES_JSON` to `secrets.txt`.
3. **Offline CMS Entitlement Audit**: Both `setup` and `doctor` parse the XML plist embedded inside `.mobileprovision` via stdlib `plistlib` and flag any missing App Group or iCloud container before CI runs.
4. **Modern `ios.yml` Workflow**: Automatically imports Apple WWDR G3–G6 intermediate certificates, installs profiles as `<UUID>.mobileprovision` into both `~/Library/MobileDevice/Provisioning Profiles` and `~/Library/Developer/Xcode/UserData/Provisioning Profiles`, builds multi-target `ExportOptions.plist`, and uploads via pure-Python `buildUploads`.

## 5. Fast Troubleshooting Lookup

- **`App 图标含 Alpha 透明通道` / `ITMS-90022`**: App Store icons must be 1024×1024 RGB with no alpha channel (`color_type` 2, no `tRNS` chunk). Fix locally with `python tools/make-icon.py <logo.png> --out <xcodeDir>/Assets.xcassets/AppIcon.appiconset`.
- **`缺少本地 .entitlements 声明的 App Groups / iCloud 容器`**: Open `developer.apple.com/account/resources/identifiers/list`, enable the capability and select the container on the App ID, then re-run `python tools/ship.py setup` and `python tools/ship.py secrets`.
- **`MAC verification failed (wrong password?)` in macOS CI**: macOS `security import` requires 3DES + SHA1 PKCS#12 (`-certpbe PBE-SHA1-3DES -keypbe PBE-SHA1-3DES -macalg sha1`), handled automatically by `apple-auto.py` when `openssl` is installed.
- **HTTP 409 during upload**: Run `python tools/ship.py status --json` before retrying — either the binary is already `PROCESSING` / `VALID`, or `CURRENT_PROJECT_VERSION` collided with an existing build.

Further details: [README.md](README.md) · [docs/USAGE_GUIDE.md](docs/USAGE_GUIDE.md) · [docs/pitfalls.md](docs/pitfalls.md) · [docs/architecture.md](docs/architecture.md) · [docs/asc-api.md](docs/asc-api.md)
