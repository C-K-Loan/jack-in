"""cct handoff — a clean drop box for files the human should review (HOF).

The defect this closes: an agent that wanted a human to look at a report dropped it in
``~/Downloads`` (or pasted it into a pane), where it sits unattributed among everything else.
``cct handoff <file|dir>`` instead copies it, over cct's own ssh settings (never a remote cct
command), into the human's handoff tree on the target host:

    <CCT_HANDOFF_ROOT>/<org>/<fleet-or-project>/<YYYY-MM-DD>-<name>      (default root:
    ``~/Agent-human-handoff``; org/fleet come from the CALLER's own mapping, ``--to`` overrides)

Gates, each a refusal rather than a guess:
  * SECRETS never leave the host. A secret-looking FILENAME (``.env*``, ``id_*``, key/token/
    credential shapes, ``*.pem``-like key files) or file CONTENT (the payload gate's token
    shapes, plus every value of the secret store when ``CCT_PAYLOAD_REAL_SECRETS=1`` — the same
    opt-in as the sandbox payload gate, because building the set reads every stored secret) is
    refused, at call time AND again at delivery time. A store that cannot be read whole refuses
    too: at call time for good, at delivery the row waits for the next try.
  * The path must be inside the caller's own cwd/project (``--force-path`` overrides);
    ``--to`` only picks the destination, it never widens this gate to another org's project.
    A human at a terminal has no mapping and no restriction.
  * SIZE is capped (200 MB default; ``--max-mb`` raises it).
  * A SANDBOX CELL cannot hand anything off yet (``cct org cell-report`` is its one channel).
  * A top-level SYMLINK source is refused (the copy would ship the link, not the content);
    links inside a handed-off tree ride as links.
  * NEVER OVERWRITE: the claim CREATES the leaf atomically, and the claim MATCHES the
    payload — a single FILE is claimed as a file (``O_EXCL``, so the reported path IS the
    delivered file), a tree as the directory it fills (``mkdir``; ``EEXIST`` walks the
    ``-2``, ``-3``... suffixes either way) — two handoffs racing for the same name can never
    both take it, and rsync can never write over a delivered one.

The handoff ROOT is r-x like ``~/Agent``: it is created (and chmod-ed) by the copy, and once it
is locked a NEW org folder under it cannot be made by an agent — ask the human, exactly as a new org
under ``~/Agent`` needs the human. The tree layout mirrors ``~/Agent``: org / fleet / leaf.

A host that is ASLEEP does not fail the handoff: the copy is queued in the cross-host outbox
(the same journal, retrier and ``cct outbox`` view as queued sends) and delivered, with the
notice, when the host answers. rc 9 (``EXIT_QUEUED``) is the caller's verdict meanwhile. At
delivery EVERY source gate re-runs (existence, regular files only, the caller's size cap,
the secret scan, the root containment) and a source that now fails one is dropped with a
PERMANENT refusal, never retried forever: a file swapped for a fifo since queueing must not
hang the retrier.

After a successful copy an fyi INBOX ITEM tells the human who handed what, where, and the note (a
one-line file preview unless the caller's fleet is private, in which case no preview is shown).
A local JSONL log under ``<CCT_DIR>/handoff/`` is what ``cct handoff ls`` lists.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any

from . import isolation, mapping, names, orgs, payloadgate, privacy, privdirs, remote, secretprov
from .errors import (
    EXIT_BLOCKED,
    EXIT_FAILED,
    EXIT_OK,
    EXIT_QUEUED,
    EXIT_USAGE,
    CctError,
    failed,
    usage,
)

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

__all__ = ["KIND", "hop", "ls", "root", "rows", "run", "scan_secrets", "target_host"]

_NO_STORE = "the check against the stored secrets cannot be done"
KIND = "handoff"  # the queue-row kind, and the outbox's one-word target for a handoff row
DEFAULT_ROOT = "~/Agent-human-handoff"
DEFAULT_MAX_MB = 200
MB = 1024 * 1024
NAME_MAX = 100  # the basename inside <date>-<name>; the date and dash ride on top
LS_ROWS = 20  # what `cct handoff ls` shows
PREVIEW_BYTES = 4096
PREVIEW_CHARS = 120
SCAN_CHUNK = 1 << 20  # content is scanned a megabyte at a time...
SCAN_OVERLAP = 256  # ...with this much carried over, so no token shape straddles a boundary
# (more when a stored value is longer: _scan_kinds)
ROOT_MODE = "555"  # the handoff root is r-x, like ~/Agent (org/fleet/leaf stay 755)
CTRL = re.compile(r"[\x00-\x1f\x7f]")  # a control char in a name breaks the claim protocol
# rsync/ssh noise that means "the link is down", not "the copy failed": the row stays queued.
_LINK_ERR = re.compile(
    r"(?i)connection (refused|reset|closed|timed out|aborted)|no route to host"
    r"|could not resolve hostname|timed out|host key verification failed"
)
# A filename that looks like a credential: .env files, ssh identities, key-store/key files.
_SECRET_SUFFIX = re.compile(
    r"(?i)\.env$|^\.env($|\.)|^id_[a-z0-9._-]+$|\.(pem|key|p12|pfx|kdbx|keystore)$"
)
# A "secret"/"token"/"credential"/"password"/"api key" word, delimited so `keynotes.md` is fine.
_SECRET_WORD = re.compile(
    r"(?i)(^|[.\-_ ])(api[_\-]?key|secrets?|tokens?|credentials?|passwords?|passwd)([.\-_ ]|$)"
)


class _OfflineError(Exception):
    """The target host did not answer: the handoff belongs in the queue, not in an error."""


def target_host(cfg: Config) -> str:
    """`CCT_HANDOFF_HOST`, the alias of the human's main host. Unset is a usage refusal.

    No default: nothing else in a profile names "the human's main host", so an unset key must
    say so rather than guess a machine (CCT_SPAWN_HOST names where agents spawn, which is a
    different question — on a satellite host that is itself).
    """
    host = (cfg.env.get("CCT_HANDOFF_HOST") or "").strip()
    if not host:
        raise usage(
            "cct handoff: no handoff host — set CCT_HANDOFF_HOST (env or ~/.cct/config) to the "
            "ssh alias of the human's main host, the tree CCT_HANDOFF_ROOT lives on"
        )
    if host.startswith("-") or any(c.isspace() for c in host):
        raise usage(f"cct handoff: bad handoff host {host!r}")
    return host


def root(cfg: Config) -> str:
    """`CCT_HANDOFF_ROOT` on the TARGET host (default `~/Agent-human-handoff`)."""
    return os.path.expanduser(cfg.env.get("CCT_HANDOFF_ROOT") or DEFAULT_ROOT)


def _human(n: int) -> str:
    """Bytes the way an operator reads them."""
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


_COMPONENT = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


def _component(value: str) -> str:
    """A safe single path component: plain slug, no traversal ('' when it is not one).

    `names.slug` only lowercases and swaps spaces, so `..`, dots and slashes survive it —
    exactly the shapes that would walk the claim out of the handoff root. One component:
    starts with a letter/digit, then letters, digits, dots, underscores or hyphens, and it
    is neither `.` nor `..`.
    """
    value = names.slug(value)
    return value if _COMPONENT.fullmatch(value) and value not in (".", "..") else ""


def _org_fleet(cfg: Config, m: dict[str, Any], to: str) -> tuple[str, str]:
    """The (org, fleet) path components for this caller, or a usage refusal for a bad `--to`.

    Both come from the caller's own mapping: the org is the first component of the session's
    cwd under the agent root (a KNOWN org folder, else `misc`), the fleet is the mapping's
    fleet (else `misc`). `--to org/fleet` overrides both for a cross-fleet handoff, with
    each component validated as a plain name — never a path.
    """
    if to:
        org, sep, fleet = to.partition("/")
        org, fleet = _component(org), _component(fleet)
        if not (org and fleet and sep):
            raise usage(
                "cct handoff: --to is <org>/<fleet> — two plain names (letters, digits,"
                " . _ -), not a path"
            )
        return org, fleet
    cwd = str(m.get("cwd") or "")
    first = ""
    if cwd:
        rel = os.path.relpath(os.path.realpath(cwd), os.path.realpath(cfg.agent_root))
        first = rel.split(os.sep)[0] if not rel.startswith("..") else ""
    org = _component(first) if first in orgs.folders(cfg) else ""
    fleet = _component(str(m.get("fleet") or ""))
    return (org or "misc", fleet or "misc")


def _refuse_cell(cfg: Config, org: str, fleet: str, who: str = "") -> None:
    """A contained (sandbox-cell) agent may not hand files off yet: one clear refusal."""
    if isolation.enabled(cfg, org, fleet, agent=who):
        raise CctError(
            f"cct handoff: refused: {org}/{fleet} runs in a sandbox cell, and a contained agent "
            f"cannot hand files off yet — use the cell report relay (cct org cell-report) or "
            f"ask the cell's owner on the host",
            EXIT_BLOCKED,
        )


def _leaf_name(src: str) -> str:
    """`<YYYY-MM-DD>-<basename>`: the destination leaf, or a usage refusal for an unusable name."""
    base = os.path.basename(os.path.abspath(src).rstrip("/"))
    if not base or len(base) > NAME_MAX or CTRL.search(base):
        raise usage(
            f"cct handoff: cannot use {base!r} as a handoff name"
            f" (empty, over {NAME_MAX} chars, or control characters)"
        )
    return f"{time.strftime('%Y-%m-%d')}-{base}"


def tree_bytes(path: str) -> int:
    """On-disk size of a file or a whole tree (unreadable entries count as 0, never fail)."""
    if os.path.isfile(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return 0
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(dirpath, f))
            except OSError:  # noqa: PERF203 - one stat per file, never a crash: an unreadable
                continue  # entry counts as 0 (rsync would fail on it anyway)
    return total


def _known_secrets(cfg: Config, *, asked: bool = False) -> payloadgate.SecretSet:
    """Every stored secret VALUE — only under the payload gate's opt-in, never by default.

    Building the set runs the secret command for every stored secret, so it rides the same
    `CCT_PAYLOAD_REAL_SECRETS=1` opt-in the sandbox payload gate uses rather than costing every
    handoff a sweep of the whole store. `asked`: a queued row says its caller opted in; it can only
    switch the check on. Raises `SecretError` when the store cannot be read whole.
    """
    if not (asked or payloadgate.real_secrets_wanted(cfg.env)):
        return payloadgate.SecretSet()
    return payloadgate.real_secrets()


def _looks_secret(base: str) -> bool:
    """True when the FILENAME alone says this is a credential, not a report."""
    return bool(_SECRET_SUFFIX.search(base) or _SECRET_WORD.search(base))


def _scan_kinds(path: str, secrets: payloadgate.SecretSet) -> list[str]:
    """The token kinds whose shape appears in `path`'s content ([] when it cannot be read)."""
    kinds: list[str] = []
    try:
        with open(path, "rb") as fh:
            # bytes are carried over, not text: a character split by the chunk edge stays whole
            prev, overlap = b"", max(SCAN_OVERLAP, secrets.longest)
            while True:
                data = fh.read(SCAN_CHUNK)
                if not data:
                    break
                data = prev + data
                text = data.decode("utf-8", "surrogateescape")
                for kind, rx in payloadgate.TOKEN_SHAPES.items():
                    if kind not in kinds and rx.search(text):
                        kinds.append(kind)
                if (
                    len(secrets)
                    and "known stored secret value" not in kinds
                    and secrets.holds(text)
                ):
                    kinds.append("known stored secret value")
                prev = data[-overlap:]
    except OSError:
        pass  # unreadable now: the copy would fail on it anyway, and a scan must never crash
    return kinds


