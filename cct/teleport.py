"""`cct teleport <agent> <host>`: take one conversation to another of the human's hosts.

COPY ONLY: nothing on either side is deleted, and nothing is marked before every copy is
checked. The transport is `cct move`'s (`remote.ssh_prefix`: plain ssh + rsync).

Two shapes:

* **pane** (the target runs cct): `move.run` does the work (copy, archive `moved_to`, spawn,
  verify); this only adds the private refusal and the transcript prefix guard.
* **desktop** (the target is a Mac, or has no cct, or `--desktop`): the working folder, this
  session's transcript, its sidecar, the folder's `memory/` and the desktop app's index entry
  are copied; the source is stopped, archived `moved_to` and recorded, so `--back` can bring
  newer turns home.

The two-live-copies guard: a transcript is only ever written over one that is a byte PREFIX of
it, so a copy that has turns of its own is never replaced.
"""

from __future__ import annotations

import contextlib
import dataclasses
import glob
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any

from . import (
    archive,
    hostcfg,
    ids,
    isolation,
    legacy,
    mapping,
    monitor,
    move,
    names,
    orgs,
    privacy,
    privdirs,
    remote,
    transcripts,
)
from .errors import EXIT_BLOCKED, CctError, failed, usage
from .jsonio import read_json, write_json_atomic

if TYPE_CHECKING:
    from typing import TextIO

    from .config import Config
    from .resolve import World

__all__ = ["back", "run"]

# The only fields of the desktop app's index entry that always travel. Everything else there (MCP
# server configs, enabled tools, approvals) can carry a token or a grant; the two permission
# modes travel only through `_PERMISSIONS`, never through this list.
INDEX_KEYS = (
    "sessionId",
    "cliSessionId",
    "createdAt",
    "lastActivityAt",
    "model",
    "effort",
    "title",
    "titleSource",
    "completedTurns",
)
# the app's permission modes the human set, and the only values of them that may be carried
_PERMISSIONS = {
    "permissionMode": ("default", "acceptEdits", "plan", "auto"),
    "chromePermissionMode": ("skip_all_permission_checks",),
}
_MEANS = {
    "default": "default (tools ask as usual)",
    "acceptEdits": "acceptEdits (file edits run there without asking)",
    "plan": "plan (planning only)",
    "auto": "auto (tools run there without asking)",
    "skip_all_permission_checks": (
        "browser checks SKIPPED (actions in {host}'s logged-in browser run without asking)"
    ),
}
_NOT_HUMAN = (
    "only the human can carry them: run `cct teleport` yourself from a plain terminal or ssh "
    "login, outside tmux; a Mac source cannot"
)
QUIET_S = 120  # a paneless transcript written this recently may be a turn in progress
_SESSION_ID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_DESKTOP_ID = re.compile(r"local_[A-Za-z0-9-]{1,80}")
_INDEX_REL = re.compile(
    r"claude-code-sessions/[A-Za-z0-9-]+/[A-Za-z0-9-]+/local_[A-Za-z0-9-]+\.json"
)
_HOSTS_KEY = "CCT_TELEPORT_HOSTS"
_AWAY = ".cct-teleport"  # in a home: what a copy replaced, never inside a folder it copied
_NOTE = "TELEPORTED-TO-*.md"
# files of the folder that grant or configure things: they do not travel to a desktop app
_GRANTS = ("settings.local.json", ".mcp.json")
_NO_HOME_DIRS = (".ssh", ".cct", ".gnupg", "Library", ".config")
_SIDE = ".teleport-"
_END_WILL = (
    "quit and reopen the Claude app on %s to see it (the app reads its session list only at "
    "start); set the call voice once in the app on %s (an app setting; it does not travel)."
)
_END_NOW = (
    "Now: quit and reopen the Claude app on %s to see it (the app reads its session list only "
    "at start).\nThen set the call voice once in the app on %s (an app setting; it does not "
    "travel)."
)
_NOW = "NOW.md"
_QUIT = (
    "Quit the session in the app HERE before opening it there; cct cannot see a session that "
    "is open only in the desktop app."
)
# the rsync options of every copy; the target is tried with them before anything is sent
_OPTIONS = ("-a", "-u", "--backup", "--chmod=Fgo-rwx")


def project_key(cwd: str) -> str:
    """Claude's documented folder name for a cwd: every non-alphanumeric character is `-`."""
    key = re.sub(r"[^A-Za-z0-9]", "-", cwd)
    if len(key) > 200:  # claude truncates and appends its own hash: not reproduced here
        raise usage(f"cct teleport: the folder name for '{cwd}' is over 200 characters")
    return key


def _app_dir(home: str, system: str, xdg: str = "") -> str:
    """Where the Claude desktop app keeps its data."""
    if system == "Darwin":
        return f"{home}/Library/Application Support/Claude"
    return f"{xdg or home + '/.config'}/Claude"


def _find_index(app: str, session: str) -> list[tuple[str, dict[str, Any]]]:
    """(path under the app dir, entry) for a `local_` id or a transcript uuid, oldest first."""
    hits = []
    for path in glob.glob(f"{glob.escape(app)}/claude-code-sessions/*/*/local_*.json"):
        entry = read_json(path)
        rel = os.path.relpath(path, app)
        if (
            isinstance(entry, dict)
            and _INDEX_REL.fullmatch(rel)
            and session in (entry.get("sessionId"), entry.get("cliSessionId"))
        ):
            hits.append((str(entry.get("lastActivityAt") or ""), rel, entry))
    return [(rel, entry) for _, rel, entry in sorted(hits, key=lambda h: h[:2])]


def _source_permissions(app: str, uuid: str) -> tuple[dict[str, str], list[str]]:
    """(what may be carried, the keys set here that may not) over EVERY entry of this talk.

    A key travels only when all entries hold the same allowlisted string: never invented,
    never picked from the wider of two.
    """
    entries = [e for _, e in _find_index(app, uuid) if e.get("cliSessionId") == uuid]
    carry: dict[str, str] = {}
    dropped = []
    for key, allowed in _PERMISSIONS.items():
        if not any(key in e for e in entries):
            continue
        first = entries[0].get(key)
        same = all(e.get(key) == first for e in entries)
        if same and isinstance(first, str) and first in allowed:
            carry[key] = first
        else:
            dropped.append(key)
    return carry, dropped


def _target_knows(cfg: Config, host: str, p: dict[str, Any]) -> bool:
    """Does the target app hold this talk under ANY entry? A search that fails counts as yes.

    Its human may have chosen a stricter mode there; a second entry must not widen it.
    """
    top = shlex.quote(f"{p['tapp']}/claude-code-sessions")
    ids_ = [p["uuid"], str(p["index"][1].get("sessionId") or "")]
    words = " ".join(f"-e {shlex.quote(i)}" for i in ids_ if i)
    each = f'for f; do grep -q -F {words} -- "$f"; [ $? = 1 ] || echo hit; done'
    command = (
        f"if [ ! -e {top} ]; then echo none; else "
        f"out=$(find -L {top} -name 'local_*.json' -exec sh -c {shlex.quote(each)} sh {{}} + 2>&1) "
        '&& [ -z "$out" ] && echo none; true; fi'
    )
    try:
        return _ssh(cfg, host, command).strip() != "none"
    except CctError:
        return True


