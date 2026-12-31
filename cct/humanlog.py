"""`cct human-log`: WHEN the human typed to which agent, with no text and no lengths.

Rows `{ts, agent, host, source, origin, fleet, org}` for each message the human sent to an agent
living on THIS host (run it per host; nothing here shells out to another one):

* pane        a human turn in the agent's transcript (typed or pasted into the pane)
* dash        the dashboard's send log (`dash-sends.jsonl`, rc 0 only)
* send-human  a bus record sent from the human's origin that no dash record explains (the CLI)
* relay       a transcript turn labelled `[From <human> via <relay>]`

The human/agent split is the chat-history-extract.py rule: a `[from <agent>]` line, a relay tag,
a system notice or a tool result is agent traffic. Labelled `[from <human>@...]` turns are NOT read
from the transcript (the bus/dash records already carry them), so nothing is counted twice.
A turn copied into a fork is counted once, for the first transcript that holds its uuid.

ORIGIN says whose traffic a row is, decided per TARGET agent from what cct itself records, never
from a name pattern: `bench` = the agent's fleet is a bench sub-fleet (kind=bench in the org
registry); `harness` = the agent is (or was) time-boxed by a TTL, i.e. a throwaway test/rig agent;
everything else is `human`. Rows of the other origins are left out unless `all_origins` is set.
`fleet` and `org` come from the agent's mapping and the central registry on this host.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
from typing import TYPE_CHECKING, Any

from . import bus, mapping, orgs, privdirs, transcripts, ttl
from .display import DEFAULT_HUMAN, human_labels, human_name, label_pattern

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .config import Config

__all__ = ["pane_source", "rows", "valid_iso"]

_FROM = re.compile(r"^\s*\[from ([^\]\s]+)", re.IGNORECASE)
_AGENT_TAG = re.compile(r"^\s*\[(cct-[a-z0-9-]+|[a-z0-9]+(?:-[a-z0-9]+)+)\]\s")


def _human_res(human: str) -> tuple[re.Pattern[str], re.Pattern[str]]:
    """(relay, legacy-agent-tag) patterns for the human's label and its old ones."""
    who = label_pattern(human)
    return (
        re.compile(rf"^\s*\[from {who} via ", re.IGNORECASE),
        re.compile(
            rf"^\s*\[(?![Ff]rom {who})([^\]]*(?:→|->|heartbeat|review|kickoff|manager)[^\]]*)\]",
            re.IGNORECASE,
        ),
    )


_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
_PASTE = re.compile(r"^\s*<pasted_content[^>]*>\s*(.*?)\s*</pasted_content[^>]*>\s*$", re.DOTALL)
_SKIP = (
    "<task-notification>",
    "This session is being continued from a previous conversation",
    "<local-command-stdout>",
    "<local-command-stderr>",
    "<local-command-caveat>",
    "[Request interrupted by user",
    "Caveat: The messages below were generated",
)
DASH_WINDOW_S = 30.0  # a bus send and its dash record are the same message within this


def _epoch(ts: str) -> float:
    try:
        return dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def valid_iso(value: str) -> bool:
    """True for a timestamp `rows` can read (the date alone is fine)."""
    return _epoch(value) > 0


def _iso(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(x.get("text", ""))
            for x in content
            if isinstance(x, dict) and x.get("type") == "text"
        )
    return ""


def pane_source(raw: str, human: str = DEFAULT_HUMAN) -> str:
    """'pane' / 'relay' for a human turn, '' for anything that is not the human typing."""
    t = _REMINDER.sub("", raw).strip()
    if not t or t.startswith(_SKIP):
        return ""
    m = _PASTE.match(t)
    inner = m.group(1) if m else t
    relay, legacy = _human_res(human)
    if relay.match(inner):
        return "relay"
    if _FROM.match(inner) or _AGENT_TAG.match(inner) or legacy.match(inner):
        return ""  # labelled traffic: an agent, or a <human>@ send counted from the bus
    return "pane"


_CACHE_VERSION = 1
_HEAD = (
    256  # bytes fingerprinting a file's start: a rewritten file (same or larger size) is re-read
)


def _cache_path(cfg: Config) -> str:
    return os.path.join(cfg.cct_dir, "humanlog-cache.json")


