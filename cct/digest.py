"""cct-11 — the daily state-of-the-world digest: ONE short plain-English page per day for USER.

Per fleet: what got DONE, what is IN FLIGHT, what NEEDS USER (with age). Sources are the stores
the rest of cct already reads (fleet reports, tasks, agent status, open inbox items) plus `gh`
for merged PRs. Written to `<cct_dir>/digests/YYYY-MM-DD.md`; `--post` also drops ONE `fyi`
item in the dash inbox (the file attached, so the dash links it). Dash inbox only: no Telegram,
no email. `--timer on` installs an opt-in systemd USER timer (13:30 Berlin), like cct-outbox.

ADHD rules: short bullets, no em-dashes, no dollar signs (cost never appears), a list longer
than its cap ends in "+N more"; fleets with the most open asks come first.
"""

from __future__ import annotations

import contextlib
import glob
import json
import math
import os
import re
import shlex
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import db, dbstatus, fleetreport, items, outboxtimer, privacy, privdirs, tasks
from . import mapping as mapping_mod
from .errors import CctError
from .jsonio import read_json
from .version import entry_argv

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

SERVICE = "cct-digest.service"
TIMER = "cct-digest.timer"
SENDER = "cct-digest"
MAX_ROWS = 8  # merged PRs and USER asks
TOP = {"needs": 10, "done": 8, "flight": 8}  # rows in the TOP block
TOP_LINE = 80  # chars of an item in the TOP block (the inbox item must stay short)
DIVIDER = "\n---\n"
CAPS = {"NEEDS HUMAN": 8, "DONE": 6, "IN FLIGHT": 4}
LINE_MAX = 140
DEFAULT_REPOS = ""  # no GitHub section unless CCT_DIGEST_REPOS names a repo
_STAMP = re.compile(r"(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}):(\d{2}):(\d{2})Z)?$")


def digest_dir(cfg: Config) -> str:
    """Where the daily pages live."""
    return os.path.join(cfg.cct_dir, "digests")


def _tz(cfg: Config) -> ZoneInfo | timezone:
    """Berlin by default (CCT_DIGEST_TZ overrides); UTC when the zone is unknown here."""
    try:
        return ZoneInfo(cfg.env.get("CCT_DIGEST_TZ") or "Europe/Berlin")
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return timezone.utc


def _epoch(stamp: Any) -> float | None:
    """Epoch seconds of a `YYYY-MM-DD` or `YYYY-MM-DDTHH:MM:SSZ` stamp, else None."""
    m = _STAMP.match(str(stamp or ""))
    if not m:
        return None
    y, mo, d, hh, mm, ss = (int(g or 0) for g in m.groups())
    try:
        return datetime(y, mo, d, hh, mm, ss, tzinfo=timezone.utc).timestamp()
    except ValueError:  # impossible calendar date or clock time
        return None


def _age(stamp: Any, now: float) -> str:
    """Compact age (3d / 5h / 12m) of a stamp, '' when it has none or is unreadable."""
    then = _epoch(stamp)
    if then is None:
        return ""
    s = max(0, int(now - then))
    for unit, div in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= div:
            return f"{s // div}{unit}"
    return "0m"


def clean(text: Any, limit: int = LINE_MAX) -> str:
    """One plain line: no dashes-as-prose, no dollar signs, no newlines, clipped."""
    out = " ".join(str(text or "").replace("\u2014", "-").replace("\u2013", "-").split())
    out = out.replace("$", "")
    return out if len(out) <= limit else out[: limit - 3].rstrip() + "..."


class _Fleet:
    """The three lists one fleet's section prints."""

    def __init__(self) -> None:
        self.done: list[str] = []
        self.flight: list[str] = []
        self.needs: list[tuple[float, str, str]] = []  # (since epoch or inf, text, age)


def _fleet_names(cfg: Config) -> list[str]:
    """Every fleet that has a report card (DB when that store is on, else the files)."""
    if db.enabled(cfg, "fleet_reports"):
        with contextlib.closing(db.open_read(cfg)) as con:
            return [r[0] for r in con.execute("SELECT fleet FROM fleet_reports ORDER BY fleet")]
    return sorted(
        os.path.basename(p)[: -len(".json")]
        for p in glob.glob(os.path.join(cfg.fleet_report_dir, "*.json"))
    )