def _withheld(cfg: Config, host: str, p: dict[str, Any], tcwd: str, home: str) -> str:
    """Why the carried modes must stay here ('' = they may go)."""
    try:
        who = isolation._not_human(cfg)  # noqa: SLF001 -- the one shared human check
    except Exception:  # noqa: BLE001 -- undecidable is never the human
        who = "the human check failed"
    if who:
        return _NOT_HUMAN
    real_home = _ssh(cfg, host, f"cd {shlex.quote(home)} && pwd -P").strip()
    for folder, at in ((tcwd, home), (p["tcwd"], home), (p["tcwd"], real_home)):
        if _forbidden(folder, at) or at.startswith(folder.rstrip("/") + "/"):
            return f"'{folder}' is a home, system or settings folder"
    if _target_knows(cfg, host, p):
        return f"{host} already knows this talk; its own settings stand"
    return ""


def _means(modes: dict[str, str], host: str) -> str:
    return ", ".join(_MEANS[v].format(host=host) for v in modes.values())


def _permissions_line(host: str, p: dict[str, Any]) -> str:
    """The plan's line. Only allowlisted literals are ever printed."""
    carry, dropped = p["perms"]
    parts = []
    if carry:
        verdict = f"not carried ({p['withheld']})" if p["withheld"] else "will be carried"
        parts.append(f"on {host}: {_means(carry, host)}: {verdict}")
    if dropped:
        parts.append(
            f"{', '.join(dropped)} not carried (a value cct never carries, or entries differ)"
        )
    return f"  permissions: {'; '.join(parts) or 'none set here'}\n"


def _rebuild_index(
    entry: dict[str, Any], cwd: str, moved: dict[str, str], modes: dict[str, str]
) -> dict[str, Any]:
    """The entry for the target: allowlisted scalar fields, the folders rewritten, the `modes`."""
    out = {k: entry[k] for k in INDEX_KEYS if isinstance(entry.get(k), str | int | float | bool)}
    origin = str(entry.get("originCwd") or cwd)
    out["cwd"] = moved[cwd]
    out["originCwd"] = moved.get(origin, moved[cwd])
    out["isArchived"] = False
    out.update(modes)
    return out


def _record_path(cfg: Config, name: str) -> str:
    return os.path.join(cfg.cct_dir, "teleport", f"{name}.json")


def _sha(path: str, length: int | None = None) -> str:
    """sha256 of the file, or of its first `length` bytes."""
    h, left = hashlib.sha256(), os.path.getsize(path) if length is None else length
    with open(path, "rb") as fh:
        while left > 0 and (block := fh.read(min(left, 1 << 20))):
            h.update(block)
            left -= len(block)
    return h.hexdigest()


# works on linux (sha256sum) and mac (shasum)
_SHA = "{ sha256sum 2>/dev/null || shasum -a 256; }"


def _ssh(cfg: Config, host: str, command: str) -> str:
    """The stdout of a shell command on `host`; any failure raises."""
    r = move._sh(cfg, host, command)  # noqa: SLF001 -- the one transport of cct's host copies
    if r.returncode != 0:
        raise failed(f"cct teleport: a command on '{host}' failed (rc {r.returncode})")
    return r.stdout or ""


def _remote_file(cfg: Config, host: str, path: str, head: int | None = None) -> tuple[int, str]:
    """(size, sha256) of a file on `host`, of its first `head` bytes; (-1, '') when absent."""
    q = shlex.quote(path)
    read = f"cat {q}" if head is None else f"head -c {int(head)} {q}"
    out = _ssh(
        cfg, host, f"if [ -f {q} ]; then wc -c < {q} && {read} | {_SHA}; else echo -1; fi"
    ).split()
    if out[:1] == ["-1"]:
        return -1, ""
    if len(out) < 2 or not out[0].isdigit():
        raise failed(f"cct teleport: could not read {path} on '{host}'")
    return int(out[0]), out[1]


def _diverged(where: str) -> CctError:
    return CctError(
        f"cct teleport: {where} has turns the copy being sent lacks (it is not a prefix of it). "
        "Two copies of the conversation went their own ways; nothing was overwritten or marked. "
        "Choose which one to keep and move the other file aside by hand",
        EXIT_BLOCKED,
    )


def _is_link(cfg: Config, host: str, path: str) -> bool:
    return bool(_ssh(cfg, host, f"[ -L {shlex.quote(path)} ] && echo link; true").strip())


def _check_prefix_there(cfg: Config, host: str, local: str, remote_path: str) -> None:
    """The file on the target is absent, or a plain file that `local` starts with."""
    if _is_link(cfg, host, remote_path):
        raise failed(f"cct teleport: {host}:{remote_path} is a link; it is not written through")
    size, sha = _remote_file(cfg, host, remote_path)
    if size >= 0 and (size > os.path.getsize(local) or _sha(local, size) != sha):
        raise _diverged(f"{host}:{remote_path}")


def _push(
    cfg: Config,
    host: str,
    src: str,
    dst: str,
    *,
    is_dir: bool,
    backup: str = "",
    links: bool = False,
    exclude: tuple[str, ...] = (),
) -> None:
    """Rsync to the target, files owner-only, keeping in `backup` whatever it replaces."""
    r = move._rsync(  # noqa: SLF001
        cfg,
        host,
        src,
        dst,
        is_dir=is_dir,
        update=bool(backup),
        copy_links=links,
        exclude=(_NOTE, *exclude),
        extra=(*(("--backup", f"--backup-dir={backup}") if backup else ()), _OPTIONS[-1]),
    )
    if r.returncode != 0:
        raise failed(f"cct teleport: copying {src} failed (rc {r.returncode}): {r.stderr.strip()}")


def _pull_argv(
    cfg: Config, host: str, src: str, dst: str, *, is_dir: bool, exclude: tuple[str, ...]
) -> list[str]:
    ssh = " ".join(shlex.quote(a) for a in remote.ssh_prefix(cfg, host))
    never = (*move._never_copied(), _NOTE, *exclude)  # noqa: SLF001
    slash = "/" if is_dir else ""
    return [
        "rsync", "-a", "-e", ssh, *(f"--exclude={e}" for e in never),
        f"{host}:{src}{slash}", dst + slash,
    ]  # fmt: skip


def _pull(
    cfg: Config,
    host: str,
    src: str,
    dst: str,
    *,
    is_dir: bool,
    backup: str = "",
    exclude: tuple[str, ...] = (),
) -> None:
    """The same, from the target (`--back`)."""
    argv = _pull_argv(cfg, host, src, dst, is_dir=is_dir, exclude=exclude)
    argv[1:1] = ["-u", "--backup", f"--backup-dir={backup}"] if backup else []
    r = subprocess.run(argv, capture_output=True, text=True, env=cfg.child_env(), check=False)
    if r.returncode != 0:
        raise failed(f"cct teleport: copying from {host} failed (rc {r.returncode})")


