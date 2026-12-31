r"""Is the Cell box config closed to READS? boxd's startup check on `Sandboxie.ini` (read-only).

Free Sandboxie-Plus (no supporter certificate) lets a boxed process READ every path the config does
not close: that is Sandboxie's default (docs/SBIE-READ-ACCESS.md). The only free tools are the
Closed*/Write* rule lists, and without rule specificity the classic order is fixed:
Closed > Write > Read > Open > Normal. A Closed parent therefore also closes a Read child, and no
rule can re-open anything below a Closed path. So the template closes by NAME and, for the data
drive, by first character, and this module checks that the live ini still says so: every required
line present, no Open*/Template/specificity switch that could re-open a path, and no path the box
needs closed by mistake.

Pure text in, problems out: `check_ini_file` reads the ini (UTF-16 or UTF-8) through an injected
reader and never writes. boxd refuses to start with `box_config_open` on any problem.
"""

from __future__ import annotations

import argparse
import functools
import json
import re
import string
import sys
from typing import TYPE_CHECKING, Any

from . import sbienames, sbienet, sbieroots
from .sbieroots import DEFAULT_ROOTS, Roots, RootsError, RootSets

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = [
    "CLASSES_ANY",
    "CLASSES_NT",
    "CLOSED_KEYS",
    "ISO3_CLOSED_KEYS",
    "ISO3_WRITE_FILES",
    "ISO3_WRITE_KEYS",
    "NEEDED_READABLE",
    "check_ini_file",
    "check_ini_text",
    "check_section",
    "closed_files",
    "closed_ipc",
    "decode_ini",
    "drive_closures",
    "drive_names",
    "named_files",
    "needed_readable",
    "parse_sections",
    "render",
    "required",
    "uncovered_root_files",
    "unfilled",
]

FILE_KEYS = (
    "ClosedFilePath",
    "WriteFilePath",
)  # Write = host copy hidden, box-side creates allowed
KEY_KEYS = ("ClosedKeyPath", "WriteKeyPath")
_CELL = re.compile(r"^Cell_\d\d$", re.IGNORECASE)
_PLACEHOLDER = re.compile(r"@[A-Z_]+@")
_SELECTOR = re.compile(r"^[^\\/:*?|]*,")  # `prog,path` / `!prog,path` / `<Group>,path`
_BAD_FLAGS = {"userulespecificity": "y", "nosecurityisolation": "y", "nosecurityfiltering": "y"}

# A data drive that holds a readable root (default: D: with D:\CellStage, D:\CellApps) is closed
# BY FIRST CHARACTER: a Closed parent would also close the Read children, so every name except
# the ones that start like a root is closed, and those by name only (`closed_drive_names`). A drive
# without a root (E:..Z:, and D: in a C: layout) is closed whole.
_FIRST = (*string.ascii_lowercase, *string.digits, *"$_.-~#@(!")
_ALL_DRIVES = tuple(string.ascii_uppercase)
_HEAD = (
    r"C:\ProgramData\Tailscale",
    r"C:\ProgramData\ssh",
    r"C:\ProgramData\Sunshine",
    r"C:\ProgramData\Playnite",
    r"C:\ProgramData\Sandboxie-Plus",
    r"C:\Program Files\Sunshine",
    r"C:\Program Files\Steam",
    r"C:\Program Files\Playnite",
    r"C:\Program Files (x86)\Steam",
    r"C:\Windows\Sandboxie.ini",
    r"C:\Windows.old",
    r"C:\Sandbox",
)
_PD_NAMED = (  # Closed by name: the secret dirs under a Write letter, and in the m*/p* gap
    r"C:\ProgramData\Mozilla",
    r"C:\ProgramData\NordVPN",
    r"C:\ProgramData\Claude",
    r"C:\ProgramData\Microsoft\Crypto",  # machine keys
    r"C:\ProgramData\Microsoft\Vault",
    r"C:\ProgramData\Microsoft\Wlansvc",  # Wi-Fi profiles and keys
    r"C:\ProgramData\Microsoft\Credentials",
)
_PD_FIRST = (*(c for c in string.ascii_lowercase + string.digits if c not in "mp"), *"$_.-~#@(!")
_USER_SECRETS = (  # Closed outright: a box never needs to create these
    r".ssh\*",
    r".aws\*",
    r".config\*",
    r"AppData\Local\Google\*",
    r"AppData\Local\Mozilla\*",
    r"AppData\Local\Microsoft\Edge\*",
    r"AppData\Local\BraveSoftware\*",
    r"AppData\Local\Steam\*",
    r"AppData\Local\Playnite\*",
    r"AppData\Local\Tailscale\*",
    r"AppData\Roaming\Mozilla\*",
    r"AppData\Roaming\discord\*",
    r"AppData\Roaming\Playnite\*",
    r"AppData\Roaming\Tailscale\*",
)


