"""`cct gate-route`: tell the owning dev when the merge train turns their PR red (GATEROUTE).

The merge train appends one JSON row per PR per run to the gate results file (format:
reviews/GATE-RESULTS-FORMAT.md). This reads those rows and sends each RED / ERROR to the right
session ONCE, so nobody has to relay "your PR is red" by hand. GitHub checks are not the source
(paused, billing); the train's own verdict is.

  * RED (and DROPPED carrying `failing`) goes to the PR's owner: the row's `owner`, else the
    owners file (`gate-owners.json`: `{"prs": {"923": "dev"}, "branches": {"prefix/": "dev"}}`),
    else cct-gate-master. ERROR is the train failing, not the PR, so it goes to cct-gate-master.
  * Never stale: nothing from before the first real pass (no history replay), nothing older than
    2 h, nothing a later row for the PR overtook (GREEN, MERGED, or another sha).
  * Never revives: an owner that is not running is replaced by the session that spawned it, else
    cct-gate-master; every send is `--on-wake`, so a dormant last resort only gets it parked.
  * One message per (pr, sha, verdict): a new push that is red again is news, a rerun is not.
  * One message per recipient per pass (a digest of up to 10 when there are more), at most
    `--max` (6) messages per recipient per hour, the fallback included; the rest wait (`limited`).
  * An unreachable recipient falls back into cct-gate-master's message with the owner named.
  * A bad results row or owners file is skipped and named once; it never stops the pass.
  * DEFAULT OFF: a real pass needs CCT_GATE_ROUTE=1; `--dry-run` shows what would go and writes
    nothing. It sends messages only: it never merges, bounces labels or touches a PR.

Metric: every decision appends a row to gate-routes.jsonl with `lag_s` = seconds from the
train's verdict to this send (red-to-dev-knows); `--stats` prints sent count, p50 and max lag.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import time
from typing import TYPE_CHECKING, Any

from . import children, messaging
from .errors import CctError, usage
from .jsonio import append_jsonl

if TYPE_CHECKING:
    from typing import TextIO

    from .config import Config
    from .resolve import World

    Item = tuple[dict[str, Any], str, str]  # (results row, its owner, note for the message)

__all__ = ["owners_path", "parse", "results_path", "route", "routes_path", "run", "stats"]

GATE_MASTER = "cct-gate-master"
DEFAULT_MAX = 6
HOUR_S = 3600
MAX_AGE_S = 2 * HOUR_S
DIGEST_MAX = 10
ROUTED = ("RED", "ERROR", "DROPPED")
VERDICTS = (*ROUTED, "GREEN", "MERGED")
DONE = ("sent", "fallback")  # a decision that is final; limited / failed rows retry next pass
USAGE = "usage: cct gate-route [--dry-run] [--max N] [--stats] [--json]  (needs CCT_GATE_ROUTE=1)"


def results_path(cfg: Config) -> str:
    """The train's rows; $CCT_GATE_RESULTS overrides the default."""
    return cfg.env.get("CCT_GATE_RESULTS") or os.path.join(cfg.cct_dir, "gate-results.jsonl")


def routes_path(cfg: Config) -> str:
    """Our own decisions: the dedupe state and the lag metric in one file."""
    return os.path.join(cfg.cct_dir, "gate-routes.jsonl")


def owners_path(cfg: Config) -> str:
    """Optional PR/branch -> session map for rows that carry no `owner`."""
    return os.path.join(cfg.cct_dir, "gate-owners.json")