def _newer(
    cfg: Config, host: str, src: str, dst: str, *, pull: bool, exclude: tuple[str, ...]
) -> list[str]:
    """Files the copy leaves alone because the receiving side's one is newer."""
    seen = []
    for flags in ((), ("-u",)):
        if pull:
            argv = _pull_argv(cfg, host, src, dst, is_dir=True, exclude=exclude)
        else:
            ssh = " ".join(shlex.quote(a) for a in remote.ssh_prefix(cfg, host))
            never = (*move._never_copied(), _NOTE, *exclude)  # noqa: SLF001
            argv = ["rsync", "-a", "-e", ssh, *(f"--exclude={e}" for e in never)]
            argv += [src.rstrip("/") + "/", f"{host}:{dst}/"]
        argv[1:1] = [*flags, "-n", "--existing", "--out-format=%n"]
        r = subprocess.run(argv, capture_output=True, text=True, env=cfg.child_env(), check=False)
        if r.returncode != 0:
            raise failed(f"cct teleport: could not compare {src} (rc {r.returncode})")
        seen.append({ln for ln in r.stdout.splitlines() if ln and not ln.endswith("/")})
    return sorted(seen[0] - seen[1])


def _check_options(cfg: Config, host: str) -> None:
    """Try the exact rsync options there, between two temp folders (a Mac's rsync may be old)."""
    flags = " ".join(shlex.quote(o) for o in _OPTIONS)
    out = _ssh(
        cfg,
        host,
        'd=$(mktemp -d) && mkdir "$d/a" "$d/b" && echo new > "$d/a/f" && echo old > "$d/b/f" '
        '&& touch -t 200001010000 "$d/b/f" && '
        f'rsync {flags} --backup-dir="$d/k" "$d/a/" "$d/b/" >/dev/null 2>&1 '
        '&& [ -f "$d/k/f" ] && echo options-ok; rm -f "$d/a/f" "$d/b/f" "$d/k/f"; '
        'rmdir "$d/a" "$d/b" "$d/k" "$d" 2>/dev/null; true',
    )
    if "options-ok" not in out:
        raise failed(
            f"cct teleport: the rsync on {host} does not do `{' '.join(_OPTIONS)} --backup-dir`; "
            "install a newer rsync there. Nothing was copied"
        )


def _check_target_host(cfg: Config, host: str) -> None:
    """Only a host the account's OWN profile names: a typo must not send a talk to any ssh host."""
    move._check_host(host)  # noqa: SLF001
    names.validate_name(host, what="teleport host")
    profile = hostcfg._profile(hostcfg.account_home() or cfg.home)  # noqa: SLF001
    allowed = {h.strip() for h in profile.get(_HOSTS_KEY, "").split(",") if h.strip()}
    if host not in allowed:
        raise usage(
            f"cct teleport: '{host}' is not a teleport target; name your own hosts in "
            f"~/.cct/config: {_HOSTS_KEY}=mac,otherhost"
        )


def _probe(cfg: Config, host: str) -> dict[str, Any]:
    """The target's name, $HOME and system; refuses this machine."""
    _check_target_host(cfg, host)
    out = _ssh(cfg, host, 'hostname; uname -s; printf "%s\\n" "$HOME"').splitlines()
    if len(out) != 3 or not out[2].startswith("/"):
        raise failed(f"cct teleport: cannot read the host '{host}'")
    if out[0].split(".")[0] == os.uname().nodename.split(".")[0]:
        raise usage(f"cct teleport: '{host}' is THIS machine")
    return {"system": out[1], "home": out[2]}


def _has_cct(cfg: Config, host: str) -> bool:
    r = remote.run(cfg, host, ["--version"])
    return r.returncode == 0 and remote.is_cct_banner(r.stdout or "")


def _inside(path: str, folder: str) -> bool:
    return (path + os.sep).startswith(folder.rstrip(os.sep) + os.sep)


def _host_agents(cfg: Config) -> tuple[list[dict[str, Any]], list[str]]:
    """Every mapping, live and archived, of every view of this host, and what could not be read.

    A fleet's agents may be registered in another view than the caller's.
    """
    named, broken = _host_listing(cfg)
    return [m for _n, m in named], broken


def _host_listing(cfg: Config) -> tuple[list[tuple[str, dict[str, Any]]], list[str]]:
    """`_host_agents` with the name of each mapping."""
    found: list[tuple[str, dict[str, Any]]] = []
    broken: list[str] = []
    for view in privacy.views(cfg):
        try:
            # the listings read an unreadable folder as an empty one: try the folders themselves
            for folder in (view.map_dir, mapping.archive_config(view).map_dir):
                for path in (folder, ids.ids_dir(dataclasses.replace(view, map_dir=folder))):
                    with contextlib.suppress(FileNotFoundError):
                        os.listdir(path)
            for name, m in _everyone(view):
                if m:
                    found.append((name, m))
                else:
                    broken.append(f"{name} (in {view.map_dir})")
        except Exception:  # noqa: BLE001, PERF203 -- fail closed; a handful of views
            broken.append(f"the records in {view.map_dir}")
    return found, sorted(set(broken))


def _isolated_folders(cfg: Config, said: set[str] | None = None) -> list[str]:
    store = isolation.load(cfg)
    found = [
        os.path.join(cfg.agent_root, f)
        for f in orgs.folders(cfg)
        if isolation.resolve(cfg, store, f)["state"] == "on"
    ]
    said = set() if said is None else said  # each stderr line once per teleport

    def say(text: str) -> None:
        if text not in said:
            said.add(text)
            print(text, file=sys.stderr)

    everyone, broken = _host_agents(cfg)
    for (kind, scope, _key), row in store.items():
        if kind != "fleet" or row.get("state") != "on":
            continue
        folder = orgs.org_folder_for(cfg, fleet=scope)
        if folder:
            found.append(os.path.join(cfg.agent_root, folder, str(row.get("project") or scope)))
            continue
        # a fleet with no org folder may be launched under any org, or under none: its cell ...
        project = str(row.get("project") or scope)
        cells = [
            cell
            for f in (*orgs.folders(cfg), "")
            if os.path.lexists(cell := os.path.join(cfg.agent_root, f, project))
        ]
        # ... and it is where its own agents work
        mine = [m for m in everyone if m.get("fleet") == scope]
        cwds = [str(m["cwd"]) for m in mine if m.get("cwd")]
        found.extend(cells + cwds)
        # agents with no folder known, or records nobody can read (they may be this fleet's):
        # anywhere. A cell alone closes only itself; a row with neither has no data on this host
        if broken:
            say(
                f"cct teleport: cannot read the mapping(s) {', '.join(broken)}: an isolated "
                "fleet may be among them, so every folder counts as its own"
            )
        if broken or (mine and not cwds):
            found.append(cfg.agent_root)
        elif not mine and not cells:
            say(
                "cct teleport: an isolated fleet has no agent and no folder on this host: "
                "nothing of it to protect here"
            )
    return [os.path.realpath(f) for f in found]


def _everyone(cfg: Config) -> list[tuple[str, dict[str, Any]]]:
    """Every mapping, live and archived."""
    return [
        (n, m)
        for archived in (False, True)
        for n, m in mapping.load_all_listing(cfg, archived=archived).items()
    ]


def _org_folder_of(cfg: Config, cwd: str) -> str:
    """The org folder under the agent root that `cwd` is in, '' when it is in none."""
    top = os.path.relpath(os.path.realpath(cwd), os.path.realpath(cfg.agent_root)).split(os.sep)[0]
    return top if top in orgs.folders(cfg) else ""


def _org_has_private(cfg: Config, folder: str) -> bool:
    if privacy.undecided(cfg):  # a lost list names no fleet: every org counts as private then
        return True
    for fleet in privacy.private_fleets(cfg):
        org = orgs.org_of_fleet(cfg, fleet)
        if org and orgs.folder_of(cfg, org) == folder:
            return True
    return False


