# cct dash desktop app (Tauri 2)

A thin native window around the **live dash**. Rule #1: one UI, one code base. The window loads the dash origin (default `http://127.0.0.1:8765`; a build of your own can fix another one, see Build settings); this app ships **no UI**, no `frontendDist`, no copy of `dash/index.html`, so a dash deploy updates web, PWA and desktop at once. It adds only native bits:

- tray / menu-bar icon with the open-Inbox count; closing the window hides it to the tray (if the desktop has no tray host, closing quits instead)
- OS notifications for new Inbox items (ask / review / blocker; not FYI), also with the window closed
- auto-reconnect: the Rust side watches the dash; on loss it overlays "tailnet unreachable, retrying" with exponential backoff (1 s .. 60 s) and reloads the page when the dash is back
- window size / position remembered

Design: `~/Agent/cct/reviews/desktop-app-design-2026-12-16.md`.

## Guard rails (tested)
- The window can only show the configured origin (`on_navigation` lock); the origin must be loopback, `100.64.0.0/10`, `*.ts.net`, or a private DNS suffix fixed when the app was built (none in the public app). No argument, environment variable or file widens this in a built app; `0.0.0.0` is refused. The app opens **no listener**.
- No capability is granted to the remote page: it cannot call any Tauri API.
- `tauri.conf.json` must never set a bundled `frontendDist` (only the URL form); `dash/tests/test_desktop_app_config.py` fails otherwise.
- The only secret kept is the device token (`~/.config/cct-dash-desktop/token`, mode 0600; macOS `~/Library/Application Support/cct-dash-desktop`, Windows `%APPDATA%`).

## Pairing (for notifications)
The page itself needs nothing. For Inbox notifications the app needs a device token: in the dash open **Devices**, make a pairing code, then `cct-dash-desktop --pair CODE` (add `--url https://<your dash>` if not the default). Pair only while your dash is running: on a shared computer another user could hold the default local port while it is off. Without it the app still shows the dash and says "not paired" in the tray. It reads `GET /api/v1/stream` (SSE, with `Last-Event-ID` resume) and falls back to polling `GET /api/v1/inbox` every 15 s after 3 failed stream attempts.

## Install (easy)
Tailnet only. From any machine on the tailnet: `curl -fsSL https://<your dash>/install.sh | sh` (Linux AppImage or macOS dmg; checks the SHA-256 and refuses a mismatch; installs into your home, no sudo; `-s -- --deb` for the .deb with sudo). Windows: `irm https://<your dash>/install.ps1 | iex`. Page with buttons and checksums: `https://<your dash>/download/`. The dash serves whatever is in `~/.cct/desktop-dist/` on the dash host (names `cct-dash-desktop-<linux|macos|windows>-<x86_64|aarch64>.<AppImage|deb|dmg|msi|exe>`); nothing is uploaded anywhere, no GitHub release.
Builds are **unsigned**: macOS Gatekeeper (right-click the app > Open), Windows SmartScreen (More info > Run anyway). Signing needs developer accounts of your own.

## Build recipes (each OS builds its own; `sh dash/desktop/build-dist.sh --public|--lab [DEST]` does it all)
- **Linux (the script runs under nice 19)**: Rust via rustup (user level), `libwebkit2gtk-4.1-dev libgtk-3-dev libayatana-appindicator3-dev librsvg2-dev libssl-dev`, then `sh dash/desktop/build-dist.sh --lab`. Writes the `.deb` + AppImage into `~/.cct/desktop-dist/` on the dash host.
- **Mac (3 lines)**: `curl https://sh.rustup.rs -sSf | sh` ; `git clone <this repository> cct && cd cct` ; `sh dash/desktop/build-dist.sh --lab /tmp/dist` (needs Xcode command line tools), then copy `/tmp/dist/*.dmg` to the dash host's `~/.cct/desktop-dist/`.
- **Windows (by hand)**: install rustup (MSVC), Visual Studio Build Tools, then in Git Bash `sh dash/desktop/build-dist.sh --lab C:/dist` (WebView2 is built into Windows 11); copy `*.msi` and `*.exe` into `~/.cct/desktop-dist/` on the dash host.

### Build settings
The script wants one of two words; there is no default.
- `--public`: the app anyone may have. It opens `http://127.0.0.1:8765` and trusts no private DNS suffix. The script ignores the settings below, also when they are set. For a release, give a DEST of its own: the default folder is what your dash hands out.
- `--lab`: an app for your own dash. It needs all three settings, from the environment or as `KEY=value` lines in `~/.config/cct-dash-desktop/build.env` on the build machine: `CCT_DESKTOP_URL` (the dash it opens), `CCT_DESKTOP_TRUSTED_SUFFIXES` (comma list of private DNS suffixes it also trusts, for example `corp.example`), `CCT_DESKTOP_ID` (the app identifier; keep it the same from build to build, the OS knows the app by it).

A missing or bad value stops the build. The values are fixed in the app; a built app reads none of them. A plain `cargo tauri build` with these variables set is not a release build.

## Dev
`cd dash/desktop/src-tauri && cargo test` (pure logic + a mock dash for SSE / pairing / inbox; no display needed). Run: `cargo run -- --url http://127.0.0.1:8765`.

## Linux tray
Tauri's tray goes through libayatana-appindicator = StatusNotifierItem. GNOME needs the AppIndicator extension; KDE, XFCE and COSMIC (its panel hosts StatusNotifierItems) show it natively. Not verified on every desktop; the app degrades to "close quits" if no tray can be built.
