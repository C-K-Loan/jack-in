"""`cct fleet-report view|split|tmux-keys`: the fleet report inside the terminal (Alt+R).

One source of truth: the card comes from `fleetreport.show` (the same central-DB-or-file read the
dash uses) and USER's last messages from `humanlog.rows`; nothing here parses markdown. The layout
follows the dash's Fleet report: cooking, needs from USER (with age), roadmap active then done,
last messages from USER. ANSI colour and box headings, wrapped to the terminal width so it reads on
a phone over ssh. Switchable off with CCT_FLEET_VIEW=off. The key bindings are a cct-owned snippet
that is only ever written to the file the user's tmux.conf is told to source (a backup first).
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import textwrap
import time
import urllib.request
from typing import TYPE_CHECKING, Any, TextIO

from . import callview, errlog, fleetreport, humanlog, privacy, privdirs
from . import fvwviewer as viewer
from . import mapping as mapping_mod
from .errors import EXIT_FAILED, usage
from .jsonio import read_json, write_json_atomic

if TYPE_CHECKING:
    from .config import Config
    from .fvwviewer import Source
    from .tmuxctl import Tmux

__all__ = [
    "age",
    "build",
    "install_keys",
    "keys_snippet",
    "pane_fleet",
    "render",
    "run",
    "spawn_warm",
    "split",
    "warm",
]

_USER_WINDOW = 3 * 86400.0  # how far back "last messages from USER" looks
_USER_ROWS = 8
_FALLBACK_TRANSCRIPTS = 30  # no dash: read only this fleet's newest N transcripts
_WARM_EVERY = 60.0  # a fleet's cache is warmed by focus events at most this often
_FORCE_DEBOUNCE = 5.0
_WARM_SECS = 2  # a warm-up that has not finished by now is abandoned
_NO_FLEET = "this agent has no fleet"
_C = {"b": "1", "dim": "2", "red": "31", "grn": "32", "yel": "33", "cyn": "36", "mag": "35"}
_STATE_ORDER = ("active", "blocked", "queued")
_MARK = {"active": ("▶", "grn"), "blocked": ("■", "red"), "queued": ("○", "dim")}


def enabled(cfg: Config) -> bool:
    return (cfg.env.get("CCT_FLEET_VIEW") or "").strip().lower() != "off"


def age(ts: object, now: float) -> str:
    """'5m' / '3h' / '2d' since an ISO stamp; '' when it does not parse."""
    from .transcripts import iso_epoch

    t = iso_epoch(ts)
    if t is None:
        return ""
    secs = max(0, int(now - t))
    if secs < 3600:
        return f"{secs // 60}m"
    if secs < 86400:
        return f"{secs // 3600}h"
    return f"{secs // 86400}d"


def pane_fleet(cfg: Config, tmux: Tmux, pane: str) -> str:
    """The fleet of the agent in `pane`: its `@fleet` option, else its mapping's fleet."""
    r = tmux.run("display-message", "-p", "-t", pane, "#{@fleet}\t#{session_name}")
    fleet, _, session = (r.stdout.rstrip("\n") if r.returncode == 0 else "").partition("\t")
    if fleet:
        return fleet
    return str((mapping_mod.load_listing(cfg, session) or {}).get("fleet") or "") if session else ""


def _row_fleet(cfg: Config, row: dict[str, Any]) -> str:
    """The fleet of a dash row: the one the dash reports (its own host's mapping), else ours."""
    if "fleet" in row:
        return str(row["fleet"] or "")
    return str((mapping_mod.load_listing(cfg, str(row.get("agent"))) or {}).get("fleet") or "")


