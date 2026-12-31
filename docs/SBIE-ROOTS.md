# Cell box roots by config (C: layout, or one set per cell range)

boxd's three host roots are one block in its `config.json` (admin-write). The block is required: a
`config.json` that names none is refused at start (`box_config_open`, `config.json roots: not
configured`), so nothing assumes somebody else's disks. A C: layout, or one set per cell range, is a
config change and nothing else.

```json
{"roots": {"stage_root": "C:\\CellStage", "apps_root": "C:\\CellApps", "box_root": "C:\\Sandbox"}}
```

| key | what lives there |
|---|---|
| `stage_root` | staged installers, first-contact work dir (`<stage_root>\_wsb`), read-only to the boxes |
| `apps_root` | install targets `<apps_root>\<id>` (`\_log` below), the boxes' `ForceFolder` |
| `box_root` | Sandboxie's `FileRootPath` parent: `<box_root>\Cell_nn` |

There are no defaults: all three keys are required, and a block that names only some of them is refused at
start too (`config.json roots: apps_root is missing (a block names all three)`).

Everything else is derived from them: the `_wsb`/`_log` dirs, the firewall roots, the closed lines the startup
check requires.

**The quarantine source** is its own key in the same file (the one host path boxd reads over UNC):

```json
{"quarantine": "\\\\<box-host>\share\quarantine"}
```

It is the dir `items` lists and `install` copies an item from: a UNC dir (`\\host\share\dir`, the
usual case) or an absolute local one (`D:\Drop`). Absent, empty or invalid: boxd is clearly unconfigured, not
half-configured — `items` lists nothing, every `install` is refused `quarantine_unset`, and its start audit
line says `quarantine: unset` (`quarantine_error` when a value was refused).

