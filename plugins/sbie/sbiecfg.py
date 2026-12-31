r"""Boxd's admin-written files: `config.json` (limits, roots, quarantine, 7-Zip) and `deps.json`.

Both live in boxd's data dir (`C:\ProgramData\<box>\boxd\` by convention; admin-write, boxd only
reads). Nothing here reads the environment: the cell side cannot move a limit, a root or the
install source. A bad or missing file never crashes boxd: config falls back to the safe defaults per
field, deps reports a short error code — but a missing `roots` block is not a default, boxd refuses
to start and audits why.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from . import sbienames, sbienet, sbieroots, sbieschema

__all__ = [
    "AW_BUCKET_PREFIX",
    "AW_BUCKET_TYPE",
    "AW_CLIENT",
    "DEFAULT_AW_URL",
    "DEFAULT_FC_BASE_MIN",
    "DEFAULT_FC_CAP_MIN",
    "DEFAULT_FC_PER_GB_MIN",
    "DEFAULT_MIN_FREE",
    "DEFAULT_STAGE_CAP",
    "DEPS_MAX",
    "AwCfg",
    "BoxdConfig",
    "load_config",
    "parse_aw",
    "read_deps",
]

DEFAULT_STAGE_CAP = 64 << 30
DEFAULT_MIN_FREE = 20 << 30
# first contact (Windows Sandbox) limit: base + per staged GB, capped; see `BoxdConfig.fc_limit_s`
DEFAULT_FC_BASE_MIN = 10
DEFAULT_FC_PER_GB_MIN = 1
DEFAULT_FC_CAP_MIN = 60
_GB = 1 << 30
# the local ActivityWatch server boxd heartbeats presence into (see `parse_aw`): the bench
# bucket a boxd input action is reported on, so the activity dashboard never counts it as the user
DEFAULT_AW_URL = "http://127.0.0.1:5600"
AW_BUCKET_PREFIX = "aw-watcher-bench_"
AW_BUCKET_TYPE = "app.bench"
AW_CLIENT = "boxd"
_AW_HOST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,62}$")
_AW_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
# OUTSIDE the data dir (`C:\ProgramData\<box>\`): the boxes close that dir and, without the
# supporter certificate, a ReadFilePath inside a closed dir does not win (RC12 log W2b-X: "Access is
# denied." for the boxed console).
DEFAULT_SEVENZIP_DIR = r"C:\CellTools\7zip"
DEPS_MAX = 64
DEPS_FILE_MAX = 64 * 1024
PRINTABLE = re.compile(r"^[\x20-\x7e]{1,64}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
PINNED_FILES = ("7z.exe", "7z.dll")


@dataclass(frozen=True)
class BoxdConfig:
    """The limits, the pinned 7-Zip console and the host roots. Defaults are the safe ones."""

    stage_cap: int = DEFAULT_STAGE_CAP
    min_free: int = DEFAULT_MIN_FREE
    sevenzip_dir: str = DEFAULT_SEVENZIP_DIR
    sevenzip_sha256: dict[str, str] = field(default_factory=dict)
    roots: sbieroots.Roots | sbieroots.RootSets | None = None  # None: config.json names none
    roots_error: str = sbieroots.NO_ROOTS  # why `roots` was refused (or is missing): no start
    quarantine: str = ""  # the dir `items`/`install` use; "" = not configured, installs refused
    quarantine_error: str = ""  # why `quarantine` was refused: left unset
    input_gate: bool = True  # False: the user's input no longer makes boxd busy or aborts a box
    input_gate_error: str = ""  # a non-bool `input_gate`: boxd refuses to start
    gpu_url: str = ""  # the GPU state URL; '' = no GPU hold signal
    gpu_url_error: str = ""  # no `gpu_url` key at all: boxd refuses to start
    network_exceptions: tuple[sbienet.NetExc, ...] = ()  # the allowlisted (box, exe) internet pairs
    network_exceptions_error: str = ""  # why the list was refused: NO exception at all
    protected_boxes: tuple[str, ...] = ()  # Cell_NN boxes whose `reset` is refused (shared boxes)
    protected_boxes_error: str = ""  # a bad list: boxd refuses to start (never half-protected)
    closed_root_files: tuple[str, ...] = ()  # more files in C:\ to close, on top of sbienames'
    closed_root_files_error: str = ""  # a bad list: boxd refuses to start, nothing is rendered
    fc_base_min: int = DEFAULT_FC_BASE_MIN  # first-contact limit: minutes at 0 GB ...
    fc_per_gb_min: int = DEFAULT_FC_PER_GB_MIN  # ... plus this many per staged GB (rounded up) ...
    fc_cap_min: int = DEFAULT_FC_CAP_MIN  # ... never more than this
    fc_error: str = ""  # a bad fc_* value: all three fall back to the defaults, audited at start
    aw: AwCfg | None = None  # the `aw` block: None = not configured, the feature is OFF
    aw_error: str = ""  # why the `aw` block was refused: the feature is OFF, audited at start

    def fc_limit_s(self, size: int) -> int:
        """Seconds the guest may run the installer or the extraction for an item of `size` bytes."""
        gb = -(-max(size, 0) // _GB)
        return 60 * min(self.fc_cap_min, self.fc_base_min + self.fc_per_gb_min * gb)


@dataclass(frozen=True)
class AwCfg:
    """The `aw` block of boxd's config.json: where the local ActivityWatch server listens.

    `host` names the bench bucket (`aw-watcher-bench_<host>`) and is also the bucket's
    `hostname`; `url` is the aw-server's base URL, loopback only (boxd never reports presence
    to a non-local server).
    """

    url: str
    host: str

    @property
    def bucket(self) -> str:
        """The ActivityWatch bucket boxd's presence heartbeats go to."""
        return AW_BUCKET_PREFIX + self.host