def _ssh_hostname(alias: str) -> str:
    """The HostName `ssh -G <alias>` resolves (the alias itself when ssh can't say)."""
    try:
        out = subprocess.run(
            ["ssh", "-G", alias], capture_output=True, text=True, timeout=2, check=False
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return alias
    found = [ln[9:].strip() for ln in out.splitlines() if ln.startswith("hostname ")]
    return (found or [""])[0] or alias


def dash_url(cfg: Config) -> str:
    """Where the dash answers: `CCT_DASH_URL`, else the host in `CCT_DASH_HOST`, else this host.

    `CCT_DASH_HOST` is an ssh alias from the hosts registry (port 8765). Both keys can live in
    ~/.cct/config, which a tmux restart or a non-tmux shell does not lose.
    """
    url = cfg.env.get("CCT_DASH_URL")
    host = (cfg.env.get("CCT_DASH_HOST") or "").strip()
    if not url and host:
        url = f"http://{_ssh_hostname(host)}:8765"
    return (url or "http://127.0.0.1:8765").rstrip("/")


def dash_user(cfg: Config, fleet: str) -> list[dict[str, Any]] | None:
    """USER's last messages for `fleet` as the dash built them (his text + first reply).

    None when the dash is down or slow (the caller falls back to human-log rows); [] when it
    answered and has nothing for this fleet: that is final, no scan follows.
    """
    url = dash_url(cfg) + "/api/human-last"
    try:
        with urllib.request.urlopen(url, timeout=1) as r:  # noqa: S310 — the dash URL
            rows = json.load(r).get("rows") or []
    except (OSError, ValueError, AttributeError):
        return None
    mine = [
        r for r in rows if isinstance(r, dict) and r.get("text") and _row_fleet(cfg, r) == fleet
    ]
    return mine[:_USER_ROWS]


def build(cfg: Config, fleet: str, now: float) -> dict[str, Any]:
    """The data behind the view: the card (None = no report) plus USER's recent messages."""
    rep, _warnings = fleetreport.show(cfg, fleet)
    user = dash_user(cfg, fleet)
    source = "dash" if user is not None else "fallback"
    if user is None:  # no dash: agent / age / source rows from this fleet's newest transcripts
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - _USER_WINDOW))
        mine = humanlog.rows(cfg, since, fleet=fleet, max_transcripts=_FALLBACK_TRANSCRIPTS)
        user = mine[::-1][:_USER_ROWS]
    return {"fleet": fleet, "report": rep, "user": user, "user_source": source}


# -- the per-fleet cache: Alt+R draws from it at once, a detached warm-up refreshes it
def cache_path(cfg: Config, fleet: str) -> str:
    return os.path.join(cfg.cct_dir, "fleetview-cache", f"{fleet.replace(os.sep, '_')}.json")


def read_cache(cfg: Config, fleet: str) -> dict[str, Any] | None:
    """The cached view data (with its `at` epoch), or None when absent or unreadable."""
    data = read_json(cache_path(cfg, fleet))
    return data if isinstance(data, dict) and isinstance(data.get("at"), (int, float)) else None


def write_cache(cfg: Config, fleet: str, data: dict[str, Any], now: float) -> None:
    """Atomic replace, no lock: a reader sees the old file or the new one, never a torn one."""
    path = cache_path(cfg, fleet)
    privdirs.makedirs(os.path.dirname(path))
    write_json_atomic(path, {**data, "at": now})


def _timeout(_sig: int, _frame: object) -> None:
    raise TimeoutError("warm-up exceeded its budget")


def warm(cfg: Config, fleet: str, *, force: bool = False) -> int:
    """Refresh `fleet`'s cache. Never raises, never holds a lock, gives up after `_WARM_SECS`.

    Debounced by a marker touched at the START (once a minute per fleet; 5 s when forced), so a
    burst of focus events starts one build. Runs at the lowest CPU priority.
    A private fleet gets no cache.
    """
    if privacy.is_private_fleet(cfg, fleet):
        return 0
    now = time.time()
    marker = cache_path(cfg, fleet) + ".warm"
    try:
        if now - os.stat(marker).st_mtime < (_FORCE_DEBOUNCE if force else _WARM_EVERY):
            return 0
    except OSError:
        pass
    with contextlib.suppress(Exception):
        privdirs.makedirs(os.path.dirname(marker))
        with open(marker, "a", encoding="utf-8"):
            os.utime(marker)
        with contextlib.suppress(OSError):
            os.nice(19)
        signal.signal(signal.SIGALRM, _timeout)
        signal.alarm(_WARM_SECS)
        try:
            write_cache(cfg, fleet, build(cfg, fleet, now), time.time())
        finally:
            signal.alarm(0)
    return 0