def _load_cache(path: str, human: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        if d.get("v") == _CACHE_VERSION and d.get("human") == human:
            return dict(d["files"])
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        pass
    return {}


def _save_cache(path: str, human: str, files: dict[str, Any]) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        privdirs.makedirs(os.path.dirname(path))
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"v": _CACHE_VERSION, "human": human, "files": files}, fh)
        os.replace(tmp, path)
    except OSError:
        pass  # a cache is an optimisation: never fail the command over it


def _parse_line(line: str, human: str) -> tuple[float, str, str] | None:
    """(ts, source, uuid) of a human turn line, else None."""
    if '"type":"user"' not in line.replace('"type": "user"', '"type":"user"'):
        return None
    try:
        r = json.loads(line)
    except ValueError:
        return None
    if r.get("type") != "user" or r.get("isMeta") or r.get("isCompactSummary"):
        return None
    if r.get("toolUseResult") is not None:
        return None
    ts = _epoch(str(r.get("timestamp") or ""))
    if not ts:
        return None
    src = pane_source(_text((r.get("message") or {}).get("content")), human)
    return (ts, src, str(r.get("uuid") or "")) if src else None


def _scan(path: str, ent: dict[str, Any] | None, human: str) -> dict[str, Any] | None:
    """The cache entry for `path`, or None when it cannot be opened.

    Reuses `ent` when unchanged, reads only the appended tail when the file grew (transcripts
    are append-only), and reads it all when it shrank or was rewritten.
    """
    try:
        st = os.stat(path)
        fh = open(path, "rb")  # noqa: SIM115
    except OSError:
        return None
    with fh:
        head = fh.read(_HEAD).hex()
        off, rows = 0, []
        if ent and ent["head"] == head[: len(ent["head"])] and ent["off"] <= st.st_size:
            off, rows = ent["off"], list(ent["rows"])
            if st.st_size == off:
                return {**ent, "mtime": st.st_mtime}
        fh.seek(off)
        data = fh.read()
    cut = data.rfind(b"\n") + 1
    tail = data[cut:]
    if tail:  # an unterminated last line counts once it is whole JSON; else wait for its newline
        try:
            json.loads(tail)
            cut = len(data)
        except ValueError:
            pass
    for raw in data[:cut].decode("utf-8", errors="replace").splitlines():
        row = _parse_line(raw, human)
        if row:
            rows.append(list(row))
    return {"off": off + cut, "mtime": st.st_mtime, "head": head, "rows": rows}


def _transcript_rows(
    entry: dict[str, Any] | None, since: float, until: float, seen: set[str]
) -> Iterator[tuple[float, str]]:
    for ts, src, uid in (entry or {}).get("rows", ()):
        if uid and uid in seen:
            continue
        if uid:
            seen.add(uid)  # even outside the window: a fork's copy must not count again
        if since <= ts <= until:
            yield ts, src


def _dash_sends(cfg: Config, since: float, until: float) -> list[tuple[float, str]]:
    out: list[tuple[float, str]] = []
    p = cfg.env.get("CCT_DASH_SENDLOG") or os.path.expanduser("~/.cct/dash-sends.jsonl")
    try:
        lines = open(p, encoding="utf-8").read().splitlines()  # noqa: SIM115
    except OSError:
        return out
    for ln in lines:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        ts = float(r.get("ts") or 0)
        if r.get("rc") == 0 and since <= ts <= until and r.get("name"):
            out.append((ts, str(r["name"]).rpartition(":")[2]))
    return out


def _bus_human_sends(cfg: Config, since: float, until: float) -> list[tuple[float, str]]:
    out: list[tuple[float, str]] = []
    names = human_labels(cfg)
    lines: list[str] = []
    with bus.open_generations(cfg) as files:  # X38: the window may start before a rotation
        for _path, fh in files:
            if os.fstat(fh.fileno()).st_mtime >= since:
                lines += fh.read().decode("utf-8", "replace").splitlines()
    for ln in lines:
        if '"from"' not in ln or not any(n in ln for n in names):
            continue
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        frm = str(r.get("from") or "")
        ts = _epoch(str(r.get("ts") or ""))
        if frm.partition("@")[0] in names and r.get("to") and since <= ts <= until:
            if str(r.get("kind") or "") in ("send-outcome", "org"):
                continue
            out.append((ts, str(r["to"])))
    return out