def _readable_drives(roots: Roots) -> dict[str, set[str]]:
    """`{drive: first characters of the readable top-level names}` for the non-C drives."""
    out: dict[str, set[str]] = {}
    for path in (roots.stage_root, roots.apps_root):
        if path[0].upper() != "C":
            out.setdefault(path[0].upper(), set()).add(path[3].lower())
    return out


@functools.lru_cache(maxsize=8)
def _drive_parts(roots: Roots) -> tuple[list[str], list[str], list[str]]:
    drives = _readable_drives(roots)
    names = [
        f"{d}:\\{n}"
        for d, firsts in sorted(drives.items())
        for c in sorted(firsts)
        for n in sbienames.load().closed_drive_names.get(c, ())
    ]
    firsts = [f"{d}:\\{c}*" for d, kept in sorted(drives.items()) for c in _FIRST if c not in kept]
    whole = [f"{d}:\\" for d in _ALL_DRIVES if d != "C" and d not in drives]
    return names, firsts, whole


def drive_names(roots: Roots = DEFAULT_ROOTS) -> tuple[str, ...]:
    """The `closed_drive_names` on a data drive that stays partly readable."""
    return tuple(_drive_parts(roots)[0])


def drive_closures(roots: Roots = DEFAULT_ROOTS) -> tuple[str, ...]:
    """The ClosedFilePath values for every drive but C: first characters, then whole drives."""
    return tuple(_drive_parts(roots)[1] + _drive_parts(roots)[2]) + roots.closed_extra


@functools.lru_cache(maxsize=8)
def closed_files(roots: Roots = DEFAULT_ROOTS) -> tuple[str, ...]:
    """Every ClosedFilePath value a Cell box needs for these roots (the D: layout by default)."""
    names, firsts, whole = _drive_parts(roots)
    return (
        sbienames.load().data_root + "\\",
        *_HEAD,
        roots.box_root + "\\",
        *names,
        r"\Device\ViGEmBus",
        r"\\.\ViGEmBus",
        *(f"C:\\Users\\*\\{p}" for p in _USER_SECRETS),
        *firsts,
        *whole,
        *roots.closed_extra,  # the other sets' stage/apps/box on this box's drives and on C:
    )


# iso3 (2026-12-18), grouped so the croot rebase stays mechanical: C:\ root FILES by name
# (C:\ and `*` crossing backslashes rule out a root-only pattern), C:\ProgramData closed by first
# character except `m` (Microsoft) and `p` (Package Cache); secrets inside them are closed by name.
def _root_files(more: tuple[str, ...] = ()) -> tuple[str, ...]:
    r"""The closed files in `C:\`: those of `sbienames`, then config.json's `more`; each once."""
    names: dict[str, str] = {}
    for n in (*sbienames.load().closed_root_files, *more):
        names.setdefault(n.casefold(), n)
    return tuple(f"C:\\{n}" for n in names.values())


def _program_data() -> tuple[str, ...]:
    return tuple(f"C:\\ProgramData\\{n}" for n in sbienames.load().closed_program_data)


def named_files() -> tuple[str, ...]:
    r"""The files in `C:\` and the ProgramData folders that are closed by name."""
    return (*_root_files(), *_program_data(), *_PD_NAMED)