def _refuse_private(cfg: Config, p: dict[str, Any]) -> None:
    """A private or isolated agent's data never leaves its host, by name OR by folder.

    With the folder copied, anything private inside or above it refuses; without (`--no-cwd`),
    what still travels is the session, `memory/` (both keyed by the folder itself) and the
    folder's NOW.md.
    """
    name, cwd = p["name"], os.path.realpath(p["cwd"])
    hit = privacy.is_private(cfg, name) or privacy.is_private(cfg, p["uuid"])
    hit = hit or privacy.is_private_fleet(cfg, str(p["m"].get("fleet") or ""))
    agents, broken = _host_listing(cfg)  # every view of the host, not only the caller's
    # a private agent may be among the unreadable ones; with nothing private on the host nobody is
    if broken and (privacy.undecided(cfg) or privacy.private_fleets(cfg)):
        say = p.setdefault("said", set())
        text = f"cct teleport: cannot read the mapping(s) {', '.join(broken)}: refused"
        if text not in say:
            say.add(text)
            print(text, file=sys.stderr)
        hit = True
    for other, m in agents:
        # an ARCHIVED agent is no name to is_private (it reads live mappings): ask its fleet too
        private = privacy.is_private(cfg, other) or privacy.is_private_fleet(
            cfg, str(m.get("fleet") or "")
        )
        if hit or not m.get("cwd") or not private:
            continue
        theirs = os.path.realpath(str(m["cwd"]))
        if p["no_cwd"]:
            hit = theirs == cwd or project_key(theirs) == project_key(cwd)
        else:
            hit = _inside(theirs, cwd) or _inside(cwd, theirs)
    if not p["mapped"]:  # no fleet to ask about: the org that owns the folder answers for it
        org = _org_folder_of(cfg, cwd)
        if not org and not p["no_cwd"]:
            raise usage(f"cct teleport: {cwd} belongs to no org: without a mapping, only --no-cwd")
        hit = hit or bool(org and _org_has_private(cfg, org))
    for folder in _isolated_folders(cfg, p.setdefault("said", set())):
        hit = hit or _inside(cwd, folder) or (not p["no_cwd"] and _inside(folder, cwd))
    if hit:
        hint = (
            ""
            if p["no_cwd"]
            else " (--no-cwd sends the conversation and its NOW.md, without the folder)"
        )
        raise CctError(
            "cct teleport: refused: private data does not leave its host. "
            f"'{name}', or something private in or around its folder{hint}",
            EXIT_BLOCKED,
        )


def _refuse_foreign_session(cfg: Config, name: str, uuid: str) -> None:
    """The session is this mapping's or nobody's: agents share folders, not conversations."""
    for other, m in _everyone(cfg):
        history = [h.get("uuid") for h in m.get("history") or [] if isinstance(h, dict)]
        if other != name and uuid in (m.get("uuid"), *history, *transcripts.chain_of(cfg, m)):
            raise CctError(
                f"cct teleport: session {uuid} belongs to another agent's mapping", EXIT_BLOCKED
            )


def _one_transcript(cfg: Config, uuid: str) -> str:
    """The one transcript file of this session over every config home."""
    found = {
        os.path.realpath(f)
        for root in (cfg.projects_dir, *transcripts.account_roots(cfg))
        for f in glob.glob(f"{glob.escape(root)}/*/{uuid}.jsonl")
    }
    if len(found) != 1:
        raise usage(f"cct teleport: {len(found)} transcripts of session {uuid}; need exactly one")
    return found.pop()


def _forbidden(path: str, home: str) -> bool:
    """A folder that is no agent folder: a root, a home, or a settings/secrets tree of it."""
    if path in (home, "/"):
        return True
    parts = os.path.relpath(path, home).split(os.sep)
    secret = set(legacy.names("secret_dirs")) & set(parts)
    return bool(secret) or (
        parts[0] != ".." and (parts[0] in _NO_HOME_DIRS or parts[0].startswith(".claude"))
    )


def _plan(cfg: Config, name: str, session: str, *, no_cwd: bool, folder: str) -> dict[str, Any]:
    """The source side of a teleport, with every refusal that needs no target."""
    if os.path.exists(_record_path(cfg, name)):
        raise usage(f"cct teleport: '{name}' was already teleported: `cct teleport {name} --back`")
    m = mapping.load(cfg, name)
    mapped = bool(m)
    if not m:
        if mapping.load_archived(cfg, name) or not (session and folder):
            raise usage(
                f"cct teleport: no saved mapping '{name}' (an archived one: unarchive it; a "
                "desktop session without a mapping: name it with --session AND --cwd)"
            )
        m = {"engine": "claude", "cwd": os.path.normpath(folder), "uuid": "", "fleet": ""}
    elif folder:
        raise usage(f"cct teleport: --cwd is for a session without a mapping; '{name}' has one")
    cwd = str(m.get("cwd") or "")
    if (m.get("engine") or "claude") != "claude":
        raise usage(f"cct teleport: only claude agents teleport ('{name}' is {m.get('engine')})")
    if not os.path.isabs(cwd) or not os.path.isdir(cwd):
        raise usage(f"cct teleport: '{name}' has no usable folder ({cwd!r})")
    if not no_cwd and _forbidden(os.path.realpath(cwd), os.path.realpath(cfg.home)):
        raise usage(f"cct teleport: '{cwd}' is not a folder that can be copied; --no-cwd")
    wanted = session or str(m.get("uuid") or "")
    app = _app_dir(cfg.home, os.uname().sysname, cfg.env.get("XDG_CONFIG_HOME", ""))
    found = _find_index(app, wanted) if wanted else []
    index = found[-1] if found else None
    # without a mapping the app's own entry is the only proof this is a session of the app
    if not mapped and (len(found) != 1 or str(found[0][1].get("cwd") or "") != cwd):
        raise usage(
            f"cct teleport: without a mapping the desktop app must have exactly one entry for "
            f"{wanted}, with the folder {cwd} ({len(found)} found)"
        )
    uuid = str(index[1].get("cliSessionId") or "") if index else wanted
    if not _SESSION_ID.fullmatch(uuid):
        raise usage(f"cct teleport: '{name}' has no session to copy ({wanted!r})")
    p: dict[str, Any] = {"name": name, "m": m, "cwd": cwd, "uuid": uuid, "index": index}
    p["no_cwd"], p["mapped"] = no_cwd, mapped
    _refuse_private(cfg, p)
    _refuse_foreign_session(cfg, name, uuid)
    p["jf"] = _one_transcript(cfg, uuid)
    if os.path.basename(os.path.dirname(p["jf"])) not in (
        transcripts.encode(cwd),
        project_key(cwd),
    ):
        raise usage(f"cct teleport: session {uuid} is not under the folder {cwd}")
    return p


