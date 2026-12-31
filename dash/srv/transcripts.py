"""srv.transcripts: the transcript index, last message / model facts, the tmux roster and /proc facts, dash refactor slice S2.

Moved verbatim out of app.py, which re-exports every name.
"""

import glob
import hashlib
import json
import os
import re
import subprocess
import time

import chat as dashchat
import engtx
import errlog as dasherr

from srv.common import UUID_RE, parse_ts
from srv.config import HOMES


def transcript_index():
    """uuid -> [paths]; one scandir per project dir."""
    idx: dict[str, list[str]] = {}
    seen = set()
    for h in HOMES:
        root = os.path.realpath(f"{h}/projects")
        if root in seen or not os.path.isdir(root):
            continue
        seen.add(root)
        for proj in os.scandir(root):
            if not proj.is_dir():
                continue
            try:
                for f in os.scandir(proj.path):
                    if f.name.endswith(".jsonl"):
                        idx.setdefault(f.name[:-6], []).append(f.path)
            except OSError:
                # silence is right: a project folder that vanished mid-scan
                pass
    # One conversation can exist as several files (an account move or a cwd change leaves the old
    # copy behind). Every reader takes [0], so the newest file goes first: scandir order showed
    # a weeks-old copy as the chat, and every new message looked dropped.
    for paths in idx.values():
        if len(paths) > 1:
            paths.sort(key=_mtime_or_zero, reverse=True)
    return idx