# ProgramData by first character is WRITE, not Closed (2026-12-18 round): host content stays
# invisible but the box can create its own C:\ProgramData\<vendor>\ (some Inno setups write
# ProgramData\<vendor>). Closed beats Write without rule specificity, so the named dirs above
# stay closed under these wildcards (Sandboxie-Plus WriteFilePath / ClosedFilePath docs). A letter
# wildcard that is Closed is refused.
ISO3_WRITE_FILES: tuple[str, ...] = tuple(f"C:\\ProgramData\\{c}*" for c in _PD_FIRST)
# remote-access services: the SOFTWARE keys above and these service keys (both control-set names:
# CurrentControlSet is only an alias of ControlSet001, and a box reaches the key by either)
SERVICES = ("Tailscale", "VNCServer", "sshd", "ssh-agent", "SunshineService")
SERVICE_KEYS: tuple[str, ...] = tuple(
    rf"HKEY_LOCAL_MACHINE\SYSTEM\{cs}\Services\{svc}"
    for svc in SERVICES
    for cs in ("CurrentControlSet", "ControlSet001")
)
ISO3_CLOSED_KEYS: tuple[str, ...] = (
    r"HKEY_LOCAL_MACHINE\SOFTWARE\RealVNC",
    r"HKEY_LOCAL_MACHINE\SOFTWARE\WOW6432Node\RealVNC",
    r"HKEY_LOCAL_MACHINE\SOFTWARE\OpenSSH",
    *SERVICE_KEYS,
)
# hidden like HKCU\Software: the box keeps its own copy (Closed would break installers)
ISO3_WRITE_KEYS: tuple[str, ...] = (
    r"HKEY_CURRENT_USER\Environment",
    r"HKEY_CURRENT_USER\Software\Classes",  # box-local: installers register their classes here
)
# The user's Classes hive: WRITE (host keys invisible, box writes go to the box copy: same semantics
# as HKCU\Software, Sandboxie WriteKeyPath doc https://sandboxie-plus.com/sandboxie/writekeypath/),
# by its kernel name `\REGISTRY\USER\<SID>_Classes`: live test 12-18 showed the `HKEY_USERS\` form
# has no effect and that CLOSING it also blocks the box-local HKCU\Software\Classes (same hive), so
# installers could not register file types. The SID is per host, so the template has @USERSID@
# (render step, from boxd.sid) and the check wants a well-formed SID: an unfilled placeholder or a
# typo is `missing`.
_SID = re.compile(r"^S-1-5-21(-[0-9]+){4}$")
CLASSES_NT = re.compile(r"^\\REGISTRY\\USER\\S-1-5-21(-\d+){4}_Classes$", re.IGNORECASE)
CLASSES_ANY = re.compile(
    r"^(HKEY_USERS|\\REGISTRY\\USER)\\S-1-5-21(-\d+){4}_Classes$", re.IGNORECASE
)
CLOSED_KEYS: tuple[str, ...] = (
    r"HKEY_CURRENT_USER\Software\Valve",
    r"HKEY_LOCAL_MACHINE\SOFTWARE\Tailscale IPN",
    r"HKEY_LOCAL_MACHINE\SOFTWARE\Valve",
    r"HKEY_LOCAL_MACHINE\SOFTWARE\WOW6432Node\Valve",
    r"HKEY_LOCAL_MACHINE\SOFTWARE\Playnite",
    r"HKEY_LOCAL_MACHINE\SOFTWARE\Google",
    r"HKEY_LOCAL_MACHINE\SOFTWARE\Mozilla",
)
_CLOSED_IPC: tuple[str, ...] = (
    r"\Device\NamedPipe\openssh-ssh-agent",
    r"\Device\NamedPipe\Tailscale*",
    r"\Device\NamedPipe\Playnite*",
    r"\Device\ViGEmBus",
)


def closed_ipc() -> tuple[str, ...]:
    """The pipes and devices no box may open: boxd's own pipe first."""
    return (rf"\Device\NamedPipe\{sbienames.load().pipe}*", *_CLOSED_IPC)


# The user's whole profile tree and HKCU\Software are HIDDEN (Write = Box Only), not Closed: Closed
# also blocks the box's own sandbox copy, so an installer could not write %TEMP% or its HKCU keys.
USERS_DIR = "C:\\Users\\"
HKCU_SOFTWARE = r"HKEY_CURRENT_USER\Software"