def _check_quiet(cfg: Config, world: World, p: dict[str, Any], force: bool) -> bool:
    """Is the source pane live? Refuses a turn in progress or an attached human (unless --force)."""
    name = p["name"]
    live = world.has_live(name)
    if live and move._self_name(cfg, world) == name:  # noqa: SLF001
        raise CctError("cct teleport: run it from another session than the agent", EXIT_BLOCKED)
    busy = ""
    if live and monitor.classify(cfg, world, name) != "idle":
        busy = "mid-turn or busy"
    elif live and world.tmux.has_human_client(name):
        busy = "being used by an attached human"
    elif not live and time.time() - os.path.getmtime(p["jf"]) < QUIET_S:
        busy = f"writing its transcript in the last {QUIET_S}s (the app may be mid-turn)"
    if busy and not force:
        raise CctError(f"cct teleport: '{name}' is {busy}; wait, or pass --force", EXIT_BLOCKED)
    return live


def _send_index(cfg: Config, host: str, p: dict[str, Any], stamp: str) -> str:
    """Put the app's index entry where the target app looks; never over an existing file.

    `p["carried"]` ends up holding the permission modes that were really written.
    """
    if p["index"] is None:
        return "no desktop index entry on this host: nothing to copy"
    rel, entry = p["index"]
    dst = f"{p['tapp']}/{rel}"
    there = _ssh(
        cfg,
        host,
        f"[ -e {shlex.quote(dst)} ] && echo file; [ -d {shlex.quote(os.path.dirname(dst))} ] "
        "&& echo dir; true",
    ).split()
    carry = p["perms"][0]
    if "file" in there:
        p["withheld"] = p["withheld"] or "the target's own entry is kept"
        return "the app on the target already has this entry: left as it is"
    if "dir" not in there:
        p["withheld"] = p["withheld"] or "no entry was written"
        return "the target app has no folder for this account: entry not written"
    # asked again here: copying the folder takes a while
    if carry and not p["withheld"] and _target_knows(cfg, host, p):
        p["withheld"] = f"{host} already knows this talk; its own settings stand"
    modes = {} if p["withheld"] else carry
    body = json.dumps(_rebuild_index(entry, p["cwd"], {p["cwd"]: p["tcwd"]}, modes))
    f, side = shlex.quote(dst), shlex.quote(dst + _SIDE + stamp)
    # JSON on stdin, written aside, then `ln`: it fails when the name has appeared meanwhile
    argv = [*remote.ssh_prefix(cfg, host), host]
    argv.append(f"umask 077; cat > {side} && ln {side} {f}; r=$?; rm -f {side}; exit $r")
    r = subprocess.run(
        argv, input=body, capture_output=True, text=True, env=cfg.child_env(), check=False
    )
    if r.returncode != 0:
        raise failed(f"cct teleport: the index entry could not be written on {host}")
    p["carried"] = modes
    return f"index entry written to {dst}"


def _outside_links(top: str, project: str) -> list[str]:
    """Links under `top` (followed ones too) that lead out of the session's project folder."""
    project, seen, out = os.path.realpath(project), set(), []
    todo = [(top, "")]
    while todo:
        folder, rel = todo.pop()
        real = os.path.realpath(folder)
        if real in seen:
            continue
        seen.add(real)
        for e in os.scandir(folder):
            name = f"{rel}/{e.name}"
            if e.is_symlink() and not _inside(os.path.realpath(e.path), project):
                out.append(name)
            elif e.is_dir():
                todo.append((e.path, name))
    return sorted(out)


def _sides(p: dict[str, Any], out: TextIO) -> list[tuple[str, str, tuple[str, ...]]]:
    """(folder, its name, excludes) of the session's sidecar and the folder's memory/."""
    project = os.path.dirname(p["jf"])
    found = []
    for name in (p["uuid"], "memory"):
        side = os.path.join(project, name)
        if not os.path.isdir(side):
            continue
        if os.path.islink(side) and not _inside(os.path.realpath(side), os.path.realpath(project)):
            print(f"cct teleport: {side} leads to another folder: skipped", file=out)
            continue
        bad = _outside_links(side, project)
        for rel in bad:
            print(f"cct teleport: {side}{rel} leads to another folder: skipped", file=out)
        found.append((side, name, tuple(bad)))
    return found


def _env_files(cwd: str) -> list[str]:
    """The `.env*` files of the folder, as they are named under it."""
    out = []
    for folder, dirs, files in os.walk(cwd):
        dirs[:] = [d for d in dirs if d not in move.COPY_EXCLUDES and d != ".git"]
        out += [
            os.path.relpath(os.path.join(folder, f), cwd) for f in files if f.startswith(".env")
        ]
    return sorted(out)


def _sha_text(path: str) -> str:
    return _sha(path) if os.path.isfile(path) else ""


def _git_state(cwd: str) -> dict[str, str] | None:
    """HEAD, index, refs and packed-refs of a folder's own repository; None without one."""
    top = os.path.join(cwd, ".git")
    if not os.path.isdir(top):
        return None
    refs = hashlib.sha256()
    for path in sorted(glob.glob(f"{glob.escape(top)}/refs/**", recursive=True)):
        if os.path.isfile(path):
            refs.update(f"{os.path.relpath(path, top)}={_sha(path)}\n".encode())
    state = {k: _sha_text(os.path.join(top, k)) for k in ("HEAD", "index", "packed-refs")}
    return {**state, "refs": refs.hexdigest()}


def _cwd_excludes() -> tuple[str, ...]:
    return (*move.COPY_EXCLUDES, *_GRANTS)


def _transcript_over(cfg: Config, host: str, jf: str, dst: str, want: str, stamp: str) -> None:
    """Send the transcript beside the live name, check it, check the rule again, rename."""
    side = dst + _SIDE + stamp
    _push(cfg, host, jf, side, is_dir=False)
    if _remote_file(cfg, host, side)[1] != want:
        raise failed("cct teleport: the transcript changed or arrived damaged; nothing was marked")
    _check_prefix_there(cfg, host, jf, dst)
    _ssh(cfg, host, f"mv -f {shlex.quote(side)} {shlex.quote(dst)}")


def _now_file(cwd: str) -> str:
    """The folder's NOW.md when it is a plain file inside the folder, else ''."""
    path = os.path.join(cwd, _NOW)
    ok = os.path.isfile(path) and not os.path.islink(path)
    return path if ok else ""


def _now_line(p: dict[str, Any]) -> str:
    """The dry run's line about NOW.md (it travels with the session even without the folder)."""
    if not p["no_cwd"]:
        return ""
    path = _now_file(p["cwd"])
    what = f"{path} travels (kept if the one there is newer)" if path else "none in the folder"
    return f"  {_NOW}:     {what}\n"


def _remote_mtime(cfg: Config, host: str, path: str) -> int:
    """Seconds mtime of a file on `host` (linux or mac stat), -1 when absent."""
    q = shlex.quote(path)
    out = _ssh(
        cfg, host, f"[ -f {q} ] && {{ stat -c %Y {q} 2>/dev/null || stat -f %m {q}; }}; true"
    ).split()
    return int(out[0]) if out and out[0].isdigit() else -1


