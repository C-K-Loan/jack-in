# Windows sandbox (Sandboxie) W2b: downloaded archives, multi-part rar, two-pass install, `deps`

What `items`, `install` and `status` answer since W2b (boxd, the Windows host). Design: section 12 of
`reviews/SANDBOX-GUI-DRIVER-DESIGN-2026-12-16.md`.

## `items` / `install` names
`items` lists `{id, name, size}`. `name` is a display name only (printable ASCII, anything else shown as `_`);
`id` = the slug of the dir name (40 chars) + 8 hex of its sha256 and is what `install` takes (the plain dir
name still works when it is a plain name). Links, files, dot-names and names with control characters are not
listed. The staging dir and the install target are `D:\CellStage\<id>` and `D:\CellApps\<id>`.

## Where the installer is (staged item, 3 folders deep)
top-level `setup*`/`install*` .exe/.msi > such a file at any depth > the largest top-level .exe/.msi > the FIRST
volume of an archive set at any depth > nothing (`no_installer`). A release keeps its subfolders (an Inno
`setup_*.exe` next to `Goodies/`, or `disc/app/rar/g.part1.rar`...).

## Archives
`.7z .zip .iso .rar`, multi-part rar (`name.part1.rar`, `.part01.rar`, `name.rar` + `.r00..`) and `.7z.001`/`.zip.001`.
Only the first volume is named; every volume must be in the item or the answer is `archive_incomplete`
(gaps by name, or 7-Zip's own "missing volume / unexpected end"). A password-protected archive answers
`archive_password`: 7-Zip runs with stdin NUL, so it never prompts and nothing is guessed. 7-Zip is the pinned
console (`7z.exe` + `7z.dll`, sha256 in boxd's `config.json`), run INSIDE the box with its output in a log inside
the box; `.iso` is extracted read-only, never mounted. Not pinned/placed/matching: `sevenzip_untrusted`
(`detail` unpinned|missing|mismatch). A volume name cmd.exe would interpret (`& ^ % ! "`): `archive_odd_name`.

**The listing fails closed.** boxd creates `D:\CellApps\<id>\_log` (in the box root) before the first run, then reads
the `7z l -slt` log. Password text and missing-volume text are looked for first (`archive_password`,
`archive_incomplete`); after that ANY non-zero exit, a timeout, an empty log or a log without a `Type = ` line is
`listing_failed`, so a console that could not run ("Access is denied.", exit 1) never skips the password, volume, size
and disk checks. (`archive_bad` is no longer returned.)

**Where the console lives (RC12 W2b-X).** NOT under `C:\ProgramData\cct-box\`: every box has
`ClosedFilePath=C:\ProgramData\cct-box\` and, without the supporter certificate (no rule specificity), a `ReadFilePath` inside
a closed dir loses ("Access is denied."). The default is now `C:\CellTools\7zip\` (admin-write: SYSTEM and
Administrators full, boxd's user and boxrpc read+execute, no inheritance). Infra step, once: move `7z.exe` + `7z.dll` there
(hashes unchanged), set `sevenzip_dir` in `config.json`, add `ReadFilePath=C:\CellTools\7zip` to every `[Cell_NN]`
section of Sandboxie.ini (and to `plugins/sbie/etc/Cell.ini.template` by the deploy), `Start.exe /reload`, remove the old
`C:\ProgramData\cct-box\boxd\7zip` and its `ReadFilePath` line.

Two passes: (1) Windows Sandbox unpacks the archive with the same pinned 7-Zip mapped read-only (`C:\SevenZip`),
(2) the box unpacks it to `D:\CellApps\<id>\_x1`, boxd rescans that tree (3 folders deep, the staging link /
reparse / name refusals) and picks setup/install .exe/.msi, else any .msi, else the largest .exe, else an archive
(ONE more level, `_x2`). The installer is then run exactly like a top-level one (Windows Sandbox first contact,
firewall rule, silent flags); the guest's and the box's copy must hash the same (`extract_mismatch`). A largest
`.exe` with no installer signature is the program itself: the answer is `{verdict: "extracted", kind: "extracted",
files: [...up to 200 paths relative to D:\CellApps, exes first], truncated}` so the agent can `launch` it.

New refusals: `disk_low`, `archive_incomplete`, `archive_password`, `listing_failed`, `archive_odd_name`,
`sevenzip_untrusted`, `extract_failed`, `extract_mismatch`.

The staged copy is hashed again right before anything runs from it (before and after the box unpacks an
archive, and before the installer starts). A difference from what was checked or OKed refuses
`staged_changed`; `detail` names the added, removed and changed files. Files already unpacked into the box stay.

Right before an unpacked tree runs (or is answered as `extracted`), every file of the box's tree is compared with the
first contact's: path, size, content. An extra, missing or changed file refuses `extract_mismatch` and is named. A
file left by an earlier try stays refused until the item's `_x1` / `_x2` folder in the box is removed.
A new stage folder is created 0700 (on Windows an ACL only from Python 3.12.4 on).

## Limits (boxd's `config.json`, never the cell's environment)
`C:\ProgramData\cct-box\boxd\config.json` (admin-write):
```json
{"stage_cap": 68719476736, "min_free": 21474836480, "sevenzip_dir": "C:\\CellTools\\7zip",
 "sevenzip_sha256": {"7z.exe": "<64 hex>", "7z.dll": "<64 hex>"}}
```
Defaults: stage cap 64 GiB, `disk_low` when staging would leave under 20 GiB free (unpacking counts the guest
copy plus the box copy). A bad field falls back to its default; without both pinned hashes archives are refused.

## `status` and `deps`
`status` adds `deps` from `C:\ProgramData\cct-box\boxd\deps.json` (written by the box host's admin: VC++ redists, DirectX, .NET, XNA,
OpenAL, PhysX, 7-Zip): a flat `{"vcredist_x64_2015_2022": "14.4x", ...}` or a list of `{name, version}`. At most 64
entries; names and versions are printable ASCII up to 64 chars, anything else is dropped. Missing, unreadable or
invalid file: `"deps": null` plus `"deps_error"` = `deps_missing|deps_unreadable|deps_invalid`; never a crash.
The reply passes through `cct-boxproxy` unchanged.

## Odd names inside an item (P1)

Staging no longer refuses an item for an odd file or folder name (`™`, accents, CJK ...): the staged copy uses a safe name per path part (NFKD transliteration, then `A-Za-z0-9._ ()[]+,'&!#@%=~-`, anything else `_`; extension kept; at most 120 chars; `-<4 hex of sha256(original)>` before the extension when it collides with a sibling). Files and folders share one mapping, so an Inno `<stem>.exe` + `<stem>-1.bin` pair keeps its stem. The install answer carries `renamed`: up to 20 `{from, to}` pairs (`from` display-cleaned). Still `stage_refused`: links/reparse points, `:` (alternate data streams), control characters, `.`/`..`, a name that is empty after mapping. `&`, `!` and `%` are in the safe set, so an archive volume holding them still answers `archive_odd_name`. Extracted trees (`scan_tree`) keep the strict check.