@functools.lru_cache(maxsize=8)
def required(roots: Roots = DEFAULT_ROOTS) -> tuple[tuple[tuple[str, ...], str], ...]:
    """`(accepted keys, value)`: the check needs one matching line per entry, no selector."""
    return (
        *((("ClosedFilePath",), v) for v in closed_files(roots)),
        *((("ClosedFilePath",), v) for v in named_files()),
        *((("WriteFilePath",), v) for v in ISO3_WRITE_FILES),
        (FILE_KEYS, USERS_DIR),
        (KEY_KEYS, HKCU_SOFTWARE),
        *((("ClosedKeyPath",), v) for v in CLOSED_KEYS),
        *((("ClosedKeyPath",), v) for v in ISO3_CLOSED_KEYS),
        *((KEY_KEYS, v) for v in ISO3_WRITE_KEYS),
        *((("ClosedIpcPath",), v) for v in closed_ipc()),
        (("OpenClipboard",), "n"),  # the clipboard is the user's too (Sandboxie's default is y)
        (("ReadFilePath",), roots.stage_root),  # an ini rendered for other roots is refused
        (("ForceFolder",), roots.apps_root),
    )


def needed_readable(roots: Roots = DEFAULT_ROOTS) -> tuple[str, ...]:
    """Paths the box must still read (installers, 7-Zip, programs): no Closed/Write rule matches."""
    return (
        *_NEEDED,
        f"{roots.stage_root}\\item\\setup.exe",
        f"{roots.apps_root}\\slug\\app.exe",
    )


_NEEDED = (
    r"C:\Windows\System32\kernel32.dll",
    r"C:\Program Files\7-Zip\7z.exe",
    r"C:\Program Files\Sandboxie-Plus\Start.exe",
    r"C:\Program Files (x86)\Common Files\x.dll",
    r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs\x.lnk",
    r"C:\ProgramData\Package Cache\{guid}\setup.exe",
    r"C:\CellTools\7zip\7z.exe",
)
NEEDED_READABLE = needed_readable()


def parse_sections(text: str) -> dict[str, list[tuple[str, str]]]:
    """`{section: [(key, value), ...]}` in file order; comments and blank lines dropped."""
    out: dict[str, list[tuple[str, str]]] = {}
    cur: list[tuple[str, str]] | None = None
    for raw in text.splitlines():
        line = raw.strip().lstrip("\ufeff")
        if not line or line[0] in ";#":
            continue
        if line[0] == "[" and line[-1] == "]":
            cur = out.setdefault(line[1:-1], [])
        elif cur is not None and "=" in line:
            key, _, val = line.partition("=")
            cur.append((key.strip().lower(), val.strip()))
    return out


@functools.lru_cache(maxsize=4096)  # one ini check matches each rule against every needed path
def _glob_rx(pattern: str) -> re.Pattern[str]:
    pat = pattern.casefold()
    if pat.startswith("|"):  # a leading `|` suppresses the implicit trailing star
        pat = pat[1:]
    elif "*" not in pat:
        pat += "*"
    rx = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pat)
    return re.compile(rx, re.DOTALL)


def _glob(pattern: str, path: str) -> bool:
    """Sandboxie's path match: case-blind `*`/`?`; a star is appended unless one is there."""
    return _glob_rx(pattern).fullmatch(path.casefold()) is not None


def _plain(items: list[tuple[str, str]], keys: tuple[str, ...]) -> list[str]:
    """The values of `keys` rules that name a path for every program (no selector)."""
    want = {k.lower() for k in keys}
    return [v for k, v in items if k in want and not _SELECTOR.match(v)]