def scan_secrets(path: str, secrets: payloadgate.SecretSet | None = None) -> list[str]:
    """Every reason `path` may not be handed off ([] = clean). Never names a found value.

    A secret-looking FILENAME is refused without reading a byte; content is scanned for the
    payload gate's token shapes and (opt-in) known stored secret values. Findings name the file
    and the KIND, never the value.
    """
    secrets = secrets if secrets is not None else payloadgate.SecretSet()
    out: list[str] = []
    if os.path.isfile(path):
        entries = [(path, True)]
    else:
        # every FILE and every subdirectory name in the tree (a secret-named dir with nothing
        # in it is still a secret sitting in the review tree)
        entries = [
            (os.path.join(dirpath, f), True)
            for dirpath, _dirs, files in os.walk(path)
            for f in files
        ] + [
            (os.path.join(dirpath, d), False)
            for dirpath, dirs_, _files in os.walk(path)
            for d in dirs_
        ]  # fmt: skip
    for f, is_file in entries:
        base = os.path.basename(f)
        linked = os.path.basename(os.readlink(f)) if os.path.islink(f) else ""
        if _looks_secret(base):
            out.append(f"{base}: the name looks like a key/token/.env/id_* file")
            continue
        if linked and _looks_secret(linked):
            out.append(f"{base}: it links to {linked}, which looks like a key/token file")
            continue
        if not is_file:
            continue
        if not os.path.isfile(f):
            # a FIFO/socket/device: opening one BLOCKS (a fifo with no writer hangs the scan
            # forever), and rsync would only recreate it as a useless special file anyway
            out.append(f"{base}: a special file (fifo/socket/device) — hand off a plain tree")
            continue
        out.extend(
            f"{base}: the content holds a {kind}-shaped value" for kind in _scan_kinds(f, secrets)
        )
    return out