def _jsonl(path: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    v = json.loads(line)
                except ValueError:
                    continue
                if isinstance(v, dict):
                    out.append(v)
    except OSError:
        pass
    return out


def _key(r: dict[str, Any]) -> str:
    return f"{r.get('pr')}|{r.get('sha')}|{r.get('verdict')}"


def _clean(v: object) -> bool:
    """A non-empty string with no control characters (safe as a session name)."""
    return isinstance(v, str) and bool(v) and v.isprintable()


def _finite(v: object) -> bool:
    if isinstance(v, bool) or not isinstance(v, int | float):
        return False
    try:
        return math.isfinite(v)
    except OverflowError:  # an integer too big for a float
        return False


def _problem(r: object) -> str:
    """Why this results row cannot be used, or ''."""
    if not isinstance(r, dict):
        return "not a JSON object"
    if type(r.get("pr")) is not int or r.get("verdict") not in VERDICTS:
        return "bad pr or verdict"
    if r["verdict"] not in ROUTED:
        return ""
    checks = (
        (_finite(r.get("ts")), "ts is not a finite number"),
        (_clean(r.get("sha")), "bad sha"),
        (isinstance(r.get("failing") or [], list), "failing is not a list"),
        (not r.get("owner") or _clean(r["owner"]), "bad owner"),
    )
    return next((why for ok, why in checks if not ok), "")


def _results(path: str) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    """``(usable rows, [(id, complaint)])`` from the train's file."""
    rows: list[dict[str, Any]] = []
    bad: list[tuple[str, str]] = []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for n, line in enumerate(fh, 1):
                if not line.strip():
                    continue
                try:
                    r = json.loads(line)
                except (ValueError, RecursionError):
                    r = None
                why = _problem(r)
                if why:
                    bad.append((_digest_id(line), f"{path} line {n} skipped: {why}"))
                else:
                    rows.append(r)
    except OSError:
        pass
    return rows, bad


def _digest_id(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def _owners(cfg: Config) -> tuple[dict[str, str], dict[str, str], list[tuple[str, str]]]:
    """``(prs, branches, [(id, complaint)])`` from the hand-written owners file."""
    path = owners_path(cfg)
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except FileNotFoundError:
        return {}, {}, []
    except OSError as e:
        return {}, {}, [(_digest_id(str(e)), f"{path} skipped: {e}")]
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        data = None
    bad = not isinstance(data, dict)
    maps: list[dict[str, str]] = []
    for key in ("prs", "branches"):
        part = {} if not isinstance(data, dict) else data.get(key, {})
        good = {k: v for k, v in part.items() if _clean(v)} if isinstance(part, dict) else {}
        bad = bad or not isinstance(part, dict) or len(good) != len(part)
        maps.append(good)
    note = [(_digest_id(text), f"{path}: unusable entries skipped")] if bad else []
    return maps[0], maps[1], note


def _owner(prs: dict[str, str], branches: dict[str, str], r: dict[str, Any]) -> str:
    if r["verdict"] == "ERROR":
        return GATE_MASTER
    if r.get("owner"):
        return str(r["owner"])
    hit = prs.get(str(r["pr"]))
    if hit:
        return hit
    branch = str(r.get("branch") or "")
    return next((who for p, who in branches.items() if branch.startswith(p)), GATE_MASTER)


def _recipient(cfg: Config, world: World, owner: str) -> tuple[str, str]:
    """``(who to tell, note)``: the running owner, else its running spawner, else gate master."""
    if owner == GATE_MASTER or world.has_live(owner):
        return owner, ""
    boss = children.parent_of(cfg, owner)
    if not boss or not world.has_live(boss):
        boss = GATE_MASTER
    return boss, f" (owner {owner} not running)"


def _text(r: dict[str, Any], note: str = "") -> str:
    fail = ", ".join(str(x) for x in (r.get("failing") or [])[:10])
    line = (
        f"PR #{r['pr']} {r['verdict']} on {r['sha'][:7]}"
        + (f": failing {fail}" if fail else "")
        + (f" (log {r['log']})" if r.get("log") else "")
        + note
    )
    return "".join(c if c.isprintable() else " " for c in line)


def _message(items: list[Item]) -> str:
    lines = [_text(r, note) for r, _owner_name, note in items]
    if len(lines) == 1:
        return "[gate] " + lines[0]
    return f"[gate] {len(lines)} verdicts:\n" + "\n".join(f"- {x}" for x in lines)


def _try_send(cfg: Config, world: World, target: str, text: str) -> bool:
    try:
        # on_wake: a target that stopped since we looked is parked, never revived
        return messaging.send(cfg, world, target, text, on_wake=True) in (0, 5)
    except CctError:
        return False


def _superseded(rows: list[dict[str, Any]]) -> set[int]:
    """Indexes of rows that a LATER row for the same PR made untrue."""
    out: set[int] = set()
    closed: set[int] = set()  # PRs with a later GREEN / MERGED
    shas: dict[int, set[str]] = {}  # PR -> shas of later rows
    for i in range(len(rows) - 1, -1, -1):
        r = rows[i]
        pr, sha = r["pr"], r.get("sha")
        later = shas.setdefault(pr, set())
        if pr in closed or later - {sha}:
            out.add(i)
        if r["verdict"] in ("GREEN", "MERGED"):
            closed.add(pr)
        if _clean(sha):
            later.add(str(sha))
    return out


def _pending(
    rows: list[dict[str, Any]], told: set[str], start: float, now: float
) -> tuple[list[dict[str, Any]], int]:
    """``(rows still worth telling, how many were dropped as stale)``."""
    old = _superseded(rows)
    out: dict[str, dict[str, Any]] = {}
    stale: set[str] = set()
    for i, r in enumerate(rows):
        if r["verdict"] not in ROUTED or _key(r) in told:
            continue
        if r["verdict"] == "DROPPED" and not r.get("failing"):
            continue
        if i in old or r["ts"] < start or now - r["ts"] > MAX_AGE_S:
            stale.add(_key(r))
        else:
            out.setdefault(_key(r), r)
    return list(out.values()), len(stale - set(out))


def _complain(cfg: Config, bad: list[tuple[str, str]], named: set[str], dry_run: bool) -> int:
    """Name each bad input once; return how many were new."""
    new = 0
    for ident, why in bad:
        if ident in named:
            continue
        named.add(ident)
        new += 1
        print(f"cct gate-route: {why}", file=sys.stderr)
        if not dry_run:
            append_jsonl(routes_path(cfg), {"result": "invalid", "id": ident})
    return new


def route(
    cfg: Config,
    world: World,
    *,
    now: float | None = None,
    max_per_target: int = DEFAULT_MAX,
    dry_run: bool = False,
) -> dict[str, int]:
    """One pass over the results file.

    Returns counts: sent, limited, failed, would_send, stale (verdicts) and invalid (inputs).
    """
    now = time.time() if now is None else now
    made = _jsonl(routes_path(cfg))
    start = next((float(m["ts"]) for m in made if m.get("result") == "start"), None)
    if start is None:  # first enable: what is already in the file is history, not news
        start = now
        if not dry_run:
            append_jsonl(routes_path(cfg), {"ts": now, "result": "start"})
    done = [m for m in made if m.get("result") in DONE]
    told = {_key(m) for m in done}
    recent: dict[str, set[float]] = {}  # recipient -> send times (a digest is one message)
    for m in done:
        if now - float(m.get("ts") or 0) < HOUR_S:
            recent.setdefault(str(m.get("target")), set()).add(float(m["ts"]))
    rows, bad = _results(results_path(cfg))
    prs, branches, bad_owners = _owners(cfg)
    counts = {"sent": 0, "limited": 0, "failed": 0, "would_send": 0}
    pending, counts["stale"] = _pending(rows, told, start, now)
    named = {str(m.get("id")) for m in made if m.get("result") == "invalid"}
    counts["invalid"] = _complain(cfg, bad + bad_owners, named, dry_run)

    queue: dict[str, list[Item]] = {GATE_MASTER: []}
    for r in pending:
        owner = _owner(prs, branches, r)
        who, note = _recipient(cfg, world, owner)
        queue.setdefault(who, []).append((r, owner, note))
    # gate master goes last, so that what bounced elsewhere rides in its one message
    for who in sorted(queue, key=lambda w: w == GATE_MASTER):
        items = queue[who]
        if not items:
            continue
        if len(recent.get(who, ())) >= max_per_target:
            counts["limited"] += len(items)
            continue
        batch = items[:DIGEST_MAX]
        counts["limited"] += len(items) - len(batch)
        if dry_run:
            counts["would_send"] += len(batch)
        elif _try_send(cfg, world, who, _message(batch)):
            counts["sent"] += len(batch)
            _record(cfg, who, batch, now)
        elif who == GATE_MASTER:
            counts["failed"] += len(batch)
        else:
            queue[GATE_MASTER] += [(r, o, f" (owner {o} unreachable)") for r, o, _ in batch]
    return counts


def _record(cfg: Config, who: str, batch: list[Item], now: float) -> None:
    for r, _owner_name, note in batch:
        append_jsonl(
            routes_path(cfg),
            {
                "ts": now,
                "pr": r["pr"],
                "sha": r["sha"],
                "verdict": r["verdict"],
                "target": who,
                "result": "fallback" if note else "sent",
                "lag_s": int(now - r["ts"]),
            },
        )


def stats(cfg: Config) -> dict[str, int]:
    """Sent count and red-to-dev lag (seconds) p50 / max over every recorded route."""
    lags = sorted(
        int(m["lag_s"])
        for m in _jsonl(routes_path(cfg))
        if m.get("result") in DONE and "lag_s" in m
    )
    return {
        "sent": len(lags),
        "p50_lag_s": lags[len(lags) // 2] if lags else 0,
        "max_lag_s": lags[-1] if lags else 0,
    }


def parse(argv: list[str]) -> dict[str, Any]:
    """Options for run: dry_run, max, stats, as_json."""
    o: dict[str, Any] = {"dry_run": False, "max": DEFAULT_MAX, "stats": False, "as_json": False}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--dry-run":
            o["dry_run"] = True
        elif a == "--stats":
            o["stats"] = True
        elif a == "--json":
            o["as_json"] = True
        elif a == "--max" and i + 1 < len(argv) and argv[i + 1].isdigit():
            o["max"] = int(argv[i + 1])
            i += 1
        else:
            raise usage(f"cct gate-route: unknown arg '{a}'\n{USAGE}")
        i += 1
    return o


def run(cfg: Config, world: World, opts: dict[str, Any], out: TextIO | None = None) -> int:
    """Dispatch a parsed `cct gate-route`: stats, a dry run, or (opt-in) a real pass."""
    out = sys.stdout if out is None else out
    if opts["stats"]:
        print(json.dumps(stats(cfg)) if opts["as_json"] else _fmt(stats(cfg)), file=out)
        return 0
    if not opts["dry_run"] and cfg.env.get("CCT_GATE_ROUTE") != "1":
        print("cct gate-route: off (set CCT_GATE_ROUTE=1, or use --dry-run to look)", file=out)
        return 0
    counts = route(cfg, world, max_per_target=opts["max"], dry_run=opts["dry_run"])
    print(json.dumps(counts) if opts["as_json"] else _fmt(counts), file=out)
    return 0


def _fmt(d: dict[str, int]) -> str:
    return " ".join(f"{k}={v}" for k, v in d.items())