def _origin(fleet: str, name: str, bench: set[str], boxed: set[str]) -> str:
    if fleet and fleet in bench:
        return "bench"
    return "harness" if name in boxed else "human"


def _candidates(
    cfg: Config, local: dict[str, Any], lo: float, fleet: str, cap: int
) -> list[tuple[str, str]]:
    """(agent, transcript path) of the claude agents worth reading, by name; newest `cap` only."""
    cands: list[tuple[float, str, str]] = []
    # One directory listing per projects tree for the whole roster (a miss is final inside it),
    # not one glob per agent: 647 locates were 4.3 of 4.8 CPU-s of a warm run.
    with transcripts.scan_once(cfg):
        for name, m in local.items():
            if not m or (m.get("engine") or "claude") != "claude":
                continue
            if fleet and m.get("fleet") != fleet:
                continue
            path = transcripts.locate(cfg, m)
            mtime = os.stat(path).st_mtime if path else 0.0
            if path and mtime >= lo:
                cands.append((mtime, name, path))
    if cap:
        cands = sorted(cands, reverse=True)[:cap]
    return [(n, p) for _mt, n, p in sorted(cands, key=lambda c: c[1])]


def rows(
    cfg: Config,
    since: str = "",
    until: str = "",
    *,
    all_origins: bool = False,
    fleet: str = "",
    max_transcripts: int = 0,
) -> list[dict[str, Any]]:
    """Every human message to a local agent inside [since, until], oldest first.

    Messages to bench / harness agents are left out unless `all_origins` (see ORIGIN above).
    `fleet` keeps one fleet's agents and never reads another's transcript; `max_transcripts`
    reads only the newest N transcripts (by mtime): the cheap shape the fleet view needs.
    """
    lo = _epoch(since) if since else 0.0
    hi = _epoch(until) if until else float("inf")
    host = cfg.host_label
    local = mapping.load_all_listing(cfg)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    kinds = orgs.fleet_links(cfg)[1]
    bench = {f for f, k in kinds.items() if k == "bench"}
    boxed = ttl.timeboxed(cfg)
    org_of: dict[str, str] = {}

    def meta(agent: str) -> dict[str, str]:
        fleet = str((local.get(agent) or {}).get("fleet") or "")
        if fleet not in org_of:
            org_of[fleet] = (orgs.org_of_fleet(cfg, fleet) if fleet else "") or ""
        return {
            "origin": _origin(fleet, agent, bench, boxed),
            "fleet": fleet,
            "org": org_of[fleet],
        }

    human = human_name(cfg)
    cpath = _cache_path(cfg)
    cache = _load_cache(cpath, human)
    dirty = False
    for name, path in _candidates(cfg, local, lo, fleet, max_transcripts):
        old = cache.get(path)
        ent = _scan(path, old, human)
        if ent is not None and ent is not old and (old is None or ent["off"] != old["off"]):
            cache[path], dirty = ent, True
        out.extend(
            {"ts": _iso(ts), "agent": name, "host": host, "source": src, **meta(name)}
            for ts, src in _transcript_rows(ent, lo, hi, seen)
        )
    if dirty:
        _save_cache(cpath, human, {p: e for p, e in cache.items() if os.path.exists(p)})
    if fleet:  # the dash / bus sources below only count this fleet's agents
        local = {n: m for n, m in local.items() if (m or {}).get("fleet") == fleet}
    dash = _dash_sends(cfg, lo, hi)
    for ts, agent in dash:
        if agent in local:
            out.append(
                {"ts": _iso(ts), "agent": agent, "host": host, "source": "dash", **meta(agent)}
            )
    for ts, agent in _bus_human_sends(cfg, lo, hi):
        if agent not in local or any(a == agent and abs(t - ts) <= DASH_WINDOW_S for t, a in dash):
            continue
        out.append(
            {"ts": _iso(ts), "agent": agent, "host": host, "source": "send-human", **meta(agent)}
        )
    if not all_origins:
        out = [r for r in out if r["origin"] == "human"]
    out.sort(key=lambda r: (r["ts"], r["agent"]))
    return out