def _mtime_or_zero(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


_CXI: dict = {"t": 0.0, "v": {}}


def codex_rollout(uid):
    """rollout path for a codex conversation uuid; one walk of ~/.codex/sessions, cached 60 s."""
    if time.time() - _CXI["t"] > 60:
        v = {}
        for f in glob.glob(
            os.path.expanduser("~/.codex/sessions/**/rollout-*.jsonl"), recursive=True
        ):
            v[os.path.basename(f)[:-6][-36:]] = f
        _CXI["v"], _CXI["t"] = v, time.time()
    return _CXI["v"].get(uid)


def _superseded(path, off):
    """cct's rule: a marker is superseded iff a LATER row with a timestamp is a user/assistant row.
    Footer rows (last-prompt, cost-state: no timestamp) do not count."""
    try:
        with open(path, "rb") as fh:
            fh.seek(off)
            rest = fh.read()
    except OSError:
        return False
    for line in rest.split(b"\n")[1:]:
        if b'"type":"user"' not in line and b'"type":"assistant"' not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") in ("user", "assistant") and d.get("timestamp"):
            return True
    return False


_CACHE_CAP = 4096


def _cache_put(cache, path, entry):
    """Insert into a transcript-path-keyed cache, evicting the OLDEST entries past the cap.

    _CI/_LM/_LMT/_TXC were keyed by transcript path and never pruned: a dashboard left open for
    weeks grew one entry per transcript ever seen. dict order is insertion order; re-inserting an
    updated key moves it to the back, so what is evicted is what was refreshed longest ago.
    """
    cache.pop(path, None)
    cache[path] = entry
    while len(cache) > _CACHE_CAP:
        cache.pop(next(iter(cache)), None)


_CI: dict = {}
CONTINUED_TAIL = (
    4 * 1024 * 1024
)  # the cold dash scanned EVERY transcript back to front (GBs, 17 of 21 s of the first /api/state on host-a; a growing live transcript was re-scanned whole on every change)


def continued_in(path):
    """Cached by (size, mtime): finished transcripts are never re-read."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (st.st_size, int(st.st_mtime))
    hit = _CI.get(path)
    if hit and hit[0] == key:
        return hit[1]
    val = _continued_in(path)
    _cache_put(_CI, path, (key, val))
    return val


def _continued_in(path):
    """(target uuid, row timestamp) of the last continued-in row anywhere in the file, else None."""
    import mmap

    try:
        with open(path, "rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            i = mm.rfind(
                b'"type":"continued-in"', max(0, len(mm) - CONTINUED_TAIL)
            )  # only the tail: the marker is the file's LAST rows, and one buried under MBs of newer rows is superseded (callers stop there, same as no marker)
            if i < 0:
                return None
            a = mm.rfind(b"\n", 0, i) + 1
            b = mm.find(b"\n", i)
            line = mm[a : b if b > 0 else len(mm)]
    except (OSError, ValueError):
        return None
    try:
        d = json.loads(line)
    except ValueError:
        return None
    tgt = d.get("continuedInSessionId")
    if not tgt:
        return None
    return (tgt, d.get("timestamp"), _superseded(path, i))


_LM: dict = {}
MODEL_RE = re.compile(rb'"model"\s*:\s*"([^"]+)"')


_LMT: dict = {}


def _prompt_text(d):
    """The text of a user row that is a PROMPT (a typed/sent message), None for a tool_result row."""
    c = (d.get("message") or {}).get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        t = [x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text"]
        return "\n".join(t) if t else None
    return None


def _reaper_aware_last(lines):
    """Epoch of the newest real user/assistant row of a claude transcript window, where a turn that a `[from cct-reaper]` ask started
    (the ask, the agent's reply, its KEEP / kill tool calls) does NOT count: the reaper asks a long-idle agent "can I reap you?",
    and that ask + reply used to read as 'active just now' to the stale-report / summary nudges and the 'recently active' flags.
    Chronological: a prompt row opens a turn (reaper's or not); every row until the next prompt belongs to it."""
    return _turn_aware_last(lines)[0]


_HARNESS_FROM = ("[from cct-reaper", "[from cct-harness-system")


def _prompt_is_human(txt):
    """A prompt row typed or sent by the human (bare text, or `[from user@...]`): not a peer's `[from other-agent]`, not the harness's, not a system note / task notification / relayed wrapper."""
    m = dashchat._PEER.match(txt)
    if m:
        who = m.group(1).strip()
        return who.lower() in dashchat.HUMAN_FROM or bool(dashchat._HUMAN_DEVICE.fullmatch(who))
    return not txt.lstrip().lower().startswith(dashchat.NOTE_PREFIXES)


def _turn_aware_last(lines):
    """(last, chat, work): three clocks over a transcript window, chronological, a prompt row opens a turn and every row until the next prompt belongs to it.
    last = newest real row, the reaper's turns skipped (the nudge logic's "active" clock); work = also skips every turn the harness started (`[from cct-harness-system]`: stale-report nudges,
    YO checks): the agent's real activity; chat = only turns the HUMAN started: what the Chats list shows and sorts by (a peer's message and its reply, a nudge and its answer do not bump a chat)."""
    last = chat = work = None
    in_reaper = in_harness = human = False
    for line in lines:
        if b'"timestamp"' not in line or (b'"type":"user"' not in line and b'"type":"assistant"' not in line):
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") not in ("user", "assistant") or d.get("isSidechain") or d.get("isCompactSummary") or not d.get("timestamp"):
            continue
        if d["type"] == "user":
            txt = _prompt_text(d)
            if txt is not None:
                head = txt.lstrip()
                in_reaper = head.startswith("[from cct-reaper")
                in_harness = head.startswith(_HARNESS_FROM)
                human = _prompt_is_human(txt)
        if not in_reaper:
            last = parse_ts(d["timestamp"])
            if not in_harness:
                work = last
                if human:
                    chat = last
    return last, chat, work


def store_facts(row, path):
    """Transcript facts of an engine with its own store (engtx.STORES): size, last-message time and model, when the session file exists."""
    if not path:
        return
    try:
        row["tx_bytes"] = os.stat(path).st_size
    except OSError:
        return
    line = engtx.last_ts_line(row["engine"], path)
    try:
        ts = parse_ts(json.loads(line)["timestamp"]) if line else None
    except (ValueError, KeyError, TypeError):
        ts = None
    if ts:
        row["msg_ts"] = ts
    lm = last_model(path, claude=False)
    if lm:
        row["model"] = lm


def last_msg_ts(path, codex=False, kind=0):
    """Epoch of the last real user/assistant row (main chain, with a timestamp). The file's mtime also moves when claude rewrites
    its footer rows (custom-title, last-prompt, mode...) on attach/resume, so it can say 'minutes ago' for a conversation that
    went quiet days ago. Tail-read, cached by (size, mtime); None when no such row is in the last 8 MB. kind 1 = the last row of a turn the HUMAN started (the chat clock), 2 = of any non-harness turn (the work clock)."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (st.st_size, int(st.st_mtime))
    hit = _LMT.get(path)
    if hit and hit[0] == key:
        return hit[1][kind]
    val, cv = None, (None, None)
    for span in (262144, 2 * 1024 * 1024, 8 * 1024 * 1024):
        with open(path, "rb") as fh:
            fh.seek(max(0, st.st_size - span))
            data = fh.read()
        if not codex:  # claude: the cct-reaper's ask and the turn it causes are not activity (see _reaper_aware_last)
            val, *cv = _turn_aware_last(data.split(b"\n")[1 if st.st_size > span else 0 :])  # the first line of a tail read may be cut; a whole file's is not
            if val is not None or st.st_size <= span:
                break
            continue
        for line in reversed(data.split(b"\n")[1:]):
            if b'"timestamp"' not in line:
                continue
            if (
                codex
            ):  # rollout: event_msg rows of a person or the agent speaking / finishing a turn
                if b'"type":"event_msg"' not in line or not (
                    b'"user_message"' in line
                    or b'"agent_message"' in line
                    or b'"task_complete"' in line
                ):
                    continue
            elif b'"type":"user"' not in line and b'"type":"assistant"' not in line:  # pragma: no cover  # defensive-unreachable (a claude transcript always leaves the loop above)
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if codex:
                ok = d.get("type") == "event_msg" and (d.get("payload") or {}).get("type") in (
                    "user_message",
                    "agent_message",
                    "task_complete",
                )
            else:  # pragma: no cover  # defensive-unreachable (a claude transcript always leaves the loop above)
                ok = d.get("type") in ("user", "assistant") and not d.get("isSidechain") and not d.get("isCompactSummary")   # the harness's own compaction summary (idle compaction writes one) is not a message
            if ok and d.get("timestamp"):
                val = parse_ts(d["timestamp"])
                break
        if val is not None or st.st_size <= span:
            break
    got = (val, val, val) if codex else (val, *cv)
    _cache_put(_LMT, path, (key, got))
    return got[kind]


def last_model(path, claude=True):
    """The model named by the last assistant row that carries a real one (claude transcripts), or the last
    "model" value anywhere in the file (codex rollouts). '<synthetic>' rows are API-error placeholders, skipped.
    Cached by (size, mtime) like continued_in."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (st.st_size, int(st.st_mtime))
    hit = _LM.get(path)
    if hit and hit[0] == key:
        return hit[1]
    val = _last_model(path, claude)
    _cache_put(_LM, path, (key, val))
    return val


def model_of_lines(lines, claude=True):
    """Same rule as _last_model, for transcript lines already in hand (a remote tail fetched over ssh): the newest real model, '<synthetic>' skipped,
    and for claude only on assistant rows."""
    for line in reversed(lines[-400:]):
        if b'"model"' not in line:
            continue
        m = MODEL_RE.search(line)
        if not m or m.group(1) == b"<synthetic>":
            continue
        if claude and b'"type":"assistant"' not in line:
            continue
        return m.group(1).decode("utf8", "replace")
    return None


def _last_model(path, claude):
    import mmap

    try:
        with open(path, "rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            pos = len(mm)
            for _ in range(200):
                i = mm.rfind(b'"model"', 0, pos)
                if i < 0:
                    return None
                pos = i
                a = mm.rfind(b"\n", 0, i) + 1
                b = mm.find(b"\n", i)
                line = mm[a : b if b > 0 else len(mm)]
                m = MODEL_RE.search(line)
                if not m or m.group(1) == b"<synthetic>":
                    continue
                if claude and b'"type":"assistant"' not in line:
                    continue
                return m.group(1).decode("utf8", "replace")
    except (OSError, ValueError):
        return None
    return None


def terminal(uuid, idx, limit=6):
    hops = 0
    cur = uuid
    while hops < limit and cur in idx:
        ci = continued_in(idx[cur][0])
        if not ci or ci[0] == cur or ci[2]:
            break
        cur, hops = ci[0], hops + 1
    return cur, hops


# D3: the page polls /api/chat every second per open chat, and every poll forked `tmux list-sessions` and `tmux capture-pane` before it could answer "nothing new". The chat poll now
# reads the session list through a short memo (any other caller of tmux_sessions() refreshes it, so the poller keeps it warm) and the pane through a capture that is reused while the
# window did not change. Sends, kills and wakes still ask tmux directly: they must see a session that started a moment ago. A chat whose window showed output in the last
# CHAT_BUSY_S seconds (the agent is working) also asks tmux on every poll, so its 'right now' strip is as fresh as before; only a quiet chat rides on the memo, and it sees the
# start of new output at most TMUX_MEMO_S late.
TMUX_MEMO_S = 1.0
CHAT_BUSY_S = 3.0
_TMUX_MEMO: dict = {"t": 0.0, "v": None, "fn": None}
_TMUX_ERR: dict = {"t": 0.0, "msg": ""}   # set while the last real `tmux list-sessions` FAILED: the roster is then the stale one, and /api/state says so


def tmux_sessions_recent(max_age=None):
    """The session list, at most TMUX_MEMO_S old. For READ paths that are polled (the chat): never for a decision to send, wake or kill."""
    fn = tmux_sessions
    now = time.time()
    if _TMUX_MEMO["v"] is not None and _TMUX_MEMO["fn"] is fn and 0 <= now - _TMUX_MEMO["t"] < (TMUX_MEMO_S if max_age is None else max_age):
        return _TMUX_MEMO["v"]
    out = fn()
    _TMUX_MEMO.update(t=time.time(), v=out, fn=fn)   # (the real tmux_sessions stamps it itself; this covers a replaced one)
    return out


def tmux_sessions():
    fmt = "#{session_name}\t#{pane_pid}\t#{pane_width}x#{pane_height}\t#{@acct}\t#{session_activity}\t#{session_attached}\t#{pane_dead}\t#{window_activity}"
    try:
        r = subprocess.run(["tmux", "list-sessions", "-F", fmt], capture_output=True, text=True, timeout=10)  # noqa: PLW1510  (moved verbatim)
        err = "" if r.returncode == 0 or "no server running" in r.stderr else f"tmux list-sessions rc {r.returncode}: {r.stderr.strip()[-200:]}"
    except (OSError, subprocess.SubprocessError) as e:
        r, err = None, f"tmux list-sessions could not run: {e!r}"
    if err:   # a FAILED listing is not "no agents": keep the last good one (stale), say so, and leave a row
        _TMUX_ERR.update(t=time.time(), msg=err)
        dasherr.record("dash", "tmux list-sessions failed", err, throttle_s=3600)
        return _TMUX_MEMO["v"] if _TMUX_MEMO["v"] is not None else {}
    _TMUX_ERR.update(t=0.0, msg="")
    out = {}
    for line in r.stdout.splitlines():
        p = line.split("\t")
        if len(p) >= 8:
            out[p[0]] = {
                "wactivity": int(p[7]) if p[7].isdigit() else 0,
                "pid": int(p[1]) if p[1].isdigit() else 0,
                "size": p[2],
                "acct": p[3] or "a",
                "activity": int(p[4]) if p[4].isdigit() else 0,
                "attached": p[5] != "0",
                "dead": p[6] == "1",
            }
    _TMUX_MEMO.update(t=time.time(), v=out, fn=tmux_sessions)   # every real listing is also the chat poll's next answer
    return out


def proc_info(pid):
    info = {"argv_uuid": None, "cfg": None, "tok": None, "engine": None}
    try:
        argv = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
        argv = [a.decode("utf-8", "ignore") for a in argv]
        info["engine"] = os.path.basename(argv[0]) if argv else None
        for i, a in enumerate(argv):
            if a in ("--resume", "--session-id", "resume") and i + 1 < len(argv):
                if UUID_RE.fullmatch(argv[i + 1]):
                    info["argv_uuid"] = argv[i + 1]
                    if a != "--session-id":
                        break
        env = open(f"/proc/{pid}/environ", "rb").read().split(b"\0")
        for e in env:
            if e.startswith(b"CLAUDE_CONFIG_DIR="):
                info["cfg"] = e.split(b"=", 1)[1].decode()
            elif e.startswith(b"CLAUDE_CODE_OAUTH_TOKEN="):
                info["tok"] = hashlib.sha256(e.split(b"=", 1)[1]).hexdigest()[:6]
    except OSError:
        # silence is right: the process exited before its environ could be read
        pass
    return info


def ram_by_pid():
    """pid -> (rss_mb of its whole process tree, number of processes). One ps call."""
    r = subprocess.run(["ps", "-eo", "pid=,ppid=,rss="], capture_output=True, text=True)  # noqa: PLW1510  (moved verbatim)
    if r.returncode != 0:
        dasherr.record("dash", "ps failed (ram by pid)", f"rc {r.returncode}: {(r.stderr or '').strip()[-200:]}", throttle_s=3600)
    kids: dict[int, list[int]] = {}
    rss: dict[int, int] = {}
    for line in r.stdout.splitlines():
        p = line.split()
        if len(p) == 3 and all(x.isdigit() for x in p):
            pid, ppid, kb = int(p[0]), int(p[1]), int(p[2])
            rss[pid] = kb
            kids.setdefault(ppid, []).append(pid)

    def tree(pid):
        tot, n, stack = 0, 0, [pid]
        while stack:
            x = stack.pop()
            tot += rss.get(x, 0)
            n += 1
            stack.extend(kids.get(x, []))
        return round(tot / 1024), n

    return tree, kids


ROLLOUT_RE = re.compile(
    r"rollout-.*-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$"
)


ROLLOUT_PATH: dict = {}


def open_rollouts(pid, kids):
    """Codex session ids held open anywhere in the pane's process tree (read from the fd links)."""
    found, stack = [], [pid]
    while stack:
        x = stack.pop()
        stack.extend(kids.get(x, []))
        try:
            fds = os.listdir(f"/proc/{x}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                m = ROLLOUT_RE.search(os.readlink(f"/proc/{x}/fd/{fd}"))
            except OSError:
                continue
            if m and m.group(1) not in found:
                found.append(m.group(1))
                try:
                    ROLLOUT_PATH[m.group(1)] = os.readlink(f"/proc/{x}/fd/{fd}")
                except OSError:
                    # silence is right: the process closed this fd while we looked
                    pass
    return found