def spawn_warm(cfg: Config, fleet: str) -> None:
    """Start a detached forced warm-up for `fleet` (after `fleet-report set`, or from the view)."""
    if not enabled(cfg) or not os.path.isfile(cache_path(cfg, fleet)):  # nobody looks: no cache
        return
    with errlog.swallow(cfg, "fleetview", "forced warm-up could not be started"):
        from .lifecycle import _spawn_detached, helper_argv

        argv = [*helper_argv(), "fleet-report", "view", "--warm", "--force"]
        _spawn_detached([*argv, "--fleet", fleet], cfg.child_env())


class _Out:
    """Collects wrapped, optionally coloured lines for one width."""

    def __init__(self, width: int, color: bool) -> None:
        self.width, self.color = max(30, width), color
        self.lines: list[str] = []

    def c(self, text: str, *styles: str) -> str:
        if not self.color:
            return text
        return "\x1b[" + ";".join(_C[s] for s in styles) + "m" + text + "\x1b[0m"

    def heading(self, title: str) -> None:
        title = title[: self.width - 6]
        bar = "─" * (self.width - len(title) - 5)
        self.lines.append(self.c(f"╭─ {title} {bar}╮", "b", "cyn"))

    def para(self, text: str, indent: str = "  ", *styles: str) -> None:
        for ln in textwrap.wrap(
            text, self.width, initial_indent=indent, subsequent_indent=indent + "  "
        ):
            self.lines.append(self.c(ln, *styles) if styles else ln)

    def row(self, mark: str, mstyle: str, text: str, meta: str = "") -> None:
        body = textwrap.wrap(text, self.width - 4) or [""]
        self.lines.append("  " + self.c(mark, mstyle) + " " + body[0])
        self.lines.extend("    " + b for b in body[1:])
        self.lines.extend("    " + self.c(m, "dim") for m in textwrap.wrap(meta, self.width - 4))


def render(
    data: dict[str, Any], width: int, *, color: bool = True, now: float | None = None
) -> str:
    """The report as text for a terminal `width` wide."""
    now = time.time() if now is None else now
    o, rep = _Out(width, color), data.get("report")
    if not rep:
        o.heading(f"Fleet report · {data['fleet']}")
        o.para("no report for this fleet yet", "  ", "dim")
    else:
        stamp = age(rep.get("ts"), now)
        o.heading(f"Fleet report · {rep.get('fleet')}")
        o.para(
            f"manager {rep.get('manager')}" + (f" · updated {stamp} ago" if stamp else ""),
            "  ",
            "dim",
        )
        o.heading("Cooking")
        o.para(rep.get("cooking") or "nothing posted")
        needs = rep.get("needs_human") or []
        o.heading(f"Needs from the human ({len(needs)})")
        for e in needs:
            how = age(e.get("since"), now)
            who = ", ".join(
                b for b in (e.get("agent"), "yes/no" if e.get("answer_type") == "yn" else "") if b
            )
            meta = " · ".join(b for b in (who, how and f"waiting {how}") if b)
            why = f" — {e['why']}" if e.get("why") else ""
            o.row("!", "yel", f"{e.get('item')}{why}", meta)
            rec = e.get("recommendation")
            o.para(f"recommend: {rec or '(none given)'}", "    ", *([] if rec else ["dim"]))
        if not needs:
            o.para("nothing needs the human", "  ", "dim")
        road = rep.get("roadmap") or []
        o.heading("Roadmap · active")
        live = [e for s in _STATE_ORDER for e in road if e.get("state") == s]
        for e in live:
            mark, style = _MARK[e["state"]]
            note = f" — {e['note']}" if e.get("note") else ""
            o.row(
                mark, style, f"{e.get('item')}{note}", e["state"] if e["state"] != "active" else ""
            )
        if not live:
            o.para("nothing active", "  ", "dim")
        o.heading("Roadmap · done")
        done = [e for e in road if e.get("state") == "done"]
        for e in done:
            o.row("✓", "dim", str(e.get("item")))
        if not done:
            o.para("nothing done yet", "  ", "dim")
    o.heading("Last messages from the human")
    for r in data.get("user") or []:
        if r.get("text"):  # the dash's rows: his text, then the agent's first reply
            who = f"{r.get('agent')} · {age(r.get('ts'), now)} ago"
            o.row("\u203a", "mag", str(r["text"]), who)
            if r.get("reply"):
                o.row("\u21b3", "grn", str(r["reply"]))
            continue
        when = f"{age(r.get('ts'), now)} ago · {r.get('source', '')}"
        o.row("\u203a", "mag", f"{r.get('agent')}", when)
    if not data.get("user"):
        o.para("none in the last 3 days", "  ", "dim")
    return "\n".join(o.lines)


