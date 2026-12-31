"""The cell tools catalog and the package-mirror presets (CELL-PROFILES design 1.3, 2.3, 2.4).

`tools=` takes NAMES only. Each name maps here to fixed apt/pip/npm package lists, so no setting
can inject a build argument: the image build line is made from this table and nothing else.
Adding a row is a reviewed code change, never a setting. Pure: no cct imports, no IO.
"""

from __future__ import annotations

import hashlib
import re
import shlex

__all__ = [
    "BROWSER",
    "BROWSER_EPOCH",
    "DESKTOP",
    "MIRRORS",
    "TOOLS",
    "build_args",
    "build_command",
    "canonical",
    "expand_allow",
    "image_key",
    "image_state",
    "stamp_epoch",
    "stamp_text",
    "tools_hash",
]

# name -> (apt, pip, npm). The base image already has git, curl, ripgrep, node/npm AND (baked into
# every cell image) python3 + pip + venv, jq, zip/unzip, file, ffmpeg, mediainfo and 7z: not here.
TOOLS: dict[str, tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = {
    "build": (("build-essential", "pkg-config"), (), ()),  # pip/npm native builds
    "sqlite": (("sqlite3",), (), ()),
    "media": (("imagemagick",), (), ()),
    # the Flipper RPC client in the cell image (etc/org-agent/cct-flipper): pyserial for the
    # CDC port, protobuf + the official flipperzero-protobuf definitions for the RPC framing
    "flipper": ((), ("pyserial", "protobuf", "flipperzero-protobuf"), ()),
}

# The hidden row behind `browser=` (cct/cellbrowser.py). It is no `tools=` name: one switch, one
# gate. Its packages are fixed in the Containerfile; the build only learns the epoch.
BROWSER = "browser"
# The day this browser recipe was last refreshed. It is part of the image key, so a bump (a reviewed
# change) is what makes every cell build a NEW Chromium instead of reusing an archive or a cached
# layer. The browser refuses to start 30 days after it.
BROWSER_EPOCH = "2026-12-26"
# The second hidden row, on top of the first: `browser=desktop` (a full Chromium on an X server).
DESKTOP = "desktop"

# `allow=@pkg-mirrors` expands to these at write time. deb.debian.org serves /debian AND
# /debian-security in the bookworm sources, so security.debian.org is NOT needed.
MIRRORS: dict[str, tuple[str, ...]] = {
    "@pkg-mirrors": (
        "deb.debian.org:443",
        "pypi.org:443",
        "files.pythonhosted.org:443",
        "registry.npmjs.org:443",
    ),
    "@git-mirrors": (
        "github.com:443",
        "codeload.github.com:443",
        "objects.githubusercontent.com:443",
        "release-assets.githubusercontent.com:443",
    ),
}

_SAFE = re.compile(r"[a-z0-9][a-z0-9+._-]*")


def canonical(tools: list[str]) -> list[str]:
    """Catalog names in catalog order, once each; an unknown name is a ValueError."""
    rows = (*TOOLS, BROWSER, DESKTOP)
    bad = [t for t in tools if t not in rows]
    if bad:
        raise ValueError(f"not in the tools catalog: {', '.join(bad)}")
    return [t for t in rows if t in tools]


def build_args(tools: list[str]) -> dict[str, str]:
    """`{CCT_APT, CCT_PIP, CCT_NPM}` for the image build: space-joined, deduplicated, fixed.

    Plus `CCT_BROWSER=<epoch>` and `CCT_DESKTOP=on`, each for its hidden row only.
    """
    out: dict[str, str] = {}
    for i, var in enumerate(("CCT_APT", "CCT_PIP", "CCT_NPM")):
        pkgs = list(dict.fromkeys(p for t in canonical(tools) if t in TOOLS for p in TOOLS[t][i]))
        assert all(_SAFE.fullmatch(p) for p in pkgs)  # noqa: S101 -- guards a catalog edit
        out[var] = " ".join(pkgs)
    if BROWSER in tools:
        out["CCT_BROWSER"] = BROWSER_EPOCH
    if DESKTOP in tools:
        out["CCT_DESKTOP"] = "on"
    return out


def tools_hash(tools: list[str]) -> str:
    """The `cct.tools` label: 12 hex of the canonical names (`none` for no tools)."""
    names = canonical(tools)
    return hashlib.sha256(",".join(names).encode()).hexdigest()[:12] if names else "none"


def image_key(tools: list[str], files: dict[str, bytes]) -> str:
    """The content key of the org-agent image: 16 hex over `files` + the tools row.

    `files` is `etc/org-agent/*` as `{name: bytes}` — every input the build reads. The key
    names the published image archive (provisioning saves/loads by it), so two cells with
    the same key run byte-identical images and a new cell reuses one build instead of
    running its own. Order-free in both arguments; pure.
    """
    h = hashlib.sha256()
    for name in sorted(files):
        h.update(name.encode())
        h.update(b"\0")
        h.update(files[name])
        h.update(b"\0")
    for var, val in build_args(tools).items():
        h.update(f"{var}={val}\0".encode())
    return h.hexdigest()[:16]


def build_command(user: str, tools: list[str]) -> str:
    """The `podman build` line of the provisioning script, as the cell `user`."""
    args = "".join(f"--build-arg {k}={shlex.quote(v)} " for k, v in build_args(tools).items() if v)
    return (
        f"sudo -u {user} env XDG_RUNTIME_DIR=/run/user/$(id -u {user}) podman build "
        f"{args}--label cct.tools={tools_hash(tools)} -t cct-org-agent -f $d/Containerfile $d"
    )


def expand_allow(items: list[str]) -> list[str]:
    """Expand `@preset` words into their hosts (once each, order kept); others pass through.

    Raises ValueError for an unknown `@name`.
    """
    out: list[str] = []
    for it in items:
        hosts = MIRRORS.get(it.strip().lower()) if it.strip().startswith("@") else (it,)
        if hosts is None:
            raise ValueError(f"unknown preset {it.strip()!r} (known: {', '.join(MIRRORS)})")
        out += [h for h in hosts if h not in out]
    return out


def stamp_text(tools: list[str]) -> str:
    """What provisioning records after a build: the names, the browser's with its epoch."""
    return ",".join(f"{t}:{BROWSER_EPOCH}" if t == BROWSER else t for t in canonical(tools))


def stamp_epoch(stamp: str | None) -> str | None:
    """The browser epoch in a build stamp; None when that build has no browser."""
    for word in (stamp or "").strip().split(","):
        name, _, epoch = word.partition(":")
        if name == BROWSER:
            return epoch
    return None


def image_state(tools: list[str], stamp: str | None) -> str:
    """`''` (no tools, none built), `ok` or `stale`: the setting vs what provisioning last built.

    `stamp` is the `stamp_text` written after a successful build (None: never built).
    """
    want = stamp_text(tools)
    have = (stamp or "").strip()
    if have == want == "":
        return ""
    return "ok" if have == want else "stale"