def _read_report(cfg: Config, fleet: str) -> dict[str, Any]:
    rep, _warn = fleetreport.show(cfg, fleet)
    return rep or {}


_TICKET = re.compile(
    r"\bPR\s+(?:[\w.-]+\s+)?#\d+|[\w.-]*#\d+|\b(?:cct|rmt|pr|issue)-\d+\b|\btask\s+[\w-]*\d+\b",
    re.IGNORECASE,
)
_PREFIX = re.compile(r"^(?:[\w.-]+(?:\([^)]*\))?!?:\s+)+")


def plain(text: Any) -> str:
    """One short everyday sentence for USER: no PR numbers, task ids or `fix:` prefixes."""
    t = _TICKET.sub("", str(text or ""))
    t = re.sub(r"\(\s*\)|\s{2,}", " ", t).strip(" -:,;")
    t = _PREFIX.sub("", t).strip(" -:,;")
    t = re.split(r"(?<=[.!?])\s", t, maxsplit=1)[0].rstrip(".")
    t = clean(t)
    return t[:1].upper() + t[1:]


def _add_report(box: _Fleet, rep: dict[str, Any], since: float, now: float) -> None:
    """Fold one fleet card in: done roadmap rows (recent), active rows, lanes, cooking, needs."""
    for r in rep.get("roadmap") or []:
        if r.get("state") == "done":
            at = _epoch(r.get("since"))
            if at is not None and at >= since:
                box.done.append(plain(r.get("item")))
        elif r.get("state") == "active":
            box.flight.append(f"roadmap: {clean(r.get('item'))}")
    for lane in rep.get("lanes") or []:
        box.flight.append(f"lane {clean(lane.get('lane'), 40)}: {clean(lane.get('doing'))}")
    if rep.get("cooking"):
        box.flight.insert(0, f"cooking: {clean(rep['cooking'])}")  # the headline line leads
    for n in rep.get("needs_human") or []:
        age = _age(n.get("since"), now)
        at = _epoch(n.get("since"))
        box.needs.append((math.inf if at is None else at, clean(n.get("item")), age))


def _add_tasks(cfg: Config, boxes: dict[str, _Fleet], since: float) -> None:
    """Done tasks closed in the window; open work that is moving."""
    for t in tasks.rows(cfg):
        key = str(t.get("fleet") or t.get("project") or "other")
        if privacy.is_private_fleet(cfg, key):  # a private fleet's task titles are not copied
            continue
        box = boxes.setdefault(key, _Fleet())
        line = f"task {t.get('id')}: {clean(t.get('title'))}"
        if t.get("status") == "done":
            at = _epoch(t.get("closed_at"))
            if at is not None and at >= since:
                box.done.append(plain(t.get("title")))
        elif t.get("status") in ("in_progress", "review", "claimed"):
            box.flight.append(f"{line} [{t['status']}]")


def _agent_records(cfg: Config) -> list[dict[str, Any]]:
    recs = None
    if db.enabled(cfg, "agent_status"):
        try:
            recs = dbstatus.records(cfg)
        except (OSError, CctError, sqlite3.Error, ValueError, KeyError, TypeError) as e:
            dbstatus.warn(e)
    if recs is None:
        recs = [
            r
            for p in sorted(glob.glob(os.path.join(cfg.status_dir, "*.json")))
            if isinstance(r := read_json(p), dict)
        ]
    return recs


def _add_agents(cfg: Config, boxes: dict[str, _Fleet], since: float) -> None:
    """Live agents' cooking line (their current task), for those that wrote it in the window."""
    for rec in _agent_records(cfg):
        name = str(rec.get("session_name") or "")
        at = _epoch(rec.get("updated_at"))
        if not name or not rec.get("task") or at is None or at < since:
            continue
        fleet = str((mapping_mod.load_listing(cfg, name) or {}).get("fleet") or "") or "unsorted"
        line = (
            f"{name}: private ({clean(rec.get('state'), 20) or 'state unknown'})"
            if privacy.is_private(cfg, name)
            else f"{name}: {clean(rec['task'])}"
        )
        boxes.setdefault(fleet, _Fleet()).flight.append(line)