def _flag(argv: list[str], name: str) -> str:
    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else ""


def _resolve_fleet(cfg: Config, tmux: Tmux, argv: list[str]) -> str:
    fleet = _flag(argv, "--fleet")
    if fleet:
        return fleet
    pane = _flag(argv, "--pane")
    if "#{" in pane:  # tmux 3.2a display-popup does not expand formats: a literal is no pane
        pane = ""
    pane = pane or os.environ.get("TMUX_PANE", "")
    return pane_fleet(cfg, tmux, pane) if pane else ""


def _ms(start: float, end: float) -> float:
    return round((end - start) * 1000, 1)


def _mtime(path: str) -> float:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def _bench(cfg: Config, fleet: str, out: TextIO) -> int:
    """`view --bench`: how long the read, the build and the render take, as one JSON line."""
    t0 = time.perf_counter()
    cached = read_cache(cfg, fleet)
    t1 = time.perf_counter()
    data = build(cfg, fleet, time.time())
    t2 = time.perf_counter()
    text = render(data, 100, color=False)
    t3 = time.perf_counter()
    row = {
        "fleet": fleet,
        "cached": cached is not None,
        "user_source": data["user_source"],
        "cache_ms": _ms(t0, t1),
        "build_ms": _ms(t1, t2),
        "render_ms": _ms(t2, t3),
        "lines": text.count("\n") + 1,
    }
    print(json.dumps(row), file=out)
    return 0


def _heard(cfg: Config, data: dict[str, Any]) -> dict[str, Any]:
    """`data` as it may be drawn: on a call a private agent is left out.

    The card goes through `callview.card`, as in `show`, and its last messages are dropped.
    """
    if not callview.on_call(cfg):
        return data
    out = dict(data)
    for key, value in data.items():
        if isinstance(value, list):  # the last messages, the one list the view data holds
            out[key] = [r for r in value if not callview.hidden_name(cfg, r.get("agent"))]
    if data.get("report"):
        out["report"] = callview.card(cfg, data["report"])
    return out


def _refusal(cfg: Config, fleet: str) -> tuple[str, int] | None:
    """(what to say, exit code) when `view` shows nothing of `fleet`; `show` answers the same.

    On a call a private fleet and a fleet without a report must not be told apart.
    """
    hushed = privacy.is_private_fleet(cfg, fleet)
    if callview.on_call(cfg):
        if hushed or fleetreport.show(cfg, fleet)[0] is None:
            return f"cct fleet-report: no report for fleet '{fleet}'", EXIT_FAILED
    elif hushed:
        return f"cct fleet-report: fleet {fleet}: {privacy.STUB}", privacy.EXIT_PRIVATE
    return None


