"""The `home` plugin's dash side: GET /api/human-last, the "last messages from <human>" list at the bottom of the fleet report.

`app` is the dash module: the CLI runner (`_cct`), the ssh runner (`_ssh_out`), the chat parser (`chat_payload`) and the host
list (`_remote_hosts`) are its own, so this list reads a transcript exactly the way the chat does.
"""

import datetime
import functools
import json
import subprocess
import sys
import threading
import time

# ---- LAST MESSAGES FROM THE HUMAN (bottom of the fleet report): where they left off ----
# One row per human prompt (newest first) with the agent's FIRST prose reply. WHICH messages are the human's comes from `cct human-log` (origin == human: no bench / harness
# agent, no agent-to-agent traffic; `[from you@host via ...]` dash sends count); the TEXT comes from the agent's transcript through the same parser (and, for a remote
# agent, the same cached ssh tail) the chat uses. Built in a background thread when the section is opened and cached; a poll never builds it.
LAST_TTL_S = 120.0
LAST_WINDOW_S = 7 * 86400
LAST_ROWS = 60
LAST_AGENTS = 20
LAST_MATCH_S = 90.0   # a transcript turn and its human-log row are the same message within this
LAST_CLIP = 1500
LAST_DUP_S = 120.0    # the same text to the same agent inside this is one send replayed, not two
_LAST = {"t": 0.0, "data": None, "busy": False}


def _epoch(ts):
    try:
        return datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def human_events(name, items):
    """Chat items of one agent -> [{id, ts, agent, text, reply}]: every human prompt (a typed turn, or a dash/CLI send labelled `[from you@...]`), with the FIRST
    assistant prose text after it as `reply` (tool-only turns have none; None = no reply yet). Agent-to-agent peers, notes and tool rows are not prompts."""
    out, waiting = [], []
    for it in items or []:
        role = it.get("role")
        if role == "user" or (role == "peer" and it.get("human_cli")):
            txt = (it.get("text") or "").strip()
            if not txt:
                continue
            ev = {"id": it.get("id", ""), "ts": it.get("ts", ""), "agent": name, "text": txt[:LAST_CLIP], "reply": None}
            # The human sent it once: after an Esc interrupt Claude Code replays the queued prompt as a SECOND identical user turn seconds later (18 s apart,
            # one queue-operation); human-log counts transcript turns, so both arrive here. The earlier turn stands, the later one only carries the reply on.
            prev = next((e for e in reversed(out) if e["text"] == ev["text"]), None)
            if prev is not None and 0 <= _epoch(ev["ts"]) - _epoch(prev["ts"]) <= LAST_DUP_S:
                if prev not in waiting:
                    waiting.append(prev)
                continue
            out.append(ev)
            waiting.append(ev)
        elif role == "assistant" and waiting:
            txt = (it.get("text") or "").strip()
            if txt:
                for ev in waiting:
                    ev["reply"] = txt[:LAST_CLIP]
                waiting = []
    return out


def human_pick(events, hl_ts, now, window=LAST_WINDOW_S, match=LAST_MATCH_S):
    """Keep the events `human-log` confirms (a row of that agent within `match` seconds) inside the window; newest first."""
    keep = []
    for ev in events:
        t = _epoch(ev["ts"])
        if not t or now - t > window:
            continue
        if any(abs(t - h) <= match for h in hl_ts):
            keep.append({**ev, "t": t})
    keep.sort(key=lambda e: -e["t"])
    return keep


def _human_log_rows(app, host, since_iso):
    """`cct human-log --json` of one host (local: the CLI; remote: one ssh, only when the cache is rebuilt). [] on any failure."""
    try:
        if host is None:
            r = app._cct(["human-log", "--json", "--since", since_iso], 40)
            raw = r.stdout if r.returncode == 0 else ""
        else:
            raw = app._ssh_out(host, f"cct human-log --json --since {since_iso}", timeout=40).decode(errors="replace")
        rows = json.loads(raw or "[]")
        return rows if isinstance(rows, list) else []
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []


def last_build(app, now=None, hl=None, chat=None, hosts=None):
    now = now or time.time()
    chat = chat or app.chat_payload
    hl = hl or functools.partial(_human_log_rows, app)
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - LAST_WINDOW_S))
    by_agent = {}   # dash name -> [human-log epochs]
    fleet_of = {}   # dash name -> the fleet human-log reports for it (its own host's mapping)
    for host in [None] + list(app._remote_hosts() if hosts is None else hosts):
        for r in hl(host, since):
            if not isinstance(r, dict) or not r.get("agent") or r.get("origin") != "human":
                continue
            nm = str(r["agent"]) if host is None else f"{host}:{r['agent']}"
            t = _epoch(r.get("ts"))
            if t:
                by_agent.setdefault(nm, []).append(t)
                fleet_of[nm] = str(r.get("fleet") or fleet_of.get(nm) or "")
    newest = sorted(((max(v), n) for n, v in by_agent.items()), reverse=True)[:LAST_AGENTS]
    rows = []
    for _, nm in newest:
        try:
            code, p = chat(nm)
        except Exception:
            continue
        if code != 200 or not isinstance(p, dict):
            continue
        rows.extend(human_pick(human_events(nm, p.get("items")), by_agent[nm], now))
    rows.sort(key=lambda e: -e["t"])
    return {"generated": now, "rows": [{"ts": e["ts"], "t": e["t"], "agent": e["agent"], "fleet": fleet_of.get(e["agent"], ""), "text": e["text"], "reply": e["reply"]} for e in rows[:LAST_ROWS]]}


def last_view(app, now=None, build=None):
    """The cached list; a stale/missing one starts ONE background rebuild and the stale rows (or none, `building`) answer meanwhile."""
    now = now or time.time()
    build = build or functools.partial(last_build, app)
    d = _LAST["data"]
    if now - _LAST["t"] > LAST_TTL_S and not _LAST["busy"]:   # `t` starts at 0; a failed FIRST build waits for its retry time too
        _LAST["busy"] = True

        def run():
            try:
                _LAST["data"], _LAST["t"] = build(), time.time()
            except Exception as e:
                _LAST["t"] = time.time() - LAST_TTL_S + 15   # retry soon, keep the old rows
                print(f"home: the last-messages list could not be built: {type(e).__name__}: {str(e)[:200]}", file=sys.stderr, flush=True)
            finally:
                _LAST["busy"] = False

        threading.Thread(target=run, daemon=True, name="home-last-build").start()
    return {**(d or {"generated": 0, "rows": []}), "building": _LAST["busy"]}


def _get(app, h):
    return 200, last_view(app)


get_routes = {"/api/human-last": _get}
get_routes["/api/human-last"] = _get