def _add_items(cfg: Config, boxes: dict[str, _Fleet], now: float) -> None:
    """Open inbox items that wait for USER (q / review / hard), oldest first, with age."""
    for it in items.rows(cfg):
        if it.get("kind") == "fyi" or it.get("from") == SENDER:
            continue
        age = _age(it.get("ts"), now)
        fleet = str(it.get("fleet") or "") or "unsorted"
        body = privacy.STUB if privacy.is_private_fleet(cfg, fleet) else clean(it.get("text"))
        text = f"{str(it.get('kind')).upper()} from {it.get('from')}: {body}"
        at = _epoch(it.get("ts"))
        boxes.setdefault(fleet, _Fleet()).needs.append((math.inf if at is None else at, text, age))


def merged_prs(cfg: Config, since: float) -> list[str] | None:
    """`#N title` lines of PRs merged since `since`, per repo; None when gh cannot answer."""
    repos = (cfg.env.get("CCT_DIGEST_REPOS") or DEFAULT_REPOS).split(",")
    gh = shlex.split(cfg.env.get("CCT_GH") or "gh")
    day = time.strftime("%Y-%m-%d", time.gmtime(since))
    out: list[str] = []
    for repo in (r.strip() for r in repos if r.strip()):
        argv = [
            *gh,
            "pr",
            "list",
            "--repo",
            repo,
            "--state",
            "merged",
            "--search",
            f"merged:>={day}",
            "--limit",
            "100",
            "--json",
            "number,title,mergedAt",
        ]
        try:
            r = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=30)
            rows = json.loads(r.stdout) if r.returncode == 0 else None
        except (OSError, subprocess.SubprocessError, ValueError):
            rows = None
        if not isinstance(rows, list):
            return None
        for p in sorted(rows, key=lambda x: str(x.get("mergedAt"))):
            at = _epoch(p.get("mergedAt"))
            if at is not None and at >= since:
                out.append(plain(p.get("title")))
    return out


def _bullets(rows: list[str], cap: int = MAX_ROWS) -> list[str]:
    shown = [f"- {r}" for r in rows[:cap]]
    if len(rows) > cap:
        shown.append(f"- +{len(rows) - cap} more")
    return shown


def build(cfg: Config, now: float, hours: int = 24) -> tuple[str, dict[str, int]]:
    """The page text and its counts {done, flight, needs}."""
    since = now - hours * 3600
    boxes: dict[str, _Fleet] = {}
    for fleet in _fleet_names(cfg):
        if privacy.is_private_fleet(cfg, fleet):  # its card is agent-written text: name only
            boxes.setdefault(fleet, _Fleet()).flight.append("private fleet: content not shown")
            continue
        _add_report(boxes.setdefault(fleet, _Fleet()), _read_report(cfg, fleet), since, now)
    _add_tasks(cfg, boxes, since)
    _add_agents(cfg, boxes, since)
    _add_items(cfg, boxes, now)
    prs = merged_prs(cfg, since)
    counts = {
        "done": sum(len(b.done) for b in boxes.values()) + len(prs or []),
        "flight": sum(len(b.flight) for b in boxes.values()),
        "needs": sum(len(b.needs) for b in boxes.values()),
    }
    for box in boxes.values():
        box.needs.sort(key=lambda n: n[0])  # oldest first, unknown ages last
    local = datetime.fromtimestamp(now, _tz(cfg))
    lines = [
        f"# Digest {local:%Y-%m-%d}",
        f"Last {hours}h, built {local:%H:%M}. "
        f"{counts['needs']} need you, {counts['done']} done, {counts['flight']} in flight.",
        *_top(boxes, prs),
        DIVIDER.strip("\n"),
        "# Detail by fleet",
    ]
    lines += ["", "## Merged PRs", *_bullets(prs)] if prs else []
    if prs is None:
        lines += ["", "## Merged PRs", "- not checked (gh gave no answer)"]
    for fleet in sorted(boxes, key=lambda f: (-len(boxes[f].needs), f)):
        box = boxes[fleet]
        parts = (
            ("NEEDS HUMAN", [f"{t}" + (f" ({a})" if a else "") for _e, t, a in box.needs]),
            ("DONE", box.done),
            ("IN FLIGHT", box.flight),
        )
        if not any(rows for _t, rows in parts):
            continue
        lines += ["", f"## {fleet}"]
        for head, rows in parts:
            if rows:
                lines += [f"**{head}**", *_bullets(rows, CAPS[head])]
    return "\n".join(lines) + "\n", counts