def _source(cfg: Config, fleet: str, color: bool) -> Source:
    """The viewer's feed: cached data at once (cold: one build), a detached warm-up behind it."""

    def source(width: int, force: bool) -> tuple[str, str]:
        refused = _refusal(cfg, fleet)  # an open view outlives `org set-private`
        if refused:
            return "Fleet report", refused[0]
        now = time.time()
        data = None if force else read_cache(cfg, fleet)
        if data is None:
            data = build(cfg, fleet, now)
            with contextlib.suppress(OSError):
                write_cache(cfg, fleet, data, now)
            data["at"] = now
        elif now - float(data["at"]) >= viewer.REFRESH_SECS:
            spawn_warm(cfg, fleet)
        stamp = age((data.get("report") or {}).get("ts"), now)
        title = f"Fleet report \u00b7 {fleet}" + (f" \u00b7 updated {stamp} ago" if stamp else "")
        title += f" \u00b7 refreshed {int(now - float(data['at']))}s ago"
        return title, render(_heard(cfg, data), width, color=color, now=now)

    return source


def run(cfg: Config, tmux: Tmux, argv: list[str], out: TextIO | None = None) -> int:
    """`cct fleet-report view`: the viewer (--pager), one render, --warm or --bench."""
    out = sys.stdout if out is None else out
    if not enabled(cfg):
        print("cct fleet-report view: switched off (CCT_FLEET_VIEW=off)", file=sys.stderr)
        return 1
    fleet = _resolve_fleet(cfg, tmux, argv)
    pager = "--pager" in argv and out.isatty()
    if not fleet:
        if not (pager and viewer.run(lambda _w, _f: ("Fleet report", _NO_FLEET))):
            print(_NO_FLEET, file=out)
        return 0
    if "--warm" in argv:
        return warm(cfg, fleet, force="--force" in argv)  # silent for a private fleet
    refused = _refusal(cfg, fleet)  # before the bench, the pager and the cache
    if refused:
        said, code = refused
        if not (pager and viewer.run(lambda _w, _f: ("Fleet report", said))):
            print(said, file=sys.stderr)
        return code
    if "--bench" in argv:
        return _bench(cfg, fleet, out)
    color = "--no-color" not in argv and (out.isatty() or "--color" in argv)
    stamp = functools.partial(_mtime, cache_path(cfg, fleet))
    if not (pager and viewer.run(_source(cfg, fleet, color), stamp=stamp)):
        width = int(_flag(argv, "--width") or shutil.get_terminal_size((100, 24)).columns)
        data = _heard(cfg, build(cfg, fleet, time.time()))
        print(render(data, width, color=color), file=out)
    return 0


def split(cfg: Config, tmux: Tmux, pane: str) -> int:
    """Alt+Shift+R: toggle a 50/50 split beside `pane` running the same viewer."""
    if not enabled(cfg):
        return 1
    r = tmux.run("show-options", "-wqv", "-t", pane, "@cct_frv")
    old = r.stdout.strip() if r.returncode == 0 else ""
    alive = old and old in tmux.run("list-panes", "-t", pane, "-F", "#{pane_id}").stdout.split()
    if old:
        tmux.run("set-option", "-wu", "-t", pane, "@cct_frv")
    if alive:
        tmux.run("kill-pane", "-t", old)
        return 0
    cct = shlex.join(_stable_entry())
    cmd = f"{cct} fleet-report view --pane {pane} --pager --color"
    made = tmux.run(
        "split-window", "-h", "-l", "50%", "-d", "-P", "-F", "#{pane_id}", "-t", pane, cmd
    )
    if made.returncode != 0:
        return 1
    tmux.run("set-option", "-w", "-t", pane, "@cct_frv", made.stdout.strip())
    return 0