def _preview(src: str) -> str:
    """One line of a text file, for the inbox notice ('' for a dir or a binary file)."""
    if not os.path.isfile(src):
        # a dir is no preview, and a fifo/socket/device would BLOCK on open — the notice
        # never opens anything but a regular file (r2: the queue path must not hang)
        return ""
    try:
        with open(src, "rb") as fh:
            head = fh.read(PREVIEW_BYTES)
    except OSError:
        return ""
    if b"\x00" in head:
        return ""
    text = head.decode("utf-8", "replace")
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    return line[:PREVIEW_CHARS]


def _sh(
    cfg: Config, host: str, script: str, *, timeout: float = 120
) -> subprocess.CompletedProcess[str]:
    """Run a shell script on `host` over cct's own ssh settings (BatchMode, timeouts)."""
    argv = [*remote.ssh_prefix(cfg, host), host, script]
    try:
        return subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, env=cfg.child_env(), check=False
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        raise failed(f"cct handoff: a shell command on '{host}' failed: {e}") from None


def _claim_remote(
    cfg: Config, host: str, root_: str, org: str, fleet: str, base: str, *, is_dir: bool
) -> str:
    """Create the org/fleet dirs on the host and ATOMICALLY claim the leaf; its path.

    One ssh round trip: `mkdir -p` (on demand), lock the root to r-x like ~/Agent, then
    CREATE the leaf — atomically, so two handoffs racing for the same name can never both
    take it (EEXIST walks the `-2`, `-3`... suffixes; any OTHER create failure exits and
    the copy refuses). The claim MATCHES the payload (vibe-bug): a single FILE is claimed
    as a FILE (`set -o noclobber; : >` is O_EXCL — the reported path IS the delivered
    file), a tree as the DIRECTORY it fills, so rsync can never write over a delivered
    handoff either way. ssh rc 255 = the host being ASLEEP.
    """
    d = f"{root_}/{org}/{fleet}"
    q = shlex.quote
    # a dir claims with mkdir; a file with a noclobber create (O_EXCL: fails on ANY
    # existing name — a file, a dir, or a DANGLING symlink, which is why the walk tests
    # -L too, not just -e)
    take = 'mkdir "$d/$n"' if is_dir else '(set -o noclobber; : > "$d/$n")'
    script = (
        f"mkdir -p {q(d)} || exit 1\n"
        f"chmod {ROOT_MODE} {q(root_)}\n"
        f"d={q(d)} b={q(base)} i=1 n=$b\n"
        f"while :; do\n"
        f"  if {take} 2>/dev/null; then break; fi\n"
        f'  if [ -e "$d/$n" ] || [ -L "$d/$n" ]; then i=$((i+1)); n="$b-$i"; continue; fi\n'
        f"  exit 1\n"
        f"done\n"
        f"printf '%s\\n' \"$d/$n\"\n"
    )
    r = _sh(cfg, host, script)
    if r.returncode == 255:
        raise _OfflineError(f"'{host}' is unreachable")
    got = (r.stdout or "").strip().splitlines()
    if r.returncode != 0 or not got:
        # EXIT_USAGE, not FAILED: in the outbox this counts as a PERMANENT refusal
        # (netoutbox.is_permanent), so a queued handoff whose org folder nobody has made
        # fails at once instead of re-attempting the same doomed claim for 24 h
        raise CctError(
            f"cct handoff: could not create '{host}:{d}'"
            f" ({(r.stderr or 'no answer').strip()[:200]}). The handoff root is r-x like"
            f" ~/Agent: a NEW org folder under it is created by the human, not by an agent",
            EXIT_USAGE,
        )
    return got[-1]