The `D:\` paths used as examples here and in `SBIE-ISOLATION.md`, `SBIE-READ-ACCESS.md` and
`SBIE-ARCHIVES.md` are the **example layout** `plugins/sbie/etc/Cell.ini.template` is rendered for
(`sbieroots.DEFAULT_ROOTS`, also what `python -m plugins.sbie.sbieiso render` uses with no flags); boxd itself has
no built-in layout, it only ever uses the block.

**Validation** (a bad or missing block means boxd refuses to start with `box_config_open` and the reason in
`config.json roots ...`): each root is an absolute local path `X:\Name[\Name...]` with `X` in
`C`..`Z`, no `..`/`.`, no UNC, no `/`, no trailing dot or space, none inside `C:\Users`, `C:\Windows`,
`C:\Program Files*`, `C:\ProgramData`, and none may contain another.

**Startup check.** `plugins/sbie/sbieiso.py` requires, for the configured roots, in every `Cell_nn`: `FileRootPath`,
`ReadFilePath=<stage_root>`, `ForceFolder=<apps_root>`, and the closed lines. A drive that holds a readable root
(D: by default) is closed by first character (the root's own first character stays open, the names of `closed_drive_names` closed by
name); every other drive, including D: in a C: layout, is closed whole. An ini rendered for other roots fails
(`missing ...`), so a mixed layout never starts.

**Render the ini** (Cell_01..Cell_48; `plugins/sbie/etc/Cell.ini.template` has `@NN@ @STAGE@ @APPS@ @BOXROOT@
@DRIVE_NAMES@ @DRIVE_CLOSURES@`):

```
python -m plugins.sbie.sbieiso render plugins\sbie\etc\Cell.ini.template --stage C:\CellStage --apps C:\CellApps --box C:\Sandbox > Sandboxie.cells.ini
```

The three flags go together (a `--stage` on its own is refused), like the keys of a block; no options at all =
the reference layout above (identical to the old template with `@NN@` replaced). This is a render tool only:
nothing boxd runs adopts the reference layout.

**Firewall helper.** `CellFirewall-helper.ps1` reads `CellFirewall-roots.json` next to it (admin-write, same
three keys as above, all three required). It has no built-in layout either: a missing or invalid file refuses
every request (`bad_roots_config`, boxd then fails the install closed) and the task exits 1, so a host that never
wrote the file is loud instead of being filtered on somebody's D: disks. Write it with
`python -m plugins.sbie.sbieiso fwroots --config config.json` **before** the helper has to answer anything.

## Moving to C: (the box host's admin, by hand, delete nothing)
1. Create `C:\CellStage`, `C:\CellApps`, `C:\Sandbox` with the same ACLs as their D: twins (`icacls D:\CellStage /save`
   then `/restore` onto the C: parent, or copy the grants by hand). The old D: dirs stay.
2. Write the `roots` block into `config.json` and the same three keys into `CellFirewall-roots.json`.
3. Back up the live `Sandboxie.ini`, render the cells as above into it (keep the non-Cell sections), reload Sandboxie.
4. Restart boxd: it must start (no `box_config_open`); run one install and one launch.

## Per cell range: small items on D:, big items on C: (`roots` as a list)

`roots` is EITHER the single object above (one set for every cell; it keeps working unchanged, its render is
byte-identical) OR a list of sets, each for a range of cells. An example layout (2026-12-18):

```json
{"roots": [
  {"cells": "01-40", "stage": "D:\\CellStage", "apps": "D:\\CellApps", "box": "D:\\Sandbox", "max_item_gb": 20},
  {"cells": "41-48", "stage": "C:\\CellStage", "apps": "C:\\CellApps", "box": "C:\\Sandbox", "min_item_gb": 20}
]}
```

`cells` is `NN` or `NN-MM` (Cell_NN numbers); a set names all three roots (`stage`/`apps`/`box`, or the
`stage_root`/`apps_root`/`box_root` spelling of the single object); the size bounds are optional. Refused (boxd
does not start, `box_config_open` + the reason): a malformed or overlapping range, a root that fails the single-object
rules, roots of two sets that nest (an identical shared root is fine), `min_item_gb >= max_item_gb`. A Cell box no
set covers is refused at start (`box_config_not_loaded`: `Cell_NN: no root set covers Cell_NN`) and by every verb
(`no_such_box`).

**Everything resolves per box.** Staging copies to the box's set's `stage`, the install target is in the box's set's
`apps`, the Windows Sandbox work dir is that set's `<stage>\_wsb`, the unpacker logs under its `apps` root, and the
startup/loaded checks want that box's own `FileRootPath`, `ReadFilePath`, `ForceFolder` and closed lines.

**What a box can see.** A box only ever sees ITS OWN set's stage and install root. In its ini section: every drive that holds
none of its readable roots is closed whole (a C: box: `D:\` shut, so the D: set's stage, install root and boxes are gone), a
data drive that holds them is closed by first character except its own (a D: box: `D:\c*` stays, a name in `closed_drive_names` is shut
by name), and the OTHER sets' stage, install root and box root on C: and on that drive are added as `ClosedFilePath` lines
(a D: box closes `C:\CellStage`, `C:\CellApps`, `C:\Sandbox\`). C: itself is never closed whole (Windows lives
there), so its sensitive dirs stay closed exactly as before for both kinds of box. The firewall: the helper may
build rules for the union of the sets, but a request is checked against THE BOX's set only (`fw_request_refusal`, and
the helper's own check), so a D: box cannot get a rule for an exe under C:\CellApps.

**Placement by size** (decided before anything is copied, from the item's on-disk size in `items`): an item over 20 GB
(GB = GiB; `max_item_gb` is inclusive, `min_item_gb` exclusive, so 20.0 exactly goes to the D: cells) must go to a C:
cell, a smaller one to a D: cell. A wrong cell is refused `size_wrong_disk` with the detail
`item 31.4 GB does not belong in Cell_05: use cells 41-48`; nothing is staged.

**What a cell sees.** `status` and `items` add `root_sets` (`cells`, `disk` as `D:`, the bounds; never a host path)
and `items` adds `use_cells` per item. `etc/org-agent/cct-box.js` prints both with a one-line hint, and the
sandbox cell prompt says how to pick a cell.

**Render** (per cell, every `Cell_nn` from its own set; the sets come from the config, a flag refuses to override them):

```
python -m plugins.sbie.sbieiso render plugins\sbie\etc\Cell.ini.template --config C:\ProgramData\cct-box\boxd\config.json --sid <SID> > Sandboxie.cells.ini
python -m plugins.sbie.sbieiso fwroots --config C:\ProgramData\cct-box\boxd\config.json > CellFirewall-roots.json
```

**Firewall helper roots file.** `CellFirewall-roots.json` keeps the old flat form (one set for every cell) and accepts
`{"sets": [{"cells": "01-40", "stage_root": ..., "apps_root": ..., "box_root": ...}, ...]}`; `fwroots` writes it from
the same config. A cell no set covers answers `outside_cell_roots`, a present but invalid file `bad_roots_config`.

**Infra steps (never hand-install before the merge deploys it):** back up `config.json` and `Sandboxie.ini`; write the
two-set `roots` into `config.json`; create `C:\CellStage`, `C:\CellApps`, `C:\Sandbox` with the ACLs of their D:
twins; render all 48 cells into `Sandboxie.ini` (keep the non-Cell sections), reload Sandboxie, 0 SBIE errors in the
System log; write `CellFirewall-roots.json` with `fwroots`; restart boxd (it must start). Live check: a small item
into a D: cell installs, a big one into a D: cell is refused `size_wrong_disk`, a big one into a C: cell installs.

## Names: the data folder, the pipe, the tasks

`plugins/sbie/sbienames.py` holds them. The defaults are `C:\ProgramData\cct-box` (boxd's data is in
its `boxd` folder), the pipe `cct-boxd` and the tasks `CCT-CellFirewall` and `CCT-Boxd`. A tree that
carries `plugins/sbie/live-names.json` uses the names in that file instead, all of them; a broken
file stops boxd and boxproxy. boxd also refuses to start (exit 5) when `--data` is another folder
than the one the names say, because only that one is closed to the boxes.

The files in `etc/` hold placeholders. Render them, then deploy the rendered copies:

```
python -m plugins.sbie.sbieetc render --out rendered
```

**Files directly in `C:\` are readable in every box**, because `C:\` cannot be closed whole. Only
`DumpStack.log` is closed by default. Keep nothing private there; a file that has to stay can be closed
by name in boxd's `config.json` (admin-write):

```
"closed_root_files": ["notes.txt", "backup-2026*"]
```

Plain file names; a `*` may stand at the end, after at least three characters. `sbieiso render --config`
adds them to every box, and boxd refuses to start when the ini lacks one (exit 5) or the list is bad
(`bad_config`, exit 7). Render, splice and reload after a change.

At every start boxd writes `root_files_open` in its audit log: the number of files in `C:\` that no
rule closes, without names.