def _aw_url_ok(url: object) -> bool:
    """True for an http URL on a loopback host with an explicit port and nothing else."""
    if not isinstance(url, str) or len(url) > 200:
        return False
    try:
        parts = urlsplit(url)
        port = parts.port  # raises ValueError on a bad port
    except ValueError:
        return False
    if parts.scheme != "http" or parts.hostname not in _AW_LOOPBACK:
        return False
    extra = (parts.username, parts.password, parts.query, parts.fragment)
    if any(extra) or parts.path not in ("", "/"):
        return False
    return port is not None  # an explicit port: no default-port surprises


def parse_aw(raw: object) -> tuple[AwCfg | None, str]:
    """`(AwCfg, '')` from the `aw` block of config.json, else `(None, why)`.

    An absent block (`None`) means the feature is OFF, with no error. A block must name a
    `host` (the bucket suffix and the bucket's hostname); `url` defaults to the local
    aw-server (`http://127.0.0.1:5600`) and must be http on loopback with an explicit port.
    Anything else refuses the whole block: the feature is OFF and boxd audits why at start.
    """
    if raw is None:
        return None, ""
    if not isinstance(raw, dict):
        return None, "aw: not an object with url and host"
    for key in raw:
        if key not in ("url", "host"):
            return None, f"aw: unknown key {str(key)[:40]}"
    host = raw.get("host")
    if not isinstance(host, str) or not _AW_HOST.fullmatch(host):
        return None, "aw: host must be a host name (letters, digits, . and -, up to 63 chars)"
    url = raw.get("url", DEFAULT_AW_URL)
    if not _aw_url_ok(url):
        return None, "aw: url must be http://127.0.0.1:<port> (loopback only, explicit port)"
    return AwCfg(url.rstrip("/"), host), ""


def parse_fc(raw: dict[str, Any]) -> tuple[tuple[int, int, int], str]:
    """`((base, per_gb, cap) minutes, '')` from `fc_base_min` / `fc_per_gb_min` / `fc_cap_min`.

    Absent = the defaults. Whole numbers only: base 1..120, per GB 0..60, cap 1..240 and
    cap >= base. Anything else: ALL three default, with the reason (boxd audits it at start).
    """
    dflt = (DEFAULT_FC_BASE_MIN, DEFAULT_FC_PER_GB_MIN, DEFAULT_FC_CAP_MIN)
    got = [raw.get(k, d) for k, d in zip(("fc_base_min", "fc_per_gb_min", "fc_cap_min"), dflt)]
    bounds = ((1, 120), (0, 60), (1, 240))
    for name, v, (lo, hi) in zip(("fc_base_min", "fc_per_gb_min", "fc_cap_min"), got, bounds):
        if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
            return dflt, f"{name} must be a whole number of minutes from {lo} to {hi}"
    if got[2] < got[0]:
        return dflt, "fc_cap_min must not be below fc_base_min"
    return (got[0], got[1], got[2]), ""


def parse_protected(raw: Any) -> tuple[tuple[str, ...], str]:
    """`(names, '')` for a list of `Cell_NN` names (absent = none), else `((), why)`."""
    if raw is None:
        return (), ""
    if not isinstance(raw, list):
        return (), "protected_boxes must be a list of Cell_NN names"
    for i, name in enumerate(raw):
        if not isinstance(name, str) or not sbieschema.BOX.match(name):
            return (), f"protected_boxes[{i}] is not a Cell_NN name"
    return tuple(dict.fromkeys(raw)), ""


def _size(v: Any, default: int) -> int:
    """A byte count between 1 GiB and 4 TiB, else the default."""
    ok = isinstance(v, int) and not isinstance(v, bool) and (1 << 30) <= v <= (4 << 40)
    return v if ok else default