def _stable_entry() -> list[str]:
    from .ptyhost import stable_entry

    return stable_entry()


def keys_snippet() -> str:
    """The tmux.conf lines: Alt+R (zoomed viewer), Alt+Shift+R (split toggle), cache warm-up."""
    cct = shlex.join(_stable_entry())
    low = "nice -n 19 " + ("ionice -c3 " if shutil.which("ionice") else "")
    warm_cmd = (
        f"run-shell -b \\\"{low}{cct} fleet-report view --warm --fleet '#{{@fleet}}' "
        f"--pane '#{{pane_id}}' >/dev/null 2>&1\\\""
    )
    return (
        "# cct fleet report (cct fleet-report tmux-keys): Alt+R viewer, Alt+Shift+R split toggle\n"
        # run-shell expands the formats (display-popup does not on tmux 3.2a, and a popup dies
        # with SIGHUP when the window is resized): a ZOOMED split is full screen, survives
        # resizes, and closes when the viewer exits (q)
        f"bind-key -n M-r run-shell \"tmux split-window -Z -h -t '#{{pane_id}}' "
        f'\\"{cct} fleet-report view --pane \'#{{pane_id}}\' --pager --color\\" || true"\n'
        f"bind-key -n M-R run-shell \"{cct} fleet-report split --pane '#{{pane_id}}'\"\n"
        # warm the fleet's cache when a client attaches or a pane is focused: detached
        # (run-shell -b), lowest priority, the verb debounces to once a minute per fleet
        "set-option -g focus-events on\n"
        f'set-hook -g client-attached[71] "{warm_cmd}"\n'
        f'set-hook -g pane-focus-in[72] "{warm_cmd}"\n'
    )


def install_keys(cfg: Config, conf: str) -> list[str]:
    """Write the snippet to <CCT_DIR>/tmux-keys.conf and add ONE source-file line to `conf`.

    The conf is backed up first (`<conf>.cct-bak-<epoch>`) and only touched when the line is
    missing. Nothing is re-sourced here: a running tmux picks it up when its owner chooses.
    """
    snippet = os.path.join(cfg.cct_dir, "tmux-keys.conf")
    privdirs.makedirs(cfg.cct_dir)
    with open(snippet, "w", encoding="utf-8") as fh:
        fh.write(keys_snippet())
    line = f"source-file -q {snippet}"
    text = ""
    if os.path.isfile(conf):
        with open(conf, encoding="utf-8") as fh:
            text = fh.read()
    notes = [f"wrote {snippet}"]
    if line in text:
        return [*notes, f"{conf} already sources it"]
    if text:
        backup = f"{conf}.cct-bak-{int(time.time())}"
        shutil.copy2(conf, backup)
        notes.append(f"backed up {conf} -> {backup}")
    with open(conf, "a", encoding="utf-8") as fh:
        fh.write(("\n" if text and not text.endswith("\n") else "") + line + "\n")
    return [*notes, f"added to {conf}: {line}", "not re-sourced: run `tmux source-file` yourself"]


def command(cfg: Config, tmux: Tmux, argv: list[str], out: TextIO | None = None) -> int:
    """Dispatch the three sub-verbs; `view` is `run`."""
    out = sys.stdout if out is None else out
    sub, rest = (argv[:1] or [""])[0], argv[1:]
    if sub == "view":
        return run(cfg, tmux, rest, out)
    if sub == "split":
        pane = _flag(rest, "--pane") or os.environ.get("TMUX_PANE", "")
        if not pane:
            raise usage("cct fleet-report split --pane <pane id>")
        return split(cfg, tmux, pane)
    if "--install" in rest:
        conf = _flag(rest, "--conf") or os.path.join(cfg.home, ".tmux.conf")
        for n in install_keys(cfg, conf):
            print(n, file=out)
    else:
        print(keys_snippet(), end="", file=out)
    return 0