def _claim_local(root_: str, org: str, fleet: str, base: str, *, is_dir: bool) -> str:
    """`_claim_remote` for a target that IS this host: no ssh, the same rules."""
    d = os.path.join(root_, org, fleet)
    try:
        privdirs.makedirs(d)
    except OSError as e:
        raise CctError(
            f"cct handoff: could not create '{d}' ({e}). The handoff root is r-x like ~/Agent:"
            f" a NEW org folder under it is created by the human, not by an agent",
            EXIT_USAGE,
        ) from None
    with contextlib.suppress(OSError):
        os.chmod(root_, 0o555)  # noqa: S103 - deliberate: the root is r-x, like ~/Agent
    leaf, i = base, 1
    while True:
        path = os.path.join(d, leaf)
        try:
            if is_dir:
                os.mkdir(path, 0o700)  # the atomic claim: EEXIST walks the suffixes
            else:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
                os.close(fd)
        except FileExistsError:  # the retry IS the suffix walk
            i += 1
            leaf = f"{base}-{i}"
        except OSError as e:  # a real failure (permissions): permanent, like the remote arm
            raise CctError(f"cct handoff: could not create '{path}' ({e})", EXIT_USAGE) from None
        else:
            return path


def _rsync(
    cfg: Config, host: str, src: str, dst: str, *, is_dir: bool
) -> subprocess.CompletedProcess[str]:
    """Rsync `src` to its claimed leaf `host:dst` over cct's own ssh settings.

    NO --delete, ever. The destination is always the freshly CLAIMED (empty) leaf, so
    rsync can never write over a delivered handoff: a FILE is copied ONTO its exact
    claimed path (the reported path IS the file — vibe-bug), a tree's contents fill its
    claimed directory. `-s` (--protect-args) keeps the path out of the remote shell's
    parser; the ssh command is the same `remote.ssh_prefix` every other cross-host copy
    in cct uses.
    """
    ssh = " ".join(shlex.quote(a) for a in remote.ssh_prefix(cfg, host))
    s = src.rstrip("/") + "/" if is_dir else src
    # a file: dst EXACT (the claimed file, no trailing slash); a dir: into dst/
    d = f"{host}:{dst.rstrip('/')}/" if is_dir else f"{host}:{dst}"
    return subprocess.run(
        ["rsync", "-a", "-s", "-e", ssh, s, d],
        capture_output=True,
        text=True,
        env=cfg.child_env(),
        check=False,
    )