def _top(boxes: dict[str, _Fleet], prs: list[str] | None) -> list[str]:
    """The TOP block: the oldest asks, the newest wins, one line per busy fleet."""
    asks = sorted(
        (n[0], fleet, n) for fleet, b in boxes.items() for n in b.needs
    )  # (epoch, fleet, row): oldest first, ties by fleet
    wins = [f"{fleet}: {d}" for fleet in sorted(boxes) for d in boxes[fleet].done] + list(prs or [])
    busy = sorted((f for f in boxes if boxes[f].flight), key=lambda f: (-len(boxes[f].flight), f))
    out = ["## Needs you"]
    out += [
        f"- {clean(f'{fleet}: {n[1]}', TOP_LINE)}" + (f" ({n[2]})" if n[2] else "")
        for _e, fleet, n in asks[: TOP["needs"]]
    ] or ["- nothing"]
    out += ["## Done since yesterday"]
    out += [f"- {clean(w, TOP_LINE)}" for w in wins[: TOP["done"]]] or ["- nothing"]
    out += ["## In flight"]
    for fleet in busy[: TOP["flight"]]:
        rows = boxes[fleet].flight
        more = f" (+{len(rows) - 1} more)" if len(rows) > 1 else ""
        out.append(f"- {clean(f'{fleet}: {rows[0]}', TOP_LINE)}{more}")
    return out if busy else [*out, "- nothing"]


def top(text: str) -> str:
    """The TOP block of a digest page (everything above the divider)."""
    return text.split(DIVIDER, 1)[0].rstrip("\n") + "\n"


def write(cfg: Config, now: float, text: str) -> str:
    """Write today's page (atomic enough: tmp + rename); return its path."""
    d = digest_dir(cfg)
    privdirs.makedirs(d)
    path = os.path.join(d, f"{datetime.fromtimestamp(now, _tz(cfg)):%Y-%m-%d}.md")
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)
    return path


def post(cfg: Config, world: World, path: str) -> str | None:
    """One `fyi` item for the dash inbox: the TOP block, page attached; None if posted today."""
    head = f"# Digest {os.path.basename(path)[: -len('.md')]}"
    if any(
        str(r.get("text")).startswith(head) for r in items.rows(cfg, name=SENDER, open_only=False)
    ):
        return None
    with open(path, encoding="utf-8") as fh:
        text = top(fh.read())
    rec = items.post(cfg, world, "fyi", text, artifacts=[path], sender=SENDER, clip=True)
    return str(rec["id"])


def unit_texts(cfg: Config) -> tuple[str, str]:
    """(service, timer) unit texts: `cct digest --post --quiet` daily at 13:30 Berlin."""
    exe = shlex.join(entry_argv())
    env = f"Environment=CCT_DIR={cfg.cct_dir}\n" if cfg.env.get("CCT_DIR") else ""
    service = (
        "[Unit]\nDescription=cct: write the daily digest\n\n"
        f"[Service]\nType=oneshot\n{env}ExecStart={exe} digest --post --quiet\n"
    )
    timer = (
        "[Unit]\nDescription=cct: daily digest at 13:30 Berlin\n\n"
        "[Timer]\nOnCalendar=*-*-* 13:30:00 Europe/Berlin\nPersistent=true\n\n"
        "[Install]\nWantedBy=timers.target\n"
    )
    return service, timer


def install(cfg: Config) -> int:
    """Write the digest units and enable the timer; 0 on success."""
    d = outboxtimer.unit_dir(cfg)
    privdirs.makedirs(d)
    for name, text in zip((SERVICE, TIMER), unit_texts(cfg), strict=True):
        with open(os.path.join(d, name), "w", encoding="utf-8") as fh:
            fh.write(text)
    if outboxtimer.systemctl(cfg, "daemon-reload") or outboxtimer.systemctl(
        cfg, "enable", "--now", TIMER
    ):
        return 1
    return 0


def remove(cfg: Config) -> int:
    """Disable the timer and delete the units; 0 always (absent is fine)."""
    outboxtimer.systemctl(cfg, "disable", "--now", TIMER)
    for name in (SERVICE, TIMER):
        with contextlib.suppress(OSError):
            os.unlink(os.path.join(outboxtimer.unit_dir(cfg), name))
    outboxtimer.systemctl(cfg, "daemon-reload")
    return 0