def check_section(
    name: str,
    items: list[tuple[str, str]],
    roots: Roots | RootSets = DEFAULT_ROOTS,
    exceptions: tuple[sbienet.NetExc, ...] = (),
    closed: tuple[str, ...] = (),
) -> list[str]:
    """Problems of one box section (empty = closed as required), against THIS box's root set."""
    try:
        roots = roots.for_box(name)
    except RootsError as exc:
        return [f"{name}: {exc}"]
    out: list[str] = sbienet.section_problems(
        name, [v for k, v in items if k == "allownetworkaccess"], exceptions
    )
    more = tuple((("ClosedFilePath",), v) for v in _root_files(closed))
    for keys, value in dict.fromkeys((*required(roots), *more)):
        have = {v.casefold() for v in _plain(items, keys)}
        if value.casefold() not in have:
            out.append(f"{name}: missing {keys[0]}={value}")
    out.extend(
        f"{name}: ClosedFilePath={v} must be WriteFilePath (the box needs its own ProgramData copy)"
        for v in _plain(items, ("ClosedFilePath",))
        if v.casefold() in {w.casefold() for w in ISO3_WRITE_FILES}
    )
    if not any(CLASSES_NT.match(v) for v in _plain(items, ("WriteKeyPath",))):
        out.append(f"{name}: missing WriteKeyPath=\\REGISTRY\\USER\\<user SID>_Classes")
    out.extend(
        f"{name}: ClosedKeyPath={v} closes the box-local HKCU\\Software\\Classes too"
        for v in _plain(items, ("ClosedKeyPath",))
        if CLASSES_ANY.match(v)
    )
    for key, val in items:
        if key.startswith("open") and (key != "openclipboard" or val.lower() != "n"):
            out.append(f"{name}: {key}={val} opens a path")
        if key == "template":
            out.append(f"{name}: Template={val} (templates add rules this check cannot see)")
        if _BAD_FLAGS.get(key) == val.lower():
            out.append(f"{name}: {key}={val} lets a rule re-open a closed path")
    if roots.box(name).casefold() not in {v.casefold() for v in _plain(items, ("FileRootPath",))}:
        out.append(f"{name}: missing FileRootPath={roots.box(name)}")
    shut = _plain(items, FILE_KEYS)
    out.extend(
        f"{name}: needed path {p} is closed by {rule}"
        for p in needed_readable(roots)
        for rule in shut
        if _glob(rule, p)
    )
    return out


def syntax_problems(text: str) -> list[str]:
    """Lines Sandboxie's parser rejects in a Cell box: a `;` comment (SBIE1405, seen 12-17).

    Only `key=value` lines and `[section]` headers may stand inside a `Cell_nn` section.
    """
    out: list[str] = []
    cell = False
    for no, raw in enumerate(text.splitlines(), 1):
        line = raw.strip().lstrip("\ufeff")
        if line.startswith("[") and line.endswith("]"):
            cell = bool(_CELL.fullmatch(line[1:-1]))
        elif cell and line and (line[0] == ";" or "=" not in line):
            out.append(f"line {no}: syntax: {line[:30]!r} is not key=value or [section]")
    return out


def check_ini_text(
    text: str,
    roots: Roots | RootSets = DEFAULT_ROOTS,
    exceptions: tuple[sbienet.NetExc, ...] = (),
    closed: tuple[str, ...] = (),
) -> list[str]:
    """Check every `Cell_nn` section of a Sandboxie.ini text; no cell box is fine."""
    sections = parse_sections(text)
    out: list[str] = syntax_problems(text)[:3]
    for name, items in sections.items():
        if _CELL.fullmatch(name):
            out.extend(check_section(name, items, roots, exceptions, closed))
    return out