def _drop_local_claim(dest: str, *, is_dir: bool) -> None:
    """Best-effort removal of OUR OWN just-claimed leaf on THIS host, after a failed copy.

    A failed copy must not leave a zero-byte stub at the exact path the command reported
    (it would read as "an agent handed off an empty report", and transient retries would
    stack one stub per attempt). Only the claim we just made: a still-empty REGULAR file
    (not a symlink, size 0) unlinks, a still-empty dir rmdirs — anything else (a name
    someone else took, a file that somehow has bytes) stays. Failures are swallowed: the
    cleanup is cosmetic, the copy failure is the real verdict.
    """
    try:
        if is_dir:
            os.rmdir(dest)  # only an EMPTY dir can go — a filled one is not ours to drop
        elif not os.path.islink(dest) and os.path.isfile(dest) and os.path.getsize(dest) == 0:
            os.unlink(dest)
    except OSError:
        pass


def _drop_remote_claim(cfg: Config, host: str, dest: str, *, is_dir: bool) -> None:
    """`_drop_local_claim` for a remote target: one ssh round trip, the same guards.

    NOT called on the offline leg (rsync 255 / a dead link): that ssh may be half-open,
    and a queued retry claims a fresh leaf anyway.
    """
    q = shlex.quote
    if is_dir:
        script = f"rmdir {q(dest)} 2>/dev/null\n"
    else:
        script = (
            f"p={q(dest)}\n"
            # only a still-empty REGULAR file of ours: no symlink (-L), a file (-f),
            # zero bytes (! -s) — anything else at the name stays untouched
            f'if [ ! -L "$p" ] && [ -f "$p" ] && [ ! -s "$p" ]; then rm -f "$p"; fi\n'
        )
    # best-effort: a doomed cleanup must never mask the copy failure it follows
    with contextlib.suppress(CctError, _OfflineError):
        _sh(cfg, host, script)


def _deliver(cfg: Config, target: str, p: dict[str, Any]) -> str:
    """Copy `p['src']` into its claimed leaf on `target`; the destination path.

    Raises `_OfflineError` when the host is asleep (the caller queues), `CctError` for every
    refusal or copy failure. A target that IS this host copies locally, no ssh. The claim
    MATCHES the payload (vibe-bug): a single FILE is claimed as a file and the copy lands
    ON it — the reported path IS the delivered file — while a tree claims its directory
    and fills it. A FAILED copy drops the claim it just made (best-effort, still-empty
    only), so no zero-byte stub sits at the reported path and a retry lands at the base.
    """
    is_dir = os.path.isdir(p["src"])
    if target in remote.self_labels(cfg):
        dest = _claim_local(p["root"], p["org"], p["fleet"], p["base"], is_dir=is_dir)
        try:
            if is_dir:
                shutil.copytree(p["src"], dest, symlinks=True, dirs_exist_ok=True)
            else:
                shutil.copy2(p["src"], dest)
        except (OSError, shutil.Error) as e:
            _drop_local_claim(dest, is_dir=is_dir)
            raise failed(f"cct handoff: copying to {dest} failed: {e}") from None
        return dest
    dest = _claim_remote(cfg, target, p["root"], p["org"], p["fleet"], p["base"], is_dir=is_dir)
    r = _rsync(cfg, target, p["src"], dest, is_dir=is_dir)
    if r.returncode == 255 or _LINK_ERR.search(r.stderr or ""):
        raise _OfflineError(f"'{target}' went unreachable mid-copy")  # no cleanup: see above
    if r.returncode != 0:
        _drop_remote_claim(cfg, target, dest, is_dir=is_dir)
        raise failed(
            f"cct handoff: copy to {target}:{dest} failed (rsync rc {r.returncode}):"
            f" {r.stderr.strip()[:200]}"
        )
    return dest