def _send_now(cfg: Config, host: str, p: dict[str, Any], stamp: str, out: TextIO) -> None:
    """NOW.md goes with the session even without the folder: side file, hash, never over a newer."""
    src = _now_file(p["cwd"])
    if not src:
        return
    dst = f"{p['tcwd']}/{_NOW}"
    if _is_link(cfg, host, dst):
        print(f"cct teleport: {host}:{dst} is a link: NOW.md not sent", file=out)
        return
    if _remote_mtime(cfg, host, dst) > int(os.path.getmtime(src)):
        print(f"cct teleport: kept the newer {host}:{dst}", file=out)
        return
    side = dst + _SIDE + stamp
    _push(cfg, host, src, side, is_dir=False)
    if _remote_file(cfg, host, side)[1] != _sha(src):
        raise failed("cct teleport: NOW.md arrived damaged; nothing was marked")
    away = f"{p['thome']}/{_AWAY}/{stamp}"
    _ssh(
        cfg,
        host,
        f"if [ -f {shlex.quote(dst)} ]; then cp -p {shlex.quote(dst)} {shlex.quote(away)}/ "
        f"|| exit 1; fi; mv -f {shlex.quote(side)} {shlex.quote(dst)}",
    )
    print(f"cct teleport: {_NOW} sent to {host}:{dst}", file=out)


def _copy(cfg: Config, host: str, p: dict[str, Any], stamp: str, out: TextIO) -> None:
    """Every copy and check of a desktop teleport; raises before anything is marked."""
    want = _sha(p["jf"])
    away = f"{p['thome']}/{_AWAY}/{stamp}"
    dirs = " ".join(shlex.quote(d) for d in (away, p["tproj"], p["tcwd"]))
    _ssh(cfg, host, f"umask 077; mkdir -p {dirs}")
    if not p["no_cwd"]:
        skip = _newer(cfg, host, p["cwd"], p["tcwd"], pull=False, exclude=_cwd_excludes())
        for f in skip:
            print(f"cct teleport: kept the newer {host}:{p['tcwd']}/{f}", file=out)
        _push(
            cfg, host, p["cwd"], p["tcwd"], is_dir=True, backup=f"{away}/cwd",
            exclude=_cwd_excludes(),
        )  # fmt: skip
        envs = " ".join(shlex.quote(f"{p['tcwd']}/{f}") for f in _env_files(p["cwd"]))
        if envs:
            _ssh(cfg, host, f"chmod 600 {envs}")
        print(
            "cct teleport: left out (grants and server settings): .claude/settings.local.json, "
            ".mcp.json",
            file=out,
        )
    else:
        _send_now(cfg, host, p, stamp, out)
    for side, name, bad in _sides(p, out):
        dst = f"{p['tproj']}/{name}"
        for f in _newer(cfg, host, side, dst, pull=False, exclude=bad):
            print(f"cct teleport: kept the newer {host}:{dst}/{f}", file=out)
        _push(cfg, host, side, dst, is_dir=True, backup=f"{away}/{name}", links=True, exclude=bad)
    _transcript_over(cfg, host, p["jf"], f"{p['tproj']}/{p['uuid']}.jsonl", want, stamp)
    print(f"cct teleport: {_send_index(cfg, host, p, stamp)}", file=out)
    if p["carried"]:
        print(f"cct teleport: permissions carried: {_means(p['carried'], host)}", file=out)
    elif p["perms"][0]:
        print(f"cct teleport: permissions not carried ({p['withheld']})", file=out)
    if _sha(p["jf"]) != want:
        raise failed("cct teleport: the session wrote on while it was copied; nothing was marked")
    p["sha"] = want


def _mark(cfg: Config, world: World, host: str, p: dict[str, Any]) -> None:
    """The last step: record it and archive the source so it is not resumed by accident."""
    path = _record_path(cfg, p["name"])
    privdirs.makedirs(os.path.dirname(path), 0o700)
    write_json_atomic(
        path,
        {
            "host": host,
            "uuid": p["uuid"],
            "jf": p["jf"],
            "sha256": p["sha"],
            "cwd": p["cwd"],
            "no_cwd": p["no_cwd"],
            "mapped": p["mapped"],
            "git": p["git"],
            "remote_cwd": p["tcwd"],
            "remote_projects": p["tproj"],
            "permissions": p["carried"],
            "index": p["index"][0] if p["index"] else "",
            "session_id": str(p["index"][1].get("sessionId") or "") if p["index"] else "",
            "at": int(time.time()),
        },
    )
    os.chmod(path, 0o600)
    if p["mapped"]:  # without a mapping the record is the whole mark
        try:
            # retries: a pane just killed leaves a stale "pty-held" record for a moment
            move._archive(cfg, world, p["name"], host, time.sleep)  # noqa: SLF001
        except BaseException:
            os.replace(path, f"{path}.failed")
            raise
    note = os.path.join(p["cwd"], f"TELEPORTED-TO-{host.upper()}.md")
    with contextlib.suppress(OSError), open(note, "a", encoding="utf-8") as fh:
        fh.write(
            f"# {p['name']} teleported to {host}\n\n- cwd there: {p['tcwd']}\n"
            f"- session: {p['uuid']}\n- bring it back: cct teleport {p['name']} --back --apply\n\n"
        )


def _talk(p: dict[str, Any]) -> str:
    """Which conversation this is, for the one who reads the plan."""
    entry = p["index"][1] if p["index"] else {}
    title = "".join(c for c in str(entry.get("title") or "") if c.isprintable())[:60]
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(p["jf"])))
    return f'  talk:       {entry.get("sessionId", "-")} "{title}", last turn {when}\n'


