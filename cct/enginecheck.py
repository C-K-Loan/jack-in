"""`cct engines`: is each engine ready to spawn, and if not, why.

One row per engine: installed (binary found), version (`<binary> --version`, 4 s cap), a login or
key FOUND (a file or an env name, never its contents, never the network) and `why`, the reasons a
spawn would fail. A found login is not a valid one: the column says "found", not "ok".
"unknown" means cct cannot tell: it does not know that engine's login file, or only a file that
proves nothing is there.

Each probe also appends one row to `<cct_dir>/engine-probe.jsonl` (ts, engine, ms, installed, auth)
so the cost of the probe itself is a metric: `ms` is the wall time of that engine's probe.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import time
from typing import TYPE_CHECKING, Any

from . import engines, jsonio

if TYPE_CHECKING:
    from .config import Config

VERSION_TIMEOUT_S = 4.0

_KEYS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY")

# engine -> (env names, files relative to $HOME). Any one present counts as "found".
# An engine missing here reads "unknown" (cct does not know where it keeps a login).
AUTH: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "claude": (
        ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"),
        (".claude/.credentials.json",),
    ),
    "codex": (("OPENAI_API_KEY",), (".codex/auth.json",)),
    "gemini": (
        ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI"),
        (".gemini/oauth_creds.json",),
    ),
    "qwen": (("OPENAI_API_KEY", "DASHSCOPE_API_KEY"), (".qwen/oauth_creds.json",)),
    "opencode": (_KEYS, (".local/share/opencode/auth.json", ".config/opencode/opencode.json")),
    "pi": (_KEYS, (".pi/agent/auth.json", ".pi/agent/models.json")),
    "crush": (_KEYS, (".config/crush/crush.json", ".local/share/crush/crush.json")),
    "goose": (("GOOSE_PROVIDER", *_KEYS), (".config/goose/config.yaml",)),
    "aider": (_KEYS, (".aider.conf.yml",)),
    # vibe's own sources: the process env, `~/.vibe/.env`, or the OS keyring (where `vibe --setup`
    # puts an api_key; stdlib cct cannot ask the keyring). `auth_mechanism.json` is the record
    # `vibe --setup` writes and sign-out removes: its presence says the login exists.
    "vibe": (("MISTRAL_API_KEY",), (".vibe/.env", ".vibe/auth_mechanism.json")),
}

# Files that exist with or without a login: alone they read "unknown". `~/.claude.json` is claude's
# settings file, and cct's own trust step writes it.
WEAK: dict[str, tuple[str, ...]] = {"claude": (".claude.json",)}


def _auth(cfg: Config, name: str) -> tuple[str, str]:
    """(`found` | `none` | `unknown`, what was found) for one engine."""
    known = AUTH.get(name)
    if known is None:
        return "unknown", ""
    env_names, files = known
    for var in env_names:
        if cfg.env.get(var):
            return "found", f"${var}"
    for rel in files:
        if os.path.exists(os.path.join(cfg.home, rel)):
            return "found", f"~/{rel}"
    for rel in WEAK.get(name, ()):
        if os.path.exists(os.path.join(cfg.home, rel)):
            return "unknown", f"~/{rel}"
    return "none", ""


def version_line(argv0: str) -> str:
    """First line of `<binary> --version`, '' when it fails or takes over 4 s."""
    try:
        r = subprocess.run(
            [argv0, "--version"],
            capture_output=True,
            text=True,
            timeout=VERSION_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    lines = (r.stdout or r.stderr or "").strip().splitlines()
    return lines[0][:60] if r.returncode == 0 and lines else ""


def _resolve(cfg: Config, name: str) -> tuple[str, str]:
    """(first launch word, its path or '') for one engine. Looks only: nothing is started."""
    eng = engines.ENGINES[name]
    cmd = eng.override(cfg)
    try:
        words = shlex.split(cmd) if cmd else [eng.binary_default]
    except ValueError:  # an override with an unclosed quote
        words = []
    argv0 = words[0] if words else ""
    path = shutil.which(argv0) or (
        argv0 if os.path.isabs(argv0) and os.access(argv0, os.X_OK) else ""
    )
    return argv0, path


def installed(cfg: Config) -> list[tuple[str, str, str]]:
    """(name, login state, what was found) for every engine whose binary is here.

    What `cct init` and `cct doctor` use: unlike `probe` it runs no `--version` and writes nothing.
    """
    return [(n, *_auth(cfg, n)) for n in listed() if _resolve(cfg, n)[1]]


def probe(cfg: Config, name: str) -> dict[str, Any]:
    """Readiness of one engine: installed, version, auth, why, ms (this probe's wall time)."""
    t0 = time.monotonic()
    eng = engines.ENGINES[name]
    cmd = eng.override(cfg)
    argv0, path = _resolve(cfg, name)
    version = version_line(path) if path else ""
    auth, via = _auth(cfg, name)
    why: list[str] = []
    if not path:
        src = f" (CCT_ENGINE_CMD_{name.upper()} override)" if cmd else ""
        why.append(f"binary '{argv0}' not found on PATH{src}")
    elif not version:
        why.append(f"'{argv0} --version' failed or took over {VERSION_TIMEOUT_S:g} s")
    if auth == "none":
        why.append("no login or API key found: sign in once, or set a key")
    row = {
        "engine": name,
        "installed": bool(path),
        "path": path,
        "version": version,
        "auth": auth,
        "via": via,
        "ready": bool(path) and bool(version) and auth != "none",
        "why": why,
        "ms": round((time.monotonic() - t0) * 1000),
    }
    jsonio.append_jsonl(
        os.path.join(cfg.cct_dir, "engine-probe.jsonl"),
        {"ts": int(time.time()), **{k: row[k] for k in ("engine", "ms", "installed", "auth")}},
    )
    return row


def listed() -> list[str]:
    """The engines worth probing: the real ones (the test double has no binary of its own)."""
    return [n for n, e in engines.ENGINES.items() if e.binary_default]


def probe_all(cfg: Config, only: str = "") -> list[dict[str, Any]]:
    """Probe every engine (or just `only`), in registry order."""
    return [probe(cfg, n) for n in listed() if not only or n == only]


def render(rows: list[dict[str, Any]]) -> str:
    """The table `cct engines` prints."""
    out = [f"{'engine':9} {'ready':5} {'version':24} {'login':24} {'ms':>5}  why"]
    for r in rows:
        login = r["auth"] + (f" {r['via']}" if r["via"] else "")
        out.append(
            f"{r['engine']:9} {'yes' if r['ready'] else 'NO':5} "
            f"{(r['version'] or '-')[:24]:24} {login[:24]:24} {r['ms']:>5}  {'; '.join(r['why'])}"
        )
    return "\n".join(out)
