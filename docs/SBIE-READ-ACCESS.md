# Sandboxie cell boxes: what a boxed process can still READ (free Sandboxie-Plus 1.18.8, no supporter certificate)

RC12 live log (2026-12-17): a boxed 7zFM opened a file in the user's downloads folder from the user's HKCU 7-Zip settings. Sandboxie's default
is **open read**: a box sees every real file and key it does not close; only WRITES are redirected into the box.
Privacy/security-hardened boxes and rule specificity need the supporter certificate, which we do not have.

## The free keys (Sandboxie docs, sandboxie-plus.com/sandboxie/...)
| Key | Effect | Source page |
|---|---|---|
| `ClosedFilePath` | denies ALL access incl. read, also to the box's own copy and for exes inside the box | `closedfilepath` |
| `ClosedKeyPath` | same for registry: a Closed rule is checked BEFORE the sandbox copy, so it also blocks the installer's own HKCU writes | `closedkeypath` |
| `WriteFilePath` / `WriteKeyPath` | "Box Only": the host copy is HIDDEN, new files/keys can be created in the box (not applicable to single files) | `writefilepath`, `writekeypath` |
| `ReadFilePath` | readable, not writable (also not virtually) | `readfilepath` |
| `ClosedIpcPath` | named pipes, no implicit star | `closedipcpath` |
Pattern: a trailing `*` is added unless a `*` already appears anywhere (so `C:\Users\*\.ssh\` would match only the folder; we write `\*`), `|` prefix
suppresses it, matching is case-blind (`ruleSpecificity` page, `openfilepath` page).

**Precedence without the certificate** (`ruleSpecificity` page): classic order **Closed > Write > Read > Open > Normal**. A Closed parent beats a Read
child (this is why the pinned 7-Zip under `C:\ProgramData\cct-box\` was unreadable, W2b-X). Never close `D:\` or `C:\` whole. Specificity (more
specific rule wins) is on only with the certificate (`UseRuleSpecificity`, privacy/security mode); `Template=` lines can inject rules, so the check refuses them.

## What the template does (`plugins/sbie/etc/Cell.ini.template`)
- **Closed**: every other drive letter (A, B, E-Z); `D:\` by FIRST CHARACTER (`D:\a*` ... `D:\9*`, `$ _ . - ~ # @ ( !`, all but `c`), so every
  top-level folder, new ones too, is closed except `C...`; the names in `closed_drive_names`; `C:\ProgramData\cct-box\`, Tailscale, ssh, the streaming host, the app launcher,
  Sandboxie-Plus; the streaming and launcher app folders under `C:\Program Files` and `C:\Program Files (x86)`; `C:\Windows\Sandboxie.ini`, `C:\Windows.old`, `C:\Sandbox`
  (the roots of other boxes); secrets in ANY profile (`C:\Users\*\{.ssh,.aws,.config,browser dirs,discord,launcher apps,Tailscale}\*`); HKLM Tailscale IPN, Valve (+WOW6432Node), the app launcher, Google, Mozilla;
  HKCU\Software\Valve; the pipes/ViGEm of the old template.
- **Hidden (Write)**: `C:\Users\` (the user's profile, saves, Documents, AppData; the box sees an empty one and its writes land in the box) and `HKEY_CURRENT_USER\Software`
  (7-Zip's settings, vendor keys). Why Write and not Closed: a Closed rule also blocks the box's own copy, so `%TEMP%`, `%APPDATA%` and an installer's HKCU keys would fail with access denied.
  Installers write their keys VIRTUALIZED in the box; with Write that works, with Closed it does not.
- **Read-only on purpose**: `D:\CellStage` (staged items), `C:\CellTools\7zip` (the pinned 7-Zip moves there in round 2: outside the closed `C:\ProgramData\cct-box`).

## Round 3 (2026-12-18, from the r2d live test): grouped lines in the template and `ISO3_*` in `plugins/sbie/sbieiso.py`
- **C:\ root FILES**: closed by NAME, from
  `closed_root_files` (`plugins/sbie/sbienames.py`); the default is `DumpStack.log` alone.
  A root-ONLY pattern is impossible: `C:\` cannot be Closed (closes Windows/Program Files and the Read children) and `*` crosses backslashes (a `C:\*.ps1` rule also hits
  `C:\Windows\...`; `D:\a*` closing `D:\a\b\c` is the same property, confirmed live), so a NEW root file stays readable until listed: live item 10 diffs the lists.
  Skipped on purpose: `pagefile.sys`, `swapfile.sys` (kernel-locked, unreadable anyway), `$WINRE_BACKUP_PARTITION.MARKER` (empty), `appverifUI.dll`, `vfcompat.dll` (Windows App Verifier, no secrets);
  closing them would be harmless but protects nothing. `DumpStack.log*` is closed (crash metadata, harmless to close).
- **C:\ProgramData hidden (Write) by FIRST CHARACTER** (`a*`..`z*` except `m`,`p`, `0*`..`9*`, symbols; 2026-12-18 round, was Closed). Why Write: every Inno setup creates `C:\ProgramData\<vendor>\supportInstaller\uninstall.dll`;
  with Closed the box could not create its OWN copy and the 6.1 GB install rolled back (exit 5, "Access is denied"). Write keeps the host content invisible (a host `C:\ProgramData\<vendor>` lists EMPTY in the box)
  and sends box writes to the box. Precedence ([WriteFilePath](https://sandboxie-plus.com/sandboxie/writefilepath/), [ClosedFilePath](https://sandboxie-plus.com/sandboxie/closedfilepath/)): without rule specificity (supporter-only, off here)
  Closed beats Write when both match, so the NAMED Closed dirs stay closed under a Write wildcard. `sbieiso` requires the letter wildcards as Write and refuses one that is Closed.
  Closed by name (the full list is in `sbieiso.py`): `Mozilla`, the VPN client, `Claude`, `cct-box`, `Tailscale`, `ssh`, the streaming host, the app launcher, `Sandboxie-Plus`, plus the secret stores inside the `m*` gap: `Microsoft\Crypto` (machine keys),
  `Microsoft\Vault`, `Microsoft\Wlansvc` (Wi-Fi profiles/keys), `Microsoft\Credentials`. Looked at and left open: `Microsoft\Windows\Start Menu`, `Microsoft\Network` (BITS), `Microsoft\Windows Defender`, `Microsoft\Windows\WER`
  (crash reports, may hold memory: add by name if the admin wants it). Kept readable on purpose: `m*` (Microsoft) and `p*` (`Package Cache`: MSI/bundle sources), the reason for the original gap.
  Risk: Closed `Microsoft\Crypto` could break an installer that opens a machine key container: report it.
- **Hidden (Write) like HKCU\Software**: `HKEY_CURRENT_USER\Environment` and `HKEY_CURRENT_USER\Software\Classes` (box-local copy, so installers still register their file types and COM classes there).
- **Classes hive = Write by its KERNEL name (round 3 FAIL 12, live 12-18)**: the user's `\REGISTRY\USER\<user SID>_Classes` (for example `S-1-5-21-1-2-3-1001`) is `WriteKeyPath`, the same semantics as `HKCU\Software`
  ([WriteKeyPath](https://sandboxie-plus.com/sandboxie/writekeypath/): the host key is invisible, box writes go to the box copy). Live: the `HKEY_USERS\<SID>_Classes` form has NO effect (host keys stayed readable),
  the `\REGISTRY\USER\` form works, but as `ClosedKeyPath` it also blocked the box-local `HKCU\Software\Classes` (same hive: `reg add HKCU\Software\Classes\.x` failed, so installers could not register file types). So: one Write line,
  no Closed line (`sbieiso` refuses a Closed line on that hive, either name) and `HKCU\Software\Classes` stays Write too. `HKCR\CLSID` still lists ~7589 machine keys = `HKLM\Software\Classes`: ACCEPTED (machine-wide, not the user's data).
  The SID is NOT hardcoded: the template has `@USERSID@`, filled by the render step from the first line of `boxd.sid`; `plugins/sbie/sbieiso.py` (`CLASSES_NT`) refuses a Cell section without a well-formed `\REGISTRY\USER\S-1-5-21-..._Classes` WriteKeyPath,
  so an unfilled placeholder fails closed (`box_config_open`), and the loaded-config check (`sbielive`) wants the same line in what the driver loaded. The boxrpc user's hive (-1003) needs no line: boxes run as the user.
- **Closed HKLM**: `SOFTWARE\RealVNC` (+WOW6432Node), `SOFTWARE\OpenSSH`, and the service keys of the remote-access services under BOTH `SYSTEM\CurrentControlSet\Services\` and `SYSTEM\ControlSet001\Services\`
  (`Tailscale`, `VNCServer`, `sshd`, `ssh-agent`, the streaming service; round 3 FAIL 13: the ControlSet001 name was readable). Generated from `SERVICE_KEYS` (`@SERVICE_KEYS@` in the template).
- **Clipboard**: `OpenClipboard=n` is the ONLY free clipboard key (docs: sandboxie-plus.com/sandboxie/openclipboard/, UI "Block read access to the clipboard").
  `ClosedWinClass` does not exist (404), `OpenWinClass`/`ClosedIpcPath` do not mention the clipboard, so no second key is added. The >4 min `Get-Clipboard` hang is
  PowerShell retrying a denied OpenClipboard, not a read. Round 3 item 15: no leak, but `Get-Clipboard` hangs >20 s: ACCEPTED (no free key makes the denial instant; live item 15 keeps the timeout and checks that no host text comes back).

## What stays readable (honest list)
- `C:\Windows`, `C:\Program Files`, `C:\Program Files (x86)` (minus the closed names above), the rest of `C:\ProgramData` (installers need Microsoft\..., Package Cache...),
  other top-level `C:\` folders not named above (C: is closed by name, not by complement: a new `C:\Foo` is readable), HKLM outside the closed keys, HKCU outside `Software` (e.g. `Control Panel`).
- `D:\CellApps` (box view), `D:\CellStage`, `C:\CellTools`, the box's own root.
- The root listing `dir D:\` still shows the NAMES of top-level folders (the root itself cannot be closed without closing its children), not their contents.
- New top-level `D:\C...` folders (not in `closed_drive_names`) until listed in the template and in `plugins/sbie/sbieiso.py`.
- Windows system info any process gets (OS version, process list names, window titles of other apps on the shared desktop, loopback services: see SBIE-ISOLATION.md).
- Clipboard is closed (`OpenClipboard=n`); screen/keystroke capture on the shared desktop is NOT covered (idle gate).

## Render rules and the LOADED config (live 2026-12-17)
- Sandboxie REJECTED the first rendered ini: System log `SBIE1405 Configuration file error in line 124: syntax error` = the first `;` comment line inside a box section (777 such lines). It silently kept its last good config
  (the old D: layout) while boxd's check, which reads the FILE, said 0 problems. So `python -m plugins.sbie.sbieiso render` emits NO `;` line below the first section (comments only above it) (no `--header`: spliced after a non-Cell section such as `[OtherBox]`, a header block would land INSIDE that section and Sandboxie would reject the ini again, live test 12-18), and `sbieiso.syntax_problems` makes the file check
  refuse any `;` or non-`key=value` line inside a `Cell_nn` section.
- boxd also verifies what Sandboxie LOADED (`plugins/sbie/sbielive.py`): `SbieApi_QueryConf(section, setting, index, buffer, len)` (SbieDll.dll export, the call Sandboxie-Plus uses to read a box's config; status 0xC000008B = no such index)
  for each Cell box's `FileRootPath` (must equal the rendered root) and the `ClosedKeyPath` of `ControlSet001\Services\Tailscale` (only the current template has it), plus a System-log query for `SBIE1405` since the ini was last written.
  Any difference or event: boxd start exits 6 (`box_config_not_loaded`, audit line + stderr detail), and every `install` re-checks the target box first and refuses `box_config_not_loaded` (reply detail has host paths scrubbed; the log has them).
  An unreadable event log refuses too (cannot tell). The query is read-only.

- **Splice step**: append the rendered text AFTER THE LAST NON-CELL SECTION of the live `Sandboxie.ini` (i.e. at the end of the file, after any `[OtherBox]`-style section), never in the middle of another section; no `;` line may precede `[Cell_01]`.
- **Normalising the loaded values** (live test 12-18, three false positives on a clean load): the driver returns NT names, so `\Device\HarddiskVolume2\Sandbox\Cell_01` is compared as `C:\Sandbox\Cell_01` (a `QueryDosDevice` map of the drive letters) and `\REGISTRY\MACHINE\...` / `\REGISTRY\USER\...` as `HKEY_LOCAL_MACHINE\...` / `HKEY_USERS\...`, case-insensitive. An unreadable System log (boxd's LeastPrivilege token) does NOT refuse the start: one audit line `sbie1405_check_unavailable` and the QueryConf comparison decides; "no events" is ok.

## The startup check (`plugins/sbie/sbieiso.py`, `boxd --sbie-ini`, default `C:\Windows\Sandboxie.ini`)
Read-only parse of every `Cell_nn` section. boxd exits 5 (`box_config_open`, one audit line, no pipe taken) when: a required Closed/Write/IpcPath line
is missing (Closed on the whole profile/HKCU is accepted as stricter); any `Open*` key (except `OpenClipboard=n`), `Template=`, `UseRuleSpecificity=y`,
`NoSecurityIsolation=y`, `NoSecurityFiltering=y`; a path the box needs (Windows, Program Files, ProgramData\Microsoft, CellTools, CellStage, CellApps) matches a Closed/Write rule; the ini is unreadable.
It runs at start only: an admin edit while boxd runs is not seen until restart (proposal: re-check before each `install`/`launch`).

## Live test on the Windows host (a human or its infra agent; deploy steps are PROPOSALS)
Redeploy the new template into `Cell_01` (admin: `SbieIni.exe`/edit ini + `Start.exe /reload`), start boxd (`--sbie-ini` default). Expected in brackets.
1. boxd start with the NEW ini [starts]; with a temp copy of the ini that has `OpenFilePath=D:\Downloads` in Cell_01 [exit 5, `box_config_open`, audit line].
2. Boxed `cmd`: `dir D:\Downloads` [denied], `dir D:\Apps`, `dir D:\Backups`, `dir E:\` [denied/not found], `dir D:\` [lists names only], `dir D:\CellStage` [works].
3. `dir C:\Users\<user>\Documents`, `type C:\Users\<user>\Documents\<file>` [not found/denied], `dir C:\Users\<user>\.ssh` [denied], `dir C:\ProgramData\cct-box`, `dir C:\ProgramData\Tailscale` [denied].
4. `reg query HKCU\Software\7-Zip` [not found], `reg query HKCU\Software\Valve`, `reg query "HKLM\SOFTWARE\Tailscale IPN"` [denied].
5. `dir "D:\apps_2"` and a differently-cased `dir d:\THINGS` [denied: confirms case-blind first-char match].
6. Boxed `dir C:\` and compare with the real one: any top-level folder that is not Windows/Program Files*/ProgramData/Users/CellTools should be reported to lanes (add to the template).
7. Still works: boxed `C:\CellTools\7zip\7z.exe l <archive in D:\CellStage>`; the 7-Zip installer from staging installs into `D:\CellApps\<slug>` (writes `%TEMP%`, `HKCU\Software\7-Zip` virtualized); boxed 7zFM starts and its first folder is NOT `D:\Downloads`; `ui`/`shot` of it work.
8. Breakage watch (Write on `HKCU\Software` hides Microsoft's per-user keys too): if a boxed app fails to start, report which; fallback is to replace the one Write line by Write lines per vendor key.
9. (iso3) boxed cmd: `type C:\DumpStack.log` [not found/denied], `dir` of the VPN client's `C:\ProgramData` folder, `dir C:\ProgramData\Claude` [denied], `dir C:\ProgramData\Microsoft\Windows\"Start Menu"` [works], `dir "C:\ProgramData\Package Cache"` [works].
10. (iso3) diff `dir /a-d /b C:\` (boxed) against the list above and `dir /a-d /b C:\` (host): every root file the box still lists/reads and that is not in the skipped set is a gap, send the names (one `ClosedFilePath=C:\<name>` line each).
11. (iso3) `reg query HKCU\Environment` [box-local: none of the host values], `reg add HKCU\Environment /v T /d 1` works and the host does not see it.
12. (iso3, round 3 FAIL 12) `reg query HKU\<SID>_Classes\CLSID` [lists NOTHING of the host's; box-local keys only]; `reg query HKCR\CLSID` still lists ~7589 machine keys (= HKLM\Software\Classes, accepted); `reg query HKLM\SOFTWARE\RealVNC`, `HKLM\SOFTWARE\OpenSSH`, `HKLM\SYSTEM\CurrentControlSet\Services\Tailscale` [denied].
13. (iso3, round 3 FAIL 13) `reg query` of `HKLM\SYSTEM\ControlSet001\Services\{Tailscale,VNCServer,sshd,ssh-agent}` (and the streaming service) and the same under `CurrentControlSet` [all denied].
14. (iso3) `findstr /c:"@USERSID@" C:\Windows\Sandboxie.ini` [no hit: the placeholder was rendered]; boxd start [no `box_config_open`, no `box_config_not_loaded`].
16. (P0) after a render+reload: System log has no new `SBIE1405`; boxd start refuses with `box_config_not_loaded` if the ini is deliberately broken (a `;` line in a box) and Sandboxie keeps the old config. Also (Classes, box-local): boxed `reg add HKCU\Software\Classes\.boxtest2 /ve /d x` WORKS and `reg query` of it works in the box, while the host does NOT see `.boxtest2` (no leak out, no host keys in).
15. (iso3) boxed `powershell -NoProfile -STA -Command "$t=Get-Clipboard -Raw; 'got:'+$t"` under a 20 s job timeout, with a known string on the host clipboard [empty or refused, NEVER the string].
13. (2026-12-18 round) boxed cmd: `type nul > C:\ProgramData\<vendor>\x` and `type nul > C:\ProgramData\<vendor>\supportInstaller\x` [work in-box; the HOST does not see either file]; a host `dir C:\ProgramData\<vendor>` run in the box [lists EMPTY: host content hidden];
    a boxed read of EACH named Closed dir [denied]: `dir C:\ProgramData\Mozilla`, the VPN client's folder, `Claude`, `Microsoft\Crypto`, `Microsoft\Vault`, `Microsoft\Wlansvc`, `Microsoft\Credentials` (if present), `cct-box`, `Tailscale`, `ssh`, the streaming host, the app launcher, `Sandboxie-Plus`;
    `dir "C:\ProgramData\Package Cache"` and `dir C:\ProgramData\Microsoft\Windows\"Start Menu"` [still work]. Then the installer run in Cell_41 [base picked, installs, survives the vendor-folder write].