def _desktop(
    cfg: Config,
    world: World,
    p: dict[str, Any],
    host: str,
    target: dict[str, Any],
    *,
    apply: bool,
    force: bool,
    to_cwd: str,
    big: bool,
    out: TextIO,
) -> int:
    live = _check_quiet(cfg, world, p, force)
    home = p["thome"] = target["home"]
    tcwd = os.path.normpath(
        to_cwd or move._remote_path(p["cwd"], cfg.home, home)  # noqa: SLF001
    )
    if not os.path.isabs(tcwd) or (not p["no_cwd"] and _forbidden(tcwd, home)):
        raise usage(f"cct teleport: '{tcwd}' is not a folder to copy into (--to-cwd, --no-cwd)")
    p["tapp"] = _app_dir(home, target["system"])
    _check_options(cfg, host)
    q = shlex.quote(tcwd)
    there = _ssh(cfg, host, f"[ -e {q}/.git ] && echo git; true").strip()
    if there and not p["no_cwd"]:
        raise CctError(
            f"cct teleport: {host}:{tcwd} is a repository already; two repositories are never "
            "merged file by file. --no-cwd sends the conversation and its NOW.md only",
            EXIT_BLOCKED,
        )
    if not p["no_cwd"] and os.path.isfile(os.path.join(p["cwd"], ".git")):
        raise usage(f"cct teleport: '{p['cwd']}' is a linked git worktree; --no-cwd")
    p["git"] = _git_state(p["cwd"])
    # the key claude uses is that of the REAL folder there
    real = _ssh(
        cfg,
        host,
        f'p={q}; rest=; while [ ! -d "$p" ]; do rest="/$(basename "$p")$rest"; '
        'p=$(dirname "$p"); done; cd "$p" && printf "%s%s" "$(pwd -P)" "$rest"',
    ).strip()
    real = os.path.normpath(real.replace("//", "/"))
    if not p["no_cwd"] and _forbidden(real, home):
        raise usage(f"cct teleport: '{tcwd}' leads to '{real}', not a folder to copy into")
    p["tcwd"], p["tproj"] = real, f"{home}/.claude/projects/{project_key(real)}"
    _check_prefix_there(cfg, host, p["jf"], f"{p['tproj']}/{p['uuid']}.jsonl")
    if not p["no_cwd"]:
        move._check_space(  # noqa: SLF001
            cfg,
            host,
            {"no_copy": False, "size": move._cwd_bytes(p["cwd"]), "cwd": p["cwd"], "tcwd": real},  # noqa: SLF001
            big=big,
        )
    app = _app_dir(cfg.home, os.uname().sysname, cfg.env.get("XDG_CONFIG_HOME", ""))
    p["perms"] = _source_permissions(app, p["uuid"]) if p["index"] else ({}, [])
    p["carried"] = {}
    p["withheld"] = _withheld(cfg, host, p, tcwd, home) if p["perms"][0] else ""
    shown = "not copied (--no-cwd), only its NOW.md" if p["no_cwd"] else p["cwd"]
    print(
        f"cct teleport {p['name']} -> {host} (desktop app)\n"
        f"  folder:     {shown} -> {real}\n"
        f"  session:    {p['uuid']} -> {p['tproj']}\n"
        f"  app index:  {p['index'][0] if p['index'] else 'none found here'}\n"
        f"{_talk(p)}"
        f"{_permissions_line(host, p)}"
        f"  .env files: {0 if p['no_cwd'] else len(_env_files(p['cwd']))} travel (they hold keys)\n"
        f"  source:     {'stopped, then ' if live else ''}"
        f"{'archived' if p['mapped'] else 'recorded (no mapping)'}; nothing is deleted\n"
        f"{_now_line(p)}"
        f"  {_QUIT}",
        file=out,
    )
    if not apply:
        print(f"  After --apply: {_END_WILL % (host, host)}", file=out)
        print("  (dry-run — use --apply to act)", file=out)
        return 0
    if live and move.remote_kill(cfg, world, p["name"]):
        raise failed(f"cct teleport: could not stop '{p['name']}'")
    try:
        privacy.reset()  # asked again with fresh records right before the first byte leaves
        _refuse_private(cfg, p)
        _copy(cfg, host, p, time.strftime("%Y%m%d-%H%M%S"), out)
        _mark(cfg, world, host, p)
    except BaseException:  # Ctrl-C and OS errors too: the agent must not stay down
        if live:
            rc = move.resume_source(cfg, p["name"])
            print(f"cct teleport: failed; the source was resumed here (rc {rc})", file=out)
        raise
    print(
        f"cct teleport: done. {_QUIT}\nOn {host}, open it in the app with `/resume`, or in a "
        f"terminal:\n  cd {shlex.quote(real)} && claude --desktop --resume {p['uuid']}\n"
        f"Leave the copy on this host closed. Back again: cct teleport {p['name']} --back --apply\n"
        f"{_END_NOW % (host, host)}",
        file=out,
    )
    return 0


def _pane(
    cfg: Config,
    world: World,
    p: dict[str, Any],
    host: str,
    *,
    apply: bool,
    force: bool,
    merge: bool,
    to_cwd: str,
    out: TextIO,
) -> int:
    """The target runs cct: `cct move`, after refusing to replace a diverged transcript there."""
    found = _ssh(
        cfg,
        host,
        f'for f in "$HOME"/.claude*/projects/*/{p["uuid"]}.jsonl; do [ -f "$f" ] && '
        'printf "%s\\n" "$f"; done; true',
    )
    for path in found.splitlines():
        _check_prefix_there(cfg, host, p["jf"], path)
    if apply:
        privacy.reset()
        _refuse_private(cfg, p)
    return move.run(
        cfg, world, [p["name"]], host,
        apply=apply, force=force, merge=merge, to_cwd=to_cwd, mark=True, out=out,
    )  # fmt: skip


def run(
    cfg: Config,
    world: World,
    name: str,
    host: str,
    *,
    apply: bool = False,
    force: bool = False,
    desktop: bool = False,
    merge: bool = False,
    to_cwd: str = "",
    session: str = "",
    no_cwd: bool = False,
    big: bool = False,
    cwd: str = "",
    out: TextIO | None = None,
) -> int:
    """Teleport `name` to `host` (dry run unless `apply`)."""
    out = sys.stdout if out is None else out
    if session and not (_SESSION_ID.fullmatch(session) or _DESKTOP_ID.fullmatch(session)):
        raise usage("cct teleport: --session wants a session uuid or a local_ id")
    if cwd and not os.path.isabs(cwd):
        raise usage("cct teleport: --cwd wants an absolute path")
    p = _plan(cfg, name, session, no_cwd=no_cwd, folder=cwd)
    if not p["mapped"] and (force or world.has_live(name)):
        raise usage("cct teleport: without a mapping there is no --force and no pane of that name")
    target = _probe(cfg, host)
    if p["mapped"] and not desktop and target["system"] != "Darwin" and _has_cct(cfg, host):
        if session or no_cwd:
            raise usage("cct teleport: --session/--no-cwd are for the desktop app (add --desktop)")
        return _pane(
            cfg, world, p, host,
            apply=apply, force=force, merge=merge, to_cwd=to_cwd, out=out,
        )  # fmt: skip
    return _desktop(
        cfg, world, p, host, target,
        apply=apply, force=force, to_cwd=to_cwd, big=big, out=out,
    )  # fmt: skip


def _back_session(cfg: Config, host: str, rec: dict[str, Any], app: str) -> str:
    """The session id the app over there now names for OUR entry (it may have forked one).

    Read as data: only the recorded entry, only its `cliSessionId`, only if it is a uuid.
    """
    old = str(rec["uuid"])
    if not (_INDEX_REL.fullmatch(str(rec["index"])) and rec["session_id"]):
        return old
    q = shlex.quote(f"{app}/{rec['index']}")
    try:
        entry = json.loads(_ssh(cfg, host, f"if [ -f {q} ]; then cat {q}; else echo {{}}; fi"))
    except ValueError:
        return old
    if not isinstance(entry, dict) or entry.get("sessionId") != rec["session_id"]:
        return old
    new = str(entry.get("cliSessionId") or old)
    if not _SESSION_ID.fullmatch(new):
        raise failed(f"cct teleport: the app on {host} names no valid session")
    return new


def _bring_now(
    cfg: Config, host: str, rec: dict[str, Any], stamp: str, out: TextIO, *, apply: bool
) -> None:
    """NOW.md comes home with the session, never over a newer one here."""
    there, here = f"{rec['remote_cwd']}/{_NOW}", os.path.join(str(rec["cwd"]), _NOW)
    if _remote_mtime(cfg, host, there) < 0 or _is_link(cfg, host, there):
        return
    if os.path.islink(here) or (
        os.path.exists(here) and int(os.path.getmtime(here)) > _remote_mtime(cfg, host, there)
    ):
        print(f"cct teleport: kept the newer {here}", file=out)
        return
    print(f"cct teleport: {_NOW} {'comes' if apply else 'would come'} home", file=out)
    if not apply:
        return
    side = here + _SIDE + stamp
    _pull(cfg, host, there, side, is_dir=False)
    if _sha(side) != _remote_file(cfg, host, there)[1]:
        raise failed("cct teleport: NOW.md changed while it was copied; run it again")
    away = os.path.join(cfg.home, _AWAY, stamp)
    privdirs.makedirs(away, 0o700)
    if os.path.exists(here):
        shutil.copy2(here, away)
    os.replace(side, here)