def _log_path(cfg: Config) -> str:
    """The local handoff log, `<CCT_DIR>/handoff/log.jsonl`."""
    return os.path.join(cfg.cct_dir, "handoff", "log.jsonl")


def _log(cfg: Config, row: dict[str, Any]) -> None:
    """Append one delivered-handoff row (best effort: the copy, not the log, is the deliverable)."""
    with contextlib.suppress(OSError):
        privdirs.makedirs(os.path.dirname(_log_path(cfg)))
        with open(_log_path(cfg), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")


def rows(cfg: Config) -> list[dict[str, Any]]:
    """The delivered handoffs in file order (a torn line is skipped, never fatal)."""
    out: list[dict[str, Any]] = []
    try:
        with open(_log_path(cfg), encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
    except OSError:
        return []
    return out


def _notice(cfg: Config, target: str, p: dict[str, Any], dest: str) -> None:
    """Post the fyi inbox item the human reads on the dash: who, what, where, note.

    The preview line is the one thing a PRIVATE fleet does not get: the notice still names
    who/what/where, but no content of a private fleet's file is shown (cct/privacy.py).
    """
    from . import items
    from .resolve import World

    text = f"handoff: {p['base']} -> {target}:{dest} ({_human(p['size'])})"
    if p["note"]:
        text += f" — {p['note']}"
    if not p["private"]:
        head = _preview(p["src"])
        if head:
            text += f" | preview: {head}"
    items.post(cfg, World(cfg), "fyi", text, sender=p["who"])


def _record(cfg: Config, target: str, p: dict[str, Any], dest: str) -> None:
    """After a successful copy: the local log row, then the inbox notice."""
    _log(
        cfg,
        {
            "v": 1,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "from": p["who"],
            "host": target,
            "org": p["org"],
            "fleet": p["fleet"],
            "src": p["src"],
            "dest": dest,
            "note": p["note"],
            "size": p["size"],
        },
    )
    _notice(cfg, target, p, dest)


def _queue(cfg: Config, target: str, p: dict[str, Any], out: Any) -> int:
    """The host is asleep: park the handoff in the cross-host outbox and hand the caller rc 9.

    The row is delivered by the SAME per-host retrier, backoff and `cct outbox` view as a
    queued send (cct/netoutbox.py); the retrier's hop runs the copy and posts the notice.
    """
    from . import netoutbox

    msg_id = netoutbox.queue(
        cfg,
        target,
        {
            "kind": KIND,
            "name": KIND,
            "msg": f"handoff: {p['base']} ({_human(p['size'])})",
            "origin": f"{p['who']}@{cfg.host_label}",
            "high": False,
            "fast": False,
            "src": p["src"],
            "org": p["org"],
            "fleet": p["fleet"],
            "note": p["note"],
            "who": p["who"],
            "private": p["private"],
            "size": p["size"],
            "max_mb": p["max_mb"],
            "real_secrets": payloadgate.real_secrets_wanted(cfg.env),  # the retrier has its own env
        },
    )
    remote.spawn_retrier(cfg, target)
    print(
        f"cct handoff: the handoff of {p['base']} is QUEUED locally (id {msg_id[:8]}) — it is"
        f" copied, and the human notified, as soon as '{target}' answers (automatic retry, the next"
        f" cct call, or `cct outbox --flush`). Do NOT re-run: that queues a second copy."
        f" rc {EXIT_QUEUED}",
        file=out,
    )
    return EXIT_QUEUED


def _outside(cfg: Config, m: dict[str, Any], org: str, src: str) -> str:
    """'' when `src` may be handed off, else why not: the caller's own cwd/project rule.

    A caller with no mapping (the human at a terminal) is restricted by nothing: the rule
    exists so one AGENT cannot hand another agent's (or the host's) files off, not to check
    the human's own work.
    """
    cwd = str(m.get("cwd") or "")
    if not cwd:
        return ""
    roots = [cwd] + ([] if org == "misc" else [os.path.join(cfg.agent_root, org)])
    real = os.path.realpath(src)
    for root in roots:
        want = os.path.realpath(root)
        if real == want or real.startswith(want + os.sep):
            return ""
    return (
        f"cct handoff: {src} is outside your session's cwd/project ({cwd}) — pass --force-path"
        f" to hand it off anyway"
    )


def _check_inside(root_: str, org: str, fleet: str, base: str) -> None:
    """The composed destination must sit strictly INSIDE the handoff root.

    The components are already validated (`_component`, `_leaf_name`), so this never fires
    on a well-formed call — it is the belt-and-braces check that a future component bug
    cannot walk a copy out of the curated tree.
    """
    want = os.path.normpath(os.path.join(root_, org, fleet, base))
    root_n = os.path.normpath(root_)
    if want != root_n and not want.startswith(root_n + os.sep):
        raise usage(f"cct handoff: the destination escapes the handoff root ({want})")


def _check_source(path: str, max_mb: str) -> tuple[str, int]:
    """(realpath, size) of a hand-offable file or dir, or a refusal (missing / over the cap)."""
    src = os.path.abspath(path)
    if not os.path.exists(src):
        raise usage(f"cct handoff: no such file or directory: {path}")
    if os.path.islink(src):
        # rsync -a ships a top-level LINK as a link (dangling on the target), while the
        # local copy follows it — two shapes for one command. A link is almost never what
        # the caller means: hand off the file it points at (1344-r1 nit).
        raise usage(
            f"cct handoff: {path} is a symbolic link — hand off the file it points at"
            f" (the copy would ship the LINK, not the content)"
        )
    if not (os.path.isfile(src) or os.path.isdir(src)):
        raise usage(
            f"cct handoff: {path} is not a regular file or directory (a special file"
            f" would hang the copy)"
        )
    try:
        mb = int(max_mb) if max_mb else DEFAULT_MAX_MB
    except ValueError:
        raise usage("cct handoff: --max-mb is a number of megabytes") from None
    if mb <= 0:
        raise usage("cct handoff: --max-mb is a number of megabytes (greater than 0)")
    size = tree_bytes(src)
    if size > mb * MB:
        raise CctError(
            f"cct handoff: {os.path.basename(src.rstrip('/'))} is {_human(size)}, over the"
            f" {_human(mb * MB)} cap — pass --max-mb <n> to raise it",
            EXIT_BLOCKED,
        )
    return src, size


def run(
    cfg: Config,
    world: World,
    path: str,
    *,
    note: str = "",
    to: str = "",
    force_path: bool = False,
    max_mb: str = "",
    out: Any = None,
) -> int:
    """`cct handoff <file|dir>`: gates, copy, notice. rc 0 delivered, 9 queued (host asleep).

    There is no `--name`: every gate (the sandbox cell, the cwd/project rule) is keyed to the
    CALLER's own identity, and a caller-named identity would be exactly the bypass.
    """
    from . import status

    out = sys.stdout if out is None else out
    who, _ident = status.identity(cfg, world, None, "handoff")
    m = mapping.load_listing(cfg, who) or {}
    own_org, own_fleet = _org_fleet(cfg, m, "")  # the CALLER's own cell, before any --to
    _refuse_cell(cfg, own_org, own_fleet, who)
    org, fleet = _org_fleet(cfg, m, to)
    if (org, fleet) != (own_org, own_fleet):
        _refuse_cell(cfg, org, fleet, who)  # a --to pair that is itself a cell is refused too
    src, size = _check_source(path, max_mb)
    # the caller's OWN org, never the --to one: --to picks a DESTINATION, it must not
    # silently widen the path gate to another org's project (r2)
    why = _outside(cfg, m, own_org, src)
    if why and not force_path:
        raise CctError(why, EXIT_BLOCKED)
    try:
        secrets = _known_secrets(cfg)
    except secretprov.SecretError as e:
        raise CctError(f"cct handoff: refused, {_NO_STORE}: {e}", EXIT_BLOCKED) from None
    bad = scan_secrets(src, secrets)
    if bad:
        more = f" (+{len(bad) - 3} more)" if len(bad) > 3 else ""
        raise CctError(
            f"cct handoff: refusing to hand off secret-looking files: {'; '.join(bad[:3])}{more}"
            f" (a key, a token or a stored secret value never leaves the host)",
            EXIT_BLOCKED,
        )
    target = target_host(cfg)
    base = _leaf_name(src)
    _check_inside(root(cfg), org, fleet, base)
    p: dict[str, Any] = {
        "src": src,
        "base": base,
        "org": org,
        "fleet": fleet,
        "note": note,
        "who": who,
        "private": privacy.is_private(cfg, who),
        "size": size,
        "max_mb": max_mb,
        "root": root(cfg),
    }
    try:
        dest = _deliver(cfg, target, p)
    except _OfflineError:
        return _queue(cfg, target, p, out)
    _record(cfg, target, p, dest)
    print(f"cct handoff: {p['base']} -> {target}:{dest} (the human is notified)", file=out)
    return EXIT_OK


def ls(cfg: Config, *, json_out: bool = False, out: Any = None) -> int:
    """`cct handoff ls`: this host's recent handoffs, newest first."""
    out = sys.stdout if out is None else out
    recent = rows(cfg)[-LS_ROWS:]
    if json_out:
        print(json.dumps({"rows": list(reversed(recent))}, indent=2), file=out)
        return EXIT_OK
    if not recent:
        print("cct handoff: none yet", file=out)
        return EXIT_OK
    for r in reversed(recent):
        note = f"  — {r['note']}" if r.get("note") else ""
        print(
            f"{r.get('ts')}  {r.get('from')}  {r.get('host')}:{r.get('dest')}"
            f"  {_human(int(r.get('size') or 0))}{note}",
            file=out,
        )
    return EXIT_OK


def _delivery_refusal(cfg: Config, row: dict[str, Any], p: dict[str, Any]) -> str:
    """'' when the queued row may be delivered now, else the PERMANENT-refusal detail.

    EVERY source gate re-runs at DELIVERY time, on the cap the caller asked for at queue
    time: a source swapped for a fifo since queueing would hang the retrier's whole drain
    in _preview, and one that grew past the cap would deliver uncapped — a retry cannot
    un-swap or shrink a file, so both are permanent. A poisoned row (slashes or dots in
    org/fleet, a destination that escapes the root) is permanent too: raising at the hop
    would count as a TRANSIENT refusal and retry the same doomed row until MAX_AGE (r2).
    A secret store that cannot be read is no fault of the file: `SecretError` goes to the hop.
    """
    if not os.path.exists(p["src"]):
        return f"handoff source no longer exists: {p['src']}"
    try:
        p["src"], p["size"] = _check_source(p["src"], str(row.get("max_mb") or ""))
    except CctError as e:
        return str(e).splitlines()[0][:200]
    bad = scan_secrets(p["src"], _known_secrets(cfg, asked=row.get("real_secrets") is True))
    if bad:
        return f"handoff refused, the source now looks secret: {bad[0][:160]}"
    try:
        for c in (p["org"], p["fleet"]):
            if not _component(c):
                raise usage(f"cct handoff: the queued row's org/fleet is not a plain name: {c!r}")
        _check_inside(p["root"], p["org"], p["fleet"], p["base"])
    except CctError as e:
        return str(e).splitlines()[0][:200]
    return ""


def hop(cfg: Config, target: str, row: dict[str, Any]) -> tuple[int, str] | None:
    """One queued handoff row's delivery attempt (the outbox retrier's hop; cct/remote.py).

    (rc, detail) the way a queued send's hop answers: 0 delivered, EXIT_USAGE a PERMANENT
    refusal (the source is gone, or now looks secret), EXIT_FAILED a copy failure, or a secret
    store that cannot be read, worth another try. None = the host is unreachable: the row
    stays queued.
    """
    p: dict[str, Any] = {
        "src": str(row.get("src") or ""),
        "base": "",
        "org": str(row.get("org") or "misc"),
        "fleet": str(row.get("fleet") or "misc"),
        "note": str(row.get("note") or ""),
        "who": str(row.get("who") or "unknown"),
        "private": bool(row.get("private")),
        "size": int(row.get("size") or 0),
        "root": root(cfg),
    }
    # the leaf is RE-DERIVED here, not read from the row: a handoff queued on Monday and
    # delivered on Thursday is filed under Thursday's date, with the suffix walk (and the
    # atomic claim) handling any same-name collision
    try:
        p["base"] = _leaf_name(p["src"])
    except CctError:
        return (EXIT_USAGE, f"handoff source has an unusable name: {p['src']}")
    try:
        why = _delivery_refusal(cfg, row, p)
    except secretprov.SecretError as e:
        return (EXIT_FAILED, f"not copied, {_NO_STORE}: {e}")
    if why:
        return (EXIT_USAGE, why)
    try:
        dest = _deliver(cfg, target, p)
    except _OfflineError:
        return None
    except CctError as e:
        return (e.exit_code, str(e).splitlines()[0][:200])
    _record(cfg, target, p, dest)
    return (EXIT_OK, f"copied to {target}:{dest}, the human notified")
