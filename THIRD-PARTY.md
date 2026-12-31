# Third-party material

What in this repository is not ours, where it came from and under which licence. Vendored files keep
their licence headers and notices exactly as received; nothing here edits them. If you add vendored
code, fonts, images or text from another project, add it to this list in the same change.

Method: every tracked file was searched for licence headers and notices, for the words vendored,
adapted, copied and ported, and for known libraries; the folders for scripts, fonts, icons and
generated assets were read one by one. A file not listed here is ours.

## Included in the source

### JetBrains Mono (fonts)

- Files: `dash/fonts/JetBrainsMono-Regular.woff2`, `JetBrainsMono-Bold.woff2` and the two `-latin` subsets
  built from them with `dash/tools/font_subset.py`.
- Project: JetBrains Mono, https://github.com/JetBrains/JetBrainsMono. Version: not stated in the repository.
- Licence: SIL Open Font License 1.1. Notice and full text: `dash/fonts/OFL.txt` ("Copyright 2020 The
  JetBrains Mono Project Authors"; no reserved font name). The licence applies to the subsets too.
- Author e-mail addresses in the notice: none.

| file | SHA-256 |
|---|---|
| `dash/fonts/JetBrainsMono-Bold-latin.woff2` | `075c5887abbd842cb645f2d5ae97795795e97ec65e5b47a58e7020a809f55a74` |
| `dash/fonts/JetBrainsMono-Bold.woff2` | `c503cc5ec5f8b2c7666b7ecda1adf44bd45f2e6579b2eba0fc292150416588a2` |
| `dash/fonts/JetBrainsMono-Regular-latin.woff2` | `d2b35e4d341d02b861cb11d1da892321a3d98dba2e2393ab5b4f82d67f64d88e` |
| `dash/fonts/JetBrainsMono-Regular.woff2` | `a9cb1cd82332b23a47e3a1239d25d13c86d16c4220695e34b243effa999f45f2` |

### Contributor Covenant (text)

- File: `CODE_OF_CONDUCT.md`.
- Project: Contributor Covenant, version 2.1, https://www.contributor-covenant.org/version/2/1/code_of_conduct.html;
  the enforcement ladder was inspired by Mozilla's. The attribution is at the end of the file ("Attribution").
- Licence: the Contributor Covenant is published under Creative Commons Attribution 4.0. The repository
  does not copy that statement; it is the project's own, to be checked at the address above.
- Author e-mail addresses: none.

### tmux patch (not tmux itself)

- File: `scripts/tmux-patched/control-notify-3.4.patch`: a two-line backport of an upstream fix
  (tmux issue 4980) to tmux 3.4. `scripts/tmux-patched/build.sh` downloads the tmux 3.4 source archive
  from the project's own release address when you run it; no tmux source is stored here.
- Project: tmux, https://github.com/tmux/tmux. Licence: ISC (tmux's own; its source files carry the notice).
  The repository does not copy that text.
- Author e-mail addresses: none.

## Not in the source, but pulled in by a build

- `dash/desktop/src-tauri/Cargo.lock` pins 467 Rust packages (Tauri and what it needs) for the optional
  desktop app. They are fetched by `cargo` when you build it and are not stored here; each package keeps its
  own licence, which `cargo` shows with the package. Nothing in `cct.pyz` or the dashboard uses them.
- The dashboard, the plugins and `cct.pyz` use only the Python standard library and no other package.

## Not third-party

- `test/fixtures/cmp/*-vendored.py` are copies of this project's own earlier readers and writers, kept
  to test compatibility. They are ours.
- The PWA icons in `dash/static/pwa/` are drawn by `dash/tools/gen_pwa_icons.py`.
- The 95 SVGs in `dash/static/fleet-icons/` are plain shapes on a 32 by 32 tile; none carries a comment,
  title, metadata or editor tag (checked by search).
- The app icons in `dash/desktop/src-tauri/icons/` (six files, for the optional desktop app) are this
  project's own artwork.
- No other file under `dash/static/` or `plugins/` carries a third-party notice.