def _bring_tree(
    cfg: Config, host: str, rec: dict[str, Any], stamp: str, out: TextIO, *, apply: bool
) -> None:
    """The folder comes home only while this side's repository is as it was sent."""
    cwd, there = str(rec["cwd"]), str(rec["remote_cwd"])
    if rec["no_cwd"]:
        _bring_now(cfg, host, rec, stamp, out, apply=apply)
        return
    git = _git_state(cwd)
    if (
        git != rec["git"]
        or os.path.isfile(os.path.join(cwd, ".git"))
        or (git and glob.glob(f"{glob.escape(cwd)}/.git/worktrees/*"))
    ):
        print(
            f"cct teleport: the repository in {cwd} changed here (or has linked worktrees): "
            f"the folder is NOT brought back, only the conversation. It is on {host}:{there}",
            file=out,
        )
        return
    for f in _newer(cfg, host, there, cwd, pull=True, exclude=(*_cwd_excludes(), ".git")):
        print(f"cct teleport: kept the newer {cwd}/{f}", file=out)
    if not apply:
        return
    away = os.path.join(cfg.home, _AWAY, stamp)
    privdirs.makedirs(away, 0o700)
    top, aside = os.path.join(cwd, ".git"), f"{cwd}.git{_SIDE}{stamp}"
    moved = bool(git) and bool(
        _ssh(cfg, host, f"[ -d {shlex.quote(there)}/.git ] && echo git; true").strip()
    )
    if moved:  # two repositories are never mixed: this one stands aside (and stays)
        os.rename(top, aside)
    try:
        _pull(
            cfg, host, there, cwd, is_dir=True, backup=os.path.join(away, "cwd"),
            exclude=(*_cwd_excludes(), *(() if moved else (".git",))),
        )  # fmt: skip
    except BaseException:
        if moved:
            if os.path.exists(top):  # half a repository: it stands aside, the good one returns
                os.rename(top, f"{aside}.partial")
                print(f"cct teleport: the half-copied repository is in {aside}.partial", file=out)
            os.rename(aside, top)
            print(f"cct teleport: {top} is the repository as it was", file=out)
        raise
    if moved:
        print(f"cct teleport: the repository as it was is kept in {aside}", file=out)


def _check_mine(cfg: Config, host: str, here: str, there: str, size: int) -> None:
    """This host's transcript, when there is one, is a prefix of the one over there."""
    if os.path.islink(here):
        raise failed(f"cct teleport: {here} is a link; it is not written through")
    if os.path.exists(here):
        n = os.path.getsize(here)
        if n > size or _remote_file(cfg, host, there, head=n)[1] != _sha(here):
            raise _diverged("this host's copy")


def _bring_sides(
    cfg: Config, host: str, rec: dict[str, Any], new: str, stamp: str, out: TextIO
) -> None:
    project = os.path.dirname(str(rec["jf"]))
    for extra in (new, "memory"):
        src = f"{rec['remote_projects']}/{extra}"
        if not _ssh(cfg, host, f"[ -d {shlex.quote(src)} ] && echo dir; true").strip():
            continue
        dst = os.path.join(project, extra)
        privdirs.makedirs(dst, 0o700)
        for f in _newer(cfg, host, src, dst, pull=True, exclude=()):
            print(f"cct teleport: kept the newer {dst}/{f}", file=out)
        away = os.path.join(cfg.home, _AWAY, stamp, extra)
        privdirs.makedirs(os.path.dirname(away), 0o700)
        _pull(cfg, host, src, dst, is_dir=True, backup=away)


def _repoint(cfg: Config, name: str, uuid: str) -> None:
    """Name the session that came home; the one it replaces stays in the history (as resolve)."""
    m = mapping.load(cfg, name) or {}
    stored = str(m.get("uuid") or "")
    if stored == uuid:
        return
    hops = []
    if stored:  # the session being replaced keeps an owner even when no chain leads on from it
        old = transcripts.find_transcript(cfg, stored)
        hop = {
            "uuid": stored,
            "rolled_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "size_hint": os.path.getsize(old) if old else 0,
        }
        hops = [*transcripts.chain_hops(cfg, stored), hop]
    history = transcripts.merge_history(m.get("history"), hops)
    mapping.set_fields(cfg, name, uuid=uuid, history=history, journal_op="repoint")


def back(
    cfg: Config, world: World, name: str, *, apply: bool = False, out: TextIO | None = None
) -> int:
    """Bring a desktop-teleported conversation home, with the turns made over there."""
    out = sys.stdout if out is None else out
    path = _record_path(cfg, name)
    rec = read_json(path)
    if not isinstance(rec, dict):
        raise usage(f"cct teleport: no teleport of '{name}' is recorded here")
    host, uuid = str(rec["host"]), str(rec["uuid"])
    mapped = rec.get("mapped")
    if mapped is not True and mapped is not False:
        raise failed(f"cct teleport: the record {path} does not say whether there was a mapping")
    m = mapping.load_archived(cfg, name) if mapped else {}
    if m is None:
        raise failed(f"cct teleport: the mapping of '{name}' is gone")
    p = {"name": name, "m": m, "cwd": str(rec["cwd"]), "uuid": uuid, "no_cwd": rec["no_cwd"]}
    p["mapped"] = mapped
    _refuse_private(cfg, p)
    target = _probe(cfg, host)
    new = _back_session(cfg, host, rec, _app_dir(target["home"], target["system"]))
    _refuse_foreign_session(cfg, name, new)
    if privacy.is_private(cfg, new):
        raise CctError("cct teleport: refused: private data", EXIT_BLOCKED)
    there = f"{rec['remote_projects']}/{new}.jsonl"
    size, sha = _remote_file(cfg, host, there)
    if size < 0 or _is_link(cfg, host, there):
        raise failed(f"cct teleport: {host}:{there} is not a transcript; nothing was changed")
    here = os.path.join(os.path.dirname(str(rec["jf"])), f"{new}.jsonl")
    if new != uuid and _sha(str(rec["jf"])) != rec["sha256"]:
        raise _diverged("this host's copy")
    _check_mine(cfg, host, here, there, size)
    print(
        f"cct teleport {name} <- {host}\n  session: {new}\n  folder:  {rec['remote_cwd']} -> "
        f"{'not copied' if rec['no_cwd'] else rec['cwd']}",
        file=out,
    )
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if not apply:
        _bring_tree(cfg, host, rec, stamp, out, apply=False)
        print("  (dry-run — use --apply to act)", file=out)
        return 0
    # the transcript first: a bad one must leave the folder here as it was
    side = here + _SIDE + stamp
    _pull(cfg, host, there, side, is_dir=False)
    if _sha(side) != sha:
        raise failed("cct teleport: the transcript changed while it was copied; run it again")
    _check_mine(cfg, host, here, there, size)
    _bring_tree(cfg, host, rec, stamp, out, apply=True)
    _bring_sides(cfg, host, rec, new, stamp, out)
    _check_mine(cfg, host, here, there, size)
    os.replace(side, here)
    if mapped:
        archive.run(cfg, world, [name], restore=True, out=io.StringIO())
        _repoint(cfg, name, new)
    os.replace(path, f"{path}.back-{stamp}")
    open_it = f"resume it with `cct {name}`" if mapped else f"open it in the app (session {new})"
    print(
        f"cct teleport: '{name}' is home; {open_it}. The copy on {host} stays: "
        "leave it closed, or the two go their own ways",
        file=out,
    )
    return 0