def load_config(path: str) -> BoxdConfig:
    """Read `config.json`; a missing, unreadable or invalid file (or field) means the defaults.

    A `config.json` with no `roots` block (or no `quarantine` dir) leaves that field empty and the
    reason in the matching `_error`, so boxd says the feature is unconfigured instead of adopting a
    built-in layout. Without pinned hashes for BOTH `7z.exe` and `7z.dll`, archives are refused;
    without a `quarantine` dir nothing is listed and every install is refused. A missing or refused
    `aw` block (ActivityWatch presence heartbeats) just turns that feature OFF.
    """
    try:
        with open(path, encoding="utf-8-sig") as fh:
            raw = json.loads(fh.read(DEPS_FILE_MAX))
    except (OSError, ValueError):
        return BoxdConfig()
    if not isinstance(raw, dict):
        return BoxdConfig()
    pins = raw.get("sevenzip_sha256")
    pinned = (
        {
            k: pins[k]
            for k in PINNED_FILES
            if isinstance(pins.get(k), str) and SHA256.fullmatch(pins[k])
        }
        if isinstance(pins, dict)
        else {}
    )
    sdir = raw.get("sevenzip_dir")
    try:
        roots = sbieroots.from_mapping(raw.get("roots"))
        roots_error = ""
    except sbieroots.RootsError as exc:  # missing or refused: boxd refuses to start, and says why
        roots, roots_error = None, str(exc)
    try:
        quarantine, quarantine_error = sbieroots.check_quarantine(raw.get("quarantine")), ""
    except sbieroots.RootsError as exc:
        quarantine, quarantine_error = "", str(exc)
    gate = raw.get("input_gate", True)
    gate_error = "" if isinstance(gate, bool) else "input_gate must be true or false"
    gpu_url = raw.get("gpu_url")
    # leaving the signal out is said in the file, never the result of a forgotten key
    gpu_error = (
        ""
        if "gpu_url" in raw
        else 'config.json has no gpu_url; set it, or "" to switch the GPU check off'
    )
    netexc, netexc_error = sbienet.parse(raw.get("network_exceptions"))
    protected, protected_error = parse_protected(raw.get("protected_boxes"))
    closed, closed_error = sbienames.root_files(raw.get("closed_root_files"))
    (fc_base, fc_per_gb, fc_cap), fc_error = parse_fc(raw)
    aw, aw_error = parse_aw(raw.get("aw"))
    return BoxdConfig(
        fc_base_min=fc_base,
        fc_per_gb_min=fc_per_gb,
        fc_cap_min=fc_cap,
        fc_error=fc_error,
        protected_boxes=protected,
        protected_boxes_error=protected_error,
        closed_root_files=closed,
        closed_root_files_error=closed_error,
        stage_cap=_size(raw.get("stage_cap"), DEFAULT_STAGE_CAP),
        min_free=_size(raw.get("min_free"), DEFAULT_MIN_FREE),
        sevenzip_dir=sdir
        if isinstance(sdir, str) and 3 <= len(sdir) <= 200
        else DEFAULT_SEVENZIP_DIR,
        sevenzip_sha256=pinned,
        roots=roots,
        roots_error=roots_error,
        quarantine=quarantine,
        quarantine_error=quarantine_error,
        input_gate=gate if isinstance(gate, bool) else True,
        input_gate_error=gate_error,
        gpu_url="" if gpu_url is None else str(gpu_url),  # a bad value counts as busy, not as unset
        gpu_url_error=gpu_error,
        network_exceptions=netexc,
        network_exceptions_error=netexc_error,
        aw=aw,
        aw_error=aw_error,
    )


def _pairs(raw: Any) -> list[tuple[Any, Any]] | None:
    if isinstance(raw, dict):
        return list(raw.items())
    if isinstance(raw, list):
        return [(e.get("name"), e.get("version")) for e in raw if isinstance(e, dict)]
    return None


def read_deps(path: str) -> tuple[dict[str, str] | None, str]:
    """`({name: version}, '')` or `(None, code)`.

    `code` is `deps_missing`, `deps_unreadable` or `deps_invalid`.

    Accepts a flat object or a list of `{name, version}`. At most 64 entries; names and versions
    are printable ASCII up to 64 chars, anything else is dropped (not an error).
    """
    try:
        with open(path, encoding="utf-8-sig") as fh:
            text = fh.read(DEPS_FILE_MAX + 1)
    except FileNotFoundError:
        return None, "deps_missing"
    except (OSError, ValueError):
        return None, "deps_unreadable"
    if len(text) > DEPS_FILE_MAX:
        return None, "deps_invalid"
    try:
        pairs = _pairs(json.loads(text))
    except ValueError:
        return None, "deps_invalid"
    if pairs is None:
        return None, "deps_invalid"
    out: dict[str, str] = {}
    for name, ver in pairs:
        if (
            isinstance(name, str)
            and isinstance(ver, str)
            and PRINTABLE.fullmatch(name)
            and PRINTABLE.fullmatch(ver)
            and name not in out
        ):
            out[name] = ver
        if len(out) == DEPS_MAX:
            break
    return out, ""