def decode_ini(raw: bytes) -> str:
    """Sandboxie.ini is UTF-16 (BOM) or, edited by hand, UTF-8/ANSI."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def _read(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read(4 << 20)


def check_ini_file(
    path: str,
    read: Callable[[str], bytes] = _read,
    roots: Roots | RootSets = DEFAULT_ROOTS,
    exceptions: tuple[sbienet.NetExc, ...] = (),
    closed: tuple[str, ...] = (),
) -> list[str]:
    """Read `path` (never write it) and check it; an unreadable ini is a problem (fail closed)."""
    try:
        text = decode_ini(read(path))
    except OSError as exc:
        return [f"ini unreadable: {type(exc).__name__}"]
    return check_ini_text(text, roots, exceptions, closed)


def uncovered_root_files(names: list[str], closed: tuple[str, ...] = ()) -> int:
    r"""How many of these files in `C:\` no Closed rule covers, so that a box can read them."""
    rules = (*closed_files(), *named_files(), *_root_files(closed))
    return sum(not any(_glob(rule, f"C:\\{name}") for rule in rules) for name in names)


def unfilled(text: str) -> list[str]:
    """The `@NAME@` placeholders a render left in the box sections (the header names them all)."""
    lines = (ln for ln in text.splitlines() if not ln.lstrip().startswith(";"))
    return sorted({m for ln in lines for m in _PLACEHOLDER.findall(ln)})


def _body_for(body: str, roots: Roots, sid: str, closed: tuple[str, ...] = ()) -> str:
    """The section text with `roots` filled in (still holding `@NN@` and `@NETEXC@`)."""
    for key, vals in (
        ("@SERVICE_KEYS@", SERVICE_KEYS),
        ("@DRIVE_NAMES@", drive_names(roots)),
        ("@DRIVE_CLOSURES@", drive_closures(roots)),
        ("@CLOSED_ROOT_FILES@", _root_files(closed)),
        ("@CLOSED_PROGRAM_DATA@", _program_data()),
    ):
        line = "ClosedKeyPath" if key == "@SERVICE_KEYS@" else "ClosedFilePath"
        if not vals and key.startswith("@CLOSED_"):  # an empty @DRIVE_NAMES@ always left a line
            body = re.sub(rf"^{key}\r?\n", "", body, flags=re.MULTILINE)
        body = body.replace(key, "\n".join(f"{line}={v}" for v in vals))
    for key, val in (
        ("@USERSID@", sid or "@USERSID@"),
        ("@DATA@", sbienames.load().data_root),
        ("@PIPE@", sbienames.load().pipe),
        ("@STAGE@", roots.stage_root),
        ("@APPS@", roots.apps_root),
        ("@BOXROOT@", roots.box_root),
    ):
        body = body.replace(key, val)
    return re.sub(r"^[ \t]*@NETEXC@[ \t]*\r?\n", "@NETEXC@", body, flags=re.MULTILINE)


def render(
    template: str,
    roots: Roots | RootSets = DEFAULT_ROOTS,
    count: int = 48,
    sid: str = "",
    header: bool = False,
    exceptions: tuple[sbienet.NetExc, ...] = (),
    closed: tuple[str, ...] = (),
) -> str:
    r"""The Sandboxie.ini text for `Cell_01..Cell_<count>`: one header, one section per box.

    `@STAGE@ @APPS@ @BOXROOT@` are the roots OF THAT BOX (its set, when `roots` is per cell range;
    a cell no set covers is a `RootsError`), `@DRIVE_NAMES@ @DRIVE_CLOSURES@` expand to the
    ClosedFilePath lines of every other drive (D:\ is closed whole in a C: layout) plus the other
    sets' paths on C: and on the box's own drives, `@USERSID@` is `sid` and `@NN@` the box number.
    The output holds NO `;` line unless `header`: spliced after a
    non-Cell section of the live ini, a header would land INSIDE that section (SBIE1405 again).
    `@NETEXC@` becomes the `AllowNetworkAccess=<exe>,y` lines of THAT box's `exceptions` (usually
    none: the line is dropped), so no other box ever carries one. `closed` are config.json's own
    `closed_root_files`, added to those of `sbienames` in every box.
    """
    head, mark, body = template.partition("[Cell_@NN@]")
    # Sandboxie rejects a ';' line inside a box section (SBIE1405): comments stay above the first
    body = "".join(ln for ln in body.splitlines(keepends=True) if not ln.lstrip().startswith(";"))
    bodies: dict[Roots, str] = {}

    def netexc(n: int) -> str:
        lines = sbienet.lines_for(f"Cell_{n:02d}", exceptions)
        return "".join(f"AllowNetworkAccess={v}\n" for v in lines)

    def section(n: int) -> str:
        mine = roots.for_box(f"Cell_{n:02d}")
        if mine not in bodies:
            bodies[mine] = _body_for(body, mine, sid, closed)
        return mark.replace("@NN@", f"{n:02d}") + bodies[mine].replace(
            "@NETEXC@", netexc(n)
        ).replace("@NN@", f"{n:02d}")

    return (head if header else "") + "".join(section(n) for n in range(1, count + 1))


def _check_sid(sid: str) -> None:
    if sid and not _SID.fullmatch(sid):
        raise ValueError("sid: not an S-1-5-21-a-b-c-d SID")


def _config(path: str) -> Any:
    """Boxd's config.json; a refused block of it that a render uses is a ValueError."""
    from . import sbiecfg

    cfg = sbiecfg.load_config(path)
    if cfg.roots_error:
        raise ValueError(f"config.json roots refused: {cfg.roots_error}")
    if cfg.network_exceptions_error:
        raise ValueError(cfg.network_exceptions_error)
    if cfg.closed_root_files_error:
        raise ValueError(cfg.closed_root_files_error)
    return cfg


def _roots_of(cfg: Any, given: dict[str, str]) -> Roots | RootSets:
    r"""The config's roots, or the flags'; flags cannot override a list of sets.

    A flag on its own is refused (`--stage`, `--apps` and `--box` go together, like the keys of
    a `roots` block) unless `--config` supplies the others. With neither, the reference layout
    `plugins/sbie/etc/Cell.ini.template` is written for: this is a render tool, so a layout is a
    flag or this documented default, never a layout boxd would adopt.
    """
    if cfg is None:
        if given and len(given) != len(sbieroots.KEYS):  # no config: the three flags are the block
            raise ValueError("--stage, --apps and --box go together (a block names all three)")
        return sbieroots.from_mapping(given) if given else DEFAULT_ROOTS
    roots = cfg.roots
    if not given:  # `_config` refused a config with no roots block: this is a layout
        return roots  # type: ignore[no-any-return]
    if not isinstance(roots, Roots):  # a list of sets: a flag cannot override one of them
        raise ValueError("--stage/--apps/--box cannot override the sets of --config")  # noqa: TRY004
    both = {
        "stage_root": roots.stage_root,
        "apps_root": roots.apps_root,
        "box_root": roots.box_root,
        **given,
    }
    return sbieroots.from_mapping(both)


def main(argv: list[str], out: Callable[[str], object]) -> int:
    r"""`python -m plugins.sbie.sbieiso render TEMPLATE [flags]`.

    Flags: `--stage P --apps P --box P --count N --sid S`.

    Prints the rendered ini (default roots = the D: layout; with `--config` the roots and the
    network exceptions of boxd's config.json, per cell range when `roots` is a list); 2 = a refused
    root, a cell no set covers or a bad verb. `fwroots --config config.json` prints the
    `CellFirewall-roots.json` for the same roots.
    """
    ap = argparse.ArgumentParser(prog="python -m plugins.sbie.sbieiso", exit_on_error=False)
    ap.add_argument("verb", choices=["render", "fwroots"])
    ap.add_argument("template", nargs="?")
    for key in ("stage", "apps", "box"):
        ap.add_argument(f"--{key}", default=None)
    ap.add_argument("--count", type=int, default=48)
    ap.add_argument("--header", action="store_true", help="keep the template's ';' header block")
    ap.add_argument(
        "--config", help="boxd's config.json: its roots, network_exceptions and closed_root_files"
    )
    ap.add_argument(
        "--sid", default="", help="the human's SID (first line of boxd.sid), for @USERSID@"
    )
    try:
        a = ap.parse_args(argv)
        given = {
            f"{k}_root": v for k, v in (("stage", a.stage), ("apps", a.apps), ("box", a.box)) if v
        }
        cfg = _config(a.config) if a.config else None
        roots = _roots_of(cfg, given)
        if a.verb == "fwroots":
            out(json.dumps(sbieroots.firewall_json(roots), indent=2))
            return 0
        _check_sid(a.sid)
        with open(a.template or "", encoding="utf-8") as fh:  # no template: OSError, rc 2
            text = fh.read()
        exceptions, closed = (cfg.network_exceptions, cfg.closed_root_files) if cfg else ((), ())
        done = render(text, roots, a.count, a.sid, a.header, exceptions, closed)
        if left := unfilled(done):  # the SID is the one a caller can forget
            raise ValueError(f"not filled in: {', '.join(left)} (@USERSID@ needs --sid)")  # noqa: TRY301
        if any(_glob(f"C:\\{n}", "C:\\Users\\x") for n in closed):
            # Closed beats Write: every installer in every box would fail, and nothing says why
            raise ValueError("closed_root_files: a name closes C:\\Users")  # noqa: TRY301
        if closed and (bad := check_ini_text(done, roots, exceptions, closed)):
            # e.g. a name that also closes C:\Windows: say it now, not at boxd's next start
            raise ValueError(f"closed_root_files: {bad[0]}")  # noqa: TRY301
        out(done)
    except (argparse.ArgumentError, SystemExit, ValueError, OSError) as exc:
        out(f"render: {exc}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], print))
