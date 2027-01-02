#!/usr/bin/env python3
"""cct-dash: read-only local dashboard of every cct-tracked session.

Reads the stores directly (mapping files, v2 identity records, tmux, /proc, transcript
files). Imports nothing from cct, writes nothing: it must stay correct even if cct is wrong.
Read-only except POST /api/kill (loopback clients only, runs `cct kill`).
"""

import base64
import collections
import datetime
import glob
import gzip
import hashlib
import uuid
import hmac
import html
import json
import os
import re
import secrets
import select
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import tempfile
import time
import urllib.parse
import chat as dashchat
import errlog as dasherr
import engtx
import prose
import private as dashprivate
import logs as dashlogs
import apiv1
import fleetgroups as dashgroups
import desktop_dl
import peeruid
import voiceclient
import voicenotes
import voiceprefs
import voicesend
import reportdb
from review import (
    REVIEW_DENY,  # noqa: F401
    REVIEW_ROOTS,  # noqa: F401
    REVIEW_TYPES,  # noqa: F401
    review_check,  # noqa: F401
    review_file,  # noqa: F401
    review_fileinfo,  # noqa: F401  (srv.inbox imports it from review; kept re-exported)
    review_rel,
    review_root_of,  # noqa: F401
)
import convindex
import profiles as dashprofiles
import rmupdates
import smallstores
import sshmux
import statusdb
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# dash refactor (reviews/DASH-REFACTOR-PLAN-2026-12-16.md): app.py is being split into dash/srv/. Drop every srv* module first, so a
# reload of app re-reads the env in each of them, then install the facade that keeps `app.X = ...` test patches valid for moved code.
for _n in [_n for _n in sys.modules if _n == "srv" or _n.startswith("srv.")]:
    del sys.modules[_n]
from srv import cctnames  # noqa: E402
import webpush  # noqa: E402  (after cctnames: it puts the repo root on sys.path; needs no extra library to import)
from srv import cellroutes  # noqa: E402
from srv import embed  # noqa: E402
from srv import facade as _srv_facade  # noqa: E402
from srv import listen as srv_listen  # noqa: E402
from srv import machines as srv_machines  # noqa: E402
from srv import plugins as dashplugins  # noqa: E402
from srv import reports as srv_reports  # noqa: E402

_srv_facade.install(sys.modules.get(__name__) or _srv_facade.module_of(globals()))  # a copy loaded by spec_from_file_location is in no sys.modules

from srv.config import ERRORS, HOME, HOMES, HUMAN_NAME, MAP_DIR, PHRASES, PORT, PRODUCTION, human_ref  # noqa: E402,F401  (moved in slice S1; re-exported)
from srv.profile import _profile_value  # noqa: E402,F401  (moved in slice S5; re-exported)
from srv.livestate import (  # noqa: E402,F401  (moved in slice S1; re-exported)
    SPINNER,
    WORK_RECENT_S,
    _BG_HINT,
    _ANSI_ANY,
    _BOX,
    _SGR,
    _box_strip,
    content_rows,
    spinner_text,
    _idle_detail,
    _rows,
    _working,
    classify_pane,
    input_kind,
)
from srv.common import (  # noqa: E402,F401  (moved in slice S2; re-exported)
    _ANS_LOCK,
    FLEET_NAME_RE,
    _json,
    keep_rows,
    move_aside,
    parse_ts,
    read_store,
    rotate_keep,
    Unread,
    _txt,
    UUID_RE,
)
from srv.orgs import (  # noqa: E402,F401  (moved in slice S2; re-exported)
    AGENT_ROOT,
    canon_org,
    DEFAULT_ORG,
    folder_org,
    fleet_org,
    fleet_parent,
    fleet_subs_view,
    HIDDEN_FILE,
    HIDDEN_KEY_RE,
    HIDDEN_MAX,
    load_hidden,
    load_hidden_cfg,
    load_orgs,
    ORGLESS,
    _ORGS_C,
    ORGS_FILE,
    require_fleet_on,
    resolve_org,
    set_hidden,
    set_org_assign,
)
from srv.transcripts import (  # noqa: E402,F401  (moved in slice S2; re-exported)
    _CACHE_CAP,
    _cache_put,
    CHAT_BUSY_S,
    _CI,
    codex_rollout,
    _continued_in,
    continued_in,
    CONTINUED_TAIL,
    _CXI,
    _HARNESS_FROM,
    _last_model,
    last_model,
    last_msg_ts,
    _LM,
    _LMT,
    model_of_lines,
    MODEL_RE,
    _mtime_or_zero,
    open_rollouts,
    proc_info,
    _prompt_is_human,
    _prompt_text,
    ram_by_pid,
    _reaper_aware_last,
    ROLLOUT_PATH,
    ROLLOUT_RE,
    store_facts,
    _superseded,
    terminal,
    _TMUX_ERR,
    _TMUX_MEMO,
    TMUX_MEMO_S,
    tmux_sessions,
    tmux_sessions_recent,
    transcript_index,
    _turn_aware_last,
)
from srv.declared import (  # noqa: E402,F401  (moved in slice S6a; re-exported)
    _CONT_RE,
    _DC,
    _declared_hits,
    _FILE_RE,
    _hidx,
    _KIND_RE,
    _ON_IN_REASON,
    _Q_RE,
    _REVIEW_RE,
    _STAMP_TICK_NS,
    DECL_KNOWN,
    declared_for,
    DISAGREE_S,
    FRESH_S,
    GREY_AFTER_S,
    load_registry,
    load_status_files,
    load_summaries,
    parse_reason,
    REG_GLOB,
    set_summarizer,
    STATUS_DIR,
    status_index,
    status_stamp,
    STRIKE_AFTER_S,
    SUMM_CFG,
    SUMM_DIR,
    SUMM_INTERVALS,
    SUMM_STALE_S,
    summarizer_state,
    summary_for,
    WAIT_ON,
    declared_view,
    disagreement,
)
from srv import inbox as srv_inbox, wake as srv_wake  # noqa: E402
from srv.inbox import (  # noqa: E402,F401  (moved in slice S6b; re-exported)
    _ANSJOBS,
    _ANSJOBS_LOCK,
    _answer_questions,
    _CLOSE_PENDING,
    _DONE_ROW,
    _inbox_store_update,
    _ITEM_ID_RE,
    _ITEM_KINDS,
    _local_host_labels,
    _NOT_CONFIGURED_RE,
    _PASTE_TAG,
    _row_cwd,
    _row_user_texts,
    _STORE_KEYS,
    _VMEMO,
    _vnorm,
    _VSTALE,
    ANS_FILE,
    answer_questions,
    answer_status,
    CHROME_SUB,
    close_engine_item,
    close_engine_items,
    current_declared,
    inbox_history,
    INBOX_KEEP_S,
    inbox_order,
    inbox_sync,
    inbox_unpark,
    inbox_verify,
    inbox_view,
    ITEMS_DIR,
    live_items,
    load_inbox_store,
    load_saved,
    nudge_attempt,
    nudge_recent,
    NUDGE_SENDERS,
    NUDGE_SURFACE_ATTEMPTS,
    NUDGE_SURFACE_S,
    payload_in_transcript,
    peek_text,
    qid,
    save_inbox_store,
    SAVED_FILE,
    SAVED_KEEP,
    saved_view,
    screen_content,
    set_saved,
    typed_items,
    verify_attempt,
    VERIFY_GRACE_S,
    VERIFY_STALE_AFTER_S,
    VERIFY_STALE_EVERY_S,
)
from srv.wake import (  # noqa: E402,F401  (moved in slice S6b; re-exported)
    _PREWAKE,
    _PREWAKE_LOCK,
    _prewake_run,
    _wake_who,
    _WOKE,
    _WSEEN,
    note_wake,
    prewake,
    PREWAKE_COOLDOWN_S,
    track_wakes,
    wake_agent,
    wake_grace,
    WAKE_GRACE_S,
    WAKE_LOG,
    wake_log,
)
from srv.remote import (  # noqa: E402,F401  (moved in slice S5; re-exported)
    _asleep_rows,
    _BOTH_SCRIPT,
    _fan_out,
    _host_loc,
    _IDLE_SEEN,
    _parse_status_files,
    _publish_host_rows,
    _PULL,
    _pull_due,
    _pull_run,
    _pull_start,
    _REMOTE,
    _remote_both_host,
    _remote_hosts,
    _REMOTE_LOCK,
    _remote_rows_host,
    _remote_rows_once,
    _remote_status_host,
    _remote_status_host_or_ready,
    _remote_status_once,
    _RFILES,
    _ROUND,
    _rows_of,
    _RSTAT,
    _RTOP,
    _SSH_LOCK,
    _STAT_CORE,
    _STAT_READY,
    _STAT_SCRIPT,
    _status_of,
    _top_data,
    _TOP_SCRIPT,
    _unpack,
    HOST_META,
    HOST_NAME_ALIAS,
    HOSTS_FILE,
    IDLE_STEPS,
    LOCAL_LOC,
    note_viewer,
    PULL_POLL_S,
    remote_cadence,
    REMOTE_FANOUT,
    REMOTE_POLL_S,
    REMOTE_WATCH_S,
    SSH_BYTES,
    viewer_idle,
)
from srv.journal import (  # noqa: E402,F401  (moved in slice S4; re-exported)
    history_view,
    _item_since,
    _jappend,
    _JD,
    _JDKEY,
    _JLOCK,
    journal_diff,
    JOURNAL_DIR,
    JOURNAL_KEEP_LINES,
    clean_version,
    journal_load,
    JOURNAL_MAX_LINES,
    _journal_state,
    journal_update,
    _jrotate,
    _JSEEN,
    _lanes_since,
    _snap,
    _snap_body,
    SNAP_DIR,
    SNAP_MAX_BYTES,
    SNAP_ON,
    _SNAPH,
    snapshot_changes,
    snapshot_load,
    snapshot_update,
)
from srv.repos import (  # noqa: E402,F401  (moved in slice S4; re-exported)
    FLEET_REPOS_FILE,
    fleet_repos_view,
    _GH_CACHE,
    GH_FAIL_TTL_S,
    gh_items,
    _gh_json,
    GH_LIMIT,
    _GH_LOCK,
    GH_MAX_REPOS,
    GH_TIMEOUT_S,
    GH_TTL_S,
    _gh_url,
    load_fleet_repos,
    _PR_REF,
    REPO_RE,
    TASK_DIR,
    _task_file_rows,
    TASK_MAX,
    tasks_view,
)
from srv.reports import (  # noqa: E402,F401  (moved in slice S4; re-exported)
    _ci_of,
    DB_SKIPPED,
    clean_report,
    fleet_reports,
    _iso,
    _item_id,
    _item_ref,
    master_state,
    _OPS,
    _ops_live,
    _OPS_LOCK,
    _ops_prs,
    _ops_refresh,
    _ops_view,
    _PR_TAIL_RE,
    raw_report,
    raw_report_page,
    REPORT_DIR,
    REPORT_STALE_S,
    REPORT_STATES,
    STATE_LIVE_DAYS,
    STATE_PAGE,
    state_page,
    STATE_PROD,
    STATE_REPO,
    STATE_TTL_S,
    unreported_fleets,
)
from srv.usage import (  # noqa: E402,F401  (moved in slice S3; re-exported)
    DISK_FILE,
    DISK_RATE,
    DISK_PAUSE_S,
    DISK_NAP_S,
    DISK_ORG_TIMEOUT_S,
    _DISK,
    _DISK_LOCK,
    _DISK_STOP,
    _DISKWALK,
    _DISK_FOLDER_RE,
    _DISK_CWD_RE,
    disk_load,
    disk_save,
    _disk_host_label,
    _disk_call,
    disk_pass,
    disk_loop,
    _disk_folder_orgs,
    disk_view,
    _disk_last,
    PROC_EVERY_S,
    PROC_KEEP,
    PROC_FILE,
    _PROC,
    _PROC_LOCK,
    proc_pass,
    _CG,
    _cg_post,
    cg_pass,
    proc_save,
    proc_loop,
    disk_orgs_slim,
    proc_view,
    PROC_REMOTE_VIEW_S,
    _PROC_VIEWED,
    _PROC_R,
    _PROC_SAMPLERS,
    _PROC_DRIVER,
    proc_remote_cmd,
    proc_remote_pass,
    proc_remote_step,
    proc_remote_loop,
)
from srv.humanlog import (  # noqa: E402,F401  (moved in slice S3; re-exported)
    _RHOME,
    _RREV,
    RREV_MAX_BYTES,
    _remote_home,
    review_remote_get,
)
# systemd user units start with a bare PATH; without ~/.local/bin `cct` resolves to the unrelated /usr/bin/cct (exits 1). Put the real one first, for every subprocess below.
os.environ["PATH"] = os.pathsep.join(
    [f"{HOME}/.local/bin"]
    + [p for p in os.environ.get("PATH", "").split(os.pathsep) if p and p != f"{HOME}/.local/bin"]
)
CACHE: dict = {"t": 0.0, "data": None}
TTL = 8.0

# ---------------------------------------------------------------------------
# ORG resolution (read-only). Meaning: the org the SESSION works for, never the engine login.
# Orgs come only from ~/.cct/orgs.json (srv/orgs.py). Ladder: tag org:<Name> > the org folder the cwd sits in > the fleet's org
# (via load_orgs) > default. org_source says which rung won, so a wrong label is visible, never silent.
# ---------------------------------------------------------------------------
FLEET_ICON_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "fleet-icons")  # one SVG per fleet (<fleet>.svg) and per org (org-<folder>.svg): the default avatars, also served for other internal apps
SCREENS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "screens")  # one folder per standalone screen page
SCREEN_TYPES = {"html": "text/html; charset=utf-8", "js": "text/javascript; charset=utf-8", "css": "text/css; charset=utf-8", "json": "application/json"}


def fleet_icon_names():
    """The icon names that exist (file name without .svg), sorted. Adding an icon = dropping one file in static/fleet-icons/."""
    try:
        return sorted(f[:-4] for f in os.listdir(FLEET_ICON_DIR) if f.endswith(".svg") and re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,79}", f[:-4]))
    except OSError:
        return []


STATES = ["working", "idle", "input-busy", "blocked", "error", "dead-pane", "unknown", "dormant"]
POLL_S = 10.0  # default state poll; the page can opt into 2s (?fast=1 / toggle), the server follows the fastest viewer
STATE: dict = {}
VIEW = {"t": 0.0, "fast_t": 0.0}  # last /api/state request / last request that asked for fast mode

def remote_loop():
    """Refresh _REMOTE while someone is actually looking at the dashboard."""
    while True:
        every, watch = remote_cadence()
        fresh = time.time() - _REMOTE["t"] < every
        watched = time.time() - VIEW["t"] < watch
        if watched and not fresh:
            try:
                if _pull_due(time.time()) and (
                    reportdb.config() is not None
                    or reportdb.config("agent_status") is not None
                    or any(smallstores.enabled(store) for store in smallstores.STORES)
                ):
                    _REMOTE["pull_t"] = (
                        time.time()
                    )  # stamped BEFORE the run: a failed or slow pull also waits its turn
                    _pull_start()  # beside the cycle, never in front of it: a slow pull (measured 15.8 s, capped at 90 s) used to hold every host's rows back
                t0 = time.time()
                _ROUND["both"] = True  # D2 (the rest): this round asks each host ONCE for rows + status files
                try:
                    rows = _remote_rows_once()  # the hosts side by side; each one's rows and stamp were already published as it answered
                finally:
                    _ROUND["both"] = False
                with _REMOTE_LOCK:  # the round is complete: the list in host order, rows of a host that left the config gone, every host stamped at least with the round's start
                    hosts = _remote_hosts()
                    _REMOTE["rows"], _REMOTE["t"] = rows, time.time()
                    _REMOTE["host_t"] = {h: max(_REMOTE["host_t"].get(h) or 0.0, t0) for h in hosts}
                try:
                    _RSTAT.update(_remote_status_once())  # takes the status halves the round just brought; a host without one is asked by itself
                finally:
                    _STAT_READY.clear()
            except Exception:
                _REMOTE["t"] = time.time()  # never let a bad cycle spin hot
        time.sleep(5)


RING: collections.deque = collections.deque(maxlen=2000)



_TXC: dict = {}


def tx_facts(path, prev_size):
    """{'age','last','size','growing'}: age is seconds since the newest timestamp INSIDE the file (a restamp/touch cannot move it;
    file mtime only when the tail holds no timestamped row), last is the newest conversation row type, growing is a size change."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (st.st_size, int(st.st_mtime))
    hit = _TXC.get(path)
    if hit and hit[0] == key:
        last, rec_ts = hit[1], hit[2]
    else:
        last, rec_ts = None, None
        try:
            with open(path, "rb") as fh:
                fh.seek(max(0, st.st_size - 24576))
                tail = fh.read().splitlines()
            for line in reversed(tail):
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(d, dict):
                    continue
                if rec_ts is None and d.get("timestamp"):
                    rec_ts = parse_ts(d["timestamp"])
                if last is None and d.get("type") in ("user", "assistant", "system"):
                    last = d["type"]
                if last is not None and rec_ts is not None:
                    break
        except OSError:
            # silence is right: a transcript that vanished mid-read leaves the cached tail as read
            pass
        _cache_put(_TXC, path, (key, last, rec_ts))
    return {
        "age": max(0.0, time.time() - (rec_ts if rec_ts is not None else st.st_mtime)),
        "last": last,
        "size": st.st_size,
        "growing": prev_size is not None and st.st_size != prev_size,
    }


_HEALTH: dict = {}  # name -> (monotonic t, warnings): `cct peek --json` is a python start (~0.3 CPU-s)
HEALTH_TTL = (
    60.0  # wedge/health state moves over minutes; one peek per pane per minute, not per refresh
)
# A candidate only because of the bypass footer (no dialog marker) is almost every live pane
# and its state changes over hours: peek it every 5 min, not every minute (~50 spawns/min).
HEALTH_BYPASS_TTL = 300.0


def _health_warnings(name, bypass_only=False):
    """The engine owns health and inbound policy; this bridge only transports warnings.

    Cached for HEALTH_TTL: the dash refresh used to spawn one `cct peek --json` per candidate
    pane per pass (100 spawns a minute measured on host-a, cct-39). A bypass-only candidate (no
    dialog marker) uses HEALTH_BYPASS_TTL; a dialog pane keeps HEALTH_TTL, and the TTL is picked by
    the pane's state now, so a cached bypass result is re-peeked within HEALTH_TTL once a dialog shows.
    """
    hit = _HEALTH.get(name)
    if hit and time.monotonic() - hit[0] < (HEALTH_BYPASS_TTL if bypass_only else HEALTH_TTL):
        return list(hit[1])
    out = _health_warnings_uncached(name)
    _HEALTH[name] = (time.monotonic(), out)
    return list(out)


def _health_warnings_uncached(name):
    try:
        r = _cct(["peek", name, "--json", "--full"], 5)   # health only reads warnings: --full skips the transcript parse
        d = json.loads(r.stdout) if r.returncode in (0, 8) else None
        if not isinstance(d, dict):
            return []
        raw = d.get("warnings")
        warnings = [w for w in raw if isinstance(w, str)] if isinstance(raw, list) else []
        if d.get("wedged") and d.get("warning"):
            warnings.insert(0, d["warning"])
        return warnings
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []


def _capture(name, ansi=False, back=0):
    cmd = ["tmux", "capture-pane", "-p", "-t", f"={name}:"] + (["-e"] if ansi else []) + (["-S", f"-{back}"] if back else [])
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
    return r.stdout if r.returncode == 0 else ""


_CHATCAP: dict = {}  # name -> (window_activity, captured at, text): the chat poll's own capture memo (see _capture_quiet)


_BLANK_RUN = re.compile(r"\n(?:[ \t]*\n){2,}")


def _pane_view(raw):
    """The pane text the chat shows for an engine with no transcript view (agy, or an opencode whose session file is not there yet): the last 120 rows, the blank top dropped and every run of blank rows squeezed to one, so a TUI that paints its box at the bottom of a tall empty screen does not leave the body empty with the dialog scrolled out of sight."""
    txt = "\n".join(raw.rstrip().splitlines()[-120:]).lstrip("\n")
    return _BLANK_RUN.sub("\n\n", txt)


def _capture_quiet(name, tm):
    """The pane text for the chat's 'right now' strip, without a fork while the window is quiet. tmux's window_activity is in whole seconds, so a capture is only reused when it was
    taken AFTER that second was over: output that came later in the same second as an earlier capture can never be missed (a working agent's spinner moves every second, so its
    capture is simply taken every poll, as before). `tm` is the session list the caller already has."""
    row = tm.get(name)
    act = (row.get("wactivity") or 0) if isinstance(row, dict) else 0
    hit = _CHATCAP.get(name)
    if act and hit and hit[0] == act and hit[1] >= act + 1.0:
        return hit[2]
    t = time.time()
    text = _capture(name)
    if act:
        _CHATCAP[name] = (act, t, text)
        if len(_CHATCAP) > 64:
            for k in [k for k in _CHATCAP if k not in tm]:
                del _CHATCAP[k]
    return text


_CAP: dict = {}  # name -> (window_activity, text): the last capture, reused while the window has not changed (#25 C5)
CAPTURE_WORKERS = 8


def _captures(names, live):
    """Pane text for `names`: reused from _CAP when `#{window_activity}` is unchanged (tmux bumps it on any output, so an
    unchanged value means an unchanged screen), captured in parallel otherwise. One serial fork per session per tick was
    ~100 forks/s at 200 sessions in 2 s mode. A capture failure is None."""
    import concurrent.futures

    out, todo = {}, []
    for name in names:
        act = (live.get(name) or {}).get("wactivity")
        hit = _CAP.get(name)
        if act and hit and hit[0] == act:
            out[name] = hit[1]
        else:
            todo.append(name)
    if todo:

        def one(name):
            try:
                return name, _capture(name)
            except (OSError, subprocess.TimeoutExpired):
                return name, None

        with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(CAPTURE_WORKERS, len(todo))
        ) as ex:
            for name, text in ex.map(one, todo):
                out[name] = text
                if text is not None and (live.get(name) or {}).get("wactivity"):
                    _CAP[name] = (live[name]["wactivity"], text)
    for name in list(_CAP):
        if name not in live:
            del _CAP[name]
    return out


def poll_states_once(rows, prev_sizes):
    live = tmux_sessions()
    by_name = {r["name"]: r for r in rows}
    new = {}
    idx = transcript_index_cached()
    now = time.time()
    texts = _captures([n for n, t in live.items() if n in by_name and not t["dead"]], live)
    health_candidates = []
    health_bypass_only = {}  # name -> True when the bypass footer is the only reason
    for name, t in live.items():
        row = by_name.get(name)
        if row is None:  # hand-started tmux session, not a cct row: not ours to classify
            continue
        eng = row.get("engine") or "claude"
        if t["dead"]:
            new[name] = {
                "state": "dead-pane",
                "sub": "",
                "detail": "tmux pane process has exited",
                "text": "",
                "engine": eng,
            }
            continue
        text = texts.get(name)
        if text is None:
            new[name] = {
                "state": "unknown",
                "sub": "",
                "detail": "capture-pane failed",
                "text": "",
                "engine": eng,
            }
            continue
        path = None
        if eng == "claude":
            u = row.get("live_uuid") or row.get("mapping_uuid")
            path = (idx.get(u) or [None])[0] if u else None
        elif eng == "codex":
            lu = row.get("live_uuid")
            path = ROLLOUT_PATH.get(lu) if lu and lu != "unknown" else None
        tx = tx_facts(path, prev_sizes.get(path)) if path else None
        if tx:
            prev_sizes[path] = tx["size"]
        idle_s = now - t["wactivity"] if t.get("wactivity") else None
        res = classify_pane(eng, text, None, tx, idle_s)
        if res["need_ansi"]:
            try:
                ar = _capture(name, ansi=True)
                glyph = (PHRASES.get(eng) or PHRASES["claude"])["prompt"]
                arow = next((r for r in reversed(ar.splitlines()) if glyph and glyph in r), None)
                res = classify_pane(eng, text, arow, tx, idle_s)
            except (OSError, subprocess.TimeoutExpired):
                # silence is right: no ansi capture: the plain-text classification stands
                pass
        res["engine"] = eng
        # Candidate screening only: cct peek resolves account and file precedence.
        modal = res["state"] in ("idle", "input-busy", "blocked") and any(
            marker in text.lower() for marker in (PHRASES.get(eng) or PHRASES["claude"])["dialog"]
        )
        bypass = eng == "claude" and any(
            line.strip().startswith("⏵⏵ bypass permissions on") for line in text.splitlines()[-5:]
        )
        if modal or bypass:
            health_candidates.append(name)
            health_bypass_only[name] = not modal
        res["pane_idle_s"] = int(idle_s) if idle_s is not None else None
        res["at0"] = (
            now  # the moment these ages were measured: the wire derives their start from it, not from the request time (M22: a start derived from "now" slid by the time since this poll)
        )
        if tx:
            res["tx_age"] = int(tx["age"])
            res["tx_last"] = tx["last"]
        if res["state"] == "unknown":
            res["tail"] = [_box_strip(r) for r in _rows(text)[-4:]]
        new[name] = res
    if health_candidates:
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(CAPTURE_WORKERS, len(health_candidates))
        ) as ex:
            for name, warnings in zip(
                health_candidates,
                ex.map(
                    lambda n: _health_warnings(n, health_bypass_only[n]), health_candidates
                ),
            ):
                if warnings:
                    new[name]["warnings"] = warnings
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for name, res in new.items():
        old = STATE.get(name)
        if (
            old is None
            or old["state"] != res["state"]
            or (res["state"] in ("blocked", "error") and old.get("text") != res["text"])
        ):
            res["since"] = int(now)
            if old is not None:
                RING.append(
                    {
                        "ts": ts,
                        "name": name,
                        "old": old["state"],
                        "new": res["state"],
                        "text": res["text"],
                    }
                )
        else:
            res["since"] = old.get("since", int(now))
    for name in list(STATE):
        if name not in new:
            RING.append(
                {"ts": ts, "name": name, "old": STATE[name]["state"], "new": "dormant", "text": ""}
            )
            del STATE[name]
    STATE.update(new)


_IDX = {"t": 0.0, "v": {}}


def transcript_index_cached():
    if time.time() - _IDX["t"] > 10:
        _IDX["v"], _IDX["t"] = transcript_index(), time.time()
    return _IDX["v"]


def transcript_path_fresh(uuid):
    """The transcript file of a LIVE agent. A fresh agent's transcript does not exist before its first message, so the 10 s cached index cannot have it and the chat view
    showed the pane screen for up to 10 s (M19c leg B: the 8.5 s stall). When the uuid is missing the index is rebuilt on demand, at most once a second (65 ms for 46k files)."""
    paths = transcript_index_cached().get(uuid)
    if not paths and uuid and time.time() - _IDX.get("miss_t", 0.0) >= 1.0:
        _IDX["miss_t"] = time.time()
        _IDX["v"], _IDX["t"] = transcript_index(), time.time()
        paths = _IDX["v"].get(uuid)
    return (paths or [None])[0]


def poll_interval():
    """2s while a viewer asked for fast mode, POLL_S while any viewer is polling, 30s when nobody is looking."""
    now = time.time()
    if now - VIEW["fast_t"] < 30:
        return 2.0
    return POLL_S if now - VIEW["t"] < 60 else 30.0


def _poll_once(prev):
    """One poller pass, with its health recorded: never raises."""
    try:
        # the poller only needs engine/uuid per row, which change rarely: reuse the cached collect (<=120s old)
        cached = (
            CACHE["data"] if CACHE["data"] is not None and time.time() - CACHE["t"] < 120 else None
        )
        poll_states_once((cached or data())["rows"], prev)
        POLL_HEALTH["t"] = time.time()
    except Exception as e:  # never let a bad pane kill the poller -- but COUNT it, so the page can say the board is stale (#25 C8)
        POLL_HEALTH["errors"] += 1
        POLL_HEALTH["last_error"] = repr(e)[:200]
        dasherr.record_exception("dash", e, where="state poll"); print("state poll error:", repr(e), flush=True)


def release_memory(now=None):
    """Drop what is only worth keeping while someone is paging it (the anchor window), then hand freed heap back to the OS.
    Parsing a 64 MB transcript window leaves the allocator with a fragmented heap that glibc keeps (the dash sat at 1.3-1.7 GB
    RSS on host-a while the machine swapped); malloc_trim returns it. Runs from the poller loop, also while nobody is watching."""
    now = time.monotonic() if now is None else now
    for k in [k for k, v in list(_ACH.items()) if now - v[0] > ACH_TTL_S]:
        _ACH.pop(k, None)
    try:
        import ctypes

        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):  # not glibc (macOS, musl): nothing to trim
        pass


def poller():
    prev = {}
    last_release = 0.0
    while True:
        if time.monotonic() - last_release > 60:
            release_memory()
            last_release = time.monotonic()
        if (
            time.time() - VIEW["t"] > 300
        ):  # nobody has looked for 5 min: stop scraping panes (a new viewer resumes it within 2 s)
            time.sleep(2)
            continue
        _poll_once(prev)
        time.sleep(poll_interval())


def timeline_payload(now):
    """PARTIAL over-time view built from the set-task history in each status file (`tasks`: finished, plus the current `task`
    with `started_at`). States, blockers and questions are overwritten in place today, so they have no history here until
    the append-only status journal (agent-status v2) exists."""
    rows = {
        r.get("mapping_uuid"): r
        for r in ((CACHE["data"] or {}).get("rows") or [])
        if r.get("mapping_uuid")
    }
    by_name = {r["name"]: r for r in ((CACHE["data"] or {}).get("rows") or [])}
    out = []
    for d in load_status_files():
        uid = str(d.get("identifier") or "")
        r = rows.get(uid) or by_name.get(d.get("session_name")) or {}
        segs = []
        for t in d.get("tasks") or []:
            if not isinstance(t, dict):
                continue
            a, b = parse_ts(t.get("started_at")), parse_ts(t.get("ended_at"))
            if a is not None and t.get("task"):
                segs.append(
                    {
                        "s": a,
                        "e": b,
                        "t": str(t["task"])[:200],
                        "ref": str(t.get("ref") or ""),
                        "o": str(t.get("outcome") or "")[:200],
                    }
                )
        a = parse_ts(d.get("started_at"))
        if d.get("task") and a is not None and not any(g["s"] == a for g in segs):
            segs.append(
                {
                    "s": a,
                    "e": None,
                    "t": str(d["task"])[:200],
                    "ref": str(d.get("task_ref") or ""),
                    "o": "",
                }
            )
        if segs:
            segs.sort(key=lambda g: g["s"])
            out.append(
                {
                    "key": r.get("mapping_uuid") or uid or d.get("session_name"),
                    "name": r.get("name") or d.get("session_name") or uid,
                    "fleet": r.get("fleet") or "",
                    "live": r.get("state") == "live",
                    "segs": segs[-200:],
                }
            )
    out.sort(key=lambda x: (x["fleet"] == "", x["fleet"], x["name"]))
    return {"generated": int(now), "partial": True, "agents": out}


DONE_ARCHIVE_S = (
    48 * 3600
)  # a done roadmap row older than this leaves the live roadmap list (it stays in the history view)
_HN: dict = {}


def _hist_n(f):
    """Distinct roadmap items ever journaled for the fleet; memoized on the journal's (mtime, size)."""
    if reportdb.config() is not None:
        key = reportdb.history_key(f)   # memoised on the store's stat: no query, no walk over the history, unless something was written
    else:
        try:
            st = os.stat(f"{JOURNAL_DIR}/{f}.jsonl")
        except OSError:
            return 0
        key = (st.st_mtime_ns, st.st_size)
    if _HN.get(f, (None,))[0] != key:
        _HN[f] = (key, len({e.get("item") for e in journal_load(f) if e["k"] == "appeared"}))
    return _HN[f][1]


def _report_versions(fleet, db):
    """[(report ts, its roadmap rows, its manager)] oldest first: every stored version of the fleet's report (`db` = its DB history rows, None = the snapshot file)."""
    if db is not None:
        reps = [clean_version(fleet, b) for b, _seq in db]
    else:
        reps = [clean_report(d, fleet, d.get("host", "")) for d in (e["report"] for e in snapshot_load(fleet))]
    by_ts = {}
    for rep in reps:
        if rep and rep["ts"] is not None:
            by_ts[rep["ts"]] = rep
    return [(t, by_ts[t]["roadmap"], by_ts[t]["manager"]) for t in sorted(by_ts)]


_RMU: dict = {}  # fleet -> ((report ts, minute), series): looked at again when the report changed or a minute passed (the history is read, never written)
_RMU_IN: dict = {}  # fleet -> what its series was derived from (DB history only): the history rows, the report versions and events, the owners' status lists


def _series_of(fleet, sts, now):
    """The series of one fleet. With the DB history, a minute passing is no reason to derive it again: the version events are kept while the history rows are the same list, and the
    series itself while also every row owner's status list is (statusdb.history replaces the list of an agent that wrote; nothing else in the series depends on `now`)."""
    db = reportdb.rows(fleet)
    held = _RMU_IN.get(fleet)
    if db is not None and held and held["db"] is db:
        vers, events = held["vers"], held["events"]
        if all(sts.get(n) is held["sts"][n] for n in held["sts"]):
            return held["series"]
    else:
        vers = _report_versions(fleet, db)
        events = rmupdates.row_events([(t, rows) for t, rows, _m in vers])
    res = rmupdates.series([(t, rows) for t, rows, _m in vers], sts, vers[-1][2], now, events) if vers else {}
    if db is not None:
        _RMU_IN[fleet] = {"db": db, "vers": vers, "events": events, "series": res, "sts": {r["owner"]: sts.get(r["owner"]) for r in res.values()}}
    return res


def roadmap_series(fleet, rep_ts, now):
    """{item: {owner, explicit, updates (newest first), last}} for the fleet's roadmap rows, from the report history + the owners' agent-status history. Memoized."""
    key = (rep_ts, int(now // 60))
    hit = _RMU.get(fleet)
    if hit and hit[0] == key:
        return hit[1]
    try:
        res = _series_of(fleet, statusdb.history() or {}, now)
    except Exception as e:  # derived, read-only: never let it break the state payload
        dasherr.record_exception("dash", e, where="roadmap series"); print("roadmap series error:", repr(e), flush=True)
        res = {}
    _RMU[fleet] = (key, res)
    return res


def roadmap_updates(fleet, item, now=None):
    now = now or time.time()
    rep = (fleet_reports(now) or {}).get(fleet)
    res = (roadmap_series(fleet, rep["ts"] if rep else None, now) or {}).get(item)
    if res is None:
        return {
            "fleet": fleet,
            "item": item,
            "updates": [],
            "last": None,
            "owner": "",
            "known": False,
        }
    return {
        "fleet": fleet,
        "item": item,
        "known": True,
        "status_history": statusdb.history() is not None,
        **res,
    }


REPLY_MAX = 1500  # chars of a free-text reply to a report row
ACT_FILE = os.environ.get(
    "CCT_DASH_ITEMACT", f"{HOME}/.cct/dash-item-actions.json"
)  # {fleet: {"<kind>|<item>": {action, answer, ts}}}: what the human clicked on report rows (dash-side only)


def load_acts():
    return read_store(ACT_FILE)


_SIG_KEYS = (
    "item",
    "lane",
    "state",
    "note",
    "eta",
    "why",
    "task",
    "blocks",
    "doing",
    "agents",
    "answer_type",
    "agent",
    "since",
)


def _row_sig(it):
    """A row's SOURCE content (what the manager wrote, not what the dash derived): a click marker is valid only while this is unchanged."""
    return hashlib.sha1(
        json.dumps({k: it.get(k) for k in _SIG_KEYS}, sort_keys=True, default=str).encode()
    ).hexdigest()[:16]


def _row_owner(fleet, rep, kind, it, rows=None):
    """The ONLY agents a report row may address: a known, live-or-not session (local, or `host:name` on a polled remote host) that belongs to THIS fleet
    (the report's manager, the row's `agent`, or a lane's first agent). The names come from a file an agent wrote: anything else (another fleet's agent,
    an unknown name, a host that is not in ~/.cct/hosts) resolves to ''. A report published by a remote host addresses that host's agents. -> (owner, why-not)."""
    cand = (
        it.get("agent")
        or ((it.get("agents") or [None])[0] if kind == "lane" else None)
        or rep.get("manager")
        or ""
    )
    if not cand:
        return "", "no owning agent is known for this item"
    local = _local_host_labels()
    host, _, bare = cand.rpartition(":")
    if not host:
        host = rep.get("host") or ""
    if host in local:
        cand = bare  # a local host label in front of the name: it is this machine's agent
    else:
        if host not in _remote_hosts():
            return (
                "",
                f"the owning agent is on host '{host}', which this dashboard does not poll: answer it there",
            )
        cand = f"{host}:{bare}"
    row = (rows if rows is not None else known_rows()).get(cand)
    if not row or bool(row.get("remote")) != (host not in local):
        return "", f"'{cand}' is not a known session"
    if row.get("fleet") != fleet:
        return "", f"'{cand}' does not belong to fleet '{fleet}'"
    return cand, ""


def item_action_text(action, quoted, fleet, answer):
    """The message a dashboard click on a fleet-report row sends to the row's owner (also what the REPORT TEMPLATES tab shows)."""
    if action == "yn":
        return f'{human_ref(True)} answered {answer.upper()} to your fleet-report item "{quoted}" ({fleet}). Act on it, then drop or update the item in your next report.'
    if action == "reply":
        return f'{human_ref(True)} replied to your fleet-report item "{quoted}" ({fleet}): {answer} -- Act on it, then drop or update the item in your next report.'
    if action == "stale":
        return (
            f'{human_ref(True)} asks: is your fleet-report NEEDS-HUMAN item "{quoted}" ({fleet}) still relevant, or is it stale? If it is stale, deprecate it: drop it from your next report '
            f"(re-derive the whole report and refresh it via `cct fleet-report set`, never hand-write the file, then verify with `cct fleet-report show`). If it is still live, keep it. "
            f"The dashboard shows this row as pending until it changes."
        )
    return (
        f'{human_ref(True)} asks for MORE CONTEXT on your fleet-report item "{quoted}" ({fleet}): rewrite it self-contained (what, why it matters, expected outcome, the concrete '
        f"task that unblocks it), re-derive the whole report and refresh it via `cct fleet-report set` (never hand-write the file), then verify with `cct fleet-report show`. The dashboard shows this row as pending until it changes."
    )


def _asktimes():
    """(cct.asktimes, its Config), or None: when the human was shown and answered an ask is logged, the dash never fails over it."""
    try:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the repo root: dash/ sits beside cct/
        if root not in sys.path:
            sys.path.insert(0, root)
        from cct import asktimes
        from cct.config import Config

        return asktimes, Config.from_env(dict(os.environ))
    except Exception as e:  # no cct beside the dash, or a broken config: no log, the page is served
        dasherr.record_exception("dash", e, where="ask times unavailable", throttle_s=3600)
        return None


def _need_answered(fleet, item):
    """The human answered or closed a needs_human row."""
    if log := _asktimes():
        log[0].answered(log[1], log[0].need_key(fleet, item), "human")


def _asks_tried(headers, st):
    """Before /api/state is written: log a `try` for every ask IN THIS BODY not yet sent. Only for a page's own poll (a browser UA and the
    page's X-Viewer-Idle); that is a metric filter, not proof: any local process can copy the headers. -> (module, cfg, keys) or None."""
    if not (str(headers.get("User-Agent") or "").startswith("Mozilla/") and headers.get("X-Viewer-Idle") is not None):
        return None
    log = _asktimes()
    if not log:
        return None
    keys = [
        x["item_id"]
        for x in (st.get("inbox") or {}).get("items") or []
        if x.get("item_id") and x.get("status") == "open"
    ]
    for fleet, rep in (st.get("fleet_reports") or {}).items():
        keys += [log[0].need_key(fleet, it["item"]) for it in (rep or {}).get("needs_human") or [] if it.get("item")]
    keys = log[0].tried(log[1], keys)
    return (log[0], log[1], keys) if keys else None


def _asks_sent(asked, ok):
    if asked:
        asked[0].sent(asked[1], asked[2], ok)


def report_item_action(req, human, device=None):
    """A click on a fleet-report row: YES/NO for an item that declares answer_type yn, or MORE CONTEXT for any row. The item text is read from the CURRENT report
    (never trusted from the browser); the message goes to the owning agent via the same send path as the Inbox, and the click is recorded only if cct took it."""
    fleet, kind, item, action = (str(req.get(k) or "") for k in ("fleet", "kind", "item", "action"))
    if (
        not FLEET_NAME_RE.fullmatch(fleet)
        or kind not in ("needs", "road", "lane")
        or action not in ("yn", "context", "reply", "stale")
        or (action == "stale" and kind != "needs")
    ):
        return 400, {"ok": False, "error": "bad request"}
    rep = fleet_reports(time.time()).get(fleet)
    src, key = (
        {
            "needs": (rep or {}).get("needs_human"),
            "road": (rep or {}).get("roadmap"),
            "lane": (rep or {}).get("lanes"),
        }[kind],
        "lane" if kind == "lane" else "item",
    )
    it = next((x for x in src or [] if x.get(key) == item), None)
    if not it:
        return 404, {"ok": False, "error": "that item is not in the fleet's current report"}
    answer = str(req.get("answer") or "")
    if action == "yn" and (it.get("answer_type") != "yn" or answer not in ("yes", "no")):
        return 400, {"ok": False, "error": "this item does not take a yes/no answer"}
    if (
        action == "reply"
    ):  # the free-text general case; yes/no above is its closed form: same route, same owner rule, same send, same marker
        answer = re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+", " ", answer).strip()[:REPLY_MAX]
        if not answer:
            return 400, {"ok": False, "error": "the reply is empty; nothing was sent"}
    prev = (load_acts().get(fleet) or {}).get(f"{kind}|{item}")
    if action == "yn" and prev and prev.get("action") == "yn" and prev.get("sig") == _row_sig(it):
        return 409, {"ok": False, "error": "this row was already answered; nothing was sent"}
    owner, why = _row_owner(fleet, rep, kind, it)
    if not owner:
        return 409, {"ok": False, "error": why + "; NOTHING was sent"}
    quoted = re.sub(
        r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+", " ", item
    ).strip()  # QUOTED text only (agent-written: no newline may fake a header); `item` stays raw: it is the lookup/marker key
    text = item_action_text(action, quoted, fleet, answer)
    code, res = send_message(owner, text, human=human, device=device)
    if res.get("ok"):
        if human and kind == "needs" and action in ("yn", "reply"):
            _need_answered(fleet, item)
        with _ANS_LOCK:
            cur = load_acts()
            fa = cur.setdefault(fleet, {})
            live = (
                {f"needs|{x['item']}" for x in rep["needs_human"]}
                | {f"road|{x['item']}" for x in rep["roadmap"]}
                | {f"lane|{x['lane']}" for x in rep["lanes"]}
            )
            key = f"{kind}|{item}"
            gone = [k for k in fa if k not in live]  # rows that left the report take their markers with them
            keep_rows(ACT_FILE, [{"fleet": fleet, "key": k, **fa[k]} for k in [*gone, *([key] if key in fa and key not in gone else [])]])  # ... into the archive, like an answer this one replaces
            for k in gone:
                del fa[k]
            fa[key] = {
                "action": action,
                "answer": answer,
                "ts": time.time(),
                "sig": _row_sig(it),
                "owner": owner,
            }
            if not isinstance(cur, Unread):
                os.makedirs(os.path.dirname(ACT_FILE) or ".", mode=0o700, exist_ok=True)
                tmp = f"{ACT_FILE}.{os.getpid()}.tmp"
                with open(tmp, "w") as fh:
                    json.dump(cur, fh)
                os.replace(tmp, ACT_FILE)
    return code, res


_DR: dict = {}
DONE_RECENT_S, DONE_RECENT_MAX = 7 * 86400, 40


def _done_recent(f, now):
    """Roadmap items the fleet's REPORT marked done in the last 7 days, newest first: [{"item","ts"}]. Read from the journal (a done transition, or first seen already done and
    not a seed snapshot). This is what the fleet actually delivered, independent of `cct set-task --done`. Memoized on the journal's (mtime, size)."""
    if reportdb.config() is not None:
        key = reportdb.history_key(f)   # memoised on the store's stat: no query, no walk over the history, unless something was written
    else:
        try:
            st = os.stat(f"{JOURNAL_DIR}/{f}.jsonl")
        except OSError:
            return []
        key = (st.st_mtime_ns, st.st_size)
    if _DR.get(f, (None,))[0] != key:
        last = {}
        for e in journal_load(f):
            i = _txt(e.get("item"), 120)
            if (
                e["k"] == "state"
                and e.get("to") == "done"
                or e["k"] == "appeared"
                and e.get("state") == "done"
                and not e.get("seed")
            ):
                if i and isinstance(e.get("ts"), (int, float)):
                    last[i] = e["ts"]
        _DR[f] = (
            key,
            sorted(({"item": i, "ts": t} for i, t in last.items()), key=lambda x: -x["ts"]),
        )
    return [x for x in _DR[f][1] if x["ts"] >= now - DONE_RECENT_S][:DONE_RECENT_MAX]


# DASH-OWNED overlay of NEEDS-HUMAN rows the human archived: {"v":1,"archived":{"<fleet>":{"<item>":{"ts":epoch}}}}. It only HIDES the row in this dashboard (reversible); the fleet report file is
# never touched (one writer per fleet). It survives the manager re-deriving the row; the row's archived entry shows 'owner re-listed this' once the report was republished after the archive.
NEEDS_ARCHIVE_FILE = smallstores.file_path(
    "dash_archive", "CCT_DASH_NEEDS_ARCHIVE", f"{HOME}/.cct/dash-needs-archive.json"
)
NEEDS_ARCHIVE_MAX = 400


def load_needs_archive():
    d = _json(NEEDS_ARCHIVE_FILE) if os.path.isfile(NEEDS_ARCHIVE_FILE) else None
    a = (
        d.get("archived")
        if isinstance(d, dict) and d.get("v") == 1 and isinstance(d.get("archived"), dict)
        else {}
    )
    out = {}
    for f, items in list(a.items())[:200]:
        if isinstance(f, str) and FLEET_NAME_RE.fullmatch(f) and isinstance(items, dict):
            out[f] = {
                i: {"ts": v.get("ts")}
                for i, v in list(items.items())[:100]
                if isinstance(i, str)
                and i
                and isinstance(v, dict)
                and isinstance(v.get("ts"), (int, float))
            }
    return out


def set_needs_archive(mode, items):
    """mode archive|unarchive on [{fleet,item}]: archive only items that are in the fleet's CURRENT report (read here, never trusted from the browser)."""
    if (
        mode not in ("archive", "unarchive")
        or not isinstance(items, list)
        or not 0 < len(items) <= 200
    ):
        return 400, {"ok": False, "error": "bad request"}
    reps = fleet_reports(time.time())
    if smallstores.enabled("dash_archive"):
        clean = []
        for it in items:
            f, i = (it.get("fleet"), it.get("item")) if isinstance(it, dict) else (None, None)
            if not (isinstance(f, str) and FLEET_NAME_RE.fullmatch(f) and isinstance(i, str) and i):
                continue
            if mode == "unarchive" or i in {
                x.get("item") for x in (reps.get(f) or {}).get("needs_human") or []
            }:
                clean.append({"fleet": f, "item": i})
        if not clean:
            return 200, {"ok": True, "n": 0}
        code, res = smallstores.edit(
            "dash_archive", action="archive", mode=mode, items=clean, ts=time.time()
        )
        if code != 200:
            return code, res
        _SP["t"] = 0.0
        _FRM["key"] = None  # the archive overlay is read by the memoised fleet_reports section
        return 200, {"ok": True, "n": res["changed"]}
    n = 0
    with _ANS_LOCK:
        cur = load_needs_archive()
        for it in items:
            f, i = (it.get("fleet"), it.get("item")) if isinstance(it, dict) else (None, None)
            if not (isinstance(f, str) and FLEET_NAME_RE.fullmatch(f) and isinstance(i, str) and i):
                continue
            if mode == "archive":
                if i not in {x.get("item") for x in (reps.get(f) or {}).get("needs_human") or []}:
                    continue
                if i not in cur.get(f, {}) and len(cur.get(f, {})) >= 100:  # the reader keeps 100 per fleet: a 101st would be written and then silently dropped on the next load
                    return 409, {"ok": False, "error": "too many archived items in one fleet; un-archive some first"}
                if (
                    i not in cur.get(f, {})
                    and sum(len(v) for v in cur.values()) >= NEEDS_ARCHIVE_MAX
                ):
                    return 409, {
                        "ok": False,
                        "error": "too many archived items; un-archive some first",
                    }
                cur.setdefault(f, {})[i] = {"ts": time.time()}
                n += 1
            elif i in cur.get(f, {}):
                del cur[f][i]
                n += 1
        cur = {f: v for f, v in cur.items() if v}
        os.makedirs(os.path.dirname(NEEDS_ARCHIVE_FILE) or ".", mode=0o700, exist_ok=True)
        tmp = f"{NEEDS_ARCHIVE_FILE}.{os.getpid()}.tmp"
        with open(tmp, "w") as fh:
            json.dump({"v": 1, "archived": cur}, fh)
        os.replace(tmp, NEEDS_ARCHIVE_FILE)
    _SP["t"] = 0.0
    _FRM["key"] = None
    return 200, {"ok": True, "n": n}


FR_MEMO_S = 3.0  # ceiling: the fleet_reports section is never older than this, whatever the stamp says (the safety net of the per-section memo)
_FRM: dict = {"key": None, "t": 0.0, "v": None}


def _dir_sig(path):
    """(name, mtime_ns, size) of every file in a directory: an in-place append (the journal) does not move the DIRECTORY's mtime, so the files themselves are stat'ed (about 100 entries, ~1 ms)."""
    try:
        with os.scandir(path) as it:
            return tuple(sorted((e.name, e.stat().st_mtime_ns, e.stat().st_size) for e in it if e.is_file()))
    except OSError:
        return ()


def _fr_key():
    """Everything the fleet_reports section reads, as a cheap comparable: the report store (db stamp, else the report + journal directories file by file), the click-actions file, the manager-kick times, the polled
    row set and the remote poll (owners, liveness, remote reports). Time itself is covered by the FR_MEMO_S ceiling."""
    db = reportdb.stamp("fleet_reports")
    files = None if db is not None else (_dir_sig(REPORT_DIR), _dir_sig(JOURNAL_DIR))
    try:
        act = os.stat(ACT_FILE).st_mtime_ns
    except OSError:
        act = 0
    return (db, files, act, tuple(sorted(_KICKED.items())), id(CACHE.get("data")), _REMOTE.get("t"), _RSTAT.get("t"), id(_RSTAT.get("reports")))


def _reports_with_hist(now):
    """The fleet_reports section, memoised on _fr_key() (WO-2 step 2): a write to the report store, the journal, the actions file, a kick or a new poll rebuilds it; nothing changed = the same object, for at most FR_MEMO_S."""
    key = _fr_key()
    if _FRM["v"] is not None and _FRM["key"] == key and 0 <= now - _FRM["t"] <= FR_MEMO_S:
        return _FRM["v"]
    v = _reports_with_hist_build(now)
    _FRM.update(key=key, t=now, v=v)
    return v


def _reports_with_hist_build(now):
    reps = fleet_reports(now)
    journal_update(reps)
    acts_all, rows = load_acts(), known_rows()   # once per build, not once per fleet: it builds a dict of every row
    for f, r in reps.items():
        r["hist_n"] = _hist_n(f)
        r["done_recent"] = _done_recent(f, now)
        r["kicked_ts"] = _KICKED.get(
            f
        )  # when its manager was last nudged about a stale/missing report
        jd = _JD.get(f) or {}
        acts = acts_all.get(f) or {}
        for kind, key, lst in (
            ("needs", "item", r["needs_human"]),
            ("road", "item", r["roadmap"]),
            ("lane", "lane", r["lanes"]),
        ):
            for it in lst:
                it["owner"] = _row_owner(f, r, kind, it, rows)[
                    0
                ]  # where a click would go ('' = nowhere: the buttons are not offered)
                a = acts.get(f"{kind}|{it[key]}")
                if kind == "needs" and a and a.get("action") == "reply":
                    ow = rows.get(a.get("owner") or "") or {}
                    it["rstate"] = reply_view(a, it, ow.get("state") == "live", now)
                if (
                    not a or a.get("sig") != _row_sig(it)
                ):  # the row changed since the click (updated / re-raised): a fresh ask, fresh buttons
                    continue
                if a.get("action") == "yn":
                    it["act"] = {"action": "yn", "answer": a.get("answer"), "ts": a.get("ts")}
                elif a.get("action") == "reply":
                    it["act"] = {"action": "reply", "answer": a.get("answer"), "ts": a.get("ts")}
                elif (
                    a.get("action") in ("context", "stale")
                ):  # pending until THIS ROW's content changes (never compares the manager's clock with ours)
                    it["act"] = {"action": a["action"], "ts": a.get("ts"), "pending": True}
        arch = (
            load_needs_archive().get(f) or {}
        )  # archived NEEDS rows leave needs_human (every count and badge follows) and are listed in needs_archived
        r["needs_archived"] = [
            {
                **it,
                "archived_ts": arch[it["item"]]["ts"],
                "relisted": isinstance(r.get("ts"), (int, float))
                and r["ts"] > arch[it["item"]]["ts"],
            }
            for it in r["needs_human"]
            if it["item"] in arch
        ]
        r["needs_human"] = [it for it in r["needs_human"] if it["item"] not in arch]
        for it in r[
            "roadmap"
        ]:  # the report's own `since` wins; else when the item entered its current state, from the journal
            if it.get("since") is None:
                it["since"] = (jd.get("items") or {}).get(it["item"])
        t_now = time.time()
        series = roadmap_series(f, r.get("ts"), t_now)
        for it in r[
            "roadmap"
        ]:  # when the row (or its owner's status line about it) last changed, for the LAST UPDATE column
            it["last_upd"] = (series.get(it["item"]) or {}).get("last")
        for it in r[
            "roadmap"
        ]:  # DONE past 48h: RENDER-side archive only (live view hides it, history shows it); the report FILE is never touched (one writer per fleet)
            it["archived"] = (
                it.get("state") == "done"
                and isinstance(it.get("since"), (int, float))
                and t_now - it["since"] > DONE_ARCHIVE_S
            )
        for l in r["lanes"]:  # same for a lane: when its doing-line last changed
            if l.get("since") is None:
                l["since"] = ((jd.get("lanes") or {}).get(l["lane"]) or {}).get("since")
    return reps


_SP: dict = {"t": 0.0, "v": None}
_SP_LOCK = threading.Lock()
SP_MEMO_S = 1.5
POLL_HEALTH: dict = {
    "t": 0.0,
    "errors": 0,
    "last_error": "",
}  # #25: the poller's last good pass and its failures, shown as staleness


SP_STALE_S = 10.0   # a page that just opened may be answered with a build at most this old, instead of waiting for a new one
SP_WARM_S = 5.0     # the warmer rebuilds a kept payload older than this, so that a build within SP_STALE_S is (nearly) always there. On purpose it also runs with NO viewer (the poller slows after 5 min): the first open of the day must not wait


def _sp_privacy():
    """What decides what the payload may SHOW: a kept build is not served past a change of any of these."""
    out = []
    for p in (dashprivate.path(), HIDDEN_FILE, ORGS_FILE):
        try:
            st = os.stat(p)
            out.append((st.st_mtime_ns, st.st_size, st.st_ino))
        except OSError:
            out.append(None)
    return tuple(out)


def cold_payload(now=None):
    """/api/state for a page that has nothing on screen yet (X-State-Cold): a full build takes up to a second live, and the 1.5 s memo had always expired. The kept build is served if it is at most
    SP_STALE_S old, no write through the dash reset it (t == 0) and no privacy input changed since it was started; else the usual, fresh path. A status written by the CLI may show one poll later.
    No _SP_LOCK: a build in progress does not hold this answer up."""
    t = _SP["t"]   # read FIRST, then payload and privacy stamp as ONE pair: a build finishing in between must not pair an old payload with a new stamp
    v, priv = _SP.get("kept") or (None, None)
    if v is not None and t > 0 and 0 <= (now or time.time()) - t <= SP_STALE_S and priv == _sp_privacy():
        return v
    return state_payload()


def warm_once(now=None):
    """One warmer step: rebuild (and pre-serialise) a payload older than SP_WARM_S. Never raises; after a failure it waits SP_WARM_S."""
    now = now or time.time()
    if now - _SP["t"] < SP_WARM_S or now - _SP.get("warm_fail", 0.0) < SP_WARM_S:
        return
    try:
        _state_body(state_payload())
    except Exception as e:
        _SP["warm_fail"] = now
        dasherr.record_exception("dash", e, where="state warmer", throttle_s=3600)


def state_warmer(stop=None):
    stop = stop or threading.Event()
    while not stop.wait(1.0):
        warm_once()


def state_payload():
    """The page's state, memoised for SP_MEMO_S (#25 C4): it was recomputed in full per viewer every 2-10 s, and the inbox half parses
    the whole store, runs verify_attempt and may write under _ANS_LOCK. Every viewer within the window gets the one computation."""
    now = time.time()
    stamp = status_stamp()   # a status write expires the memo at once (WO-1); None = a write within the last 50 ms, rebuild
    if _SP["v"] is not None and now - _SP["t"] <= SP_MEMO_S and stamp is not None and stamp == _SP.get("stamp"):
        return _SP["v"]
    with _SP_LOCK:
        now = time.time()
        stamp = status_stamp()
        if _SP["v"] is None or now - _SP["t"] > SP_MEMO_S or stamp is None or stamp != _SP.get("stamp"):
            _SP["stamp"] = stamp
            priv = _sp_privacy()   # taken BEFORE the build: a change during it must not be remembered as seen
            if _SP["t"] == 0.0:
                _SP["t"] = -1.0   # so that a write DURING the build (it sets 0.0) is told apart
            t0 = _SP["t"]
            v = _state_payload()
            _SP["v"] = v
            _SP["kept"] = (v, priv)
            _SP["t"] = now if _SP["t"] == t0 else 0.0   # a write meanwhile: this build may predate it, so it is not fresh
        return _SP["v"]


_STATE_TIMING: dict = {"t": 0.0, "ms": {}, "total": 0.0}   # WO-2 step 1: how long each section of the LAST state build took (sent as Server-Timing; never in the body, so ETags are untouched)


def server_timing_header(now=None):
    """`Server-Timing` value for /api/state: one entry per section of the build that produced the answer, the total, and how old that build is (a memo hit is a 3 ms answer to a build made `age` ago)."""
    st = _STATE_TIMING
    parts = [f"{k};dur={v:.1f}" for k, v in st["ms"].items()] + [f"total;dur={st['total']:.1f}", f"age;dur={max(0.0, ((now or time.time()) - st['t']) * 1000):.0f}"]
    return ", ".join(parts)


def _state_payload():
    _t0, _tm, _mark = time.perf_counter(), {}, [time.perf_counter()]

    def lap(name):  # milliseconds since the previous lap, added to `name`
        t = time.perf_counter(); _tm[name] = _tm.get(name, 0.0) + (t - _mark[0]) * 1000; _mark[0] = t

    counts = collections.Counter(v["state"] for v in STATE.values())
    unc = [
        {"name": n, "tail": v.get("tail", [])} for n, v in STATE.items() if v["state"] == "unknown"
    ]
    now = time.time()
    lap("states")
    statuses, registry = load_status_files(), load_registry()
    lap("status_files")
    declared, disagree = {}, {}
    sidx, hidx = status_index(statuses), {}
    rst = _RSTAT.get("hosts") or {}
    for r in (CACHE["data"] or {}).get("rows") or []:
        if r.get(
            "remote"
        ):  # a remote row declares into ITS host's status store, polled into _RSTAT (same split as current_declared)
            h, _, base = r["name"].partition(":")
            dv = (
                declared_view(declared_for(base, None, rst.get(h) or [], None, _hidx(hidx, h, rst)), now)
                if h in rst
                else None
            )
        else:
            dv = declared_view(
                declared_for(r["name"], r.get("mapping_uuid"), statuses, registry, sidx), now
            )
        if dv:
            _mark_stale(dv, r, now)
            dv["uuid"] = r.get("mapping_uuid") or ""
            declared[r["name"]] = dv
            st = STATE.get(r["name"])
            dg = disagreement(
                st["state"] if st else None, st.get("pane_idle_s") if st else None, dv
            )
            if dg:
                disagree[r["name"]] = dg
    lap("declared")
    inbox = inbox_view(current_declared(now), now, None, set(_RSTAT.get("ok") or ()), True)
    lap("inbox")
    for x in inbox["items"]:
        if x["status"] == "open" and x["kind"] in ("q", "hard") and x["name"] in declared:
            declared[x["name"]]["needs_human"] = True
            if x["kind"] == "q":
                declared[x["name"]]["open_q"] = declared[x["name"]].get("open_q", 0) + 1
    summ = load_summaries()
    summaries = {}
    for r in (CACHE["data"] or {}).get("rows") or []:
        sm = summary_for(r, summ, now)
        if sm:
            summaries[r["name"]] = sm
    lap("summaries")
    out = {
        "generated": int(now),
        "ready": True,
        "remote_ready": bool(
            _REMOTE["t"] or not _remote_hosts()
        ),  # ready = the LOCAL reports/declared/orgs are in this reply (never wait for the first ssh cycle, `cct db pull` alone takes 15-90 s); remote_ready = remote rows merged
        "poll_s": poll_interval(),
        "declared": declared,
        "disagree": disagree,
        "inbox": inbox,
        "summaries": summaries,
        "summarizer": summarizer_state(now),
        "states": dict(STATE),
        "counts": dict(counts),
        "tmux_error": _TMUX_ERR["msg"],   # non-empty while the roster is a stale one because `tmux list-sessions` failed
        "unclassified": unc,
        "ring": (list(RING)[-60:], lap("summarizer_states"))[0],
        "fleet_reports": (_reports_with_hist(now), lap("fleet_reports"))[0],
        "fleet_kicks": kick_view(),
        "fleet_subs": (fleet_subs_view((CACHE.get("data") or {}).get("rows")), lap("fleet_kicks_subs"))[0],
        "fleet_reports_db": dict(reportdb.READ_STATE),
        **(
            {"agent_status_db": dict(statusdb.READ_STATE)}
            if reportdb.config("agent_status") is not None
            else {}
        ),
        "orgs": load_orgs(),
        "org_runners": org_runners(),
        "hidden": load_hidden_cfg(),
        "hidden_clicks": load_hidden(),
        "build": BUILD,
        # #25 C8: never silently stale. state_t is the last GOOD poll; the page shows "stale since" when it falls behind poll_s.
        "state_t": int(POLL_HEALTH["t"]),
        "poll_errors": POLL_HEALTH["errors"],
        "report_rows_skipped": DB_SKIPPED["n"],
        "poll_error": POLL_HEALTH["last_error"],
    }
    stops = _norevive_load()[1]
    if stops:  # every send to a local agent is held: the page says so and offers the repair
        out["stop_list"] = stops
    lap("orgs_etc")
    _STATE_TIMING.update(t=time.time(), ms=_tm, total=(time.perf_counter() - _t0) * 1000)
    return out


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else None


def resolve_columns(rows):
    """Make age / tok / model resolve for EVERY row, or say why not. Backfills from every source that holds the fact (transcript or rollout size and
    mtime, mapping started_at); whatever is still unknown gets row["why"][col] = [short label, long reason].
    Never leaves a column silently empty. Idempotent: safe to run on cached rows again."""
    for r in rows:
        why = {}
        eng, remote, uid = r.get("engine"), bool(r.get("remote")), r.get("mapping_uuid") or ""
        if remote:  # cct top --json carries no transcript size, model or uuid for another machine's rows (filed to cct-dev): say so, do not guess
            host = r["name"].partition(":")[0]
            if "(unreachable)" in r["name"] or any(
                "did not answer" in f for f in r.get("flags") or []
            ):
                reason = ["host down", f"{host} did not answer the last poll over ssh"]
            else:
                reason = [
                    "remote: n/a",
                    f"`cct top --json` on {host} does not report transcript size or model (waits for cctd federation); age comes from its last message",
                ]
        else:
            reason = None
            if eng == "codex" and uid:
                cp = codex_rollout(uid)
                if cp:
                    try:
                        st = os.stat(cp)
                        r["tx_bytes"] = r.get("tx_bytes") or st.st_size
                        r["tx_mtime"] = r.get("tx_mtime") or int(st.st_mtime)
                    except OSError:
                        # silence is right: a transcript that vanished: no size or mtime on this row
                        pass
                    if not r.get("model"):
                        r["model"] = last_model(cp, claude=False) or ""
            if (
                not eng and uid and not r.get("tx_bytes")
            ):  # engine missing from the mapping but the uuid has a claude transcript: use it
                paths = transcript_index_cached().get(uid)
                if paths:
                    try:
                        st = os.stat(paths[0])
                        r["tx_bytes"], r["tx_mtime"] = st.st_size, int(st.st_mtime)
                        r["msg_ts"] = r.get("msg_ts") or last_msg_ts(paths[0])
                        r["chat_ts"], r["work_ts"] = last_msg_ts(paths[0], kind=1), last_msg_ts(paths[0], kind=2)
                        r["model"] = r.get("model") or last_model(paths[0]) or ""
                        r["engine_guess"] = "claude"
                    except OSError:
                        # silence is right: a transcript that vanished: no size or mtime on this row
                        pass
            if not eng and not uid and not r.get("started"):
                reason = [
                    "empty mapping",
                    "the mapping file has no engine, uuid or start time (a probe or a broken create)",
                ]
            elif r.get("paneless"):  # CALLS: its own healthy state, never "a failed or aborted create"
                reason = [
                    "pane-less",
                    "a registered pane-less identity (kind=call): no pane or transcript by"
                    " design — cct send <name> stores its messages in its inbox",
                ]
            elif eng == "dummy":
                reason = ["test engine", "a dummy engine used by cct tests: it has no transcript"]
            elif not uid and eng in ("claude", None, ""):
                reason = [
                    "no uuid",
                    "the mapping has no conversation uuid, so there is no transcript to read (a failed or aborted create)",
                ]
            elif not uid and eng == "codex":
                reason = [
                    "no uuid",
                    "codex mapping without a rollout uuid (revive would use resume --last); never matched by cwd and time",
                ]
            elif eng == "agy":
                reason = ["n/a (agy)", "agy keeps no transcript this dashboard can read"]
            elif eng in engtx.STORES and not r.get("tx_bytes"):
                reason = ["no session file", f"{eng} has no session file for this id yet (it writes one on the first message, and deletes a session that never got one)"]
            elif eng == "claude" and "transcript missing" in (r.get("flags") or []):
                reason = [
                    "no transcript",
                    "claude has no transcript file for this uuid (it never ran, or the file was deleted)",
                ]
            elif eng == "codex" and uid and not r.get("tx_bytes"):
                reason = ["no rollout", "no codex rollout file for this uuid"]
        # age: last real message, else the file's mtime, else the mapping's start time
        if _num(r.get("msg_ts")):
            r["age_ts"], r["age_src"] = r["msg_ts"], "message"
        elif _num(r.get("tx_mtime")):
            r["age_ts"], r["age_src"] = r["tx_mtime"], "file"
        elif _num(r.get("started")):
            r["age_ts"], r["age_src"] = r["started"], "created"
        else:
            r.pop("age_ts", None), r.pop("age_src", None)
        r["age_txt"] = r.get("age_str") or ""
        if not (r.get("age_ts") or r["age_txt"]):
            why["age"] = reason or [
                "unknown",
                "no message, transcript or start time is recorded for this session",
            ]
        if not _num(r.get("tx_bytes")):
            why["tok"] = reason or ["unknown", "no transcript size is known for this session"]
        if not r.get("model"):
            if reason:
                why["model"] = reason
            elif _num(r.get("tx_bytes")):
                why["model"] = [
                    "never answered",
                    "its transcript has no assistant answer yet, so no model is recorded",
                ]
            else:
                why["model"] = ["unknown", "no model is recorded for this session"]
        if r.get("ram_mb") is None:
            why["ram"] = (
                ["asleep", "not running: no process, so no RAM"]
                if r.get("state") != "live"
                else [
                    "n/a",
                    "RAM is not reported for this session" + (" (remote host)" if remote else ""),
                ]
            )
        if why:
            r["why"] = why
        else:
            r.pop("why", None)
    return rows


BOXSTUCK_DIR = os.environ.get(
    "CCT_DASH_BOXSTUCK", f"{HOME}/.cct/box-stuck"
)  # cct/boxstuck.py (#390): one record per pane whose input box holds text cct cannot prove is its own
BOXSTUCK_AFTER_COUNT, BOXSTUCK_AFTER_SECS = (
    3,
    300.0,
)  # cct's own flag thresholds (boxstuck._AFTER_COUNT / _AFTER_SECS); the dash never imports cct
_BS: dict = {"t": 0.0, "v": {}}


def box_stuck_map(now=None):
    """{agent: refused sends waiting} for every FLAGGED stuck box (3 refusals or 5 min, same rule as `cct peek --json` box_stuck). Read-only; cached 2 s."""
    now = time.time() if now is None else now
    if now - _BS["t"] < 2 and now >= _BS["t"]:
        return _BS["v"]
    out = {}
    try:
        names = os.listdir(BOXSTUCK_DIR)
    except OSError:
        names = []
    for fn in names:
        if not fn.endswith(".json"):
            continue
        rec = _json(os.path.join(BOXSTUCK_DIR, fn))
        if not isinstance(rec, dict):
            continue
        try:
            count, first = int(rec.get("count") or 0), float(rec.get("first") or now)
        except (TypeError, ValueError):
            continue
        if count >= BOXSTUCK_AFTER_COUNT or now - first >= BOXSTUCK_AFTER_SECS:
            out[fn[:-5]] = max(count, 1)
    _BS["t"], _BS["v"] = now, out
    return out


def box_stuck_flag(n):
    return f"input box stuck: {n} message{'s' if n != 1 else ''} waiting"


def _rollout_glob(uid):
    """Last resort for a codex rollout neither the fd links nor the 60 s index know: walk the tree for this one id."""
    rp = glob.glob(os.path.expanduser(f"~/.codex/sessions/**/rollout-*-{uid}.jsonl"), recursive=True)
    return rp[0] if rp else None


def collect():
    ram, kids = ram_by_pid()
    idx = transcript_index()
    _IDX["v"], _IDX["t"] = idx, time.time()  # D20: this fresh index is also the cached one, so the chat path does not walk the transcripts again within 10 s of a collect
    stuck = box_stuck_map()  # once, not twice per live row (and one consistent answer for the whole pass)
    live = tmux_sessions()
    v2 = {}
    for p in glob.glob(f"{MAP_DIR}/ids/*.json"):
        d = _json(p)
        if d and d.get("name"):
            v2.setdefault(d["name"], []).append(d)
    rows = []
    uuid_names: dict[str, list[str]] = {}
    for p in sorted(glob.glob(f"{MAP_DIR}/*.json")):
        m = _json(p)
        name = os.path.basename(p)[:-5]
        if not isinstance(m, dict):
            rows.append({"name": name, "flags": ["unreadable mapping"], "state": "broken"})
            continue
        if (m.get("archive") or {}).get("state") == "archived":
            continue
        uid = m.get("uuid") or ""
        recs = v2.get(name, [])
        rec = recs[0] if recs else None
        if ((rec or m).get("archive") or {}).get("state") == "archived":
            continue
        t = live.get(name)
        row = {
            "name": name,
            "engine": m.get("engine"),
            "cwd": m.get("cwd"),
            "mapping_uuid": uid,
            "cct_uuid": m.get("cct_uuid"),
            "v2_uuid": rec.get("engine_uuid") if rec else None,
            "fleet": m.get("fleet") or "",
            "account": m.get("account") or "",
            "tags": (m.get("tags") or []) + (["remote-control"] if (m.get("engine_args") or {}).get("flag") else []),   # `cct engine-args`
            "role": m.get("role") or "",
            "parent": m.get("parent") or "",
            "spawned_by": m.get("spawned_by") or "",
            "model": m.get("model") or "",
            "started": m.get("started_at"),
            "state": "live" if t else "dormant",
            "flags": [],
            "loc": LOCAL_LOC,
        }
        if str(m.get("kind") or "") == "call":  # CALLS: a registered pane-less identity (kind=call)
            row["paneless"] = True
        if uid:
            uuid_names.setdefault(uid, []).append(name)
        if t:
            pi = proc_info(t["pid"])
            row["ram_mb"], row["procs"] = ram(t["pid"])
            row.update(
                acct=t["acct"],
                size=t["size"],
                attached=t["attached"],
                activity=t["activity"],
                live_uuid=pi["argv_uuid"],
                cfg=pi["cfg"] or "default",
                tok=pi["tok"],
                proc=pi["engine"],
            )
            if row["engine"] == "codex":
                ids = open_rollouts(t["pid"], kids)
                row["live_uuid"] = ids[0] if ids else "unknown"
                if len(ids) > 1:
                    row["flags"].append(
                        "codex holds several rollout files: " + ", ".join(i[:8] for i in ids)
                    )
                if ids:
                    # D20: open_rollouts (the line above) just read this file's path from the process's own fd link; a walk of the whole ~/.codex/sessions tree per live
                    # codex row found the same file. The 60 s index and then the walk remain as fallbacks.
                    rp = ROLLOUT_PATH.get(ids[0]) or codex_rollout(ids[0]) or _rollout_glob(ids[0])
                    lm = last_model(rp, claude=False) if rp else None
                    if lm:
                        row["model"] = lm
            elif row["engine"] == "agy":
                row["live_uuid"] = "unknown"
            if t["dead"]:
                row["flags"].append("pane dead")
            row["flags"].extend(STATE.get(name, {}).get("warnings", []))
            if name in stuck:
                row["flags"].append(box_stuck_flag(stuck[name]))
            if t["acct"] not in ("", "a") and not (pi["cfg"] or "").endswith(f".claude-{t['acct']}"):
                row["flags"].append("pill/config mismatch")
        row["org"], row["org_source"], row["org_detail"] = resolve_org(row)
        nonclaude = row["engine"] in ("codex", "agy", *engtx.STORES)
        row["junk"] = name.startswith("-") or (not uid and not t and not nonclaude)
        if row.get("paneless"):
            # CALLS: a kind=call identity is a HEALTHY registered agent (no pane by design),
            # not the empty-mapping/failed-create debris shape it otherwise matches — never
            # junk-hidden, and its flag below says what it is instead of "no uuid".
            row["junk"] = False
        if not t and row["engine"] in ("codex", "agy"):
            row["live_uuid"] = "unknown"
        if not uid and row["engine"] in ("codex", "agy"):
            row["flags"].append(
                "mapping has no uuid; revive would use resume --last (wrong-conversation risk)"
            )
        elif not uid and not nonclaude:
            row["flags"].append(
                "pane-less (kind=call): no pane by design; sends store in its inbox"
                if row.get("paneless")
                else "no uuid"
            )
        elif row["engine"] == "claude":
            paths = idx.get(uid)
            if not paths:
                row["flags"].append("transcript missing")
            else:
                st = os.stat(paths[0])
                row["tx_mb"] = round(st.st_size / 1e6, 1)
                row["tx_mtime"] = int(st.st_mtime)
                term, hops = terminal(uid, idx)
                if hops:
                    row["rolled_to"] = term
                    row["flags"].append(
                        f"ROLLED: mapping points at the older file; real conversation is {term}"
                    )
                tpath = (idx.get(term) or paths)[0]
                row["msg_ts"] = last_msg_ts(tpath)
                row["chat_ts"], row["work_ts"] = last_msg_ts(tpath, kind=1), last_msg_ts(tpath, kind=2)
                try:
                    row["tx_bytes"] = os.stat(tpath).st_size
                except OSError:
                    # silence is right: a transcript that vanished: no size on this row
                    pass
                lm = last_model(tpath)
                if lm:
                    row["model"] = lm
                if len(paths) > 1:
                    row["flags"].append("uuid in multiple files")
        if row["engine"] == "codex" and uid:
            cp = codex_rollout(uid)
            if cp:
                row["msg_ts"] = last_msg_ts(cp, codex=True)
                try:
                    row["tx_bytes"] = os.stat(cp).st_size
                except OSError:
                    # silence is right: a rollout that vanished: no size on this row
                    pass
        if row["engine"] in engtx.STORES and (uid or row["engine"] == "crush"):  # crush pins no id: its store is found by cwd
            # `name` fills opencode's {name} candidate db; `row` guards it (#1316: a private fleet's store, or a shared
            # ROW_GUARDED one, is never resolved without a real non-private row)
            store_facts(row, engtx.path_for(row["engine"], uid, cwd=str(m.get("cwd") or ""), name=row["name"], row=row))
        if rec and uid and rec.get("engine_uuid") and rec["engine_uuid"] != uid:
            row["flags"].append("mirror != v2 uuid")
        if len(recs) > 1:
            row["flags"].append("duplicate v2 records")
        if not rec and not row.get("paneless"):  # a kind=call identity registers no v2 record by design
            row["flags"].append("no v2 record")
        lu = row.get("live_uuid")
        if (
            lu and lu != "unknown" and uid and lu != uid
        ):  # "unknown" is the placeholder for "no open rollout/transcript seen", not a uuid
            row["flags"].append("live uuid != mapping uuid")
        rows.append(row)
    for u, names in uuid_names.items():
        if len(names) > 1:
            for r in rows:
                if r["name"] in names:
                    r["flags"].append(
                        "shares uuid: " + ", ".join(n for n in names if n != r["name"])
                    )
    rows.extend(
        _REMOTE["rows"]
    )  # other machines (pre-federation bridge); counted below like local rows
    resolve_columns(rows)
    for r in rows:  # contracts/dash-sessions-row: every promised key exists, an unknown value is "" / [] / False (null only for engine); swarm-board joins on these
        for k in (
            "cwd",
            "fleet",
            "account",
            "model",
            "loc",
            "org",
            "state",
            "mapping_uuid",
            "cct_uuid",
            "v2_uuid",
            "live_uuid",
        ):
            if (
                k in r
                and r[k] is None
                or k in ("cwd", "fleet", "account", "model", "loc", "org", "state")
                and k not in r
            ):
                r[k] = ""
        for k in ("tags", "flags"):
            if not isinstance(r.get(k), list):
                r[k] = []
        r.setdefault("engine", None)
        r.setdefault("junk", False)
    return {
        "generated": int(time.time()),
        "map_dir": MAP_DIR,
        "counts": {
            "total": len(rows),
            "live": sum(r["state"] == "live" for r in rows),
            "flagged": sum(bool(r["flags"]) for r in rows),
            "junk": sum(bool(r.get("junk")) for r in rows),
            "ram_mb": sum(r.get("ram_mb", 0) for r in rows),
        },
        "rows": rows,
    }


_DATA_LOCK = threading.Lock()


def data():
    """The cached collect(), refreshed at most once per TTL by ONE caller (#25 C3): when the TTL expired, every concurrent
    /api/sessions, chat and send request used to run collect() (ps, tmux, mapping glob, transcript index) at once."""
    now = time.time()
    if CACHE["data"] is not None and now - CACHE["t"] <= TTL:
        return CACHE["data"]
    with _DATA_LOCK:
        now = time.time()
        if (
            CACHE["data"] is None or now - CACHE["t"] > TTL
        ):  # re-checked under the lock: the waiters take the winner's result
            CACHE["data"], CACHE["t"] = collect(), now
        return CACHE["data"]


# the dashboard icon: a neon-green terminal prompt on the dark background (inline: no external files, no fonts). ICON_URL / ICON_DOT_URL are SVG data: URLs (the dot = unread messages),
# APPLE_ICON is the URL of a 180 px PNG file for the iPhone home-screen shortcut. ICON_LINKS goes into the <head> of EVERY page the dashboard serves.
ICON_URL = "data:image/svg+xml,%3Csvg%20xmlns=%22http://www.w3.org/2000/svg%22%20viewBox=%220%200%2064%2064%22%3E%3Cdefs%3E%3Cfilter%20id=%22g%22%20x=%22-30%25%22%20y=%22-30%25%22%20width=%22160%25%22%20height=%22160%25%22%3E%3CfeGaussianBlur%20stdDeviation=%222.2%22%20result=%22b%22/%3E%3CfeMerge%3E%3CfeMergeNode%20in=%22b%22/%3E%3CfeMergeNode%20in=%22SourceGraphic%22/%3E%3C/feMerge%3E%3C/filter%3E%3C/defs%3E%3Crect%20width=%2264%22%20height=%2264%22%20rx=%2214%22%20fill=%22%230a0e0b%22/%3E%3Crect%20x=%221.5%22%20y=%221.5%22%20width=%2261%22%20height=%2261%22%20rx=%2212.5%22%20fill=%22none%22%20stroke=%22%23245138%22%20stroke-width=%221.5%22/%3E%3Cg%20filter=%22url%28%23g%29%22%20fill=%22none%22%20stroke=%22%2300ff41%22%20stroke-width=%227%22%20stroke-linecap=%22round%22%20stroke-linejoin=%22round%22%3E%3Cpath%20d=%22M17%2020%20L33%2032%20L17%2044%22/%3E%3Cpath%20d=%22M38%2046%20H50%22/%3E%3C/g%3E%3C/svg%3E"
ICON_DOT_URL = "data:image/svg+xml,%3Csvg%20xmlns=%22http://www.w3.org/2000/svg%22%20viewBox=%220%200%2064%2064%22%3E%3Cdefs%3E%3Cfilter%20id=%22g%22%20x=%22-30%25%22%20y=%22-30%25%22%20width=%22160%25%22%20height=%22160%25%22%3E%3CfeGaussianBlur%20stdDeviation=%222.2%22%20result=%22b%22/%3E%3CfeMerge%3E%3CfeMergeNode%20in=%22b%22/%3E%3CfeMergeNode%20in=%22SourceGraphic%22/%3E%3C/feMerge%3E%3C/filter%3E%3C/defs%3E%3Crect%20width=%2264%22%20height=%2264%22%20rx=%2214%22%20fill=%22%230a0e0b%22/%3E%3Crect%20x=%221.5%22%20y=%221.5%22%20width=%2261%22%20height=%2261%22%20rx=%2212.5%22%20fill=%22none%22%20stroke=%22%23245138%22%20stroke-width=%221.5%22/%3E%3Cg%20filter=%22url%28%23g%29%22%20fill=%22none%22%20stroke=%22%2300ff41%22%20stroke-width=%227%22%20stroke-linecap=%22round%22%20stroke-linejoin=%22round%22%3E%3Cpath%20d=%22M17%2020%20L33%2032%20L17%2044%22/%3E%3Cpath%20d=%22M38%2046%20H50%22/%3E%3C/g%3E%3Ccircle%20cx=%2252%22%20cy=%2212%22%20r=%229%22%20fill=%22%23ff3b3b%22%20stroke=%22%230a0e0b%22%20stroke-width=%223%22/%3E%3C/svg%3E"
APPLE_ICON = "/pwa/apple-touch-icon.png"  # the PNG file in dash/static/pwa/, served by do_GET like the PWA icons
ICON_LINKS = (
    f'<link id="fav" rel="icon" type="image/svg+xml" href="{ICON_URL}">'
    f'<link rel="apple-touch-icon" sizes="180x180" href="{APPLE_ICON}">'
    '<meta name="theme-color" content="#0a0e0b">'
    '<link rel="manifest" href="/manifest.webmanifest">'
)
_PAGE_FILE = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")).read()
PLUGINS = dashplugins.load(taken_ids=frozenset(re.findall(r'\bid="([^"]+)"', _PAGE_FILE)))
# the org filter's options (`CCT_DASH_ORG_OPTIONS`, comma list; unset = only "all orgs")
ORG_OPTIONS = tuple(o.strip() for o in _profile_value("CCT_DASH_ORG_OPTIONS").split(",") if o.strip())
CALL_AGENT = cctnames.call_agent()
_HTML_RAW = (
    dashplugins.fill_page(_PAGE_FILE, PLUGINS, sorted((set(HOST_META) - {"local"}) | set(HOST_NAME_ALIAS) | set(HOST_NAME_ALIAS.values())), ORG_OPTIONS)
    .replace("__HUMAN_NAME__", json.dumps(HUMAN_NAME)[1:-1].replace("<", "\\u003c"), 1)  # CCT_HUMAN_NAME in the page's script (js-escaped) ...
    .replace("__CALL_AGENT__", CALL_AGENT, 1)  # a session name: a-z, 0-9 and hyphens
    .replace("__CALL_AGENT_OLD__", cctnames.old_call_agents(CALL_AGENT), 1)
    .replace("__HU__", html.escape(HUMAN_NAME or "you"))  # ... and in its markup (html-escaped); "" = the neutral wording
    .replace("__AFK__", f"{html.escape(HUMAN_NAME)} AFK" if HUMAN_NAME else "AFK")
    .replace("__SLEEP__", f"{html.escape(HUMAN_NAME.upper())} IS SLEEPING / AFK" if HUMAN_NAME else "YOU ARE SLEEPING / AFK")
)
# PER-BOOT DASH TOKEN (#24 C1): every POST must carry it in `X-Dash`. The page gets it when it is served and its fetch wrapper
# adds the header; a local script that only knows the URL (a prompt-injected agent on this box curling /api/send as the human,
# /api/answer, /api/kill, /api/afk) cannot. CAVEAT, stated: a process that can GET / on loopback can read the token, so this
# separates "knows the port" from "read the page"; full separation needs the sandbox tiers blocking the port, not this.
DASH_TOKEN = secrets.token_hex(16)
BUILD = hashlib.sha1((_HTML_RAW + DASH_TOKEN).encode()).hexdigest()[
    :10
]  # a tab opened before a restart compares this with /api/state and offers a reload
HTML = _HTML_RAW.replace("__BUILD__", BUILD, 1).replace("__DASH_TOKEN__", DASH_TOKEN, 1).replace("<!--ICONS-->", ICON_LINKS, 1).replace("__FAV_DOT__", ICON_DOT_URL, 1).replace("__FAV__", ICON_URL, 1)

_RE_BEFORE = frozenset("(,=:[!&|?{};+-*%<>~^")  # a "/" after one of these (or at the start) opens a regex literal; after an identifier, number, ")" or "]" it is a division
_RE_WORDS = frozenset(("return", "typeof", "case", "in", "of", "delete", "void", "throw", "new", "else", "do", "yield", "await", "instanceof"))


def strip_js(src):
    """Comments and indentation out of the page's script, for the wire only (the source file keeps them). A real little lexer, not a regex: strings, template literals (with nested ${ } and backticks),
    regex literals (told from division by the previous token) and both comment kinds are tracked, so a "//" inside a string / regex / template is never touched. A line comment leaves its newline (ASI
    semantics are unchanged), a block comment with a newline becomes a newline, else a space. Leading indentation, trailing blanks and runs of blank lines are dropped only in plain code (never inside a
    template string). A regex literal directly after ")" is read as a division: do not write `if (x) /re/.test(y)` in the page script. Returns None when the lexer ends
    in a state other than plain code (the caller then serves the script as it is)."""
    out, i, n = [], 0, len(src)
    stack = []  # one entry per open "${": the brace depth to return to template mode at
    depth = 0
    prev = ""  # the last significant token's last char (or the word when it was a keyword)
    bol = True  # at the start of a line in plain code: indentation is dropped
    ws = ""  # plain-code spaces seen since the last token: written only when a token follows (a line's trailing blanks are dropped here, never by a regex over the output)
    last_nl = True  # the last thing written was a plain-code newline: a run of blank lines collapses to one (also decided here, so text inside a template string is never touched)

    def emit(s):
        nonlocal bol, ws, last_nl
        if ws:
            out.append(ws)
            ws = ""
        out.append(s)
        bol = False
        last_nl = False

    def scan_template(i):  # i is just after the opening backtick or after the "}" closing a ${ }: copy text up to the next ${ or the closing backtick
        j = i
        while j < n:
            ch = src[j]
            if ch == "\\":
                j += 2
            elif ch == "`":
                out.append(src[i : j + 1])
                return j + 1, False
            elif ch == "$" and src[j + 1 : j + 2] == "{":
                out.append(src[i : j + 2])
                return j + 2, True
            else:
                j += 1
        raise ValueError("unterminated template")

    try:
        while i < n:
            ch = src[i]
            if ch == "\n":
                ws = ""
                if not last_nl:
                    out.append("\n")
                    last_nl = True
                bol = True
                i += 1
            elif ch in " \t\r":
                if not bol and ch != "\r":
                    ws += ch
                i += 1
            elif ch == "/" and src[i + 1 : i + 2] == "/":
                j = src.find("\n", i)
                i = n if j < 0 else j
            elif ch == "/" and src[i + 1 : i + 2] == "*":
                j = src.find("*/", i + 2)
                if j < 0:
                    return None
                if "\n" in src[i:j]:
                    ws = ""
                    if not last_nl:
                        out.append("\n")
                        last_nl = True
                    bol = True
                elif not bol:
                    ws += " "
                i = j + 2
            elif ch in "'\"":
                j = i + 1
                while j < n and src[j] != ch:
                    if src[j] == "\\":
                        j += 1
                    if src[j] == "\n":
                        return None
                    j += 1
                if j >= n:
                    return None
                emit(src[i : j + 1])
                i, prev = j + 1, "s"
            elif ch == "`":
                emit("`")
                i, more = scan_template(i + 1)
                if more:
                    stack.append(depth)
                    depth = 0
                    prev = "{"
                else:
                    prev = "s"
            elif ch == "{":
                depth += 1
                emit(ch)
                i, prev = i + 1, "{"
            elif ch == "}":
                if depth == 0 and stack:
                    emit("}")
                    depth = stack.pop()
                    i, more = scan_template(i + 1)
                    if more:
                        stack.append(depth)
                        depth = 0
                        prev = "{"
                    else:
                        prev = "s"
                else:
                    depth -= 1
                    emit(ch)
                    i, prev = i + 1, "}"
            elif ch == "/":
                if prev == "" or prev in _RE_BEFORE or prev in _RE_WORDS or prev == "}":
                    j, cls = i + 1, False  # a regex literal
                    while j < n:
                        d = src[j]
                        if d == "\\":
                            j += 1
                        elif d == "\n":
                            return None
                        elif d == "[":
                            cls = True
                        elif d == "]":
                            cls = False
                        elif d == "/" and not cls:
                            break
                        j += 1
                    j += 1
                    while j < n and (src[j].isalnum() or src[j] == "_"):
                        j += 1
                    emit(src[i:j])
                    i, prev = j, "r"
                else:
                    emit(ch)
                    i, prev = i + 1, ch
            elif ch.isalnum() or ch in "_$":
                j = i
                while j < n and (src[j].isalnum() or src[j] in "_$"):
                    j += 1
                w = src[i:j]
                emit(w)
                i, prev = j, (w if w in _RE_WORDS else "w")
            else:
                emit(ch)
                i, prev = i + 1, (")" if ch in ")]" else ch)
        if stack or depth != 0:
            return None
    except (ValueError, IndexError):
        return None
    return "".join(out)


ASSET_CACHE = "public, max-age=31536000, immutable"  # /assets/<hash>.js|css: the name IS the content hash, so a changed page gets a new URL and an old one never changes


def split_page(raw, build, token, icons, fav_dot, fav):
    """The page as a SMALL shell + two immutable assets. The 480 KB page used to be re-sent (150 KB gzip) on every load and reload because it carries the per-boot token and so is no-store. Now the
    shell (markup, a tiny `window.__BOOT` with the per-boot token / build / favicons) is no-store and ~17 KB, while the big <style> and <script> are served from /assets/<sha1-10 of their bytes>.css|js
    with a one-year immutable cache: a reload costs the shell only. The script never contains the token (it reads __BOOT), so the cached file holds nothing per boot or private.
    -> (shell html, {path: (ctype, plain bytes)}) or None when the page is not the one-style-one-script shape (then the whole page is served inline as before)."""
    css_m, js_m = list(re.finditer(r"<style>(.*?)</style>", raw, re.S)), list(re.finditer(r"<script>(.*?)</script>", raw, re.S))
    if len(css_m) != 1 or len(js_m) != 1:
        return None
    js = (
        js_m[0]
        .group(1)
        .replace('const DASH_TOKEN="__DASH_TOKEN__"', "0", 1)  # declared by the shell (the line the scripts that read the token from the page look for)
        .replace('const BUILD="__BUILD__"', "0", 1)
        .replace('BUILD!=="__BUILD__"', 'BUILD!==""', 1)
        .replace('{on:"__FAV_DOT__",off:"__FAV__"}', "{on:__BOOT.favdot,off:__BOOT.fav}", 1)
        .replace('FAV.on!=="__FAV_DOT__"', 'FAV.on!==""', 1)
    )
    small = strip_js(js)
    if small and len(small) > len(js) // 2:  # a lexer that lost half the script went wrong: serve it whole
        js = small
    css = css_m[0].group(1)
    if re.search(r"__(DASH_TOKEN|BUILD|FAV_DOT|FAV)__", js + css):
        return None
    hc, hj = (hashlib.sha1(x.encode()).hexdigest()[:10] for x in (css, js))
    boot = json.dumps({"favdot": fav_dot, "fav": fav}).replace("</", "<\\/")
    shell = raw[: css_m[0].start()] + f'<link rel="stylesheet" href="/assets/{hc}.css">' + raw[css_m[0].end() : js_m[0].start()]
    shell += f'<script>const DASH_TOKEN="{token}",BUILD="{build}";window.__BOOT={boot}</script><script src="/assets/{hj}.js"></script>' + raw[js_m[0].end() :]
    shell = shell.replace("<!--ICONS-->", icons, 1)
    return shell, {f"/assets/{hc}.css": ("text/css; charset=utf-8", css.encode()), f"/assets/{hj}.js": ("text/javascript; charset=utf-8", js.encode())}


_HTML0 = HTML  # the string the shell was made from: a replaced HTML (a test) is served as it is
_SPLIT = split_page(_HTML_RAW, BUILD, DASH_TOKEN, ICON_LINKS, ICON_DOT_URL, ICON_URL)
ASSETS: dict = {}  # path -> (ctype, plain, gzip): made once at boot (the page's two assets, plus the loaded plugins' panel scripts)
ASSETS = {p: (ct, b, gzip.compress(b, 9, mtime=0)) for p, (ct, b) in {**(_SPLIT[1] if _SPLIT else {}), **PLUGINS.assets()}.items()}

# INSTALLABLE PWA (ROADMAP 2): a web manifest + a minimal service worker, both served by this dash only (same _guard as every page: this machine or the owner's Tailscale devices; no new listener).
# The worker caches the APP SHELL only (the page, its two hashed assets, the icons) so the installed app opens with its chrome when the network is gone; it never touches /api/* (or any other path):
# no API data is ever stored, an API call is the browser's own network request.
PWA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "pwa")
PWA_ICONS = {f"/pwa/icon-{n}.png": n for n in (192, 512)}
PWA_MANIFEST = json.dumps(
    {
        "name": "cct",
        "short_name": "cct",
        "description": "cct fleet dashboard",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0a0e0b",
        "theme_color": "#0a0e0b",
        "icons": [{"src": p, "sizes": f"{n}x{n}", "type": "image/png", "purpose": "any maskable"} for p, n in PWA_ICONS.items()],
    }
).encode()
_SW_TEMPLATE = """// cct dash service worker (build __BUILD__): caches the app shell only. /api/* and everything not listed here goes straight to the network, never into a cache.
const CACHE = "cct-shell-__BUILD__";
const SHELL = __SHELL__;
const SPA = new RegExp("^(?:/|/index\\\\.html|" + __SPA__ + ")$"); // the page's own URLs (the client-routed paths); any other navigation (/api/*, /state, raw reports, downloads) is the browser's own request
const ASSET = /^\\/(assets|pwa)\\//;
self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL.map((u) => (u === "/" ? new Request(u, { cache: "reload" }) : u)))).then(() => self.skipWaiting()));
});
self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys().then((ks) => Promise.all(ks.filter((k) => k.startsWith("cct-shell-") && k !== CACHE).map((k) => caches.delete(k)))).then(() => self.clients.claim()));
});
self.addEventListener("fetch", (e) => {
  const r = e.request, u = new URL(r.url);
  if (r.method !== "GET" || u.origin !== self.location.origin) return;
  if (r.mode === "navigate") {
    if (!SPA.test(u.pathname)) return;
    // the shell carries the per-boot token, so the network wins; the cached copy is only the offline fallback
    e.respondWith(fetch(r).then((res) => { if (res.ok) { const c = res.clone(); caches.open(CACHE).then((k) => k.put("/", c)); } return res; }).catch(() => caches.match("/").then((m) => m || new Response("offline", { status: 503 }))));
    return;
  }
  if (ASSET.test(u.pathname)) {
    e.respondWith(caches.match(r).then((m) => m || fetch(r).then((res) => { if (res.ok) { const c = res.clone(); caches.open(CACHE).then((k) => k.put(r, c)); } return res; })));
  }
});
// Phone push (dash/webpush.py): the message is ONE line of text and nothing else is taken from it. A tap opens one fixed page.
self.addEventListener("push", (e) => {
  const line = e.data ? e.data.text().slice(0, 100) : "";
  e.waitUntil(self.registration.showNotification("cct", { body: line, icon: "/pwa/icon-192.png" }));
});
self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  e.waitUntil(self.clients.matchAll({ type: "window" }).then((cs) => (cs.length ? cs[0].focus().then((c) => c.navigate("/inbox")) : self.clients.openWindow("/inbox"))));
});
"""


def sw_body() -> bytes:
    shell = ["/"] + sorted(ASSETS) + sorted(PWA_ICONS)
    return _SW_TEMPLATE.replace("__BUILD__", BUILD).replace("__SHELL__", json.dumps(shell)).replace("__SPA__", json.dumps(SPA_PATH_RE.pattern)).encode()


_PAGE: dict = {"src": None, "plain": b"", "gz": b""}


def page_bytes():
    """D8: the page as bytes and as gzip, made ONCE per boot (level 9: it is paid once, so the smallest result). Every page load used to encode the 400+ KB string, hash it and, because
    the 8-entry gzip cache is shared with the polled JSON bodies and the page was soon pushed out of it, compress it again. Keyed on the HTML string itself, so a replaced HTML is rebuilt.
    No ETag on purpose: the page carries the per-boot token and must not sit in a browser cache (Cache-Control stays no-store)."""
    src = HTML
    if _PAGE["src"] is not src:
        plain = (_SPLIT[0] if _SPLIT and src is _HTML0 else src).encode()
        gz = gzip.compress(plain, 9, mtime=0)
        _PAGE.update(plain=plain, gz=gz, src=src)
    return _PAGE["plain"], _PAGE["gz"]


_ADDRS: dict = {"t": 0.0, "v": set()}


def own_addrs():
    """Loopback plus every address of this machine; refreshed every 60s."""
    if time.time() - _ADDRS["t"] > 60:
        try:
            # rc ignored on purpose: a failed `hostname -I` prints nothing, so addrs stays the loopback set
            r = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=5)
            addrs = set(r.stdout.split())
        except (
            OSError,
            subprocess.SubprocessError,
        ):  # #25: in the request path; a missing `hostname` must not 500 every request
            addrs = set(_ADDRS["v"])
        _ADDRS["v"] = {"127.0.0.1", "::1", *addrs}
        _ADDRS["t"] = time.time()
    return _ADDRS["v"]


_RUNNERS_C = {"t": 0.0, "v": {}}
RUNNERS_TTL_S = 60


def org_runners():
    """{org: {"runner": "scope"|"container", "net": {"mode": "none"|"allowlist"|"full", "allow": [...]}}} from `cct org runner --json`, cached for a minute. A failing or odd answer
    gives {} (the dash then shows no runner chip), never an error. Only the first ask waits for cct: an expired answer is served while a thread fetches the next one (the call took 300 ms of a page's /api/state)."""
    now = time.time()
    if now - _RUNNERS_C["t"] < RUNNERS_TTL_S:
        return _RUNNERS_C["v"]
    if not _RUNNERS_C["t"]:
        return _runners_fetch()
    _RUNNERS_C["t"] = now   # claimed: no second thread within the TTL
    held = _RUNNERS_C["v"]
    threading.Thread(target=_runners_fetch, name="org-runners", daemon=True).start()
    return held


def _runners_fetch():
    now = time.time()
    out = {}
    try:
        r = _cct(["org", "runner", "--json"], 15)
        j = json.loads(r.stdout) if r.returncode == 0 else {}
        for o in j.get("orgs") or []:
            if not isinstance(o, dict) or not isinstance(o.get("org"), str):
                continue
            kind = "container" if o.get("runner") == "container" else "scope"
            ent = {"runner": kind}
            n = o.get("net")
            if kind == "container" and isinstance(n, dict) and n.get("mode") in ("none", "allowlist", "full"):
                ent["net"] = {"mode": n["mode"], "allow": [_txt(a, 80) for a in (n.get("allow") or [])[:20] if isinstance(a, str)]}
            out[o["org"][:60]] = ent
    except Exception:
        out = {}
    _RUNNERS_C["t"], _RUNNERS_C["v"] = now, out
    return out


def _cct(args, timeout, stdin=None):
    """`cct <args>` captured, with the dash's own tmux client vars removed (it must never target ITS pane). One place for what
    eight call sites each spelled out (#25)."""
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    return subprocess.run(["cct", *args], input=stdin, capture_output=True, text=True, timeout=timeout, env=env)


NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,100}")


KILL_WAIT_S = 5.0  # how long /api/kill holds the request open for `cct kill`; a slower kill finishes in the background (#25)


def kill_session(name):
    """`cct kill` (host only, mapping kept). Only for names that are live tmux sessions.

    #25 C6: `cct kill` can take 45 s and the request held a server thread (and the browser's spinner) for all of it -- the
    504 class the async /api/send fixed. It runs on its own thread now and the request waits at most KILL_WAIT_S: an answer
    inside that is the old, honest result (rc, output); past it the reply is 202 `pending` and the session list shows the
    outcome on its next poll."""
    if not NAME_RE.fullmatch(name) or name not in tmux_sessions():
        return 404, {"ok": False, "error": f"no live session {name!r}"}
    box: dict = {}
    _KILLING.add(name)
    norevive(name, True)   # the human stopped it: a plain send must not wake it again, a queued one is held

    def run():
        try:
            box["r"] = _cct(["kill", name], 45)
        except (
            OSError,
            subprocess.SubprocessError,
        ) as e:  # a missing cct / the 45 s cap: reported, never a dead thread
            box["err"] = str(e)
        finally:
            _KILLING.discard(name)
        CACHE["data"] = None

    th = threading.Thread(target=run, daemon=True, name="kill-" + name)
    th.start()
    th.join(KILL_WAIT_S)
    if th.is_alive():
        return 202, {
            "ok": True,
            "pending": True,
            "out": f"cct kill {name} is still running; the list updates when it ends",
        }
    r = box.get("r")
    if r is None:
        return 500, {"ok": False, "error": box.get("err", "kill failed")[:300]}
    return (200 if r.returncode == 0 else 500), {
        "ok": r.returncode == 0,
        "rc": r.returncode,
        "out": (r.stdout + r.stderr).strip()[:300],
    }


# ---------------------------------------------------------------------------
# CHAT VIEW + SEND. Both are same-machine-only (the server may listen on all interfaces and has no login):
# the chat shows conversation contents and send types into agents that run with permissions bypassed.
# ---------------------------------------------------------------------------
SEND_MAX = 200_000  # chars of one human message (Claude Code takes a paste of this size as one "[Pasted text]"); every cap in the chain is raised to match
SEND_BODY_MAX = 1_048_576  # request-size cap of /api/send (1 MB)
ARGV_BODY_MAX = 30_000  # bytes: a body longer than this rides `cct send --file`, never argv (one argv element tops out at 128 KB, and a shell line at far less)
HUMAN_LABEL = dashchat.HUMAN_NAME  # = the profile's CCT_HUMAN (~/.cct/config); what cct stamps for a send that is positively the human
_DEVICE_MARKERS = (
    (r"\biphone\b", "iphone"),
    (r"\bipad\b", "ipad"),
    (r"\bandroid\b", "android"),
    (r"\bwindows\b", "windows"),
    (r"\b(?:macos|macintosh|mac os x|mac)\b", "mac"),
    (r"\blinux\b", "linux"),
)


def browser_device(req, headers):
    """Resolve display metadata separately from the guarded browser origin."""
    hint = req.get("device_hint")
    if not isinstance(hint, str) or not hint:
        hint = headers.get("User-Agent", "")
    override = req.get("device_override")
    override = override[:512] if isinstance(override, str) else ""
    slug = re.sub(r"[^a-z0-9]+", "-", override.lower()).strip("-")[:20].rstrip("-")
    hint = hint[:512]
    device = slug or next(
        (name for marker, name in _DEVICE_MARKERS if re.search(marker, hint, re.I)), "dash"
    )
    return {
        "device_hint": hint,
        "device_override": override,
        "device": device,
        "sender": f"{HUMAN_LABEL}@{device}",   # display/audit label: the dashboard host is no longer shown; the bus origin (CCT_SEND_ORIGIN) is unchanged
    }


def browser_like(headers):
    """True for a request a BROWSER made from this dashboard's own page: a same-origin Origin plus a browser User-Agent.
    (Sec-Fetch-* is not usable: browsers omit it on plain http to a non-localhost address, which is how the phone connects.)
    A lazy local script (curl, an agent's helper) sends neither. A script that forges both can still claim to be the human:
    the guard already limits who can call this API at all, and that residual risk is accepted and documented."""
    host, origin, ua = (
        headers.get("Host", ""),
        headers.get("Origin", ""),
        headers.get("User-Agent", ""),
    )
    return bool(host) and bool(origin) and origin_ok(origin, host) and ua.startswith("Mozilla/")


SEND_LABELS = {
    0: ("ok", "delivered and verified"),
    5: (
        "warn",
        "delivered but UNCONFIRMED: the text was typed and Enter pressed, nothing proves a turn started. Check the screen; do not resend",
    ),
    3: (
        "bad",
        "NOT delivered: the target was busy or not ready, nothing was sent. You can try again",
    ),
    2: ("bad", "NOT delivered: blocked (dialog, rate limit or usage cap)"),
    6: ("bad", "NOT sent: someone is typing in that pane"),
    4: ("bad", "NOT delivered: the target needs a login"),
    11: ("bad", "NOT delivered: this host's cct settings file cannot be read"),
    9: (
        "warn",
        "QUEUED: the target host is unreachable, so cct holds the message on this machine and delivers it, in order and once, when the link is back. Do not resend (cct-15)",
    ),
    8: (
        "bad",
        "NOT delivered: HELD by the target's inbound gate — the text reached its harness, Claude never saw it, and a re-send is held too. The receiver's human reviews it in that pane (cct peek shows the hold) (#129)",
    ),
    12: (
        "warn",
        "IN PROGRESS: an earlier send with this dedup key is still running; nothing was typed by this one. Ask again with the same key for its verdict; do not resend without it",
    ),
}
_SENDING: set = set()
SEND_HOOKS: list = []  # callables(job) run after a send job finishes (the /api/v1 stream's send.status); never raise into the queue
_SENDJOBS: dict = {}  # send_id -> job record for the async /api/send (pruned after 10 min)
_SEND_LOCK = threading.Lock()
_CHATC: dict = {}
CHATC_MAX = 24


def _chatc_put(name, entry):
    """One entry per agent ever opened, each up to 5000 parsed items: the least recently stored goes past CHATC_MAX."""
    _CHATC.pop(name, None)
    _CHATC[name] = entry
    while len(_CHATC) > CHATC_MAX:
        _CHATC.pop(next(iter(_CHATC)), None)


def known_rows():
    return {r["name"]: r for r in (data()["rows"])}


def live_tail(name, eng):
    """What the agent is doing RIGHT NOW, from its screen: the spinner row (with its time/token counter) and the last few
    lines of in-progress output above the input box. The transcript only gets a message once the agent finishes it."""
    ph = PHRASES.get(eng) or PHRASES["claude"]
    spinner, keep = None, []
    for r in content_rows(_capture_quiet(name, tmux_sessions_recent()), ph)[-14:]:   # D3: no fork while the window is quiet (the session list is the one chat_payload just read)
        s2, low = _box_strip(r), r.lower()
        if (
            not s2
            or any(f in low for f in ph["footer"])
            or (ph["prompt"] and r.lstrip().startswith(ph["prompt"]))
            or "focus-events" in low  # claude's tmux hint, pure noise on the page
            or s2.strip() == name  # the bare agent-name row
        ):
            continue
        turn = spinner_text(r, ph)
        if turn:
            spinner = turn
            continue
        keep.append(s2[:300])
    return {"spinner": spinner, "tail": keep[-6:]}


LIVE_REPLY_MAX_S = 600  # one stream never lives longer (the page re-opens it while the turn goes on)
LIVE_REPLY_IDLE_S = 5.0  # the turn is over when no spinner row has shown for this long
LIVE_REPLY_REMOTE_MAX = 3  # concurrent remote streams (each samples over ssh): more tabs than this fall back to the normal poll
LIVE_REPLY_LOCAL_S, LIVE_REPLY_REMOTE_S, LIVE_REPLY_HB_S = 0.6, 2.0, 15.0
LIVE_REPLY_LINES, LIVE_REPLY_CHARS = 80, 8000
LIVE_SPINNER_ROWS = 40  # the turn row is this close to the bottom (codex: up to ~20 rows above its composer)
LIVE_REPLY_SCROLLBACK = 200  # history rows the stream reads above the window
_LR_REMOTE = threading.Semaphore(LIVE_REPLY_REMOTE_MAX)
_ASSISTANT_MARK = ("\u25cf", "\u2022")  # claude "●", codex "•": the row that starts an assistant block on the screen


def live_reply_on():
    """/api/chat/live streams the in-progress reply of an agent whose turn is running. DEFAULT ON (measured on prod 12-09: a working open chat -50 % bytes, no CPU cost); CCT_DASH_LIVE_REPLY=0 (or off/false/no) turns it off.
    (A dash-only env key: cct/knownkeys.py and docs/CONFIG.md list only the keys written in cct/ and bin/.)"""
    return os.environ.get("CCT_DASH_LIVE_REPLY", "1").strip().lower() not in ("0", "off", "false", "no")


def live_reply_engine(eng):
    """The engine whose prose rules apply to `eng`, or None (another engine: the raw block as before). A name PHRASES does not know is read with claude's phrases, so with claude's rules too."""
    eng = eng if eng in PHRASES else "claude"
    return eng if prose.has_rules(eng) else None


def live_reply_extract(text, eng, name=""):
    """-> {working, spinner, reply}: from a pane capture, the spinner row and the text of the assistant block in progress (from the last assistant marker down, without the
    input box, footer and spinner), capped at LIVE_REPLY_LINES lines / LIVE_REPLY_CHARS chars. `working` = a spinner row is on the screen.
    For an engine with prose rules (dash/prose.py) the reply is its prose only, "" when there is none or the filter fails: never the raw rows."""
    ph = PHRASES.get(eng) or PHRASES["claude"]
    rows = content_rows(text, ph)[-200:]
    spinner, keep, start = None, [], 0
    for i, r in enumerate(rows):
        s2, low = _box_strip(r), r.lower()
        if (
            not s2
            or any(f in low for f in ph["footer"])
            or (ph["prompt"] and (r.lstrip().startswith(ph["prompt"]) or s2.startswith(ph["prompt"])))
            or "focus-events" in low
            or s2.strip() == name
        ):
            continue
        turn = spinner_text(r, ph)
        if turn:
            if len(rows) - i <= LIVE_SPINNER_ROWS:   # a spinner frame left in the history above the window is not a running turn
                spinner = turn
            continue
        if r.lstrip().startswith(_ASSISTANT_MARK):
            start = len(keep)
        keep.append(r.rstrip())
    rules = live_reply_engine(eng)
    if rules:
        try:
            out = prose.prose_of(text, rules, ph["prompt"], lambda r: spinner_text(r, ph) is not None)
        except Exception:
            out = ""
        out = "\n".join(out.split("\n")[-LIVE_REPLY_LINES:])
    else:
        out = "\n".join(x for x in keep[start:][-LIVE_REPLY_LINES:] if _box_strip(x))
    return {"working": spinner is not None, "spinner": spinner, "reply": out[-LIVE_REPLY_CHARS:], "prose": bool(rules)}


def live_row_private(name):
    """True when the agent is in a private fleet: its pane text must never reach /api/chat/live (the same flag as chat_payload). The fleet file is read by mtime; the row lookup runs only when a private fleet exists."""
    if not dashprivate.fleets():
        return False
    row = known_rows().get(name)
    return row is None or dashprivate.is_private_row(row)   # a row that vanished mid-stream (renamed, moved into a private fleet) counts as private


def live_reply_source(name):
    """-> (kind, sample_fn, interval): how to read this agent's screen. None when it is unknown or not live. Remote agents go through `cct peek host:name` (which rides the warm ssh
    connection when CCT_SSH_MUX is on)."""
    r = known_rows().get(name)
    if r is None or dashprivate.is_private_row(r) or not ((r.get("state") == "live") if r.get("remote") else (name in tmux_sessions())):
        return None
    eng = r.get("engine") or "claude"
    if r.get("remote"):
        def smp():
            try:
                p = _cct(["peek", name, "80", "--full"], 20)   # the live reply reads the screen
            except subprocess.TimeoutExpired:
                return None
            return _ANSI_ANY.sub("", p.stdout) if p.returncode == 0 else None
        return "remote", eng, smp, LIVE_REPLY_REMOTE_S
    back = LIVE_REPLY_SCROLLBACK if live_reply_engine(eng) else 0   # a reply taller than the window keeps its first row (the one that says it is prose) in the history
    return "local", eng, lambda: _capture(name, back=back), LIVE_REPLY_LOCAL_S


def live_reply_events(name, write, now=time.time, sleep=time.sleep, source=None, max_s=LIVE_REPLY_MAX_S):
    """Drive one stream: call write(bytes) for each SSE frame until the turn is over (`idle`), the client is gone (write raises), or max_s. Frames: `live` (changed spinner/reply),
    `idle` (no spinner for LIVE_REPLY_IDLE_S: the page goes back to its normal poll), `: hb` comments. Returns why it ended."""
    src = source or live_reply_source(name)
    if not src:
        return "unknown"
    kind, eng, smp, every = src
    t0 = last = hb = now()
    seen, quiet, prev = None, None, None   # prev: the reply text the page already holds (frames after the first carry only what was APPENDED)
    while now() - t0 < max_s:
        if live_row_private(name):   # the fleet turned private while the stream runs: no more pane text, the page goes back to its normal (stubbed) poll
            write(b"event: idle\ndata: {}\n\n")
            return "private"
        try:
            txt = smp()
        except Exception:
            txt = None
        v = None if txt is None else live_reply_extract(txt, eng, name)
        if txt is not None and live_row_private(name):   # asked again AFTER the sample, before anything is written: a flip during a slow `cct peek` must not send that text
            write(b"event: idle\ndata: {}\n\n")
            return "private"
        t = now()
        if v is not None:
            if v["working"]:
                quiet = None
            elif quiet is None:
                quiet = t
            key = (v["spinner"], v["reply"])
            if key != seen:
                seen = key
                d = {"spinner": v["spinner"], "working": v["working"], "prose": v["prose"]}
                if prev is not None and v["reply"].startswith(prev):   # the common case while a reply grows (and when only the spinner timer ticked): the suffix, not the whole text again
                    d["a"], d["n"] = v["reply"][len(prev):], len(v["reply"].encode("utf-16-le", "surrogatepass")) // 2   # the page counts UTF-16 units (an emoji is 2), not code points
                else:
                    d["reply"] = v["reply"]   # the first frame, or the capped window slid: the whole text
                prev = v["reply"]
                write(("event: live\ndata: " + json.dumps(d) + "\n\n").encode())
                hb = t
            if quiet is not None and t - quiet >= LIVE_REPLY_IDLE_S:
                write(b"event: idle\ndata: {}\n\n")
                return "idle"
        if t - hb >= LIVE_REPLY_HB_S:
            write(b": hb\n\n")
            hb = t
        sleep(every)
    write(b"event: idle\ndata: {}\n\n")
    return "max"


_RPEEK: dict = {}  # name -> (t, text): ssh peeks are ~1-2 s, don't re-run per chat poll
REMOTE_NAME_RE = re.compile(r"^([A-Za-z0-9._-]{1,64}):([A-Za-z0-9._-]{1,100})$")


def canon_host_name(name):
    """`host-b:foo` -> `host-b2:foo` (the dash knows that host as host-b2). A name that is itself a known row is never redirected; anything else is returned unchanged."""
    m = REMOTE_NAME_RE.fullmatch(name or "")
    if not m or m.group(1) not in HOST_NAME_ALIAS:
        return name
    try:
        if name in known_rows():
            return name
    except Exception:
        # silence is right: an unreadable roster means the name is not rewritten
        pass
    return f"{HOST_NAME_ALIAS[m.group(1)]}:{m.group(2)}"


def _ssh_out(host, cmd, timeout=15):
    """One remote command, BatchMode; returns stdout ('' on any failure) as bytes."""
    try:
        p = sshmux.run(host, cmd, subprocess.run, capture_output=True, timeout=timeout)  # M20: the remote chat poll (every 1-5 s) reuses the host's connection too
        return p.stdout if p.returncode == 0 else b""
    except (OSError, subprocess.TimeoutExpired):
        return b""


REMOTE_META_MISS_S = 1.0  # a resolution that found no transcript path is retried after this long
_RMETA: dict = {}  # name -> (t, {"engine", "path"}): remote mapping+transcript-path, resolved over ssh
_RCHAT: dict = {}  # name -> (t, payload-dict): short cache so chat polls don't re-fetch every 2s
REMOTE_CHAT_TTL = 5.0  # idle: re-read the remote transcript at most this often
REMOTE_CHAT_TTL_SENDING = 1.0  # a send to that agent is pending or just finished: the reply is about to land, re-read every second (M19: -2.5 s on the reply)


REPLY_WINDOW_S = 30.0  # after a send finishes the reply is still on its way (it lands AFTER "delivered"): keep the fast refresh this long


def send_pending(name):
    """Is a send to this agent queued/sending, or did one finish in the last REPLY_WINDOW_S (its reply is about to land)? Read-only peek at the send jobs."""
    now = time.time()
    with _SEND_LOCK:
        return any(
            j.get("name") == name
            and (j.get("state") != "done" or now - (j.get("t") or 0) < REPLY_WINDOW_S)
            for j in _SENDJOBS.values()
        )


REMOTE_META_MISS_BY_ENGINE = {"claude": REMOTE_META_MISS_S, "codex": 10.0}


def _remote_meta(name, host, rname):
    """uuid/engine from the host's mapping store, then that transcript's path THERE (cached 10 min)."""
    t, meta = _RMETA.get(name, (0.0, None))
    # a resolved path lives 10 min (10 s while a send is pending, so a rolled uuid is re-resolved before the reply is awaited); a FAILED resolution (ssh timed out under
    # load, or the mapping/transcript is not there yet) only REMOTE_META_MISS_S (1 s) for claude: it was cached 10 min as if it were an answer, and the page showed that host's pane peek
    # instead of the transcript. Codex pays a `find` over its sessions tree per miss, so its miss lives 10 s; an engine whose store the remote path does not resolve (opencode, agy) 30 s.
    ttl = (10 if send_pending(name) else 600) if meta and meta["path"] else REMOTE_META_MISS_BY_ENGINE.get((meta or {}).get("engine"), 30.0)
    if meta and time.time() - t < ttl:
        return meta
    raw = _ssh_out(
        host,
        f"cat ~/.cct/sessions/{rname}.json 2>/dev/null"
        f" || cat ~/.claude/tmux-sessions/{rname}.json 2>/dev/null",
    )
    try:
        m = json.loads(raw)
    except ValueError:
        m = {}
    uuid, eng = m.get("uuid") or "", m.get("engine") or "claude"
    path = ""
    if UUID_RE.fullmatch(uuid) and eng in ("claude", "codex"):  # only these two have a parser: nothing to resolve for another engine
        if eng == "claude":
            path = _ssh_out(
                host,
                f"ls -t ~/.claude/projects/*/{uuid}.jsonl "
                f"~/.claude-*/projects/*/{uuid}.jsonl 2>/dev/null | head -1",
            )
        else:
            path = _ssh_out(
                host, f"find ~/.codex/sessions -name 'rollout-*-{uuid}.jsonl' 2>/dev/null | head -1"
            )
        path = path.decode(errors="replace").strip()
        if not re.fullmatch(r"[A-Za-z0-9._/~-]+", path):  # it is re-embedded in an ssh command
            path = ""
    meta = {"engine": eng, "path": path}
    _RMETA[name] = (time.time(), meta)
    return meta


def remote_chat_payload(name, r, view="", since="", limit=150):
    """Remote row: fetch the transcript tail from its host over ssh, on demand, and render it
    with the same parser as local sessions. view=pane (or no transcript) falls back to that
    host's `cct peek`. Read-only; sending goes through `cct send host:name`."""
    m = REMOTE_NAME_RE.fullmatch(name)
    live = r.get("state") == "live"
    eng = r.get("engine") or "claude"
    base = {
        "name": name,
        "engine": eng,
        "live": live,
        "can_send": live,
        "state": None,
        "live_now": None,
        "live_reply": live_reply_on(),
    }
    if not live and r.get("remote") and m and m.group(1) in _remote_hosts() and not host_down(name):
        base["wakes_on_send"] = True   # a send wakes it: the far side's `cct send` resumes it
    if r.get("remote_state"):
        base["state"] = {
            "state": r["remote_state"],
            "sub": "",
            "detail": "reported by that host's cct top",
            "text": "",
        }
    if not m or m.group(1) not in _remote_hosts():
        return 200, {**base, "source": "none", "note": "unreachable host row — nothing to show"}
    host, rname = m.group(1), m.group(2)
    meta = _remote_meta(name, host, rname) if view != "pane" else {"path": ""}
    if meta["path"]:
        ct, hit = _RCHAT.get(name, (0.0, None))
        if (
            hit
            and time.time() - ct
            < (REMOTE_CHAT_TTL_SENDING if send_pending(name) else REMOTE_CHAT_TTL)
            and hit.get("limit") == limit
        ):
            payload = hit
        else:
            p = meta["path"]
            cap = (
                2_000_000 if limit <= 150 else 16_000_000
            )  # "load older" asks for more: fetch a bigger tail of the remote file
            held = ""  # "size mtime" of the cached payload for this same limit: an unchanged file is not downloaded again
            if hit and hit.get("limit") == limit and hit.get("token"):
                held = " ".join(str(hit["token"]).split(":")[:2])
            skip = f' [ "$s" = "{held}" ] ||' if held else ""
            out = _ssh_out(
                host,
                f"s=$(stat -c '%s %Y' '{p}'); echo \"$s\";{skip} tail -c {cap} '{p}'",
                timeout=25 if cap <= 2_000_000 else 60,
            )
            head, _, body = out.partition(b"\n")
            if held and not body.strip() and head.decode(errors="replace").strip() == held:
                _RCHAT[name] = (time.time(), hit)  # same size and mtime: reuse the parsed payload
                body = None
            try:
                size, mtime = (int(x) for x in head.split())
            except ValueError:
                size = mtime = 0
                body = b""
            if body is None:
                payload = hit
            elif body:
                lines = body.splitlines()
                if size > cap:
                    lines = lines[
                        1:
                    ]  # first fetched line may be cut in half (same rule as tail_lines)
                parser = (
                    dashchat.parse_claude if meta["engine"] == "claude" else dashchat.parse_codex
                )
                items = parser(
                    lines, limit + 1
                )  # one extra row tells us whether anything older exists
                # past the biggest tail we fetch (16 MB) another click would return the same rows: stop offering it and say why
                capped = limit > 150 and size > cap and len(items) <= limit
                more = len(items) > limit or (size > cap and len(items) >= 1 and not capped)
                items = items[-limit:]
                token = f"{size}:{mtime}:{limit}"
                payload = {
                    **base,
                    "model": model_of_lines(lines, meta["engine"] == "claude") or "",
                    "source": "transcript",
                    "file": meta["path"].rsplit("/", 1)[-1][:12] + "…",
                    "rolled": False,
                    "mtime": mtime,
                    "rev": dashchat.rev_of(items),
                    "token": token,
                    "items": items,
                    "more": bool(more),
                    "capped": capped,
                    "limit": limit,
                    "note": f"remote transcript fetched over ssh from {_host_loc(host)} (~5s refresh, 1s while a send is pending)",
                }
                _RCHAT[name] = (time.time(), payload)
            else:
                payload = None
                _RMETA.pop(name, None)  # path may have rolled/vanished: re-resolve next time
        if payload:
            if since and since == payload["token"]:
                return 200, {
                    **base,
                    "source": "transcript",
                    "unchanged": True,
                    "token": payload["token"],
                    "model": payload.get("model") or "",
                }
            return 200, payload
    # pane view, or no transcript resolvable: that host's own peek
    t, txt = _RPEEK.get(name, (0.0, ""))
    if time.time() - t > 5:
        out = _ssh_out(host, f"cct peek {rname} 40 --full")   # a pane view; an older host ignores the trailing flag
        txt = out.decode(errors="replace").strip() or "(host did not answer the peek over ssh)"
        _RPEEK[name] = (time.time(), txt)
    tok = hashlib.sha1(txt.encode()).hexdigest()[:12]
    note = f"remote session on {_host_loc(host)} — showing that host's `cct peek`"
    if since and since == tok:
        return 200, {**base, "source": "pane", "unchanged": True, "token": tok, "note": note}
    return 200, {**base, "source": "pane", "text": txt, "token": tok, "note": note}


ANCHOR_CTX = 50  # transcript items shown on each side of the anchor
_ACH: dict = {}  # (path, size, mtime) -> (last use, parsed items), so paging around an anchor does not re-parse a big file
ACH_TTL_S = 90.0  # ...but a 64 MB window of parsed items (hundreds of MB) is not kept for the process's life: dropped after this idle time


def _first_ts(path):
    try:
        with open(path, "rb") as fh:
            for ln in fh.read(131072).splitlines():
                m = re.search(rb'"timestamp"\s*:\s*"([^"]+)"', ln)
                if m:
                    return parse_ts(m.group(1).decode())
    except OSError:
        # silence is right: an unreadable transcript has no first timestamp
        pass
    return None


def anchored_items(r, anchor):
    """~ANCHOR_CTX items before and after the first item at-or-after `anchor` (epoch), from the right file of a rolled-over conversation.
    -> (items, anchor_item_id, file_uuid, rolled) or None when there is no Claude transcript for it."""
    idx = transcript_index_cached()
    u0 = r.get("mapping_uuid")
    if not u0 or u0 not in idx:
        return None
    chain, cur = [u0], u0
    while (
        len(chain) < 8 and cur in idx
    ):  # the mapping can point at the OLDEST file of a rolled conversation
        ci = continued_in(idx[cur][0])
        if not ci or ci[0] == cur or ci[2] or ci[0] not in idx:
            break
        cur = ci[0]
        chain.append(cur)
    pick = chain[0]
    for u in reversed(chain):  # the newest file that already existed at the anchor
        ft = _first_ts(idx[u][0])
        if ft is not None and ft <= anchor:
            pick = u
            break
    path = idx[pick][0]
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (path, st.st_size, st.st_mtime_ns)
    hit = _ACH.get(key)
    if hit is None:
        items = dashchat.parse_claude(dashchat.iter_tail_lines(path, 64_000_000), 10**6)
        _ACH.clear()
        _ACH[key] = (time.monotonic(), items)
    else:
        items = hit[1]
        _ACH[key] = (time.monotonic(), items)  # paging around an anchor keeps it warm
    i = next((k for k, it in enumerate(items) if (parse_ts(it.get("ts")) or 0) >= anchor), None)
    if i is None:
        i = max(0, len(items) - 1)
    return (
        items[max(0, i - ANCHOR_CTX) : i + ANCHOR_CTX + 1],
        (items[i]["id"] if items else ""),
        pick,
        pick != chain[-1],
    )


CHAT_N_DEFAULT, CHAT_N_MAX = (
    150,
    5000,
)  # newest messages returned; "load older" asks for more (cap keeps one reply bounded)
CHAT_N_FIRST = 30  # `first=1`: the page's FIRST paint of a chat asks for only this many (a phone lays out 150 long messages in seconds), then fetches the usual window behind it
CHAT_LIMIT_FIRST = -1  # the `limit` that means "the short first page" (chat_payload's signature stays: every caller and fake passes a limit)


SEARCH_TAIL = 6 * 1024 * 1024  # per transcript: only the newest 6 MB is searched
SEARCH_BUDGET_S = 4.0  # wall clock for one search; what was not reached is reported (partial)
SEARCH_MAX_AGENTS = 40
_SEARCH_ROLES = ("user", "assistant")


def _search_strings(o, out, depth=0):
    """Every visible text of one transcript line (message content text blocks); tool calls / results / thinking are not chat text."""
    if depth > 6 or len(out) > 40:
        return
    if isinstance(o, str):
        out.append(o)
    elif isinstance(o, list):
        for x in o:
            if isinstance(x, dict) and x.get("type") in ("tool_use", "tool_result", "thinking", "function_call", "function_call_output", "reasoning"):
                continue
            _search_strings(x, out, depth + 1)
    elif isinstance(o, dict):
        for k in ("message", "content", "text", "payload"):
            if k in o:
                _search_strings(o[k], out, depth + 1)


def _search_file(path, needle, esc):
    """-> (count, newest match {role, text, ts}) for one transcript; a cheap bytes prefilter keeps parsing to the lines that can match."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > SEARCH_TAIL:
                fh.seek(size - SEARCH_TAIL)
                fh.readline()  # drop the cut line
            data = fh.read()
    except OSError:
        return 0, None
    low = data.lower()
    if needle.encode() not in low and esc.encode() not in low:
        return 0, None
    count, best = 0, None
    for ln in data.splitlines():
        if needle.encode() not in ln.lower() and esc.encode() not in ln.lower():
            continue
        try:
            o = json.loads(ln)
        except ValueError:
            continue
        role = o.get("type") if o.get("type") in _SEARCH_ROLES else ((o.get("payload") or {}).get("role") if isinstance(o.get("payload"), dict) else None)
        if role not in _SEARCH_ROLES:
            continue
        txts = []
        _search_strings(o, txts)
        for t in txts:
            i = t.lower().find(needle)
            if i < 0:
                continue
            count += 1
            a = max(0, i - 40)
            snip = ("…" if a else "") + " ".join(t[a:i + len(needle) + 80].split())
            ts = o.get("timestamp")
            try:
                ts = datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp() if ts else 0
            except ValueError:
                ts = 0
            best = {"role": role, "text": snip[:200], "ts": ts}  # later lines overwrite: newest wins
            break
    return count, best


def chat_search(q, now=None):
    """GET /api/chat-search?q=: which agents' chats contain `q` (case-insensitive substring, 2..80 chars), across every LOCAL agent with a claude/codex transcript.
    -> {q, results: [{name, count, text, role, ts, fleet}], partial, searched} newest match first. Bounded: newest 6 MB per file, 4 s, 40 agents."""
    q = " ".join(str(q or "").split())
    if len(q) < 2 or len(q) > 80:
        return 400, {"error": "q must be 2..80 characters"}
    needle = q.lower()
    esc = json.dumps(needle)[1:-1]
    t0 = time.time()
    cands = []
    tm = tmux_sessions()
    idx = None
    for name, r in known_rows().items():
        if r.get("remote") or r.get("junk") or dashprivate.is_private_row(r):  # a private fleet's transcripts are never searched
            continue
        eng = r.get("engine") or "claude"
        live = name in tm
        path = None
        if eng == "claude":
            u = r.get("rolled_to") or (r.get("live_uuid") if live else None) or r.get("mapping_uuid")
            if u:
                if idx is None:
                    idx = transcript_index_cached()
                path = (idx.get(u) or [None])[0]
        elif eng == "codex":
            lu = r.get("live_uuid")
            path = ROLLOUT_PATH.get(lu) if live and lu and lu != "unknown" else None
            if not path and r.get("mapping_uuid"):
                path = codex_rollout(r["mapping_uuid"])
        if path:
            try:
                cands.append((os.path.getmtime(path), name, r, path))
            except OSError:
                # silence is right: a transcript that vanished is not a candidate
                pass
    cands.sort(key=lambda c: -c[0])
    out, partial, searched = [], False, 0
    for _mt, name, r, path in cands:
        if time.time() - t0 > SEARCH_BUDGET_S:
            partial = True
            break
        searched += 1
        n, best = _search_file(path, needle, esc)
        if n and best:
            out.append({"name": name, "count": n, "fleet": r.get("fleet") or "", **best})
        if len(out) >= SEARCH_MAX_AGENTS:
            partial = True
            break
    out.sort(key=lambda x: -(x["ts"] or 0))
    return 200, {"q": q, "results": out, "partial": partial, "searched": searched}


CHAT_HOLD_MAX_S = 25.0  # a poll with ?wait= is HELD this long when nothing changed (long-poll: idle chats cost one request per ~25 s, a change answers within CHAT_HOLD_STEP_S)
CHAT_HOLD_WORKING_S = 2.0  # ... but an agent that is working is held only this long: its live strip (spinner / tail) moves without any transcript write (WO-A3: 1.0 -> 2.0 s = 30 requests/min, ~12 KB/min, instead of 60; a transcript write still answers at once)
CHAT_HOLD_STEP_S = 0.1


def _chat_path(r, live, eng):
    """(transcript path or None, rolled) of a LOCAL agent row: the one place chat_payload and the long-poll probe resolve it."""
    path, rolled = None, False
    if eng == "claude":
        u = r.get("rolled_to") or (r.get("live_uuid") if live else None) or r.get("mapping_uuid")
        rolled = bool(r.get("rolled_to"))
        path = (
            (transcript_path_fresh(u) if live else (transcript_index_cached().get(u) or [None])[0])
            if u
            else None
        )
    elif eng in engtx.STORES:  # the id is pinned at spawn, so the mapping uuid names the file whether or not the agent is live
        path = engtx.path_for(eng, r.get("mapping_uuid"), cwd=str(r.get("cwd") or ""), name=r.get("name"), row=r)
    else:
        lu = r.get("live_uuid")
        path = ROLLOUT_PATH.get(lu) if live and lu and lu != "unknown" else None
        if (
            not path and eng == "codex" and r.get("mapping_uuid")
        ):  # dormant / no fd seen: same mapping-uuid lookup the table row uses
            path = codex_rollout(r["mapping_uuid"])
    return path, rolled


def _chat_probe(name, limit):
    """The cheap change test for a held poll: (stat token, alive, state, sub, send queue) of a LOCAL transcript chat, or None when it cannot be probed. One dict lookup and one stat: no payload build,
    no tmux fork, no pane capture (the full chat_payload runs once, when this changes or the hold ends)."""
    r = known_rows().get(name)
    if r is None or r.get("remote") or dashprivate.is_private_row(r):
        return None
    live = name in tmux_sessions_recent()
    path, _ = _chat_path(r, live, r.get("engine") or "claude")
    if not path:
        return None
    try:
        stt = os.stat(path)
    except OSError:
        return None
    st = STATE.get(name) or {}
    return (f"{stt.st_size}:{stt.st_mtime_ns}:{limit}", live, st.get("state"), st.get("sub"), send_queue_depth(name))


def client_gone(sock):
    """True when the browser closed (or aborted) the request this thread is serving: the socket is readable and a peek returns EOF. A pipelined next request is readable too but non-empty: not gone."""
    try:
        if not select.select([sock], [], [], 0)[0]:
            return False
        return sock.recv(1, socket.MSG_PEEK) == b""
    except (OSError, ValueError):
        return True


CHAT_REMOTE_SEG_S = 3.0   # one far-side wait is at most this long: between segments the hold looks at the browser (gone) and the host's reported state


def _remote_wait(name, token, seg):
    """The FAR side of a remote chat's long-poll (M37: the reply of a cross-host agent showed 1.2 s late, the transcript was only re-read on a 1-5 s TTL): ONE tiny ssh command over the shared master that
    returns as soon as the remote transcript's `size mtime` differs from the token's (checked every 0.2 s THERE, no payload is moved), or after `seg` seconds. -> 'changed' | 'same' | None (could not tell:
    no path, ssh failed). The payload is built by the caller, once, on 'changed'."""
    m = REMOTE_NAME_RE.fullmatch(name or "")
    if not m or m.group(1) not in _remote_hosts():
        return None
    host, rname = m.group(1), m.group(2)
    meta = _remote_meta(name, host, rname)
    p = meta.get("path") or ""
    try:
        size, mtime = (int(x) for x in str(token).split(":")[:2])
    except ValueError:
        return None
    if not p or not re.fullmatch(r"[A-Za-z0-9._/~-]+", p):
        return None
    n = max(1, round(seg / 0.2))
    cmd = (f"p='{p}'; i=0; while [ $i -lt {n} ]; do c=$(stat -c '%s %Y' \"$p\" 2>/dev/null) || exit 3; "
           f"[ \"$c\" != '{size} {mtime}' ] && echo changed && exit 0; sleep 0.2; i=$((i+1)); done; echo same")
    out = _ssh_out(host, cmd, timeout=seg + 6).decode(errors="replace").strip()
    return out if out in ("changed", "same") else None


def _remote_hold(name, view, since, anchor, limit, res, end, sleep, clock, gone, remote_wait):
    """Hold an unchanged remote chat until its transcript changes THERE (far-side wait, in segments), the host reports another state, the browser went away, or `end`. One payload build on a change."""
    r0 = (known_rows().get(name) or {}).get("remote_state")
    while clock() < end:
        if gone is not None and gone():
            return 200, {**res, "held": True}
        out = remote_wait(name, since, min(CHAT_REMOTE_SEG_S, max(0.2, end - clock())))
        if out is None:                                    # cannot wait over there: answer as before (the caller polls again), never a tight loop
            sleep(1.0)
            break
        if out == "changed" or (known_rows().get(name) or {}).get("remote_state") != r0:
            _RCHAT.pop(name, None)                          # the TTL cache would hand back the OLD tail
            code, res2 = chat_payload(name, view, since, anchor, limit)
            return code, {**res2, "held": True}
    code, res2 = chat_payload(name, view, since, anchor, limit)
    return code, {**res2, "held": True}


def chat_payload_wait(name, view="", since="", anchor=None, limit=CHAT_N_DEFAULT, wait=0.0, sleep=time.sleep, clock=time.monotonic, gone=None, probe=None, pushed=False, remote_wait=None):
    """chat_payload, long-poll style (M19/M20): with `since` and `wait` an UNCHANGED answer is held until the transcript changes (stat token), the chat's state changes, or the wait runs out
    (CHAT_HOLD_MAX_S idle, CHAT_HOLD_WORKING_S while the agent works). Answers carry held=True when they went through the hold, so the client may chain the next poll at once. Only a local
    transcript is held (a remote chat too, by a far-side wait over the shared ssh master: _remote_wait); a pane view answers at once, as before."""
    probe = probe or _chat_probe
    lim = max(CHAT_N_DEFAULT, min(int(limit or CHAT_N_DEFAULT), CHAT_N_MAX))
    # The hold's baseline is read BEFORE the payload build: a transcript write that lands while the payload is being built used to be folded into the baseline taken after it, so the hold saw
    # "no change" and sat out its whole wait (the dash reply then showed ~0.9 s late, only when the forced refresh after a send cut the hold short). Now that write differs from the baseline at once.
    p_pre = probe(name, lim) if since and wait and wait > 0 and view != "pane" else None
    code, res = chat_payload(name, view, since, anchor, limit)
    if not (since and wait and wait > 0 and code == 200 and res.get("unchanged") and res.get("source") == "transcript"):
        return code, res
    st0 = (res.get("state") or {}).get("state")
    cap = min(float(wait), CHAT_HOLD_MAX_S if pushed or st0 != "working" and not (res.get("live_now") or {}).get("spinner") else CHAT_HOLD_WORKING_S)   # pushed: the live stream (/api/chat/live) feeds the strip, so a working agent needs no 1 s re-poll (WO-A3)
    p0, end = (p_pre if p_pre is not None else probe(name, lim)), clock() + cap
    if p0 is None:
        if (known_rows().get(name) or {}).get("remote") and view != "pane":   # a remote chat: the wait happens on the far side
            return _remote_hold(name, view, since, anchor, limit, res, end, sleep, clock, gone, remote_wait or _remote_wait)
        return code, res   # not probeable (no local transcript): answer as before, no hold
    while clock() < end:
        sleep(CHAT_HOLD_STEP_S)
        if gone is not None and gone():
            return code, {**res, "held": True}   # the browser aborted this request: stop (nobody reads the answer)
        if probe(name, lim) != p0:
            code, res = chat_payload(name, view, since, anchor, limit)   # changed: build the payload ONCE
            return code, {**res, "held": True}
    code, res = chat_payload(name, view, since, anchor, limit)   # the hold ran out: one build for the carried live strip / state
    return code, {**res, "held": True}


CHAT_BATCH_MAX = 6  # tiles per tab: the batch answers at most this many chats


def chat_batch(items, wait=0.0, sleep=time.sleep, clock=time.monotonic, gone=None, probe=None):
    """ONE request for N open chats (window tiling): items = [(name, since, limit)]. Returns {name: payload} where each payload is exactly what /api/chat would have answered
    (status folded in as _code for a non-200). With `wait` and every chat unchanged, the call is HELD until ANY of them changes (the stat probe of each), the hold runs out, or the browser
    goes away: N tiles cost one request per hold, not N polls per second. A chat that cannot be probed (remote, no local transcript) or a working agent shortens the hold exactly as in
    chat_payload_wait. Answers carry held=True when they went through the hold."""
    items = list(items)[:CHAT_BATCH_MAX]

    def build():
        out = {}
        for name, since, limit in items:
            code, res = chat_payload(name, "", since, None, limit)
            out[name] = res if code == 200 else {**res, "_code": code}
        return out
    probe = probe or _chat_probe
    lims = {n: max(CHAT_N_DEFAULT, min(int(l or CHAT_N_DEFAULT), CHAT_N_MAX)) for n, _s, l in items}
    p0 = {n: probe(n, lims[n]) for n in lims} if wait and wait > 0 else {}   # baseline BEFORE the build (see chat_payload_wait): a write during the build must not be folded into it
    out = build()
    if not (wait and wait > 0) or not all(r.get("unchanged") and r.get("source") == "transcript" for r in out.values()):
        return out
    working = any((r.get("state") or {}).get("state") == "working" or (r.get("live_now") or {}).get("spinner") for r in out.values())
    cap = min(float(wait), CHAT_HOLD_WORKING_S if working else CHAT_HOLD_MAX_S)
    if any(v is None for v in p0.values()):
        return out
    end = clock() + cap
    while clock() < end:
        sleep(CHAT_HOLD_STEP_S)
        if gone is not None and gone():
            return {n: {**r, "held": True} for n, r in out.items()}
        if any(probe(n, lims[n]) != p0[n] for n in lims):
            return {n: {**r, "held": True} for n, r in build().items()}
    return {n: {**r, "held": True} for n, r in build().items()}


def plugin_chat(name, r, view, since, limit):
    """The chat a plugin keeps for a pane-less agent (`chat_items` of its dash module), or None: the usual chat."""
    if view == "pane" or name != CALL_AGENT:
        return None
    got = next(filter(None, (m.chat_items(name) for m in PLUGINS.modules.values() if hasattr(m, "chat_items"))), None)
    if not got or name in tmux_sessions_recent():   # an agent with a screen has its own transcript
        return None
    token, items = got
    base = {"name": name, "engine": r.get("engine") or "claude", "live": False, "can_send": False, "state": None, "wakes_on_send": wakes_on_send(name, {}), "source": "kept", "token": f"{token}:{limit}"}
    if since == base["token"]:
        return {**base, "unchanged": True}
    return {**base, "rev": base["token"], "items": items[-limit:], "more": len(items) > limit, "capped": False, "limit": limit}


def chat_payload(name, view="", since="", anchor=None, limit=CHAT_N_DEFAULT):
    limit = CHAT_N_FIRST if limit == CHAT_LIMIT_FIRST else max(CHAT_N_DEFAULT, min(int(limit or CHAT_N_DEFAULT), CHAT_N_MAX))
    r = known_rows().get(name)
    if r is None:
        if _remote_loading(name):
            return 503, {"error": LOADING_MSG, "loading": True}
        return 404, {"error": f"unknown session {name!r}"}
    if dashprivate.is_private_row(r):  # a private fleet: no transcript turns, no screen text; sending still works
        return 200, {"name": name, "engine": r.get("engine") or "claude", "live": r.get("state") == "live", "can_send": r.get("state") == "live", "private": True, "source": "private", "note": dashprivate.STUB, "items": []}
    if r.get("remote"):
        return remote_chat_payload(name, r, view, since, max(limit, CHAT_N_DEFAULT))   # no short first page over ssh: it would fetch the tail twice
    kept = plugin_chat(name, r, view, since, limit)
    if kept:
        return 200, kept
    tm = tmux_sessions_recent()   # D3: polled every second per open chat: the list is at most TMUX_MEMO_S old, no fork per poll
    trow = tm.get(name)
    if isinstance(trow, dict) and time.time() - (trow.get("wactivity") or 0) < CHAT_BUSY_S and time.time() - _TMUX_MEMO["t"] > 0.05:
        tm = tmux_sessions()   # the agent is working: its strip must not ride on an older list (this listing also refreshes the memo for live_tail and the other chats)
    live = name in tm
    eng = r.get("engine") or "claude"
    base = {"name": name, "engine": eng, "live": live, "can_send": live, "state": None, "live_reply": live_reply_on()}
    if not live:
        base["wakes_on_send"] = wakes_on_send(name, tm)   # asleep: a send wakes it (unless the human stopped it here: then it is parked)
    sq, aq = send_queue_depth(name), agent_queued(name) if live else 0
    if sq:
        base["sendq"] = sq
        waiting = waiting_sends(name)
        if waiting:
            base["waiting"] = waiting
    if aq:
        base["queued"] = aq
    cx = agent_ctx(name) if live else 0
    if cx:
        base["ctx"] = cx
    st = STATE.get(name)
    if st:
        base["state"] = {k: st.get(k) for k in ("state", "sub", "detail", "text")}
    if view == "pane" or eng not in ("claude", "codex", *engtx.STORES):
        if not live:
            return 200, {
                **base,
                "source": "none",
                "note": "not running and no transcript view for this engine",
            }
        txt = _pane_view(_capture_quiet(name, tm))
        tok = hashlib.sha1(txt.encode()).hexdigest()[:12]
        if since and since == tok:
            return 200, {**base, "source": "pane", "unchanged": True, "token": tok}
        return 200, {**base, "source": "pane", "text": txt, "token": tok}
    if anchor and eng == "claude":
        a = anchored_items(r, anchor)
        if a:
            items, aid, fu, rolled_a = a
            return 200, {
                **base,
                "source": "transcript",
                "anchored": True,
                "anchor": anchor,
                "anchor_id": aid,
                "file": fu[:8] + "…",
                "rolled": rolled_a,
                "rev": dashchat.rev_of(items),
                "token": f"anchor:{anchor}:{len(items)}",
                "items": items,
                "live_now": None,
            }
    path, rolled = _chat_path(r, live, eng)
    if not path:
        if live:
            txt = _pane_view(_capture(name))
            tok = hashlib.sha1(txt.encode()).hexdigest()[:12]   # a fresh agent / a shell / an engine without a transcript polled a FULL answer every second (no token = never "unchanged": no back-off)
            if since and since == tok:
                return 200, {**base, "source": "pane", "unchanged": True, "token": tok, "note": "no transcript found; showing the screen"}
            return 200, {**base, "source": "pane", "note": "no transcript found; showing the screen", "text": txt, "token": tok}
        return 200, {**base, "source": "none", "note": "dormant and no transcript found"}
    try:
        stt = os.stat(path)
    except OSError:
        return 200, {**base, "source": "none", "note": "transcript not readable"}
    key = (path, stt.st_size, stt.st_mtime_ns, limit)
    token = f"{stt.st_size}:{stt.st_mtime_ns}:{limit}"
    base["live_now"] = live_tail(name, eng) if live else None
    base["model"] = last_model(path, claude=eng == "claude") or ""  # the model actually in use: the newest assistant row's, read from the transcript
    if (
        since and since == token
    ):  # nothing new in the transcript: answer cheaply, still carry the live strip
        return 200, {**base, "source": "transcript", "unchanged": True, "token": token}
    hit = _CHATC.get(name)
    if hit and hit[0] == key:
        items, more, capped = hit[1], hit[2], hit[3]
    else:
        parser = {"claude": dashchat.parse_claude, "gemini": dashchat.parse_gemini, "pi": dashchat.parse_pi, "qwen": dashchat.parse_qwen, "goose": dashchat.parse_view, "crush": dashchat.parse_view, "aider": dashchat.parse_view, "vibe": dashchat.parse_view, "opencode": dashchat.parse_view}.get(eng, dashchat.parse_codex)
        items, cap = [], 0
        for cap in (
            (2_000_000, 12_000_000)
            if limit <= CHAT_N_DEFAULT
            else (12_000_000, 64_000_000, 256_000_000)
        ):
            items = parser(
                dashchat.iter_tail_lines(path, cap), limit + 1
            )  # one extra row tells us whether anything older exists
            if len(items) >= (min(40, limit + 1) if limit <= CHAT_N_DEFAULT else limit + 1) or stt.st_size <= cap:
                break
        capped = (
            limit > CHAT_N_DEFAULT and stt.st_size > cap and len(items) <= limit
        )  # the biggest tail (256 MB) is already read: no more to load
        more = len(items) > limit or (stt.st_size > cap and len(items) >= 1 and not capped)
        items = items[-limit:]
        _chatc_put(name, (key, items, more, capped))
    return 200, {
        **base,
        "source": "transcript",
        "file": (UUID_RE.findall(os.path.basename(path)) or [os.path.basename(path)])[-1][:8] + "…",
        "rolled": rolled,
        "mtime": int(stt.st_mtime),
        "rev": dashchat.rev_of(items),
        "token": token,
        "items": items,
        "more": bool(more),
        "capped": capped,
        "limit": limit,
    }


RECENT_N = 50   # the Chats list scrolls inside its panel; every agent the human talked to lately, not just the newest few
DOCK_FILE = os.environ.get(
    "CCT_DASH_DOCK", f"{HOME}/.cct/dash-dock.json"
)  # the mini chat dock's state, keyed to the person (shared by every browser), like the favourites
_DOCK_LOCK = threading.Lock()
_ARCH_C = [[]]  # hidden-by-the-x chats with nothing newer since (the phone list "Archived N"), built with _RECENT_C
_RECENT_C = [
    0.0,
    None,
]  # (computed_at, payload): the dock polls every few seconds; the audit file and the previews are only re-read after 3 s
_RECENT_GEN = [0]  # bumped (under _DOCK_LOCK) by every dock write; a list built from an older dock state is never cached nor returned (a hidden chat must not reappear)


def _stamp(v):
    """A time in epoch seconds: json.loads also reads Infinity and NaN, which the browser's JSON.parse refuses."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1e12


def _dock_doc():
    d = _json(DOCK_FILE) if os.path.isfile(DOCK_FILE) else None
    d = d if isinstance(d, dict) else {}
    seen = {
        n: v
        for n, v in (d.get("seen") if isinstance(d.get("seen"), dict) else {}).items()
        if FAV_NAME_RE.fullmatch(str(n)) and _stamp(v)
    }
    touched = {
        n: v
        for n, v in (d.get("touched") if isinstance(d.get("touched"), dict) else {}).items()
        if FAV_NAME_RE.fullmatch(str(n)) and _stamp(v)
    }
    hidden = {
        n: v
        for n, v in (d.get("hidden") if isinstance(d.get("hidden"), dict) else {}).items()
        if FAV_NAME_RE.fullmatch(str(n)) and _stamp(v)
    }
    # D6: the file once also held the chat BOXES of the old desktop dock (`open`, `min`, `expanded`, `rev`). The page has no boxes any more and never read them back; a file that
    # still has those keys loses them at the next write.
    return {"seen": seen, "touched": touched, "hidden": hidden}


def _dock_write(doc):
    try:
        os.makedirs(os.path.dirname(DOCK_FILE) or ".", mode=0o700, exist_ok=True)
        tmp = f"{DOCK_FILE}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump({**doc, "updated": int(time.time())}, fh)
        os.replace(tmp, DOCK_FILE)
        return True
    except OSError:
        return False


def dock_set(req):
    """Merge a partial update: `seen` ({name: epoch s}) only ever moves forward (other devices pick it up for the badges); `touch` (the person opened this chat: it joins the recent
    list), `hide` / `unhide` (the x of a recent chat). The box fields of the old dock (`open`, `min`, `expanded`) are ignored when a tab from before D6 still sends them."""
    seen, hide, unhide, touch = req.get("seen"), req.get("hide"), req.get("unhide"), req.get("touch")
    if all(v is None for v in (seen, hide, unhide, touch)):
        return 400, {"ok": False, "error": "send seen, hide, unhide and/or touch"}
    for what, v in (("hide", hide), ("unhide", unhide), ("touch", touch)):
        if v is not None and not (isinstance(v, str) and FAV_NAME_RE.fullmatch(v)):
            return 400, {"ok": False, "error": f"{what} must be one session name"}
    if seen is not None and (
        not isinstance(seen, dict)
        or len(seen) > 50
        or not all(
            isinstance(n, str)
            and FAV_NAME_RE.fullmatch(n)
            and _stamp(v)
            for n, v in seen.items()
        )
    ):
        return 400, {"ok": False, "error": "seen must be {session name: epoch seconds}"}
    with _DOCK_LOCK:
        doc, now = _dock_doc(), int(time.time())
        for n, v in (seen or {}).items():
            doc["seen"][n] = max(doc["seen"].get(n, 0), v)
        if touch is not None:  # the person OPENED this chat (search, table, list): it joins the list and comes back if hidden, but opening is read-only: it never sets the row's time or its place in the order
            doc["touched"][touch] = now
            doc["hidden"].pop(touch, None)
        if hide is not None:  # off the recent list; it comes back by itself when anything newer than this happens (see recent_chats)
            doc["hidden"][hide] = now
        if unhide is not None:
            doc["hidden"].pop(unhide, None)
        for k in ("seen", "touched", "hidden"):  # bounded: keep the newest 200
            if len(doc[k]) > 200:
                doc[k] = dict(sorted(doc[k].items(), key=lambda x: -x[1])[:200])
        if not _dock_write(doc):
            return 503, {"ok": False, "error": "could not save the dock state"}
        _RECENT_GEN[0] += 1
        _RECENT_C[1] = None
    return 200, {"ok": True, **dock_payload()}


def _last_msgs(name):
    """(last visible message {who, text, ts}, unread-from-them items' ts list) of a local chat, from the transcript cache the full chat uses; ([None, []] when there is none)."""
    try:
        code, res = chat_payload(name)
    except Exception:
        return None, []
    return _last_of(code, res)


def _last_of(code, res):
    """(last message, unread-from-them timestamps) of one chat payload: shared by local chats and the remote ones read in the background."""
    items, in_h = [], False
    for m in (res.get("items") or []) if code == 200 else []:
        if m.get("role") in ("user", "peer", "note") and ":relay" not in str(m.get("id")):   # a prompt opens a turn (a relay inside a running turn does not): only the HUMAN's makes its answer a chat message (a peer's / the harness's / a notification's does not)
            in_h = not (m.get("role") == "user" or m.get("human_cli"))
        if not in_h and (m.get("role") in ("user", "assistant") or (m.get("role") == "peer" and m.get("human_cli"))):
            items.append(m)
    if not items:
        return None, []
    m = items[-1]
    last = {
        "who": "them" if m["role"] == "assistant" else "me",
        "text": re.sub(r"\s+", " ", str(m.get("text") or "")).strip()[:160],
        "ts": _iso(m.get("ts")) or 0,
    }
    mine = max(
        [_iso(x.get("ts")) or 0 for x in items if x["role"] != "assistant"] or [0]
    )  # a reply only counts as unread if it came after the human's own last message
    return last, [
        t for t in (_iso(x.get("ts")) or 0 for x in items if x["role"] == "assistant") if t > mine
    ]


_RLAST: dict = {}  # remote name -> (t, last, theirs, busy): the last message of a remote chat, read in the BACKGROUND (an ssh per agent is far too slow for the 3 s list rebuild)
RLAST_TTL_S = 90
_RLAST_BUSY: set = set()
_RLAST_LOCK = threading.Lock()  # the check-and-add on _RLAST_BUSY: two dock polls must not start two 2 MB ssh reads for one chat


def _remote_last(name):
    """Cached (last, theirs) of a remote agent's chat; a stale or missing entry starts ONE background read (never an ssh on the request path). (None, []) until the first read lands."""
    t, last, theirs = _RLAST.get(name, (0.0, None, []))
    with _RLAST_LOCK:
        start = time.time() - t > RLAST_TTL_S and name not in _RLAST_BUSY
        if start:
            _RLAST_BUSY.add(name)
    if start:

        def work():
            try:
                code, res = chat_payload(name)
                lm, th = _last_of(code, res)
                if lm is not None or name not in _RLAST:
                    _RLAST[name] = (time.time(), lm, th)
            except Exception:
                _RLAST.setdefault(name, (time.time(), None, []))
            finally:
                _RLAST_BUSY.discard(name)

        threading.Thread(target=work, daemon=True).start()
    return last, theirs


_SLAST_C: list = [None, {}]  # (st_size, st_mtime_ns) of SENDLOG.1 and SENDLOG -> {name: last activity}; the logs are only re-parsed when one of them changed


def _sendlog_last():
    """name -> time of the last REAL activity in the send log (both generations; the service's own nudges and restart markers do not count). Memoized on both files' size/mtime."""
    sig = []
    for path in (SENDLOG + ".1", SENDLOG):
        try:
            st = os.stat(path)
            sig.append((st.st_size, st.st_mtime_ns))
        except OSError:
            sig.append(None)
    if _SLAST_C[0] == sig:
        return _SLAST_C[1]
    last = {}
    for path in (SENDLOG + ".1", SENDLOG):
        try:
            with open(path) as fh:
                lines = fh.readlines()[-20000:]   # both files are size-capped (SENDLOG_MAX): the whole of the two newest generations, not a window inside them
        except OSError:
            continue
        for line in lines:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            n, t = d.get("name"), d.get("ts")
            if (
                isinstance(n, str)
                and isinstance(t, (int, float))
                and d.get("reason") != "restart-in-flight"
                and not str(d.get("sender") or "").startswith("cct-harness")
            ):
                last[n] = max(last.get(n, 0), t)
    _SLAST_C[0], _SLAST_C[1] = sig, last
    return last


_RECENT_LOCK = threading.RLock()  # one rebuild of the recent list at a time; a second poller waits and then finds the fresh cache


def recent_chats(limit=RECENT_N, _tries=3):
    with _RECENT_LOCK:
        return _recent_chats_build(limit, _tries)


_LASTC: dict = {}  # local name -> (t, last, theirs): beyond the newest RECENT_HOT entries a chat is re-read once a minute, and a few per rebuild
RECENT_HOT, RECENT_COLD_TTL_S, RECENT_COLD_PER_BUILD = 10, 60, 8


def _recent_chats_build(limit, _tries):
    """The agents the human chats with, most recent activity first. Candidates are the people's sends in the dash's OWN send log (SENDLOG, both generations; the
    service's own nudges and restart markers do not count) plus agents opened in a dock box. Each carries the last message (theirs or ours) from the same
    transcript cache the full chat reads, how many of their messages are newer than the last-read mark, and the cheap queue numbers."""
    now = time.time()
    if _RECENT_C[1] is None or now - _RECENT_C[0] > 3:
        with _DOCK_LOCK:
            doc, gen = _dock_doc(), _RECENT_GEN[0]
        last = _sendlog_last()   # name -> time of REAL activity (the people's sends); an open (touched) only makes a chat a candidate, it never counts as activity
        known = known_rows()
        out, cold, arch = [], 0, []
        hidden = doc["hidden"]
        cand = {n: max(last.get(n, 0), tv) for n, tv in {**doc["touched"], **{k: 0 for k in last}}.items()}   # candidates: sends + opened chats (the touch time only picks WHICH chats are looked at)
        for i, (n, _c) in enumerate(sorted(cand.items(), key=lambda x: -x[1])[: limit + 4 + len(hidden)]):
            t = last.get(n, 0)
            r = known.get(n)
            if r is None:
                continue
            if r.get("remote"):
                lm, theirs = _remote_last(n)
            elif i < RECENT_HOT:
                lm, theirs = _last_msgs(n)
                _LASTC[n] = (now, lm, theirs)
            else:
                ct, lm, theirs = _LASTC.get(n, (0.0, None, []))
                if now - ct > RECENT_COLD_TTL_S and cold < RECENT_COLD_PER_BUILD:
                    cold += 1
                    lm, theirs = _last_msgs(n)
                    _LASTC[n] = (now, lm, theirs)
            seen = doc["seen"].get(n, 0)
            # an older chat's last-message text is read a few per rebuild: until then (first builds after a restart) the row's msg_ts stands in, so its time does not jump once the text is read
            ts = int(max(t, (lm or {}).get("ts") or (0 if r.get("remote") is None and n in _LASTC else (r["chat_ts"] if "chat_ts" in r else r.get("msg_ts")) or 0)))
            if n in hidden and ts <= hidden[n]:
                arch.append({"name": n, "ts": ts, "last": lm})  # the phone's "Archived N" list
                continue  # removed by the x, and nothing since: the human sending, opening its chat or a NEW message from it brings it back
            out.append(
                {
                    "name": n,
                    "ts": ts,
                    "last": lm,
                    "unread": min(9, sum(1 for x in theirs if x > seen)),
                    "sendq": send_queue_depth(n),
                    "waits": send_waits(n),
                    "queued": agent_queued(n)
                    if r.get("state") == "live" and not r.get("remote")
                    else 0,
                    "ctx": agent_ctx(n) if r.get("state") == "live" and not r.get("remote") else 0,
                }
            )
        out.sort(key=lambda x: -x["ts"])
        if gen != _RECENT_GEN[0] and _tries > 1:  # the dock changed (hide/unhide/open) while this list was being built: it is stale, build again from the new state
            return recent_chats(limit, _tries - 1)
        if gen == _RECENT_GEN[0]:  # never cache a list built from an older dock state (that kept a hidden chat visible for up to 3 s)
            _RECENT_C[0], _RECENT_C[1] = now, out[:limit]
            _ARCH_C[0] = arch[:100]
        else:
            return {"recent": [{**x, "sendq": send_queue_depth(x["name"]), "waits": send_waits(x["name"])} for x in out[:limit]], "archived": arch[:100]}
    return {"recent": [{**x, "sendq": send_queue_depth(x["name"]), "waits": send_waits(x["name"])} for x in _RECENT_C[1]], "archived": _ARCH_C[0]}


CONV_INDEX = convindex.Index(os.environ.get("CCT_DASH_CONVINDEX") or f"{HOME}/.cct/dash-convindex.json")
CONV_MAX = 1500   # rows of "chats the human had that the send log does not know": the client pages them


def _row_paths(r):
    """The local transcript files of an agent row (claude): its live / mapping / v2 uuids through the transcript index."""
    out, idx = [], transcript_index_cached()
    for k in ("live_uuid", "mapping_uuid", "v2_uuid"):
        u = r.get(k)
        for p in (idx.get(u) or [])[:1] if u and u != "unknown" else []:
            if p not in out:
                out.append(p)
    return out


def conv_paths():
    seen, out = set(), []
    for r in known_rows().values():
        if r.get("remote") or r.get("engine") not in (None, "", "claude"):
            continue
        for p in _row_paths(r):
            if p not in seen:
                seen.add(p)
                out.append(p)
    return out


def conv_more(skip, hidden):
    """Every agent the human ever TALKED to (a human turn in its transcript, found by the background index) that the send-log list does not hold, newest MESSAGE first: [{name, ts}]. ts = the row's last real
    message (msg_ts), else the newest human turn the index saw: never the file's mtime (claude rewrites footer rows on attach/resume/restart, so after a deploy every quiet agent read "5 min ago"). The index
    is filled in the background, so this only ever reads the cache; a chat the index has not reached yet simply shows up on a later poll."""
    out = []
    for n, r in known_rows().items():
        if n in skip or r.get("junk") or r.get("remote"):
            continue
        human = 0
        for p in _row_paths(r):
            human = max(human, int(CONV_INDEX.lookup(p) or 0))
        best = max(human, int((r["chat_ts"] if "chat_ts" in r else r.get("msg_ts")) or 0)) if human else 0
        if best and not (n in hidden and best <= hidden[n]):
            out.append({"name": n, "ts": best})
    out.sort(key=lambda x: -x["ts"])
    return out[:CONV_MAX]


def human_last():
    """name -> the time of the human's last message TO that agent; what the chat widget sorts by. The dash's send log holds the typed, voice and upload sends (an agent never writes it, the
    service's own are filtered out); the transcript index holds what was typed into a local pane or sent by the human's `cct send`. Agent-to-agent traffic is in neither."""
    out = dict(_sendlog_last())
    for n, r in known_rows().items():
        if not r.get("remote"):
            for p in _row_paths(r):
                out[n] = max(out.get(n, 0), CONV_INDEX.lookup(p) or 0)
    return {n: int(t) for n, t in out.items() if t}


def dock_payload():
    with _DOCK_LOCK:
        doc = _dock_doc()
    rc = recent_chats()
    skip = {x["name"] for x in rc["recent"]} | {x["name"] for x in rc["archived"]}
    return {"seen": doc["seen"], "stuck": box_stuck_map(), **rc, "more": conv_more(skip, doc["hidden"]), "human": human_last()}


FAVS_FILE = smallstores.file_path(
    "dash_favorites", "CCT_DASH_FAVS", f"{HOME}/.cct/dash-favs.json"
)  # shared by every device that opens the dashboard
FAV_NAME_RE = re.compile(r"[A-Za-z0-9._:-]{1,120}")  # host:name rows included
_FAVS_LOCK = threading.Lock()


ACTIVE_MODES = ("all", "active", "inactive")


def get_favs():
    d = _json(FAVS_FILE) if os.path.isfile(FAVS_FILE) else None
    d = d if isinstance(d, dict) else {}
    favs = d.get("favs")
    return 200, {
        "ok": True,
        "favs": [f for f in (favs or []) if isinstance(f, str) and FAV_NAME_RE.fullmatch(f)],
        "stored": isinstance(favs, list),
        "active": d.get("active") if d.get("active") in ACTIVE_MODES else "all",
    }


def set_favs(favs, active=None, who=""):
    """Shared UI state file: the pin list and the All/Active/Inactive filter. Either may be omitted and is then kept as stored."""
    if favs is None and active is None:
        return 400, {"ok": False, "error": "send favs and/or active"}
    if favs is not None and (
        not isinstance(favs, list)
        or len(favs) > 500
        or not all(isinstance(f, str) and FAV_NAME_RE.fullmatch(f) for f in favs)
    ):
        return 400, {"ok": False, "error": "favs must be a list of up to 500 session names"}
    if active is not None and active not in ACTIVE_MODES:
        return 400, {"ok": False, "error": "active must be one of " + ", ".join(ACTIVE_MODES)}
    if smallstores.enabled("dash_favorites"):
        code, res = smallstores.edit(
            "dash_favorites",
            action="favorites",
            favs=favs,
            active=active,
            updated=int(time.time()),
            by=who,
        )
        if code != 200:
            return code, res
        doc = res["document"]
        return 200, {"ok": True, "favs": doc.get("favs") or [], "active": doc["active"]}
    with _FAVS_LOCK:
        cur = _json(FAVS_FILE) if os.path.isfile(FAVS_FILE) else None
        cur = cur if isinstance(cur, dict) else {}
        clean = sorted(set(favs)) if favs is not None else cur.get("favs")
        mode = (
            active
            if active is not None
            else (cur.get("active") if cur.get("active") in ACTIVE_MODES else "all")
        )
        os.makedirs(os.path.dirname(FAVS_FILE) or ".", mode=0o700, exist_ok=True)
        old = cur.get("favs") or []
        if (
            clean is not None and len(clean) < len(old)
        ):  # a shrinking write keeps the previous list (.prev) and says who wrote it, so a vanished pin list can be restored and traced
            try:
                shutil.copyfile(FAVS_FILE, FAVS_FILE + ".prev")
            except OSError as e:
                dasherr.record_exception("dash", e, where="favs .prev copy failed", throttle_s=3600)
            print(f"favs shrunk {len(old)} -> {len(clean)} by {who or '?'}", flush=True)
        tmp = f"{FAVS_FILE}.{os.getpid()}.tmp"
        with open(tmp, "w") as fh:
            json.dump(
                {
                    **({"favs": clean} if clean is not None else {}),
                    "active": mode,
                    "updated": int(time.time()),
                },
                fh,
            )
        os.replace(tmp, FAVS_FILE)
    return 200, {"ok": True, "favs": clean or [], "active": mode}


UPLOAD_DIR = os.environ.get(
    "CCT_DASH_UPLOADS", f"{HOME}/.cct/dash-uploads"
)  # screenshots pasted into a chat; agents on this machine read them by path
UPLOAD_MAX = (
    25 * 1024 * 1024
)  # safety net: the browser already shrinks photos to ~1 MB before it uploads
_IMG_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpg"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
)


def _sniff_image(raw):
    """File extension from the bytes themselves (never from the client's claimed type), or None."""
    for magic, ext in _IMG_MAGIC:
        if raw.startswith(magic):
            return ext
    return "webp" if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP" else None


IMG_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.(?:png|jpe?g|gif|webp)", re.I)
IMG_MIME = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}
IMG_SERVE_MAX = 12 * 1024 * 1024


def chat_image(fname, host=""):
    """One uploaded image for the chat's thumbnail / lightbox: (bytes, mime) or None. Only a plain file name directly inside the uploads dir (realpath checked, no listing, no
    subpaths), only PNG/JPEG/GIF/WebP by magic bytes (never SVG). Not here and `host` is one of ours: read it over ssh from that host's uploads dir."""
    if not isinstance(fname, str) or not IMG_NAME_RE.fullmatch(fname):
        return None
    root = os.path.realpath(UPLOAD_DIR)
    path = os.path.realpath(os.path.join(root, fname))
    raw = None
    if os.path.dirname(path) == root and os.path.isfile(path):
        try:
            if os.path.getsize(path) <= IMG_SERVE_MAX:
                with open(path, "rb") as fh:
                    raw = fh.read()
        except OSError:
            raw = None
    elif host and host in _remote_hosts():
        raw = _ssh_out(host, f"head -c {IMG_SERVE_MAX} ~/.cct/dash-uploads/{fname}", timeout=30) or None
    ext = _sniff_image(raw) if raw else None
    return (raw, IMG_MIME[ext]) if ext else None


def store_upload(raw, ext):
    """Write checked image bytes into the upload dir under a generated name and return the path. Uploads are never deleted: a chat keeps showing them. The one place an upload lands (the web's save_upload and /api/v1/media)."""
    os.makedirs(UPLOAD_DIR, mode=0o700, exist_ok=True)
    path = os.path.join(
        UPLOAD_DIR, f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}.{ext}"
    )
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(raw)
    return path


def save_upload(name, data):
    """Store a pasted/attached image for a LOCAL session and return its path. PNG/JPEG/GIF/WebP only, checked by magic bytes."""
    rm = REMOTE_NAME_RE.fullmatch(name or "")
    if rm:  # host:name -> the file is copied to that host (see push_upload); the host must be one of ours
        if rm.group(1) not in _remote_hosts():
            return 404, {
                "ok": False,
                "error": f"unknown host {rm.group(1)!r} (not in ~/.cct/hosts)",
            }
    elif not NAME_RE.fullmatch(name or "") or name not in known_rows():
        return 404, {"ok": False, "error": f"unknown session {name!r}"}
    if not isinstance(data, str) or not data:
        return 400, {"ok": False, "error": "no image data"}
    if len(data) > UPLOAD_MAX * 4 // 3 + 16:
        return 413, {"ok": False, "error": f"image is larger than {UPLOAD_MAX // 1048576} MB"}
    try:
        raw = base64.b64decode(data, validate=True)
    except ValueError:
        return 400, {"ok": False, "error": "image data is not valid base64"}
    ext = _sniff_image(raw)
    if not ext:
        return 415, {"ok": False, "error": "not a PNG, JPEG, GIF or WebP image"}
    path = store_upload(raw, ext)
    if rm:
        ok, where = push_upload(rm.group(1), path)
        if not ok:
            return 502, {"ok": False, "error": where}
        path = where
    return 200, {"ok": True, "path": path, "bytes": len(raw), "type": ext}


VOICE_AUDIO_MAX = 40 * 1024 * 1024  # one kept voice note as 16 kHz mono WAV: 15 min is 29 MB
_VOICE_AUDIO: dict = {}  # clip id -> {"path", "next", "bytes", "t", "done"}: uploads in progress (a WAV arrives in slices)
_VOICE_AUDIO_LOCK = threading.Lock()


def save_voice_audio(name, clip, seq, last, data):
    """'Send as audio': a voice note the transcriber could not handle goes to the agent as a FILE instead of being lost.
    The page turns the kept recording into ONE 16 kHz mono WAV and posts it in slices (seq 0, 1, ...; `last` on the final one);
    the slices are appended to ~/.cct/dash-uploads/voice-<stamp>-<clip>.wav. The final answer carries the path (on the agent's
    own host for a remote agent), which the page puts in a normal message. A slice sent twice (a phone retry) is not appended twice."""
    rm = REMOTE_NAME_RE.fullmatch(name or "")
    if rm:
        if rm.group(1) not in _remote_hosts():
            return 404, {"ok": False, "error": f"unknown host {rm.group(1)!r} (not in ~/.cct/hosts)"}
    elif not NAME_RE.fullmatch(name or "") or name not in known_rows():
        return 404, {"ok": False, "error": f"unknown session {name!r}"}
    if not isinstance(clip, str) or not voicesend.CLIP_RE.fullmatch(clip):
        return 400, {"ok": False, "error": "bad clip id"}
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0 or not isinstance(data, str) or not data:
        return 400, {"ok": False, "error": "bad audio slice"}
    try:
        raw = base64.b64decode(data, validate=True)
    except ValueError:
        return 400, {"ok": False, "error": "audio is not valid base64"}
    with _VOICE_AUDIO_LOCK:
        now = time.time()
        for k in [k for k, v in _VOICE_AUDIO.items() if now - v["t"] > 3600]:
            _VOICE_AUDIO.pop(k)
        st = _VOICE_AUDIO.get(clip)
        if seq == 0 and st is None:
            if not (raw[:4] == b"RIFF" and raw[8:12] == b"WAVE"):
                return 415, {"ok": False, "error": "not a WAV recording"}
            os.makedirs(UPLOAD_DIR, mode=0o700, exist_ok=True)
            path = os.path.join(UPLOAD_DIR, f"voice-{time.strftime('%Y%m%d-%H%M%S')}-{clip}.wav")
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except OSError:
                return 409, {"ok": False, "error": "this voice note is already being stored"}
            os.close(fd)
            st = _VOICE_AUDIO[clip] = {"path": path, "next": 0, "bytes": 0, "t": now, "done": None}
        if st is None:
            return 409, {"ok": False, "error": "unknown voice note upload: start again from the first slice"}
        if st["done"]:  # the whole file is stored already: the same answer again
            return 200, st["done"]
        if seq == st["next"] - 1:  # this slice arrived before (its answer was lost on the way): nothing to add
            return 200, {"ok": True, "next": st["next"]}
        if seq != st["next"]:
            return 409, {"ok": False, "error": f"audio slice {seq} out of order (expected {st['next']})", "next": st["next"]}
        if st["bytes"] + len(raw) > VOICE_AUDIO_MAX:
            return 413, {"ok": False, "error": f"voice note is larger than {VOICE_AUDIO_MAX // 1048576} MB"}
        with open(st["path"], "ab") as fh:
            fh.write(raw)
        st.update(next=seq + 1, bytes=st["bytes"] + len(raw), t=now)
        if not last:
            return 200, {"ok": True, "next": st["next"]}
        path = st["path"]
        if rm:
            ok, where = push_upload(rm.group(1), path)
            if not ok:
                st["next"] = seq  # the final slice may be sent again to retry the copy; it is not appended twice
                st["bytes"] -= len(raw)
                with open(path, "r+b") as fh:
                    fh.truncate(st["bytes"])
                return 502, {"ok": False, "error": where}
            path = where
        st["done"] = {"ok": True, "path": path, "bytes": st["bytes"], "type": "wav"}
        return 200, st["done"]


def push_upload(host, path):
    """Copy a stored upload to `host`'s ~/.cct/dash-uploads (same BatchMode ssh the relay uses). (True, remote path) or (False, why).
    Only the FILE goes out of band; the message that names it is sent through `cct send host:name`, the relay."""
    ssh = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=5",
        "-o",
        "ControlMaster=no",
        "-o",
        "ControlPath=none",
    ]
    prep = "mkdir -p ~/.cct/dash-uploads && cd ~/.cct/dash-uploads && pwd"
    try:
        r = subprocess.run(
            [*ssh, host, prep], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30
        )
        rdir = r.stdout.splitlines()[0] if r.returncode == 0 and r.stdout.strip() else ""
        if not rdir:
            return False, f"cannot prepare the upload folder on {host}: {r.stderr.strip()[:200]}"
        dest = f"{rdir}/{os.path.basename(path)}"
        c = subprocess.run(
            ["scp", "-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", path, f"{host}:{dest}"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        return False, f"copy to {host} failed: {e}"
    return (
        (True, dest)
        if c.returncode == 0
        else (False, f"scp to {host} failed: {c.stderr.strip()[:200]}")
    )


def read_draft(name):
    """Read-only `cct draft <name>`: {'state','text'} for a non-empty input line, else None. Types nothing, clears nothing."""
    if not NAME_RE.fullmatch(name or ""):
        return None
    try:
        r = _cct(["draft", name], 8)
    except (subprocess.TimeoutExpired, OSError):
        return None
    lines = (r.stdout + r.stderr).splitlines()
    if not lines or "input line is empty" in lines[0]:
        return None
    m = re.search(r"\[([a-z-]+)\]", lines[0])
    text = "\n".join(lines[1:]).strip()
    return {"state": m.group(1) if m else "", "text": text[:400]} if text else None


DUP_WINDOW_S = 15.0  # an identical message to the same session inside this window is treated as an accidental double send
_LAST_SENT: dict = {}  # name -> (monotonic time, text) of the last accepted send


REMOTE_STALE_S = 150.0  # the remote poll runs every 30 s while the dash is watched; older than this = the poll is hung or the host dying


_RHLOCK = threading.Lock()


def _refresh_host(host):
    """One bounded ssh read of THIS host's rows (the poll loop is paused while nobody watches). -> True when the host answered. One probe at a time."""
    with _RHLOCK:
        t = _REMOTE["host_t"].get(host) or 0.0
        if t and time.time() - t <= REMOTE_STALE_S:  # another sender just did it
            return f"{host}: (unreachable)" not in {r["name"] for r in _REMOTE["rows"]}
        rows = _remote_rows_once(only=host) if host in _remote_hosts() else []
        _publish_host_rows(host, rows)
        return f"{host}: (unreachable)" not in {r["name"] for r in rows}


def wake_hooks(spec):
    """CCT_DASH_WAKE_HOOK `<host alias>=<command>` -> {alias: argv}: the hook that wakes a sleeping host (exit 0 = it answers ssh). Unset or malformed = no hook."""
    host, sep, cmd = spec.partition("=")
    try:
        argv = shlex.split(cmd)
    except ValueError as e:  # an unbalanced quote: no hook, and the dash still starts
        print(f"cct-dash: CCT_DASH_WAKE_HOOK ignored: {e}", file=sys.stderr)
        argv = []
    if not (sep and host.strip() and argv):
        return {}
    return {host.strip(): [os.path.expanduser(argv[0]), *argv[1:]]}


WAKE_HOOKS = wake_hooks(os.environ.get("CCT_DASH_WAKE_HOOK", ""))
WAKE_COOLDOWN_S = 20.0
_WAKE: dict = {}   # host -> {"t": last click, "proc": Popen}


def wake_host(host, runner=subprocess.Popen, now=None):
    """'Wake <host>' button: run that host's wake hook in the background (once per WAKE_COOLDOWN_S). The host's rows come back by themselves when it answers the next poll."""
    now = time.time() if now is None else now
    cmd = WAKE_HOOKS.get(host)
    if not cmd or host not in _remote_hosts():
        return 404, {"ok": False, "error": f"no wake hook for {host!r}"}
    with _RHLOCK:
        w = _WAKE.get(host) or {}
        if now - w.get("t", 0) < WAKE_COOLDOWN_S:
            return 200, {"ok": True, "started": False, "why": "already asked just now"}
        try:
            p = runner(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            return 500, {"ok": False, "error": f"wake hook failed to start: {e}"}
        _WAKE[host] = {"t": now, "proc": p}
    return 200, {"ok": True, "started": True}


HOST_DOWN_MEMORY_S = 60.0
_DOWN: dict = {}   # host -> when a fresh probe last found it dead


def host_down(name):
    """Why a send to host:name must not start typing (None = host looks fine). Reads the data the dash already polls; when that poll is old only because nobody is
    watching (the loop pauses then: nudges to remote managers were refused with 'last poll 611 s old'), the host is asked once, now, instead of being called dead."""
    host = name.split(":", 1)[0]
    if f"{host}: (unreachable)" in known_rows():
        return f"{host} did not answer the last poll over ssh"
    t = _REMOTE["host_t"].get(host) or _REMOTE["t"]
    if t and time.time() - t > REMOTE_STALE_S:
        # a poll that is old (nobody watching, OR the loop is slow/hung: 18 of 38 web sends to host-b were refused at 150-265 s) says nothing about the host: ask it now
        d = _DOWN.get(host)
        if d and time.time() - d < HOST_DOWN_MEMORY_S:   # asked and dead a moment ago: do not pay the ssh timeout on every send
            return f"{host} did not answer a fresh poll over ssh (a moment ago)"
        if _refresh_host(host):
            _DOWN.pop(host, None)
            return None
        _DOWN[host] = time.time()
        return f"{host} did not answer a fresh poll over ssh"
    return None


NOREVIVE_FILE = os.environ.get("CCT_DASH_NOREVIVE", f"{HOME}/.cct/dash-norevive.json")
_NOREVIVE_LOCK = threading.Lock()
_KILLING: set = set()  # names whose `cct kill` is still running: still listed by tmux, already stopped


_NOREVIVE_LAST: set = set()  # the names of the last good read or write


def _norevive_load():
    """-> (names, ""), or (None, why): "damaged" = the file holds no list of names (it stays so until a Stop or the Repair button), "unreadable" = this read failed."""
    try:
        with open(NOREVIVE_FILE) as fh:
            d = json.load(fh)
        if not isinstance(d, dict) or not isinstance(d.get("names"), list):
            raise ValueError("not a list of names")
        names = set(d["names"])
    except FileNotFoundError:
        return set(), ""
    except (OSError, ValueError, TypeError) as e:
        dasherr.record_exception("dash", e, where="no-revive list read failed", throttle_s=3600)
        return None, "unreadable" if isinstance(e, OSError) else "damaged"
    _NOREVIVE_LAST.clear()
    _NOREVIVE_LAST.update(names)
    return names, ""


def _norevive_names():
    """The stopped names; None = the list is there and cannot be read, and then every local agent counts as stopped."""
    return _norevive_load()[0]


def _norevive_write(names):
    """Caller holds _NOREVIVE_LOCK. -> True when the list on disk is `names`."""
    try:
        os.makedirs(os.path.dirname(NOREVIVE_FILE), mode=0o700, exist_ok=True)
        tmp = NOREVIVE_FILE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"v": 1, "names": sorted(names)}, fh)
        os.replace(tmp, NOREVIVE_FILE)
    except OSError as e:
        dasherr.record_exception("dash", e, where="no-revive list write failed", throttle_s=3600)
        return False
    _NOREVIVE_LAST.clear()
    _NOREVIVE_LAST.update(names)
    return True


def norevive_repair(human):
    """The banner's Repair button: a DAMAGED stop list is moved aside (kept, never deleted) and an empty one started, so held sends go again. Only a person in the
    browser: it lifts every stop recorded here. A list that merely could not be read this time may be good, so it is left alone. -> (code, body)."""
    if not human:
        return 403, {"ok": False, "error": "browser only"}
    with _NOREVIVE_LOCK:
        names, why = _norevive_load()
        if names is not None:  # another tab repaired it, or a Stop did
            return 200, {"ok": True, "repaired": False}
        if why != "damaged":
            return 409, {"ok": False, "error": "the stop list cannot be read right now, it may not be damaged: nothing was changed"}
        if not move_aside(NOREVIVE_FILE):  # never written over
            return 500, {"ok": False, "error": "the damaged stop list could not be moved aside: nothing was changed"}
        _norevive_write(set())  # if this fails there is no file, which also means nobody is stopped
        _NOREVIVE_LAST.clear()
    return 200, {"ok": True, "repaired": True}


def norevive(name, on):
    """A session the human stopped from this dashboard is not woken by a plain send (a message to it would burn quota they decided to stop spending). Cleared when it runs
    again or the human wakes it. Only `kill` from THIS dashboard sets it here (cct's own mark: _cct_human_stopped)."""
    with _NOREVIVE_LOCK:
        cur = _norevive_names()
        if cur is None:
            if not on or not move_aside(NOREVIVE_FILE):  # nothing can be cleared from a list that was not read; one that cannot be kept aside stays, and holds everyone
                return
            cur = set(_NOREVIVE_LAST)
        elif (name in cur) == bool(on):
            return
        cur.add(name) if on else cur.discard(name)
        _norevive_write(cur)


def _cct_human_stopped(name, rows=None):
    """cct's own stop mark (#1541: a terminal `cct kill` too): True when the HUMAN stopped this local agent, or the mark is there and cannot be read.
    False while this cct has no such mark."""
    try:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the repo root: dash/ sits beside cct/
        if root not in sys.path:
            sys.path.insert(0, root)
        from cct import stopped
        from cct.config import Config
    except ImportError:
        return False
    try:
        row = (known_rows() if rows is None else rows).get(name) or {}
        mark = stopped.read(Config.from_env(dict(os.environ)), {"cct_uuid": row.get("cct_uuid"), "uuid": row.get("mapping_uuid")}, name)
    except Exception as e:  # cannot tell = hold
        dasherr.record_exception("dash", e, where="stop mark read failed", throttle_s=3600)
        return True
    return mark is not None and (not mark or mark.get("human") is True)  # {} is a mark that could not be read


def _human_stopped(name, rows=None):
    """A LOCAL agent the human stopped (from this dashboard, or by cct's mark): nothing may type into it or wake it. `rows`: known_rows() the caller already has;
    without it the rows may be collected now, so never ask while holding _SEND_LOCK."""
    if REMOTE_NAME_RE.fullmatch(name or ""):
        return False
    names = _norevive_names()
    return names is None or name in names or _cct_human_stopped(name, rows)


def wakes_on_send(name, tm=None):
    """Local session that is not running and may be woken by a human send: has a mapping row here, is not archived (those are not listed), not stopped by the human.
    `tm`: a session list the caller already has (the chat poll); without it tmux is asked now."""
    return name in known_rows() and name not in (tmux_sessions() if tm is None else tm) and not _human_stopped(name)


def _remote_loading(name):
    """True while `name` looks like host:name and the first ssh poll of the other hosts has not landed yet (after a dash restart): its absence from the rows means 'not known yet', not 'no such session'."""
    return bool(REMOTE_NAME_RE.fullmatch(name or "")) and not _REMOTE["t"] and bool(_remote_hosts())


LOADING_MSG = "remote hosts are still loading, retry in a few seconds"


def _asleep(name):
    """True when `name` (local or host:name) is a known session that is not running."""
    if REMOTE_NAME_RE.fullmatch(name or ""):
        r = known_rows().get(name) or {}
        return bool(r.get("remote")) and r.get("state") != "live"
    return name in known_rows() and name not in tmux_sessions()


def _send_target(name, now, park, text="ok", revive=False):
    """-> (remote_row, None) when `name` is a live, known session a message may go to, else (None, (code, body)). Shared by /api/send and /api/voice-send.
    revive=True (a human at the dashboard): a dormant session (local, or host:name: the far side's `cct send` resumes it) is accepted too; `cct send` resumes it and delivers (its normal path), unless the human stopped it here."""
    remote_row = None
    if REMOTE_NAME_RE.fullmatch(name or ""):
        remote_row = known_rows().get(name)
        why_down = host_down(name)
        if (
            why_down and not ((park or (revive and (remote_row or {}).get("asleep"))) and remote_row)
        ):  # fail fast: never start typing into a dying hop (a typed-but-unsubmitted message is lost with the host)
            return None, (
                409,
                {
                    "ok": False,
                    "kind": "bad",
                    "unreachable": True,
                    "error": f"host unreachable: {why_down}. NOTHING was typed or sent. Retry when it is back",
                },
            )
        if not (remote_row and remote_row.get("remote")):
            if _remote_loading(name):
                return None, (503, {"ok": False, "loading": True, "error": LOADING_MSG})
            return None, (404, {"ok": False, "error": f"unknown session {name!r}"})
    elif not NAME_RE.fullmatch(name or "") or name not in known_rows():
        return None, (404, {"ok": False, "error": f"unknown session {name!r}"})
    if remote_row is None and not park and name in tmux_sessions():
        if name not in _KILLING:  # still listed while it dies: that is not "running again"
            norevive(name, False)
    elif remote_row is None and not park and revive:
        if _human_stopped(name):
            return None, (
                409,
                {
                    "ok": False,
                    "stopped": True,
                    "error": "you stopped this session from the dashboard: sending would wake it. Wake it first, or use 'send when it wakes'",
                },
            )
    elif remote_row is None and not park and name not in tmux_sessions():
        return None, (
            409,
            {
                "ok": False,
                "error": "not running: resume it first (sending would revive its whole context)",
            },
        )
    if remote_row is not None and not park and remote_row.get("state") != "live" and not revive and not (remote_row.get("asleep") and remote_row.get("was_live")):
        return None, (409, {"ok": False, "error": "not running on its host: resume it there first"})
    if not isinstance(text, str) or not text.strip() or len(text) > SEND_MAX or "\x00" in text:
        return None, (400, {"ok": False, "error": f"message must be 1 to {SEND_MAX} characters"})
    st = (
        (STATE.get(name) or {}) if remote_row is None else {"state": remote_row.get("remote_state")}
    )
    if now and not park and st.get("state") in ("blocked", "error"):
        return None, (
            409,
            {
                "ok": False,
                "error": f"'send now' is refused while the agent is {st['state']} (typing into a dialog could answer it). Plain send is allowed",
            },
        )
    return remote_row, None


def send_message(name, text, now=False, human=False, park=False, asyncmode=False, device=None, verb=None):
    """`cct send <name> <text>` for a LIVE, known session. Never retries; reports exactly what cct said.

    A remote row (host:name) goes through the same `cct send` — cct itself does the ssh hop."""
    remote_row, err = _send_target(name, now, park, text, revive=bool(human))
    if err:
        if human and err[0] == 409 and (err[1] or {}).get("unreachable"):   # refused because the host does not answer: the text is KEPT (failed-sends), it survives a reload; nothing was typed, nothing retries on its own
            dev = device or browser_device({}, {})
            fs_failed(name, text, {"rc": None, "label": str(err[1].get("error") or "host unreachable")[:200], "sender": dev["sender"], "kind": "bad"}, now, dev, park, verb, retry=False)
        return err
    device = (device or browser_device({}, {})) if human else None
    sender = device["sender"] if device else "cct-harness-system"
    if human:  # the person sends it again by hand: the dashboard's own retry of the same text steps aside (no double delivery)
        fs_update(match=lambda r: r.get("state") == "retrying" and r.get("name") == name and r.get("text") == text, state="superseded")
    waits = bool(human and not park and remote_row and remote_row.get("asleep") and host_down(name))
    if asyncmode or waits:   # a sleeping host: the message WAITS in the dashboard's own queue (shown as 'waits for <host>', cancellable) and goes the moment the host answers
        return _enqueue_send(name, text, now, human, park, remote_row, sender, device, verb, waits=waits)
    with _SEND_LOCK:
        if name in _SENDING or _SENDQ.get(name):
            return 429, {"ok": False, "error": "a send to this session is already in flight"}
        dup = _dup_check(name, text)
        if dup:
            return dup
        _SENDING.add(name)
    return _deliver(name, text, now, human, park, remote_row, sender, device, verb)


MODELS = {
    "claude-fable-5-2": "Fable 5.2",
    "claude-opus-5-5": "Opus 5.5",
    "claude-sonnet-5-5": "Sonnet 5.5",
    "claude-haiku-5-5": "Haiku 5.5",
}  # the models the dropdown offers; `cct model` checks the id against its own copy of this list


_CCT_FEATS = {"t": 0.0, "mtime": None, "feats": [], "good": False}
CCT_FEATS_TTL_S = 600  # `cct --version --json` only changes on a deploy, which replaces the binary
CCT_FEATS_RETRY_S = 60  # a failed read (cct missing, not json) is retried after a minute, not ten


def _cct_mtime():
    """mtime of the cct binary on PATH (a deploy changes it), or None when there is none."""
    exe = shutil.which("cct")
    try:
        return os.stat(exe).st_mtime_ns if exe else None
    except OSError:
        return None


def cct_features():
    """The `features` list of this machine's `cct --version --json`, cached for 10 minutes and dropped early when the cct binary's mtime changes (a deploy). A failed read gives [] and is retried after a minute."""
    now, mt = time.monotonic(), _cct_mtime()
    c = _CCT_FEATS
    if c["t"] and mt == c["mtime"] and now - c["t"] < (CCT_FEATS_TTL_S if c["good"] else CCT_FEATS_RETRY_S):
        return c["feats"]
    try:
        out = subprocess.run(["cct", "--version", "--json"], capture_output=True, text=True, timeout=10).stdout
        feats, good = list(json.loads(out).get("features") or []), True
    except Exception:
        feats, good = [], False
    c.update(t=now, mtime=mt, feats=feats, good=good)
    return feats


def model_feature():
    """True when this machine's cct lists `model-switch` in `cct --version --json` features. Checked before `cct model` is EVER run: an older cct reads the unknown word `model` as a session name and would SPAWN an agent called model. Cached by cct_features (10 min, dropped when the binary changes)."""
    return "model-switch" in cct_features()


ROLLBACK_BUSY_RC = 2  # `cct rollback --apply` on a mid-turn agent exits EXIT_BLOCKED (cct/errors.py: 2), changing nothing. (7 is EXIT_TAMPER: a review finding caught the dash waiting for it.)
RB_NAME_RE = re.compile(r"[A-Za-z0-9._:-]{1,120}")
RB_UUID_RE = re.compile(r"[0-9A-Za-z-]{8,64}")


def rollback_target(name):
    """(row, error) for a chat's rollback: claude agents only (cct answers rc 1 for codex/opencode)."""
    r = known_rows().get(name) if isinstance(name, str) and RB_NAME_RE.fullmatch(name) else None
    if r is None:
        return None, (404, {"ok": False, "error": f"unknown session {name!r}"})
    if (r.get("engine") or "claude") != "claude":
        return None, (400, {"ok": False, "error": "only claude transcripts can be rolled back"})
    return r, None


def rollback_preview(name, to="", turns=""):
    """`cct rollback <name> --json [--to <uuid> | --turns N]`: the turns, oldest first, with the cut marked. Changes nothing."""
    r, err = rollback_target(name)
    if err:
        return err
    args = ["rollback", name, "--json"]
    if to:
        if not RB_UUID_RE.fullmatch(to):
            return 400, {"ok": False, "error": "bad message id"}
        args += ["--to", to]
    elif turns:
        if not str(turns).isdigit() or not 1 <= int(turns) <= 500:
            return 400, {"ok": False, "error": "bad turns"}
        args += ["--turns", str(turns)]
    try:
        p = _cct(args, 60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 502, {"ok": False, "error": f"cct rollback did not answer: {e}"}
    if p.returncode:
        return 409, {"ok": False, "error": (p.stderr or p.stdout or f"cct rollback exit {p.returncode}").strip()[:600]}
    try:
        return 200, {"ok": True, **json.loads(p.stdout)}
    except ValueError:
        return 502, {"ok": False, "error": "cct rollback printed no JSON (update cct)"}


def rollback_apply(name, to, why, wait_idle, human):
    """`cct rollback <name> --to <uuid> --apply --why <text> [--wait-idle]`. Human only. rc 0 = done; rc 7 = the agent is mid-turn, nothing changed (the page offers wait-idle); other rc = refusal text.
    --wait-idle can take long: it runs detached and the page is told it is queued."""
    if not human:
        return 403, {"ok": False, "error": "rolling back is for the person at the dashboard only"}
    r, err = rollback_target(name)
    if err:
        return err
    why = (why or "").strip() if isinstance(why, str) else ""
    if not isinstance(to, str) or not RB_UUID_RE.fullmatch(to):
        return 400, {"ok": False, "error": "pick the message to roll back to"}
    if not why or len(why) > 300:
        return 400, {"ok": False, "error": "say why (1 to 300 characters)"}
    args = ["cct", "rollback", name, "--to", to, "--apply", "--why", why]
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    if wait_idle:
        try:
            subprocess.Popen([*args, "--wait-idle"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, start_new_session=True)
        except OSError as e:
            return 502, {"ok": False, "error": f"cannot start cct: {e}"}
        return 202, {"ok": True, "queued": True}
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=120, env=env)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 502, {"ok": False, "error": f"cct rollback did not finish: {e}"}
    if p.returncode == 0:
        return 200, {"ok": True}
    if p.returncode == ROLLBACK_BUSY_RC:
        return 409, {"ok": False, "busy": True, "error": "the agent is mid-turn: nothing was changed"}
    return 409, {"ok": False, "error": (p.stderr or p.stdout or f"cct rollback exit {p.returncode}").strip()[:600]}


def model_switch(name, model_id, human, device=None):
    """Switch a LIVE claude agent's model for its next turn: `cct model <name> <id>` through the normal send queue (so mid-turn it waits its turn: the page says
    'switches after this turn'). The ONE place that decides how a model switch reaches an agent. Human (browser) only, like /api/send."""
    if not human:
        return 403, {"ok": False, "error": "switching a model is for the person at the dashboard only"}
    if model_id not in MODELS:
        return 400, {"ok": False, "error": f"unknown model {model_id!r}"}
    if not model_feature():
        return 501, {"ok": False, "error": "not available: this cct has no model switch yet (update cct)"}
    r = known_rows().get(name)
    if r is None:
        return 404, {"ok": False, "error": f"unknown session {name!r}"}
    if (r.get("engine") or "claude") != "claude":
        return 400, {"ok": False, "error": "only claude agents can switch model from here"}
    live = r.get("state") == "live" if r.get("remote") else name in tmux_sessions()
    if not live:
        return 409, {"ok": False, "error": "not running: wake it first (a model switch needs a live session)"}
    return send_message(name, model_id, False, True, False, asyncmode=True, device=device, verb="model")


def _dash_proof():
    """One one-time token for cct's NARROW dash exception (answer/model by cct-master decision, and `inbox done`).

    Minted IN-PROCESS, ONLY from an authenticated handler (the browser session check above the call site IS the human proof). The token rides the spawned cct's STDIN via the bare `--dash-proof` flag — never an environment variable, never an argv value (both are readable by any same-uid process; stdin is not). "" = cannot mint: the spawn then runs without the exception and cct's normal /proc gate refuses it — fail closed.
    """
    try:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the repo root: dash/ sits beside cct/
        if root not in sys.path:
            sys.path.insert(0, root)
        from cct import dashproof
        from cct.config import Config

        return dashproof.mint(Config.from_env(dict(os.environ)))
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# STUCK-PROMPT CARDS (slice 2 of docs/PROMPTS.md): `cct prompts --json` lists the agents waiting on input (fleet-wide), `cct answer` presses the human's choice.
# The dashboard computes nothing itself: it caches the list (shared by every viewer, refreshed in the background so a request never waits on the ssh hops)
# and passes an answer through with the screen hash the person SAW (a moved screen is refused by cct, rc 3, and the page re-reads it).
# ---------------------------------------------------------------------------
PRM_TTL_S = 8
PRM_KEYS = ("Enter", "Esc", "Up", "Down", "Left", "Right", "Tab", "Space", "y", "n", *"123456789", "BSpace")  # = cct's own allowlist
PRM_TEXT_MAX = 4000
_PRM = {"t": 0.0, "rows": [], "warn": [], "ok": False, "busy": False}
_PRM_LOCK = threading.Lock()
_HASH_RE = re.compile(r"[0-9a-f]{8,64}")


def prompts_feature():
    """True when this machine's cct lists `answer-prompts` in `cct --version --json` features (an older cct would read `prompts` as a NAME and spawn an agent). Cached by cct_features."""
    return "answer-prompts" in cct_features()


def _prm_row(r):
    """One `cct prompts` row, cleaned: only known fields, bounded, with the `target` a `cct answer` takes (host:name for another machine)."""
    if not isinstance(r, dict):
        return None
    name, host = str(r.get("name") or ""), str(r.get("host") or "")
    local = host in _local_host_labels()
    target = name if local else f"{host}:{name}"
    if not (NAME_RE.fullmatch(name) and (local or REMOTE_NAME_RE.fullmatch(target))):
        return None
    opts = [
        {"n": int(o["n"]), "label": str(o.get("label") or "")[:300], "selected": bool(o.get("selected")), "checked": bool(o.get("checked")), "free": bool(o.get("free")), "submit": bool(o.get("submit"))}
        for o in (r.get("options") or [])
        if isinstance(o, dict) and isinstance(o.get("n"), int)
    ][:40]
    return {
        "target": target,
        "name": name,
        "host": "" if local else host,
        "engine": str(r.get("engine") or ""),
        "kind": str(r.get("kind") or "unknown"),
        "since": r.get("since") if isinstance(r.get("since"), (int, float)) else None,
        "age_s": r.get("age_s") if isinstance(r.get("age_s"), (int, float)) else None,
        "tail": str(r.get("tail") or "")[-6000:],
        "options": opts,
        "multi": bool(r.get("multi")),
        "free_text": bool(r.get("free_text")),
        "secret": bool(r.get("secret")),
        "form": str(r.get("form") or "")[:40],   # the form catalog name (cct/prompts.py FORMS): single-select, multi-select, multi-tab, free-text, permission, plan-approval...
        "question": str(r.get("question") or "")[:2000],
        "tabs": [str(t)[:80] for t in (r.get("tabs") or []) if isinstance(t, str)][:12],   # a multi-tab form's tab titles, Submit last
        "tab": str(r["tab"])[:80] if isinstance(r.get("tab"), str) else None,
        "hash": str(r.get("screen_hash") or ""),
        "held_since": r.get("held_since") if isinstance(r.get("held_since"), (int, float)) else None,   # cct holds every send while a form is open: since when, and how many
        "held_sends": r.get("held_sends") if isinstance(r.get("held_sends"), int) and r.get("held_sends") > 0 else 0,
    }


def _prm_refresh():
    rows, warn, ok = [], [], False
    try:
        r = subprocess.run(["cct", "prompts", "--json"], capture_output=True, text=True, timeout=45)
        if r.returncode == 0:
            data = json.loads(r.stdout or "[]")
            rows = [x for x in (_prm_row(i) for i in (data if isinstance(data, list) else [])) if x]
            warn = [ln[:200] for ln in (r.stderr or "").splitlines() if ln.strip()][:5]
            ok = True
        else:
            warn = [f"cct prompts exited {r.returncode}"]
    except (subprocess.SubprocessError, OSError, ValueError) as e:
        warn = [f"cct prompts failed: {type(e).__name__}"]
    with _PRM_LOCK:
        _PRM.update(t=time.monotonic(), rows=rows if ok else _PRM["rows"], warn=warn, ok=ok or _PRM["ok"], busy=False)


_PRM_KEEP = ("target", "name", "host", "engine", "kind", "since", "age_s")  # all a private agent's row carries
_PRM_BLANK = {"tail": dashprivate.STUB, "options": [], "multi": False, "free_text": False, "secret": False, "form": "", "question": "", "tabs": [], "tab": None, "hash": "", "held_since": None, "held_sends": 0}


def _prm_private(rows):
    """The rows with a private fleet's agents blanked. `cct prompts` already does it; this covers a host whose cct does not yet, and rows cached before the flag was set."""
    if not (rows and dashprivate.fleets()):
        return rows
    known = known_rows()
    return [{**_PRM_BLANK, **{k: r[k] for k in _PRM_KEEP}} if dashprivate.is_private_row(known.get(canon_host_name(r["target"]))) else r for r in rows]


def prompts_view():
    """The cached list of agents waiting on input; a background refresh runs when it is older than PRM_TTL_S (so a poll is instant, and one scan serves every viewer)."""
    if not prompts_feature():
        return {"ok": False, "supported": False, "rows": [], "warn": []}
    with _PRM_LOCK:
        start = not _PRM["busy"] and time.monotonic() - _PRM["t"] >= PRM_TTL_S
        if start:
            _PRM["busy"] = True
        view = {"ok": _PRM["ok"], "supported": True, "rows": list(_PRM["rows"]), "warn": list(_PRM["warn"]), "loading": not _PRM["t"]}
    if start:
        threading.Thread(target=_prm_refresh, daemon=True).start()
    view["rows"] = _prm_private(view["rows"])
    return view


def answer_prompt(req, human, device=None):
    """Press the human's answer on a waiting agent: `cct answer <target> --hash H (--pick N... | --text T | --keys K,...)`. cct re-checks the screen hash right before the
    first key (rc 3 = the screen moved: nothing was pressed, re-read it), refuses a secret prompt's text (rc 4) and a non-human caller (rc 2). Browser only."""
    if not human:
        return 403, {"ok": False, "error": "answering a prompt is for the person at the dashboard only"}
    if not prompts_feature():
        return 501, {"ok": False, "error": "not available: this cct cannot answer prompts yet (update cct)"}
    target, h = str(req.get("name") or ""), str(req.get("hash") or "")
    if not (NAME_RE.fullmatch(target) or REMOTE_NAME_RE.fullmatch(target)) or target.startswith("-"):
        return 400, {"ok": False, "error": "bad target"}
    if not _HASH_RE.fullmatch(h):
        return 400, {"ok": False, "error": "bad screen hash"}
    picks, text, keys = req.get("picks"), req.get("text"), req.get("keys")
    modes = [bool(picks), text is not None, bool(keys)]
    if modes.count(True) != 1:
        return 400, {"ok": False, "error": "send exactly one of picks, text, keys"}
    args = ["--hash", h]
    if picks:
        if not (isinstance(picks, list) and len(picks) <= 40 and all(isinstance(p, int) and not isinstance(p, bool) and 1 <= p <= 99 for p in picks)):
            return 400, {"ok": False, "error": "bad picks"}
        for p in picks:
            args += ["--pick", str(p)]
    elif text is not None:
        if not (isinstance(text, str) and 0 < len(text) <= PRM_TEXT_MAX) or any(ord(c) < 32 or ord(c) == 127 for c in text):
            return 400, {"ok": False, "error": f"text must be 1 to {PRM_TEXT_MAX} characters, no control characters"}
        args += ["--text", text]
    else:
        if not (isinstance(keys, list) and 1 <= len(keys) <= 20 and all(k in PRM_KEYS for k in keys)):
            return 400, {"ok": False, "error": "bad keys"}
        args += ["--keys", ",".join(keys)]
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE", "CCT_SEND_ORIGIN", "CCT_SEND_DEVICE")}
    env["CCT_VIA"] = "dash"
    env["CCT_SEND_ORIGIN"] = HUMAN_LABEL
    if device:
        env["CCT_SEND_DEVICE"] = device["device"]
    proof = _dash_proof()  # this handler already refused every non-browser caller above
    try:
        r = subprocess.run(["cct", "answer", *(["--dash-proof"] if proof else []), *args, "--", target], input=proof, capture_output=True, text=True, timeout=60, env=env)
    except subprocess.TimeoutExpired:
        return 200, {"ok": False, "kind": "warn", "error": "timed out waiting for cct answer; look at the agent before pressing again"}
    with _PRM_LOCK:
        _PRM["t"] = 0.0  # the next poll re-scans: the card must not outlive the answer
    why = (r.stderr or r.stdout or "").strip().splitlines()[-1:] or [""]
    if r.returncode == 0:
        return 200, {"ok": True}
    if r.returncode == 3:
        return 409, {"ok": False, "stale": True, "error": why[0][:300] or "the screen moved: read it again"}
    if r.returncode == 4:
        return 400, {"ok": False, "secret": True, "error": "type it in the terminal: " + (why[0][:200])}
    if r.returncode == 2:
        return 403, {"ok": False, "error": why[0][:300] or "refused: not the human"}
    return 502, {"ok": False, "error": why[0][:300] or f"cct answer exited {r.returncode}"}


def _dup_check(name, text):
    """Caller holds _SEND_LOCK. None = fine (and the message is recorded as the last one), else the 409 for an accidental double send."""
    prev = _LAST_SENT.get(name)
    if prev and prev[1] == text and time.monotonic() - prev[0] < DUP_WINDOW_S:
        ago = int(time.monotonic() - prev[0])
        return 409, {
            "ok": False,
            "dup": True,
            "kind": "warn",
            "error": f"duplicate ignored: the identical message went to {name} {ago}s ago. Not sent again; repeat it after {int(DUP_WINDOW_S)}s if you meant to",
        }
    _LAST_SENT[name] = (time.monotonic(), text)
    return None


# ---------------------------------------------------------------------------
# SEND QUEUE (M18): the browser's send box used to wait for each `cct send` before posting the next (10 messages = 56 s). Now /api/send puts the
# message on an ORDERED PER-TARGET queue and returns at once (202, state "queued"); one worker per target drains it through the same
# `_deliver` -> `cct send` path, one message at a time, in arrival order. Never drops (a failed send is reported on its own job and the next one
# still goes), never duplicates (a message leaves the queue before it is attempted and is never re-attempted by us). The not-yet-started
# messages are kept in SENDQ_FILE so a dash restart does not lose them; the one that was mid-delivery is NOT replayed (it may have landed): it is
# logged, and the page tells the sender to check the agent.
# ---------------------------------------------------------------------------
SENDQ_MAX = 50  # per target: more than this waiting means something is badly wrong (the agent is wedged); say so instead of piling up
SENDQ_FILE = os.environ.get("CCT_DASH_SENDQ", f"{HOME}/.cct/dash-sendq.json")
SENDQ_ON = (
    PRODUCTION or "CCT_DASH_SENDQ" in os.environ
)  # test instances (other ports) neither persist nor resume the real queue
_SENDQ: dict = {}  # name -> list of queued job dicts, oldest first (guarded by _SEND_LOCK)
_SENDQ_ACTIVE: set = set()  # names that have a drain worker running (guarded by _SEND_LOCK)
_SENDQ_FIELDS = ("id", "name", "text", "now", "human", "park", "sender", "device", "t", "verb", "ident")


# A queued message is checked again right before it is sent: minutes (or a dash restart) may lie between.
def _identity(name):
    """[cct_uuid, mapping_uuid] of the agent that has `name` now ('' where unknown)."""
    try:
        r = known_rows().get(name) or {}
    except Exception as e:  # no rows must never cost the message that asks (fs_failed)
        dasherr.record_exception("dash", e, where="identity lookup failed", throttle_s=3600)
        r = {}
    return [r.get("cct_uuid") or "", r.get("mapping_uuid") or ""]


def _same_identity(then, now):
    """Compared by the first id both sides know; a job or a row without one says nothing."""
    return next((a == b for a, b in zip(then or [], now, strict=False) if a and b), True)


def _stop_held(job):
    """True: the human stopped this job's local agent from the dashboard, and sending would type into (and wake) it. Held until the stop mark is cleared
    (Wake, or a message to it while it runs). 'send when it wakes' wakes nothing and goes through. Never under _SEND_LOCK (see _human_stopped)."""
    return not job.get("park") and _human_stopped(job["name"])


def _queue_refusal(job):
    """'' = send it; a reason = never send it; None = cannot tell yet, wait."""
    name = job["name"]
    try:
        rows = known_rows()
        if not rows:  # nothing collected: that says nothing about one name
            return None
        row = rows.get(name)
        if REMOTE_NAME_RE.fullmatch(name):
            if not (row and row.get("remote")):
                return None if _remote_loading(name) or host_down(name) else f"{name} is no longer a session on its host"
        elif row is None:  # a row may be empty, only a missing one is gone
            return f"{name} no longer exists (removed or archived)"
        if not _same_identity(job.get("ident"), _identity(name)):
            return f"the name {name} now belongs to a different agent than the one this was written to"
    except Exception as e:  # the drain thread must survive; the job stays queued
        dasherr.record_exception("dash", e, where="send queue target check failed", throttle_s=3600)
        return None
    return ""


_SENDQ_RESUMING = threading.Event()  # set while _sendq_resume has not taken in the whole file


def _sendq_save():
    """Persist the waiting (and the one in-flight) jobs. Caller holds _SEND_LOCK. Best effort, 0600, atomic."""
    if not SENDQ_ON or _SENDQ_RESUMING.is_set():  # the file is not read yet: replacing it now would drop what is in it
        return
    jobs = [
        {k: j.get(k) for k in _SENDQ_FIELDS} | {"state": j["state"]}
        for j in _SENDJOBS.values()
        if j["state"] in ("queued", "sending", "waithost")
    ]
    try:
        if not jobs:
            if os.path.exists(SENDQ_FILE):
                os.unlink(SENDQ_FILE)
            return
        os.makedirs(os.path.dirname(SENDQ_FILE), mode=0o700, exist_ok=True)
        tmp = f"{SENDQ_FILE}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(jobs, fh)
        os.replace(tmp, SENDQ_FILE)
    except OSError as e:
        dasherr.record_exception("dash", e, where="send queue write failed", throttle_s=3600)


SENDQ_READ_RETRY_S = (0.1, 0.5, 2.0)  # a failed read (EMFILE, EIO) is tried again before the file is given up


def _sendq_aside(why, copy=False):
    """Keep the queue file under another name, and say so: what is in it is not delivered by itself."""
    ok = move_aside(SENDQ_FILE, ".kept" if copy else ".unreadable", copy)
    dasherr.record("dash", "send queue file set aside" if ok else "send queue file could NOT be set aside", f"{SENDQ_FILE}: {why}")


def _sendq_read():
    """The saved jobs, or None when there is no file or it cannot be used (then it is set aside: the next save would rewrite or remove it)."""
    waits = list(SENDQ_READ_RETRY_S)
    while True:
        try:
            with open(SENDQ_FILE) as fh:
                jobs = json.load(
                    fh
                )  # the file stays until every job is back in memory AND re-saved: a second restart inside the window loses nothing
            break
        except FileNotFoundError:
            return None
        except ValueError:
            _sendq_aside("it is not JSON")
            return None
        except OSError as e:
            if not waits:
                _sendq_aside(f"it cannot be read: {e}")
                return None
            time.sleep(waits.pop(0))
    if isinstance(jobs, list):
        return jobs
    _sendq_aside("it is not a list of jobs")
    return None


def _sendq_resume():
    """Startup: re-queue what a previous dash process had accepted but not started; log (never replay) what was mid-delivery."""
    if not SENDQ_ON:
        return 0
    _SENDQ_RESUMING.set()
    try:
        n = _sendq_requeue()
    except Exception as e:  # it runs before the server listens: a file it chokes on must not keep the dash down
        _sendq_aside(f"resume failed: {e!r}")
        n = 0
    finally:
        _SENDQ_RESUMING.clear()
    with _SEND_LOCK:
        _sendq_save()  # atomic write-then-rename of what is queued now, sends accepted meanwhile included (or removes the file when nothing is)
    return n


def _sendq_requeue():
    """The body of _sendq_resume: -> how many jobs went back into the queue."""
    jobs = _sendq_read()
    if jobs is None:
        return 0
    jobs = [j for j in jobs if isinstance(j, dict) and isinstance(j.get("name"), str) and isinstance(j.get("text"), str)]
    unsaved = False
    for j in jobs:  # the mid-delivery ones FIRST: a worker started below rewrites the file without them
        if j.get("state") == "sending":
            written = _sendlog(
                {
                    "ts": int(time.time()),
                    "name": j["name"],
                    "rc": None,
                    "reason": "restart-in-flight",
                    **({"text": j["text"]} if j.get("human") else {}),  # the only copy of what the person typed
                }
            )
            unsaved = unsaved or (written is False and bool(j.get("human")))
    if unsaved:
        _sendq_aside("the send log cannot be written, and this file holds the only copy of a message that was mid-delivery", copy=True)
    n = 0
    for j in jobs:
        if j.get("state") == "sending":
            continue
        job = {k: j.get(k) for k in _SENDQ_FIELDS}
        job.update(state="waithost" if j.get("state") == "waithost" else "queued", t=time.time(), resumed=True)
        with _SEND_LOCK:
            _SENDJOBS[job["id"]] = job
            _SENDQ.setdefault(job["name"], []).append(job)
            _sendq_start(job["name"])
        n += 1
    return n


def _enqueue_send(name, text, now, human, park, remote_row, sender, device, verb=None, waits=False):
    sid = secrets.token_hex(6)
    job = {
        "id": sid,
        "name": name,
        "state": "waithost" if waits else "queued",
        "t": time.time(),
        "text": text,
        "now": bool(now),
        "human": bool(human),
        "park": bool(park),
        "sender": sender,
        "device": device,
        "remote_row": remote_row,
        "verb": verb,
        "ident": _identity(name),
    }
    with _SEND_LOCK:
        if len(_SENDQ.get(name) or []) >= SENDQ_MAX:
            return 429, {
                "ok": False,
                "error": f"{SENDQ_MAX} messages are already waiting for {name}: it is not taking them. Check the agent before sending more",
            }
        dup = _dup_check(name, text)
        if dup:
            return dup
        for k in [
            k for k, j in _SENDJOBS.items() if j["state"] == "done" and time.time() - j["t"] > 600
        ]:
            _SENDJOBS.pop(k, None)
        _SENDJOBS[sid] = job
        q = _SENDQ.setdefault(name, [])
        q.append(job)
        ahead = len(q) - 1 + (1 if name in _SENDING else 0)
        _sendq_save()
        _sendq_start(name)
    return 202, {
        "ok": True,
        "pending": True,
        "queued": True,
        "ahead": ahead,
        "send_id": sid,
        "payload": text,
        "sender": sender,
        "t0": job["t"],
    }


def _hold_slot(name, now, remote_row, sender, device, ident=None):
    """A place at the END of `name`'s send queue for a voice message that is still being transcribed (see voicesend.py). -> (202, {"send_id"}) | (429, ..)."""
    sid = secrets.token_hex(6)
    job = {
        "id": sid,
        "name": name,
        "state": "hold",
        "t": time.time(),
        "text": None,
        "now": bool(now),
        "human": device is not None,
        "park": False,
        "sender": sender,
        "device": device,
        "remote_row": remote_row,
        "ident": ident or _identity(name),  # a voice job resumed after a restart brings the one it was spoken to
    }  # a browser send always carries a device; a service/harness one does not
    with _SEND_LOCK:
        if len(_SENDQ.get(name) or []) >= SENDQ_MAX:
            return 429, {
                "ok": False,
                "error": f"{SENDQ_MAX} messages are already waiting for {name}: it is not taking them. Check the agent before sending more",
            }
        _SENDJOBS[sid] = job
        _SENDQ.setdefault(name, []).append(job)
        _sendq_start(name)
    return 202, {"ok": True, "send_id": sid, "ident": job["ident"]}


def _release_slot(sid, text):
    with _SEND_LOCK:
        job = _SENDJOBS.get(sid)
        if not job or job["state"] != "hold":
            raise RuntimeError("the queue slot is gone")
        job.update(text=text, state="queued", t=time.time())
        _sendq_save()
        _sendq_start(job["name"])


def _drop_slot(sid, why=""):
    with _SEND_LOCK:
        job = _SENDJOBS.get(sid)
        if not job or job["state"] != "hold":
            return
        q = _SENDQ.get(job["name"]) or []
        if job in q:
            q.remove(job)
        job.update(
            state="done",
            code=499,
            result={"ok": False, "kind": "bad", "label": why or "voice message not sent"},
            t=time.time(),
        )


def _voice_target(name, now, human=False):
    """Hook for voicesend: the same live-session check /api/send does -> (code, remote_row)."""
    rr, err = _send_target(name, now, False, revive=bool(human))
    return err or (200, rr)


VOICE_DIR = os.environ.get("CCT_DASH_VOICE_DIR", f"{HOME}/.cct/dash-voice")
# the audio of every voice note that went to an agent, for the voice bubble in the chat (voicenotes.py). Part of the chat history: never deleted here.
VOICE_NOTES_DIR = os.environ.get("CCT_DASH_VOICE_NOTES_DIR", f"{HOME}/.cct/dash-voice-notes" if SENDQ_ON else "")
VNOTES = voicenotes.VoiceNotes(VOICE_NOTES_DIR or None)
VOICESEND = voicesend.VoiceSend(
    voiceclient.transcribe,
    _hold_slot,
    _release_slot,
    _drop_slot,
    lambda sid: send_status(sid)[1],
    store_dir=VOICE_DIR if SENDQ_ON else None,
    keep=VNOTES.keep,
)


def voice_send(req, human, device):
    name = str(req.get("name", ""))
    now = bool(req.get("now"))
    if (
        req.get("clip") and VOICESEND.jobs.get(req.get("clip")) and not req.get("retry")
    ):  # a phone retry of a clip we already own: never re-check, never re-send
        return VOICESEND.submit(req, name, human, device)
    code, rr = _voice_target(name, now, human)
    if code != 200:
        return code, rr
    device = (device or browser_device({}, {})) if human else None
    sender = device["sender"] if device else "cct-harness-system"
    return VOICESEND.submit(req, name, human, device, remote_row=rr, sender=sender)


def _sendq_start(name):
    """Caller holds _SEND_LOCK. One drain worker per target."""
    if name not in _SENDQ_ACTIVE:
        _SENDQ_ACTIVE.add(name)
        threading.Thread(
            target=_sendq_drain, args=(name,), daemon=True, name="sendq-" + name
        ).start()


def _sendq_next(q, stopped):
    """The oldest job that is not held by a Stop, or None. `stopped`: _human_stopped of the queue's agent, asked BEFORE the lock. Caller holds _SEND_LOCK."""
    return next((j for j in q if j.get("park") or not stopped), None)


def _sendq_drain(name):
    while True:
        stopped = _human_stopped(name)   # outside the lock: it may collect the rows, and every chat poll and send waits for the lock
        with _SEND_LOCK:
            head = _sendq_next(_SENDQ.get(name) or [], stopped)
        wake = None
        local_up = None
        why = ""
        if head is not None and head["state"] == "waithost":
            wake = not host_down(name)   # asked outside the lock (it may ssh once, then the answer is remembered for 60 s)
        elif head is not None and head["state"] == "queued":
            why = _queue_refusal(head)   # outside the lock too: it may collect the rows
            if head.get("remote_row") is None and not REMOTE_NAME_RE.fullmatch(name):
                local_up = name in tmux_sessions()   # a fork: never under _SEND_LOCK (every chat poll and send status takes it)
        stopped = _human_stopped(name)   # asked again: a Stop may have been pressed meanwhile
        with _SEND_LOCK:
            q = _SENDQ.get(name) or []
            if not q:
                _SENDQ.pop(name, None)
                _SENDQ_ACTIVE.discard(name)
                return
            cur = _sendq_next(q, stopped or name in _KILLING)   # a Stop pressed while this waited for the lock
            if cur is None:
                job, wake = None, False
            elif cur is not head:
                job = None
            elif cur["state"] == "waithost":
                if wake:
                    cur["state"] = "queued"
                job = None
            elif (
                cur["state"] == "hold"
            ):  # a voice message still being transcribed holds its place: whatever was sent after it waits behind it
                job = None
            elif (
                name in _SENDING
            ):  # a synchronous caller (a nudge) holds the target: wait our turn, do not skip it
                job = None
            elif why is None:
                job, wake = None, False
            else:
                job = cur
                q.remove(job)
                if not why:
                    _SENDING.add(name)  # released by _deliver
                job["state"] = "sending"
                job["waking"] = bool(
                    not why
                    and not job["park"]
                    and (
                        (job.get("remote_row") or {}).get("state") == "dormant"
                        if job.get("remote_row") is not None
                        else not REMOTE_NAME_RE.fullmatch(name) and not local_up
                    )
                )  # `cct send` resumes a dormant target first: the page shows "waking"
                _sendq_save()
        if job is None:
            time.sleep(2.0 if wake is False else 0.2)
            continue
        try:
            rr = job.get("remote_row")
            if rr is None and REMOTE_NAME_RE.fullmatch(name):
                rr = known_rows().get(name)
            if why:   # never sent: the job says why, a person's text is kept in failed-sends
                code, res = 409, {"ok": False, "rc": None, "kind": "bad", "label": why + ". NOTHING was sent", "sender": job["sender"], "payload": job["text"]}
                if job["human"]:
                    fs_failed(name, job["text"], res, job["now"], job["device"], job["park"], job.get("verb"), retry=False)
            else:
                code, res = _deliver(
                    name,
                    job["text"],
                    job["now"],
                    job["human"],
                    job["park"],
                    rr,
                    job["sender"],
                    job["device"],
                    job.get("verb"),
                )
        except Exception as e:  # never leave a job pending forever
            with _SEND_LOCK:
                _SENDING.discard(name)
                if (_LAST_SENT.get(name) or (0, None))[1] == job["text"]:
                    _LAST_SENT.pop(name, None)  # nothing went out: a retry must not read as a duplicate
            code, res = (
                500,
                {
                    "ok": False,
                    "kind": "bad",
                    "label": f"dashboard error while sending: {e}",
                    "payload": job["text"],
                },
            )
        with _SEND_LOCK:
            job.update(state="done", code=code, result=res, t=time.time())
            _sendq_save()
        for hk in SEND_HOOKS:
            try:
                hk(job)
            except Exception:
                pass


_LSQ = {
    "t": 0.0,
    "m": {},
    "x": {},
    "busy": False,
}  # name -> messages waiting in the agent's OWN queue, and name -> context tokens, from `cct ls --json` (fields newer cct adds only when known)
LSQ_TTL_S = 8.0
# only the LIVE rows carry `queued`: `--active` skips the dormant/adoptable transcript scan that is ~80% of a plain `ls --json` (measured on host-a, 34 live rows:
# 1.3 s CPU / 575 KB plain vs 0.26 s / 5 KB; the same 34 live rows, the same `queued` fields)
LSQ_CMD = ["cct", "ls", "--json", "--active"]


def _lsq_refresh():
    try:
        r = subprocess.run(
            LSQ_CMD, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL
        )
        d = json.loads(r.stdout) if r.returncode == 0 else {}
        m = {
            x["name"]: int(x["queued"])
            for x in (d.get("live") or [])
            if isinstance(x, dict)
            and x.get("name")
            and isinstance(x.get("queued"), int)
            and x["queued"] > 0
        }
        x = {
            r["name"]: int(r["context_tokens"])
            for r in (d.get("live") or [])
            if isinstance(r, dict)
            and r.get("name")
            and isinstance(r.get("context_tokens"), int)
            and r["context_tokens"] > 0
        }
    except (OSError, ValueError, subprocess.TimeoutExpired, AttributeError):
        m, x = {}, {}
    _LSQ.update(t=time.time(), m=m, x=x, busy=False)


def agent_queued(name):
    """How many messages sit in the agent's own queue (claude: typed mid-turn, waiting for it to read them); 0 when none or when this cct does not say.
    Served from a cache that a background thread refreshes at most every LSQ_TTL_S while someone is looking: a chat poll never waits on `cct ls`."""
    if time.time() - _LSQ["t"] > LSQ_TTL_S and not _LSQ["busy"]:
        _LSQ["busy"] = True
        threading.Thread(target=_lsq_refresh, daemon=True, name="lsq").start()
    return _LSQ["m"].get(name, 0)


def agent_ctx(name):
    """Tokens in the agent's context now (claude, read by cct from the transcript's last usage), 0 when unknown or when this cct does not say.
    READS THE CACHE ONLY and starts nothing: the same `cct ls` call that fills the queued counts fills it, and agent_queued (always asked first, beside this one) is what refreshes it, so opening a page or a chat runs no extra subprocess."""
    return _LSQ["x"].get(name, 0)


def send_queue_depth(name):
    """Messages from the dashboard still on their way to `name` (waiting + the one being typed)."""
    with _SEND_LOCK:
        return len(_SENDQ.get(name) or []) + (1 if name in _SENDING else 0)


def send_waits(name):
    """The host a message from the dashboard to `name` is WAITING for (it is asleep / not answering), else ''. The Chats list marks the row."""
    with _SEND_LOCK:
        return name.split(":", 1)[0] if any(j.get("state") == "waithost" for j in (_SENDQ.get(name) or [])) else ""


def waiting_sends(name):
    """Messages to `name` that are not on their way (held by a Stop, or waiting for a sleeping host): every tab's chat lists them, with cancel."""
    with _SEND_LOCK:
        jobs = [dict(j) for j in _SENDQ.get(name) or [] if j["state"] in ("queued", "waithost") and j.get("text")]
    stopped = bool(jobs) and _human_stopped(name)
    out = [{"id": j["id"], "text": j["text"], "held": stopped and not j.get("park")} for j in jobs]
    return [w for w, j in zip(out, jobs, strict=True) if w["held"] or j["state"] == "waithost"]


def send_cancel(sid):
    """CANCEL a message that has not left the dashboard: it waits in the queue (a sleeping host, or behind another send). One that is already being typed cannot be called back."""
    with _SEND_LOCK:
        j = _SENDJOBS.get(sid or "")
        if not j:
            return 404, {"ok": False, "error": "unknown send id"}
        q = _SENDQ.get(j["name"]) or []
        if j["state"] not in ("queued", "hold", "waithost") or j not in q:
            return 409, {"ok": False, "error": "already on its way: it cannot be called back"}
        q.remove(j)
        j.update(state="done", code=200, result={"ok": False, "kind": "warn", "cancelled": True, "label": "cancelled: it was never sent", "payload": j["text"]}, t=time.time())
        _sendq_save()
    return 200, {"ok": True, "cancelled": True}


def send_status(sid):
    with (
        _SEND_LOCK
    ):  # #25: read under the writer's lock, and prune on reads too (a quiet dashboard never pruned)
        for k in [
            k for k, j in _SENDJOBS.items() if j["state"] == "done" and time.time() - j["t"] > 600
        ]:  # a waiting job is never pruned
            _SENDJOBS.pop(k, None)
        j = _SENDJOBS.get(sid or "")
        ahead = (
            (_SENDQ.get(j["name"]) or []).index(j) + (1 if j["name"] in _SENDING else 0)
            if j and j["state"] in ("queued", "hold", "waithost") and j in (_SENDQ.get(j["name"]) or [])
            else 0
        )
    if not j:
        return 404, {"ok": False, "error": "unknown send id"}
    if j["state"] == "waithost":
        return 200, {"state": "waiting_host", "host": j["name"].split(":", 1)[0], "ahead": ahead, "age_s": round(time.time() - j["t"], 1)}
    if j["state"] in ("queued", "hold"):
        return 200, {"state": "queued", "ahead": ahead, "age_s": round(time.time() - j["t"], 1), **({"held": "stopped"} if _stop_held(j) else {})}
    if j["state"] == "sending":
        return 200, {"state": "sending", "age_s": round(time.time() - j["t"], 1), "waking": bool(j.get("waking"))}
    _SP["t"] = 0.0  # the job wrote its stores: the next /api/state must recompute
    return 200, {"state": "done", "code": j["code"], "result": j["result"]}


RECONCILE_S, RECONCILE_POLL_S = (
    180.0,
    4.0,
)  # how long / how often to look for an rc5 payload in the target's transcript
SENDLOG = os.environ.get(
    "CCT_DASH_SENDLOG", f"{HOME}/.cct/dash-sends.jsonl"
)  # browser attempts, failed sends, and rc5 reconciliation


def _reconcile(name, res, text, t0):
    """Background look at the LOCAL target's transcript after an rc5: same read rc0 verification uses (verify_attempt, payload_ran substring rules).
    Mutates res["reconcile"] in place (the async job holds the same dict) and appends the outcome to SENDLOG. Never raises."""
    out = {"state": "unconfirmed", "since": res["reconcile"]["since"]}
    try:
        row = known_rows().get(name) or {}
        key = row.get("mapping_uuid") or row.get("live_uuid") or ""
        senders = [res.get("sender") or "", "unknown-agent"]
        att = {
            "key": key,
            "host": "",
            "payload": text,
            "senders": [x for x in senders if x],
            "t0": t0,
            "rc": 5,
        }
        deadline = time.time() + RECONCILE_S
        while True:
            v = verify_attempt(att, time.time())
            if v["v"] == "delivered":
                out = {
                    "state": "confirmed",
                    "at": v["at"],
                    "note": v["note"],
                    "since": out["since"],
                }
                break
            if v["v"] == "unverifiable":
                out = {"state": "unverifiable", "note": v["note"], "since": out["since"]}
                break
            if time.time() >= deadline:
                out["note"] = f"not seen in the transcript within {int(RECONCILE_S)}s"
                break
            time.sleep(RECONCILE_POLL_S)
    except Exception as e:
        out = {"state": "unconfirmed", "note": f"reconcile error: {e}", "since": out["since"]}
    res["reconcile"] = out
    _sendlog(
        {
            "ts": int(time.time()),
            "name": name,
            "sender": res.get("sender"),
            "rc": 5,
            "chars": len(text),
            "reconcile": out.get("state"),
            "at": out.get("at"),
            "note": out.get("note", ""),
        }
    )


SENDLOG_MAX = 256 * 1024  # the audit file is rotated past this size: .1 is the newest older generation, .2, .3 ... are kept too
_REASONS = {
    0: "ok",
    1: "error",
    2: "dialog",
    3: "busy",
    4: "login",
    5: "unconfirmed",
    6: "contested",
    8: "held",
    9: "queued",
    124: "timeout",
}  # the only reasons ever written: never cct's own text


def _sendlog(rec):
    """Append one JSON line to SENDLOG (0600), rotating it past SENDLOG_MAX. Callers pass NO message content (no text, no head, no cct output), except the text of a human send a restart interrupted. Never raises: -> False when the line was not written."""
    try:
        os.makedirs(os.path.dirname(SENDLOG), mode=0o700, exist_ok=True)
        try:
            rotate_keep(SENDLOG, SENDLOG_MAX)
        except OSError:
            # silence is right: a send log that cannot be rotated is appended to as it is
            pass
        fd = os.open(SENDLOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (json.dumps(rec) + "\n").encode())
        finally:
            os.close(fd)
    except OSError as e:
        dasherr.record_exception("dash", e, where="send log write failed", throttle_s=3600)
        return False
    return True


def _run_park(name, text, human, device, env, timeout):
    """`cct send --on-wake -- name text`: cct holds the message for the agent's next wake (local, or host:name over the relay: the far side parks, never revives)."""
    args, tmp = _body_args(name, text)
    cmd = ["cct", "send", "--on-wake", *args]
    if not human:
        cmd[2:2] = ["--from", "cct-harness-system"]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    finally:
        _body_cleanup(tmp)


def _body_args(name, text):
    """(`[-- name text]`, None), or for a long body (`[--file <0600 temp file> -- name]`, that path): argv cannot carry 150 000 characters, the file path can (cct send --file types it as ONE paste). The caller removes ONLY the returned path."""
    if len(text.encode("utf-8", "replace")) <= ARGV_BODY_MAX:
        return ["--", name, text], None
    fd, path = tempfile.mkstemp(prefix="dash-send-", suffix=".txt")
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    return ["--file", path, "--", name], path


def _body_cleanup(path):
    if path:
        try:
            os.unlink(path)
        except OSError:
            # silence is right: a request body file that is already gone
            pass


# ---------------------------------------------------------------------------
# FAILED HUMAN SENDS (a message typed in the widget was refused as "blocked" and lost). A browser send that `cct send` refuses with rc 2/3/6 (blocked, busy, someone typing:
# NOTHING was typed, so a retry cannot duplicate) is kept and RETRIED by the dashboard at +20 s, +1, +3 and +10 min; any other failure is only recorded. Every failed human send is kept WITH its text in
# FAILED_SENDS (0600) so it can be recovered; GET /api/failed-sends lists the last 24 h, older records move to FAILED_SENDS.archive. A manual send of the same text to the same agent takes the job over (no double delivery).
# ---------------------------------------------------------------------------
FAILED_SENDS = os.environ.get("CCT_DASH_FAILED_SENDS", f"{HOME}/.cct/dash-failed-sends.jsonl")
FAILED_KEEP_S = 24 * 3600
FS_RETRY_RCS = (2, 3, 6)
FS_PERMANENT = ("no mapping uuid", "cct send: no such agent ")   # cct answers rc 3 for these too, but retrying cannot change them
FS_RETRY_DELAYS = tuple(float(x) for x in os.environ.get("CCT_DASH_FS_RETRY_DELAYS", ",".join(["1", "2", "4", "8", "15", "30", "60", "120", "180", "180"])).split(",") if x.strip())  # 1, 2, 4, 8, 15, 30 s (a box the human just sent or cleared is still noticed within ~1 s, but 6 `cct send` processes in the first minute, not 60: each is a python start + ~13 tmux calls), then 60/120/180/180 s: 10 min in all  # seconds; an env override exists for the tests
_FS_LOCK = threading.Lock()
_FS_BOOT = uuid.uuid4().hex[:8]  # a `retrying` record of an earlier dash process has no job any more


def _fs_parse():
    """(records, lines that are no record). Missing file: nothing. Raises OSError when it is there and cannot be read."""
    recs, bad = [], []
    try:
        with open(FAILED_SENDS, "rb") as fh:
            lines = fh.readlines()
    except FileNotFoundError:
        lines = []
    for x in lines:
        if not x.strip():
            continue
        try:
            d = json.loads(x)
        except ValueError:
            d = None
        if isinstance(d, dict):
            recs.append(d)
        else:
            bad.append(x)
    return recs, bad


def _fs_read():
    try:
        return _fs_parse()[0]
    except OSError:
        return []


def _fs_write(recs):
    os.makedirs(os.path.dirname(FAILED_SENDS) or ".", mode=0o700, exist_ok=True)
    tmp = f"{FAILED_SENDS}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, "".join(json.dumps(r) + "\n" for r in recs).encode())
    finally:
        os.close(fd)
    os.replace(tmp, FAILED_SENDS)


def fs_update(rid=None, now=None, add=None, match=None, **kw):
    """Under the lock: archive what is past 24 h, add `add`, update the record `rid` (or every `match(rec)` one) with kw; -> the touched record(s)' list. Never raises."""
    now = now or time.time()
    try:
        with _FS_LOCK:
            every, bad = _fs_parse()
            recs = [r for r in every if now - (r.get("ts") or 0) < FAILED_KEEP_S]
            keep_rows(FAILED_SENDS, bad + [r for r in every if now - (r.get("ts") or 0) >= FAILED_KEEP_S])
            if add:
                recs.append(add)
            hit = []
            for r in recs:
                if (rid and r.get("id") == rid) or (match and match(r)):
                    r.update(kw, updated=int(now))
                    hit.append(dict(r))
            _fs_write(recs)
            return hit
    except OSError as e:
        dasherr.record_exception("dash", e, where="failed-send store write failed", throttle_s=3600)
        if add:  # the only copy of the message: at least append it to the archive
            try:
                keep_rows(FAILED_SENDS, [add])
            except OSError:
                # silence is right: the failure is recorded above, the page still holds the text
                pass
        return []


def failed_sends_view(name=None, now=None):
    now = now or time.time()
    out = [r for r in reversed(_fs_read()) if now - (r.get("ts") or 0) < FAILED_KEEP_S and (not name or r.get("name") == name)]
    for r in out:
        if r.get("state") == "retrying" and r.get("boot") != _FS_BOOT:
            r["state"], r["stale"] = "failed", True  # its job died with that process, perhaps mid-send: the page must not call it "not sent"
    return out


def fs_retry_loop(rid, name, text, now_flag, device, sleep=time.sleep):
    """The retry job of one failed human send. Stops when delivered, superseded by a manual send (state changed), the target is gone, or a refusal that is not rc 2/3/6."""
    for d in FS_RETRY_DELAYS:
        sleep(d)
        rec = next((r for r in _fs_read() if r.get("id") == rid), None)
        if not rec or rec.get("state") != "retrying":
            return
        remote_row, err = _send_target(name, now_flag, False, text, revive=True)
        if err:
            fs_update(rid, state="failed", label=str((err[1] or {}).get("error") or "target gone")[:200])
            return
        why = _queue_refusal({"name": name, "ident": rec.get("ident")}) if rec.get("ident") else ""   # a record from before ident: _send_target's checks only
        if why:
            fs_update(rid, state="failed", label=(why + ". NOTHING was sent")[:200])
            return
        if why is None or name in _KILLING:
            continue  # cannot tell yet, or it is being stopped: next round
        with _SEND_LOCK:
            if name in _SENDING or _SENDQ.get(name):
                continue  # another send to it is in flight: next round
            _SENDING.add(name)
        rec = next((r for r in _fs_read() if r.get("id") == rid), None)
        if not rec or rec.get("state") != "retrying":  # a manual resend superseded it between the read above and the claim: do not send twice
            with _SEND_LOCK:
                _SENDING.discard(name)
            return
        sender = device["sender"] if device else "cct-harness-system"
        code, res = _deliver(name, text, now_flag, True, False, remote_row, sender, device, None, fs_retry=True)
        fs_update(rid, tries=int(rec.get("tries") or 0) + 1, rc=res.get("rc"), label=res.get("label"))
        if res.get("ok"):
            fs_update(rid, state="delivered")
            return
        if res.get("rc") not in FS_RETRY_RCS:
            break
        if any(m in (res.get("out") or "") for m in FS_PERMANENT):   # a refusal that no waiting fixes: stop, say so (the label already carries cct's words)
            break
    fs_update(rid, state="failed")


def fs_failed(name, text, res, now_flag, device, park, verb, retry=True):
    """A human send was refused (res not ok): keep it with its text; rc 2/3/6 also starts the retry job. Mutates `res` for the page (retry_queued, fs_id)."""
    rid = uuid.uuid4().hex[:12]
    forever = any(m in (res.get("out") or "") for m in FS_PERMANENT)  # no job for what cannot work
    queue = bool(retry and not park and verb != "model" and res.get("rc") in FS_RETRY_RCS) and not forever
    rec = {"id": rid, "ts": int(time.time()), "name": name, "text": text, "rc": res.get("rc"), "label": res.get("label"), "out": (res.get("out") or "")[:300],
           "sender": res.get("sender"), "state": "retrying" if queue else "failed", "tries": 0, "boot": _FS_BOOT, "ident": _identity(name)}
    fs_update(add=rec)
    dasherr.record("dash-send", f"dashboard send not delivered (rc {res.get('rc')})", f"to {name}: {res.get('label')} | {(res.get('out') or '')[:200]}", id=rid, state=rec["state"])   # the message text stays in FAILED_SENDS (0600) only
    res["fs_id"] = rid
    if queue:
        res["retry_queued"] = True
        res["kind"] = "warn"
        res["label"] = f"NOT delivered yet ({res['label'].replace('NOT delivered: ', '')}): the dashboard keeps your message and retries it for up to 10 min. Do not resend; it is also saved on the server"
        threading.Thread(target=fs_retry_loop, args=(rid, name, text, now_flag, device), daemon=True, name="fs-retry-" + name).start()


SEND_TIMEOUT_S = 200  # above cct send's own total deadline (150 s) and its cross-host budget (170 s): killing it at the same instant cut it off between paste and Enter


def _deliver(name, text, now, human, park, remote_row, sender, device, verb=None, fs_retry=False):
    """The EXACT cct send call + result mapping, with the in-flight claim already taken by the caller (released here)."""
    t0 = time.time()
    rdorm = bool(remote_row is not None and not park and remote_row.get("state") == "dormant" and not (remote_row.get("asleep") and remote_row.get("was_live")))   # an agent that was running when its host fell asleep is not dormant: nothing to revive, cct holds the message
    dormant = rdorm or bool(
        remote_row is None and not park and not REMOTE_NAME_RE.fullmatch(name) and name not in tmux_sessions()
    )  # `cct send` revives a dormant target (messaging.send -> _revive_dormant) before it types
    if dormant:
        note_wake(name, "send", t0, sender=sender, device=(device or {}).get("device"))
    audit = {
        "ts": int(t0),
        "name": name,
        "sender": sender,
        "now": bool(now),
        "park": bool(park),
        "chars": len(text),
        **(device or {}),
    }
    try:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("TMUX", "TMUX_PANE", "CCT_SEND_ORIGIN", "CCT_SEND_DEVICE")
        }
        env["CCT_VIA"] = "dash"  # so a send from the dashboard can be told apart later
        if human:  # a browser at the dashboard's own page = the human; cct cannot see that from a detached helper and would stamp unknown-agent
            env["CCT_SEND_ORIGIN"] = HUMAN_LABEL
            env["CCT_SEND_DEVICE"] = device["device"]
        try:
            # `--` BEFORE THE POSITIONALS, ALWAYS. `text` is whatever a browser typed (or an answer
            # body an agent wrote), and cct send parses options ANYWHERE before the terminator:
            # a message beginning "--file /etc/..." or "--high" was read as a FLAG, not typed —
            # a flag-shaped body silently changed what the send did. The terminator makes the
            # name and the body positional no matter what they start with (RMT-09 shape).
            tmp = None  # the temp file of a long body (removed in the finally below), never inferred from argv
            proof = _dash_proof() if (verb == "model" and human) else ""
            if verb == "model":  # `cct model <name> <id>`: types ONLY "/model <id>" (id from cct's own allowlist), human origin only, works across the relay
                cmd = ["cct", "model", *(["--dash-proof"] if proof else []), "--", name, text]
            elif park:  # for an agent that is not running: cct holds the message and delivers it when the agent next wakes (nothing is revived now)
                args, tmp = _body_args(name, text)
                cmd = ["cct", "send", "--on-wake", *args]
            else:
                # "send now" is --fast: typed mid-turn, claude queues it. Never --high from here: a host still on an older cct
                # ESCAPES and INTERRUPTS the running turn on --high (SND-12, removed after the 2026-12-26 incident).
                args, tmp = _body_args(name, text)
                cmd = ["cct", "send", *(["--fast"] if now else []), *args]
            if not human:  # a send the service makes on its own (nudges, non-browser callers) arrives named, not as unknown-agent
                cmd[2:2] = ["--from", "cct-harness-system"]
            try:
                r = subprocess.run(cmd, input=proof or None, capture_output=True, text=True, timeout=SEND_TIMEOUT_S, env=env)
            finally:
                _body_cleanup(tmp)
        except subprocess.TimeoutExpired:
            if human:
                _sendlog({**audit, "rc": 124, "reason": _REASONS[124]})
            res = {
                "ok": False,
                "rc": None,
                "kind": "warn",
                "label": "timed out waiting for cct send; delivery unknown: the dashboard checks the transcript"
                if remote_row is None and not park
                else "timed out waiting for cct send; delivery unknown: look at the chat before sending it again",
                "out": "",
                "payload": text,
                "sender": sender,
                "t0": t0,
            }
            if remote_row is None and not park:  # the text may have been typed: say so only when something really looks (local transcripts), and look
                res["reconcile"] = {"state": "pending", "since": time.time()}
                threading.Thread(target=_reconcile, args=(name, res, text, t0), daemon=True, name="reconcile-" + name).start()
            if human and not fs_retry:  # keep the text (no automatic retry: it may already be typed)
                fs_failed(name, text, res, now, device, park, verb, retry=False)
            return 200, res
        kind, label = SEND_LABELS.get(r.returncode, ("bad", f"cct send exited {r.returncode}"))
        if r.returncode not in (
            0,
            5,
        ):  # nothing was delivered: a retry is legitimate, so it must not look like a duplicate
            with _SEND_LOCK:
                _LAST_SENT.pop(name, None)
        if human or r.returncode not in (0, 5):
            _sendlog({**audit, "rc": r.returncode, "reason": _REASONS.get(r.returncode, "other")})
        res = {
            "ok": r.returncode in (0, 5),
            "rc": r.returncode,
            "kind": kind,
            "label": label,
            "sent_as": sender,
            "out": (r.stdout + r.stderr).strip()[:300],
            "parked": bool(park),
            "payload": text,
            "sender": sender,
            "t0": t0,
        }
        revived_busy = (
            (r.returncode in (2, 3, 6)) if rdorm else (dormant and r.returncode not in (0, 5) and name in tmux_sessions())
        )   # (a remote target cannot be looked up from here: rc 2/3/6 = it answered and refused the text) # it woke, but then refused the text (busy, dialog): an ordinary failure, retry is legit
        if dormant and not revived_busy:
            if r.returncode in (0, 5):
                res["woke"] = True
                res["label"] = "woke it (it was asleep), then " + res["label"]
            else:  # the resume failed: the message is NOT lost: cct parks it for the agent's next wake, and the failure is said out loud
                why = (r.stdout + r.stderr).strip().splitlines()[-1:] or [label]
                try:
                    pr = _run_park(name, text, human, device, env, 60)
                except (subprocess.TimeoutExpired, OSError):
                    pr = None
                res["wake_failed"] = why[0][:200]
                if pr is not None and pr.returncode == 0:
                    res.update(
                        ok=True,
                        kind="warn",
                        parked=True,
                        label=f"could NOT wake it ({why[0][:120]}): your message is PARKED and is delivered when it next wakes",
                    )
                else:
                    res["label"] = f"could NOT wake it and could not park the message either: {label}"
        if (
            r.returncode in (2, 3, 5, 6) and remote_row is None and not park and not (dormant and not revived_busy)
        ):  # refused: say WHAT is in the way (read-only look at the input line)
            res["draft"] = read_draft(name)
        if (
            r.returncode == 5 and remote_row is None and not park
        ):  # unconfirmed: the proof may land seconds later, so go and look (local transcripts only)
            res["reconcile"] = {"state": "pending", "since": time.time()}
            threading.Thread(
                target=_reconcile, args=(name, res, text, t0), daemon=True, name="reconcile-" + name
            ).start()
        if human and not fs_retry and not res.get("ok"):
            fs_failed(name, text, res, now, device, park, verb)
        return 200, res
    finally:
        with _SEND_LOCK:
            _SENDING.discard(name)


# ---------------------------------------------------------------------------
# AUTO-NUDGE (managers/masters only): ONE plain `cct send` when the agent was active in the last 30 min (its last real message moved
# at >=2 poll samples, i.e. it took turns) but its agent-status stamp did not change. Max 1 per agent per window; any rc counts as the
# attempt (rc3/5/6 are dropped, next try only in the next window). Every attempt is logged to NUDGE_LOG for the human to audit.
# ---------------------------------------------------------------------------
NUDGE_WIN_S = 2 * 3600  # a status is stale after 2 h (was 30 min)
NUDGE_RETRY_S = 5 * 60  # a nudge that could not be typed (host unreachable) is tried again after this, not after a full window
NUDGE_SAMPLE_S = (
    240  # sampling cadence when nobody is viewing (a full collect() costs ~15 s of CPU)
)
NUDGE_MIN_MOVES = 1  # ANY activity in the window earns the kick; zero activity (chilling) = no kick ever
NUDGE_SETTLE_S = 120  # activity right after our own nudge is the nudge's turn, not evidence
NUDGE_LOG = os.environ.get("CCT_DASH_NUDGE_LOG", f"{HOME}/.cct/dash-nudges.jsonl")
NUDGE_CFG = os.environ.get(
    "CCT_DASH_NUDGE_CFG", f"{HOME}/.cct/dash-nudge.json"
)  # {"enabled": false} switches it off
NUDGE_REPEAT_S = 4 * 3600  # at most ONE activity nudge per agent per this long: twice the window, else an agent that keeps working without a new status would be nudged at the end of EVERY window
NUDGE_TEXT = f"Status is stale (>{NUDGE_WIN_S // 3600} h): refresh cct agent-status + cct fleet-report set."
_MGR_NAME_RE = re.compile(r"-(manager|master)$")
STALE_KICK_S = (
    25 * 3600
)  # a report older than this (or missing) with a LIVE manager earns ONE targeted nudge. 25 h, not 24: a daily publisher (a 05:30 UTC timer) is ~24h00m old just before its run
STALE_KICK_REPEAT_S = (
    24 * 3600
)  # ...repeated at most daily per manager; the 30-min per-manager cap (_NLAST) applies on top
STALE_KICK_WAITING_S = 72 * 3600  # a manager whose report only WAITS ON the human (needs_human / blocked rows, no lane or roadmap row moving) has nothing to refresh daily: kicked after this, not 25 h
KICK_PER_PASS = 3  # at most this many managers get the stale-report kick in ONE sampling pass (the rest wait for the next pass, 4 min later): 12 at once piled up after a quiet stretch
_KICKED: dict = {}  # fleet -> time of the last stale-report kick to its manager (shown on the card)
_SLAST: dict = {}  # uuid-or-name -> time of the last stale-report kick
NEWFLEET_GRACE_S = 900  # a fleet with NO report gets its manager kicked only this long after its first live member appeared (a manager still starting up is left alone)
KICK_RECHECK_S = 900  # a kick that came back rc5 (delivered/queued, unconfirmed) is re-checked; still unproven this long later = shown as 'not delivered'
_FLIVE: dict = {}  # fleet with a live member and no report -> when that was first seen
_KICKS: dict = {}  # fleet -> {t, name, state: sent|pending|answered|undelivered|failed, queued, payload}: what became of its last stale-report kick (shown on the fleet card)


def note_fleet_live(rows, reports, now):
    live = {r["fleet"] for r in rows if r.get("fleet") and r.get("state") == "live"}
    for f in live:
        if f in reports:
            _FLIVE.pop(f, None)
        else:
            _FLIVE.setdefault(f, now)
    for f in [f for f in _FLIVE if f not in live]:
        _FLIVE.pop(f, None)


def kick_grace_ok(fleet, rep, now):
    """A fleet that HAS a report (stale, no cooking line...) is kicked as before; one with NO report waits NEWFLEET_GRACE_S after its first live member."""
    return rep is not None or now - _FLIVE.get(fleet, now) >= NEWFLEET_GRACE_S


def note_kick(fleet, key, name, text, res, now):
    """Record what became of a stale-report kick. rc0 = sent. rc5 (delivered or QUEUED behind a human draft, unconfirmed) is only 'pending' until kick_recheck proves it: it is NOT counted as
    sent. A refused/failed send is 'failed' and retried after NUDGE_RETRY_S."""
    rc, ok = res.get("rc"), bool(res.get("ok"))
    blob = f"{res.get('out') or ''} {res.get('label') or ''}".upper()
    st = "sent" if ok and rc == 0 else "pending" if ok and rc == 5 else "failed"
    _KICKS[fleet] = {"t": now, "name": name, "state": st, "queued": "QUEUED" in blob, "payload": text}
    if st == "sent":
        _KICKED[fleet] = now
    else:
        _KICKED.pop(fleet, None)
    if st == "failed":
        _SLAST[key] = now - STALE_KICK_REPEAT_S + NUDGE_RETRY_S
        _NLAST[key] = now - NUDGE_REPEAT_S + NUDGE_RETRY_S  # the kick gate also needs _NLAST past NUDGE_WIN_S: without this the short retry above waits the full 2 h


def kick_recheck(reports, now):
    """Pending kicks: a report filed since = answered; the local transcript showing the text = sent; unproven KICK_RECHECK_S later (or proven absent) = undelivered, shown on the card."""
    for f, k in _KICKS.items():
        if k["state"] != "pending":
            continue
        rep = reports.get(f)
        if rep and isinstance(rep.get("ts"), (int, float)) and rep["ts"] >= k["t"]:
            k["state"] = "answered"
            _KICKED[f] = k["t"]
            continue
        try:
            v = verify_attempt(
                {"key": k["name"], "host": "", "payload": k["payload"], "senders": NUDGE_SENDERS, "t0": k["t"], "rc": 5}, now
            )
        except Exception:
            v = {"v": "unverifiable"}
        if v["v"] == "delivered":
            k["state"] = "sent"
            _KICKED[f] = k["t"]
        elif v["v"] == "not-delivered" or (v["v"] != "pending" and now - k["t"] >= KICK_RECHECK_S):
            k["state"] = "undelivered"


def kick_view():
    return {f: {"t": int(k["t"]), "name": k["name"], "state": k["state"], "queued": k["queued"]} for f, k in list(_KICKS.items())}


def only_waits_on_human(rep):
    """True when the report has something the human must answer (a needs_human row or a blocked roadmap row) and nothing else is moving: no lane doing anything, no roadmap row in a live state.
    Such a manager has nothing new to say daily; it is kicked after STALE_KICK_WAITING_S instead of STALE_KICK_S."""
    if not rep:
        return False
    road = rep.get("roadmap") or []
    blocked = any(x.get("state") == "blocked" for x in road)
    if not (rep.get("needs_human") or blocked):
        return False
    if any((x.get("doing") or "").strip() for x in rep.get("lanes") or []):
        return False
    return all(x.get("state") in ("blocked", "done", "dropped", "parked", "archived") for x in road)


HARNESS_SETTLE_S = 3600  # a message in a row within this long after a harness nudge to it is the nudge itself and the reply to it, not activity
REPORT_SETTLE_S = 600  # ...and so is the manager's last turn around writing the report (its reply ends a few seconds after the report's ts)
_HARN: dict = {}  # row name -> time of the last harness nudge (kick/ask/reply/activity) sent to it (restored from the nudge journal)


def fleet_active_since(fleet, since, rows, now=None):
    """a report is stale only when something REAL happened after it. True when a row of this fleet (or of a sub-fleet of it) has a message newer than `since`
    that is not (a) our own harness nudge to that row or its reply (HARNESS_SETTLE_S after the nudge), nor (b) a manager's own turn around writing the report itself (REPORT_SETTLE_S).
    A human/agent message to a manager, any member's turn count (a task/PR event shows as the member's turn). Rows without a msg_ts key at all -> True (unknown, not idle)."""
    if not fleet or since is None:
        return False
    known = False   # a fleet none of whose rows carries a msg_ts at all (a caller without sampled rows) is UNKNOWN, not idle: the old rule (age alone) applies
    for r in rows or []:
        rf = r.get("fleet") or ""
        if rf != fleet and fleet_parent(rf) != fleet:
            continue
        known = known or "msg_ts" in r
        t = r.get("msg_ts")
        if not isinstance(t, (int, float)) or t <= since:
            continue
        h = _HARN.get(r.get("name"))
        if h is not None and h - 60 <= t <= h + HARNESS_SETTLE_S:
            continue
        if _MGR_NAME_RE.search(r.get("name") or "") and t <= since + REPORT_SETTLE_S:
            continue
        return True
    return not known


def stale_since(fleet, rep):
    """The time after which activity makes the report's age worth a kick: the report's ts, or the last kick we sent the fleet's manager if later (a manager that answered the nudge without
    refreshing the report is not woken again for the same old activity)."""
    ts = (rep or {}).get("ts")
    return None if ts is None else max(ts, _KICKED.get(fleet, 0))


def stale_kick_text(rep, now, active=True):
    """What is wrong with this fleet's report, named exactly -> the nudge text; None when the report is fresh and complete.
    `active` (fleet_active_since for the report's ts): False = nothing real happened since the report, so its AGE alone is no reason to wake the manager."""
    if rep is None:
        why = "there is NO fleet report for your fleet"
    elif rep.get("ts") is None:
        why = "your fleet report has no readable ts"
    elif now - rep["ts"] > (STALE_KICK_WAITING_S if only_waits_on_human(rep) else STALE_KICK_S):
        if not active:
            return None
        lim = STALE_KICK_WAITING_S if only_waits_on_human(rep) else STALE_KICK_S
        why = f"your fleet report is {int((now - rep['ts']) // 3600)}h old (stale after {lim // 3600}h)"
    elif not (rep.get("cooking") or "").strip():
        why = "your fleet report has no `cooking` line"
    else:
        return None
    return (
        f"YO {why}. Re-derive it from live state and refresh it via `cct fleet-report set` (verify with `cct fleet-report show`; never hand-write the file; "
        f"schema: ~/Agent/cct/FLEET-REPORT-SCHEMA.md). On the re-derive, re-verify EVERY NEEDS HUMAN row against live state: an ask that was resolved outside the dash "
        f"(the human answered in chat, the blocker cleared) must be dropped, not carried over. (automatic stale-report nudge from cct-dash, max 1 per day)"
    )


ASK_STALE_S = (
    3 * 24 * 3600
)  # an ask/blocked row nobody re-confirmed for 3 days is "unconfirmed"
ASK_RETRY_S = 600  # a refused ask send is retried after this, not after a day
ASK_REPEAT_S = 24 * 3600  # ...the live manager is asked ONCE per item per day
ASK_PER_PASS = 3  # ...and at most this many items per manager per sampling pass (the rest wait for the next pass)
_ILAST: dict = {}  # (fleet, kind, item) -> time of the last "still valid?" nudge for that item


def stale_asks(rep, now):
    """[(kind, item, checked_epoch_or_None, ref)] for the needs_human rows and BLOCKED roadmap rows whose `checked` (else `since`) is over ASK_STALE_S old."""
    out = []
    for kind, rows in (
        ("needs", rep.get("needs_human") or []),
        ("road", [x for x in rep.get("roadmap") or [] if x.get("state") == "blocked"]),
    ):
        for x in rows:
            c = x.get("checked") or x.get("since")
            if x.get("item") and (c is None or now - c > ASK_STALE_S):
                out.append((kind, x["item"], c, x.get("ref") or x["item"]))
    return out


def ask_owner_row(rep, kind, item, rows):
    """The LIVE row of whoever owns this ask: the row's `agent` (the writer unless --needs-agent/--roadmap-agent named someone), else None.
    A local row matches by its name, a remote one by host:agent or its bare name; dormant/dead owners are None (the caller falls back to the fleet manager)."""
    src = rep.get("needs_human") if kind == "needs" else rep.get("roadmap")
    ag = next((x.get("agent") for x in src or [] if x.get("item") == item), None)
    if not isinstance(ag, str) or not ag:
        return None
    for r in rows:
        if r.get("state") != "live":
            continue
        nm = r.get("name") or ""
        m = REMOTE_NAME_RE.fullmatch(nm)
        if nm == ag or (r.get("remote") and m and ag in (m.group(2), nm)):
            return r
    return None


def stale_ask_text(kind, item, checked, now, ref=None):
    check, drop = (
        ("--needs-check", "--needs-done")
        if kind == "needs"
        else ("--roadmap-check", "--roadmap-drop")
    )
    ref = item if ref is None else ref  # the text, or `#id` when the dash had to shorten it
    seen = (
        "it has no check time"
        if checked is None
        else f"it was last confirmed {int((now - checked) // 86400)}d ago"
    )
    return (
        f"YO is {shlex.quote(item)} still valid? ({seen}; {human_ref()} cannot tell an old ask from a live one.) Re-confirm with "
        f"`cct fleet-report set {check} {shlex.quote(ref)}` (stamps it checked; the text, a unique prefix or its #id all match) or drop it with `{drop} {shlex.quote(ref)}`. "
        "(automatic stale-ask nudge from cct-dash, max 1 per item per day)"
    )


def _is_report_manager(r, reports):
    """True when `r` is the manager its fleet's report names (by name, or by the bare name of a host:name row)."""
    rep = reports.get(r.get("fleet") or "")
    mgr = (rep or {}).get("manager") or ""
    nm = r.get("name") or ""
    m = REMOTE_NAME_RE.fullmatch(nm)
    return bool(mgr) and mgr in (nm, m.group(2) if m else nm)


def _ask_nudges(rows, pinned, reports, now, send, ctx=None):
    """ONE nudge per stale item to the LIVE manager that owns the fleet (local, or remote through the relay); never dormant/dead rows, never twice a day for one item."""
    sent, done = [], set()
    cands = list(manager_rows(rows, pinned))
    for r in rows:
        m = REMOTE_NAME_RE.fullmatch(r.get("name") or "")
        if r.get("remote") and r.get("state") == "live" and m and _MGR_NAME_RE.search(m.group(2)):
            cands.append(r)
    seen = {r["name"] for r in cands}
    for r in rows:  # the report's own manager is a candidate whatever it is called (a fleet's report can name ops-master while a second manager is also in the fleet)
        if r.get("state") == "live" and r["name"] not in seen and _is_report_manager(r, reports):
            cands.append(r)
    cands.sort(key=lambda r: not _is_report_manager(r, reports))  # stable: the report's manager first, so it (not the first manager-NAMED row of the fleet) takes the fleet's fallback slot
    for r in cands:
        fleet = r.get("fleet") or ""
        rep = reports.get(fleet)
        if not fleet or fleet in done or not rep:
            continue
        done.add(fleet)
        n = 0
        for kind, item, checked, ref in stale_asks(rep, now):
            if ctx is None and n >= ASK_PER_PASS:   # (with a pass context the limit is ONE message per target per pass, below)
                break
            if now - _ILAST.get((fleet, kind, item), 0) < ASK_REPEAT_S:
                continue
            if not fleet_active_since(fleet, max(checked if checked is not None else rep.get("ts") or 0, _ILAST.get((fleet, kind, item), 0)), rows, now):
                continue   # nothing real happened in the fleet since the item was last confirmed: asking again would only wake the owner for the same answer
            tgt0 = ask_owner_row(rep, kind, item, rows) or r
            if ctx is not None and tgt0["name"] in ctx["msgd"]:
                continue   # one message per manager per pass: it got a kick (or another ask) already; this ask waits for the next pass
            if ctx is not None:
                ctx["msgd"].add(tgt0["name"])
            n += 1
            text = stale_ask_text(kind, item, checked, now, ref)
            tgt = (
                ask_owner_row(rep, kind, item, rows) or r
            )  # the ask's OWNER (agent field), the fleet manager only when the owner is not live
            try:
                code, res = send(tgt["name"], text, False, False, False)
            except Exception as e:
                code, res = 500, {"ok": False, "rc": None, "error": repr(e)}
            # the day's slot is spent only by a send that went through; a refused one (the manager's dash queue is full, a 429) retries in ASK_RETRY_S
            _ILAST[(fleet, kind, item)] = now if res.get("ok") else now - ASK_REPEAT_S + ASK_RETRY_S
            nudge_log(
                {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                    "epoch": int(now),
                    "name": tgt["name"],
                    "key": tgt.get("mapping_uuid") or tgt["name"],
                    "rc": res.get("rc"),
                    "ok": bool(res.get("ok")),
                    "label": res.get("label") or res.get("error") or "",
                    "out": (res.get("out") or "")[:300],
                    "payload": text,
                    "kind": "ask",
                    "fleet": fleet,
                    "ask_kind": kind,
                    "item": item,
                    "sender": res.get("sender") or "cct-harness-system",
                }
            )
            sent.append(tgt["name"])
    return sent


REPLY_NUDGE_S = 600  # a reply to a NEEDS HUMAN row the owner has not touched for this long earns ONE nudge...
REPLY_NUDGE_MAX_S = 24 * 3600  # ...but never for a reply older than this (a restart, or a first deploy, must not nudge old replies)


def reply_updated(a, it):
    """Did the owner touch the item after the human's reply `a` (an acts record)? The row is gone (done/dropped), its text/fields changed (the marker's sig), or it was re-confirmed
    (`checked` after the reply: --needs-check stamps it)."""
    if not it:
        return True
    c = it.get("checked")
    return a.get("sig") != _row_sig(it) or (isinstance(c, (int, float)) and c > (a.get("ts") or 0))


def reply_view(a, it, owner_live, now):
    """-> {ts, answer, state, nudged} for the row's `replied` marker: updated | waiting | nopickup (waiting >= REPLY_NUDGE_S with the owner not live, so no nudge can reach it)."""
    ts = a.get("ts") or 0
    if reply_updated(a, it):
        st = "updated"
    elif now - ts >= REPLY_NUDGE_S and not owner_live:
        st = "nopickup"
    else:
        st = "waiting"
    return {"ts": ts, "answer": a.get("answer"), "state": st, "nudged": bool(a.get("nudged_ts"))}


def reply_nudge_text(item, ref, answer, ts, now):
    short = re.sub(r"\s+", " ", item).strip()
    short = short if len(short) <= 80 else short[:79] + "\u2026"
    return (
        f"{human_ref(True)} replied to your blocker '{short}': '{re.sub(chr(10) + '+', ' ', str(answer))[:200]}' ({int((now - ts) // 60)} min ago). You have not updated that item in your fleet report. "
        f"Update it (`cct fleet-report set --needs-check {shlex.quote(ref)}` or edit) or drop it if resolved (`--needs-done {shlex.quote(ref)}`). (automatic reply nudge from cct-dash, once per reply)"
    )


def _reply_nudges(rows, reports, now, send, ctx=None):
    """ONE nudge per reply of the human to a NEEDS row whose owner has not touched the item REPLY_NUDGE_S later. A second reply replaces the marker (no nudged_ts) and so re-arms it; a dormant/dead owner
    is never nudged (the card says so instead); a refused send retries after ASK_RETRY_S. Same send path as the other nudges."""
    sent, per = [], {}
    live = {r["name"]: r for r in rows if r.get("state") == "live"}
    for fleet, fa in load_acts().items():
        rep = reports.get(fleet)
        if not rep:
            continue
        for key, a in fa.items():
            if not key.startswith("needs|") or a.get("action") != "reply" or a.get("nudged_ts"):
                continue
            ts = a.get("ts") or 0
            if now - ts < REPLY_NUDGE_S or now - ts > REPLY_NUDGE_MAX_S or now - (a.get("try_ts") or 0) < ASK_RETRY_S:
                continue
            it = next((x for x in rep.get("needs_human") or [] if x.get("item") == key[6:]), None)
            tgt = live.get(a.get("owner") or "")
            if not it or reply_updated(a, it) or not tgt or per.get(tgt["name"], 0) >= ASK_PER_PASS:
                continue
            if ctx is not None and tgt["name"] in ctx["msgd"]:
                continue
            if ctx is not None:
                ctx["msgd"].add(tgt["name"])
            per[tgt["name"]] = per.get(tgt["name"], 0) + 1
            text = reply_nudge_text(it["item"], it.get("ref") or it["item"], a.get("answer") or "", ts, now)
            try:
                code, res = send(tgt["name"], text, False, False, False)
            except Exception as e:
                code, res = 500, {"ok": False, "rc": None, "error": repr(e)}
            with _ANS_LOCK:  # re-read: a newer reply (different ts) must keep its own, un-nudged marker
                cur = load_acts()
                b = (cur.get(fleet) or {}).get(key)
                if b and b.get("ts") == a.get("ts"):
                    b["nudged_ts" if res.get("ok") else "try_ts"] = now
                    os.makedirs(os.path.dirname(ACT_FILE) or ".", mode=0o700, exist_ok=True)
                    tmp = f"{ACT_FILE}.{os.getpid()}.tmp"
                    with open(tmp, "w") as fh:
                        json.dump(cur, fh)
                    os.replace(tmp, ACT_FILE)
            nudge_log(
                {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                    "epoch": int(now),
                    "name": tgt["name"],
                    "key": tgt.get("mapping_uuid") or tgt["name"],
                    "rc": res.get("rc"),
                    "ok": bool(res.get("ok")),
                    "label": res.get("label") or res.get("error") or "",
                    "out": (res.get("out") or "")[:300],
                    "payload": text,
                    "kind": "reply",
                    "fleet": fleet,
                    "item": it["item"],
                    "sender": res.get("sender") or "cct-harness-system",
                }
            )
            sent.append(tgt["name"])
    return sent


NOFLEET_REPEAT_S = 86400  # one "you have no fleet/org" nudge per agent per day
_NFLAST: dict = {}  # agent key -> time of the last SUCCESSFUL no-fleet nudge
_NFTRY: dict = {}  # agent key -> time of the last refused attempt (retried after ASK_RETRY_S, not at once, not a day later)


NOFLEET_LIST_MAX = 20


def nofleet_text(names, self_only=False):
    if self_only:
        return (f"You have no fleet/org ('{names[0]}'). Register: `cct set-fleet {names[0]} <fleet>`; if you do not know which, ask your master/manager. "
                "(automatic nudge from cct-dash, once a day while it stays unregistered)")
    shown = ", ".join(names[:NOFLEET_LIST_MAX]) + (f" (+{len(names) - NOFLEET_LIST_MAX} more)" if len(names) > NOFLEET_LIST_MAX else "")
    return (f"{len(names)} agent(s) of yours have no fleet/org: {shown}. Register each: `cct set-fleet <name> <fleet>` (or ask me which fleet). "
            "(one automatic digest from cct-dash a day while they stay unregistered)")


def _nofleet_recipient(r, live, byid):
    """-> the live agent that gets r's line in its digest: the nearest live ancestor by `parent` that is a manager (-master/-manager), else the nearest live ancestor, else the live
    manager of r's org; None = r is a live top-level agent with no known spawner or manager (it is told itself); "" = it has a spawner we must not wake (dormant): nobody."""
    cur, first, seen = r, None, {r["name"]}
    for _ in range(6):
        par = str(cur.get("spawned_by") or cur.get("parent") or "")  # the real spawner (a cct_uuid) ahead of the branch parent
        if not par:
            break
        nxt = live.get(par) or byid.get(par)
        if not nxt or nxt["name"] in seen:
            break
        seen.add(nxt["name"])
        first = first or nxt
        if _MGR_NAME_RE.search(nxt["name"]):
            return nxt
        cur = nxt
    if first:
        return first
    if r.get("org_source") not in (None, "", "default") and r.get("org"):
        mg = sorted((x for x in live.values() if x.get("org") == r["org"] and x.get("org_source") != "default" and _MGR_NAME_RE.search(x["name"]) and x["name"] != r["name"]), key=lambda x: (not x["name"].endswith("-master"), x["name"]))
        if mg:
            return mg[0]
    return "" if (r.get("spawned_by") or r.get("parent")) else None


def _nofleet_nudges(rows, now, send):
    """Any LIVE agent with no fleet, or a fleet no org owns, is listed in ONE digest to its manager (nearest live manager-named ancestor by `parent`, else nearest live spawner, else the org's
    master): at most one digest per recipient per day, never one message per agent. Only a live top-level agent with no known spawner or manager is told itself. Never the human, never a dormant
    agent; a refused send retries after ASK_RETRY_S and does not spend the day. Off unless CCT_REQUIRE_FLEET=1."""
    sent = []
    if not require_fleet_on():
        return sent
    live = {r["name"]: r for r in rows if r.get("state") == "live"}
    byid = {}
    for r in live.values():
        for k in (r.get("mapping_uuid"), r.get("cct_uuid")):
            if k:
                byid[k] = r
    groups = {}
    for r in rows:
        if r.get("state") != "live" or r.get("junk") or str(r["name"]).startswith("~"):
            continue
        if r.get("fleet") and r.get("org_source") != "default":
            continue
        tgt = _nofleet_recipient(r, live, byid)
        if tgt == "":
            continue
        tgt = tgt or r
        pf = fleet_parent(tgt.get("fleet") or "")
        if pf:  # a sub-fleet's own agent is not the one to ask: the parent fleet's manager is
            tgt = next((x for x in live.values() if x.get("fleet") == pf and _MGR_NAME_RE.search(x["name"])), tgt)
        groups.setdefault(tgt["name"], (tgt, []))[1].append(r["name"])
    for tname, (tgt, names) in sorted(groups.items()):
        key = "nofleet|" + (tgt.get("mapping_uuid") or tname)
        if now - _NFLAST.get(key, 0) < NOFLEET_REPEAT_S or now - _NFTRY.get(key, 0) < ASK_RETRY_S:
            continue
        names = sorted(names)
        text = nofleet_text(names, self_only=names == [tname])
        try:
            code, res = send(tname, text, False, False, False)
        except Exception as e:
            code, res = 500, {"ok": False, "rc": None, "error": repr(e)}
        if res.get("ok"):
            _NFLAST[key] = now
        else:
            _NFTRY[key] = now
        nudge_log(
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                "epoch": int(now),
                "name": tname,
                "key": key,
                "subjects": names[:50],
                "rc": res.get("rc"),
                "ok": bool(res.get("ok")),
                "label": res.get("label") or res.get("error") or "",
                "out": (res.get("out") or "")[:300],
                "payload": text,
                "kind": "nofleet",
                "fleet": "",
                "sender": res.get("sender") or "cct-harness-system",
            }
        )
        sent.append(tname)
    return sent


_NSAMP: dict = {}  # uuid-or-name -> [(t, msg_ts)]
_NLAST: dict = {}  # uuid-or-name -> time of the last nudge attempt


def nudge_enabled():
    env = os.environ.get("CCT_DASH_NUDGE")
    if env in ("0", "1"):
        return env == "1"
    if not PRODUCTION:  # a test instance must never message real agents
        return False
    cfg = _json(NUDGE_CFG) if os.path.isfile(NUDGE_CFG) else None
    return not (isinstance(cfg, dict) and cfg.get("enabled") is False)


def manager_rows(rows, pinned):
    """Live local rows that count as a manager: name ends -manager/-master, else a PINNED member of a fleet that has no such name."""
    named = {r["fleet"] for r in rows if r.get("fleet") and _MGR_NAME_RE.search(r["name"])}
    out = []
    for r in rows:
        if r.get("state") != "live" or r.get("remote"):
            continue
        if _MGR_NAME_RE.search(r["name"]) or (
            r.get("fleet") and r["fleet"] not in named and r.get("mapping_uuid") in pinned
        ):
            out.append(r)
    return out


def nudge_due(samples, stamp_age_s, last_nudge, now):
    """Pure rule. samples: [(t, msg_ts)] oldest first. Due iff the status stamp is older than the window (or absent), the agent had activity SINCE that stamp
    (its newest message is later than the stamp: an idle/waiting agent whose status is still true gets nothing), it moved inside the window (not counting the
    settle time after our own last nudge), and no nudge in the last NUDGE_REPEAT_S."""
    if last_nudge is not None and now - last_nudge < NUDGE_REPEAT_S:
        return False
    if stamp_age_s is not None and stamp_age_s <= NUDGE_WIN_S:
        return False
    if stamp_age_s is not None:
        seen = [m for _, m in samples if m is not None]
        if not seen or max(seen) <= now - stamp_age_s:
            return False
    start = now - NUDGE_WIN_S
    if last_nudge is not None:
        start = max(start, last_nudge + NUDGE_SETTLE_S)
    pts = [(t, m) for t, m in samples if t >= start and m is not None]
    moves = sum(1 for a, b in zip(pts, pts[1:]) if b[1] > a[1])
    return moves >= NUDGE_MIN_MOVES


def nudge_log(rec):
    if rec.get("ok") and rec.get("name") and rec.get("epoch"):
        _HARN[rec["name"]] = max(_HARN.get(rec["name"], 0), rec["epoch"])
    try:
        os.makedirs(os.path.dirname(NUDGE_LOG) or ".", mode=0o700, exist_ok=True)
        with open(NUDGE_LOG, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError as e:
        dasherr.record_exception("dash", e, where="nudge log"); print("nudge log error:", repr(e), flush=True)


NUDGE_LOAD_S = 48 * 3600  # the restart memory: every kick / ask / nudge of the last 48 h is re-read (the repeat limits are 24 h)
NUDGE_LOAD_BYTES = 16 * 1024 * 1024


def nudge_load_last(now=None):
    """Rebuild the 'last kick / ask per manager' memory from the log after a restart (crash, reboot, deploy), so nothing is kicked or asked twice.
    By TIME (the last 48 h), not by line count: a burst of kicks/asks used to push the older entries out of the last-500-lines window. NUL bytes (a torn write) and bad lines are skipped."""
    now = time.time() if now is None else now
    try:
        with open(NUDGE_LOG, "rb") as fh:
            size = fh.seek(0, 2)
            fh.seek(max(0, size - NUDGE_LOAD_BYTES))
            raw = fh.read().decode("utf-8", "replace")
        lines = raw.split("\n")
        for line in lines:
            if "\x00" in line:
                line = line.replace("\x00", "")
            if not line.strip():
                continue
            try:
                d = json.loads(line)
                if not isinstance(d, dict) or (d.get("epoch") or 0) < now - NUDGE_LOAD_S:
                    continue
                if True:
                    if d.get("ok") and d.get("name") and d.get("epoch"):
                        _HARN[d["name"]] = max(_HARN.get(d["name"], 0), d["epoch"])
                    if (
                        d.get("kind") == "ask"
                        and d.get("fleet")
                        and d.get("item")
                        and d.get("epoch")
                    ):
                        if not d.get("ok"):
                            continue  # a refused send never spent the day
                        k = (d["fleet"], d.get("ask_kind") or "", d["item"])
                        _ILAST[k] = max(_ILAST.get(k, 0), d["epoch"])
                    elif d.get("kind") == "nofleet" and d.get("key") and d.get("epoch"):
                        if d.get("ok"):
                            _NFLAST[d["key"]] = max(_NFLAST.get(d["key"], 0), d["epoch"])
                    elif d.get("key") and d.get("epoch"):
                        _NLAST[d["key"]] = max(_NLAST.get(d["key"], 0), d["epoch"])
                        if d.get("kind") == "stale":
                            # a FAILED kick keeps its short retry across a restart (live: note_kick), else it would wait the full repeat window
                            failed = d.get("ok") is False or d.get("rc") not in (None, 0, 5)
                            e = d["epoch"] - STALE_KICK_REPEAT_S + NUDGE_RETRY_S if failed else d["epoch"]
                            _SLAST[d["key"]] = max(_SLAST.get(d["key"], 0), e)
                            if failed:  # the same short retry for the nudge gate (note_kick)
                                _NLAST[d["key"]] = d["epoch"] - NUDGE_REPEAT_S + NUDGE_RETRY_S
                            if d.get("fleet") and d.get("rc") == 0:
                                _KICKED[d["fleet"]] = max(_KICKED.get(d["fleet"], 0), d["epoch"])
            except (ValueError, TypeError):
                # silence is right: a malformed journal line is skipped
                pass
    except OSError:
        # silence is right: an unreadable nudge journal starts the memory empty
        pass


def nudge_step(rows, statuses, pinned, now, send=None, reports=None):
    """One sampling pass: record msg_ts for every manager, nudge those that are due (activity without a status stamp, or a missing/stale/incomplete
    fleet report). Returns the names nudged."""
    send = send or send_message
    sent = []
    keep = set()
    reports = fleet_reports(now) if reports is None else reports
    note_fleet_live(rows, reports, now)
    kick_recheck(reports, now)
    ctx = {"msgd": set(), "kicks": 0}  # this pass: who already got a message (ONE per manager per pass) and how many stale kicks went out (KICK_PER_PASS)
    track_wakes(rows, now)
    sidx = status_index(statuses)
    for r in manager_rows(rows, pinned):
        key = r.get("mapping_uuid") or r["name"]
        keep.add(key)
        if wake_grace(r["name"], r, now):
            continue  # just revived: it answers the human message that woke it first; no nudge until it did work of its own
        smp = [x for x in _NSAMP.get(key, []) if now - x[0] <= NUDGE_WIN_S + NUDGE_SAMPLE_S]
        smp.append((now, r["work_ts"] if "work_ts" in r else r.get("msg_ts")))   # work_ts: the harness's own turns (a nudge, a YO check) and the agent's answers to them are not activity
        _NSAMP[key] = smp
        dv = declared_view(declared_for(r["name"], r.get("mapping_uuid"), statuses, None, sidx), now)
        age = dv["age_s"] if dv and dv.get("src") == "status-file" else None
        kind, text = "activity", NUDGE_TEXT
        if not nudge_due(smp, age, _NLAST.get(key), now):
            rp0 = reports.get(r.get("fleet") or "")
            kt = (
                stale_kick_text(rp0, now, fleet_active_since(r["fleet"], stale_since(r["fleet"], rp0), rows, now))
                if r.get("fleet") and not fleet_parent(r["fleet"])
                else None
            )
            if (
                not kt
                or not kick_grace_ok(r["fleet"], reports.get(r["fleet"]), now)
                or now - _NLAST.get(key, 0) < NUDGE_WIN_S
                or now - _SLAST.get(key, 0) < STALE_KICK_REPEAT_S
            ):
                continue
            if ctx["kicks"] >= KICK_PER_PASS:
                continue
            kind, text = "stale", kt
        if r["name"] in ctx["msgd"]:
            continue
        ctx["msgd"].add(r["name"])
        if kind == "stale":
            ctx["kicks"] += 1
        _NLAST[key] = now  # the attempt itself is what the dedup counts, whatever cct answers
        if kind == "stale":
            _SLAST[key] = now
        try:
            code, res = send(r["name"], text, False, False, False)
        except Exception as e:
            code, res = 500, {"ok": False, "rc": None, "error": repr(e)}
        if kind == "stale":
            note_kick(r["fleet"], key, r["name"], text, res, now)
        moves = sum(
            1 for a, b in zip(smp, smp[1:]) if b[1] is not None and a[1] is not None and b[1] > a[1]
        )
        nudge_log(
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                "epoch": int(now),
                "name": r["name"],
                "key": key,
                "rc": res.get("rc"),
                "ok": bool(res.get("ok")),
                "label": res.get("label") or res.get("error") or "",
                "out": (res.get("out") or "")[:300],
                "payload": text,
                "kind": kind,
                "fleet": r.get("fleet") or "",
                "sender": res.get("sender") or "cct-harness-system",
                "stamp_age_s": None if age is None else int(age),
                "moves": moves,
                "report_age_s": (int(now - reports[r["fleet"]]["ts"]) if kind == "stale" and (reports.get(r.get("fleet") or "") or {}).get("ts") is not None else None),
            }
        )
        if not res.get("ok") and (res.get("unreachable") or code == 503):
            # nothing was typed (host not answering / still loading): retry quietly in a few minutes, not after the full window, and no card meanwhile (live_items)
            _NLAST[key] = now - NUDGE_REPEAT_S + NUDGE_RETRY_S
            if kind == "stale":
                _SLAST[key] = now - STALE_KICK_REPEAT_S + NUDGE_RETRY_S
        sent.append(r["name"])
    for k in [k for k in _NSAMP if k not in keep]:
        _NSAMP.pop(k, None)
    sent += _remote_stale_kicks(rows, reports, now, send, ctx)
    sent += _ask_nudges(rows, pinned, reports, now, send, ctx)
    sent += _reply_nudges(rows, reports, now, send, ctx)
    sent += _nofleet_nudges(rows, now, send)
    return sent


def _remote_stale_kicks(rows, reports, now, send, ctx=None):
    """#105: managers on OTHER hosts (rows named host:name, -manager/-master) get the stale-report kick through the same `cct send` relay. Only the stale kick
    (no msg_ts activity sampling for remote rows); same caps: one per manager per day, never inside the 30-min window, one manager per fleet per pass."""
    track_wakes(rows, now)
    out, done = [], set()

    def overdue(r):  # most overdue report first: under the per-pass cap the oldest are kicked first
        rp = reports.get(r.get("fleet") or "")
        return -((now - rp["ts"]) if rp and isinstance(rp.get("ts"), (int, float)) else 0)

    for r in sorted(rows, key=overdue):
        m = REMOTE_NAME_RE.fullmatch(r.get("name") or "")
        if (
            not (
                r.get("remote")
                and r.get("state") == "live"
                and m
                and _MGR_NAME_RE.search(m.group(2))
                and r.get("fleet")
            )
            or r["fleet"] in done
        ):
            continue
        fleet, key = r["fleet"], r["name"]
        if fleet_parent(fleet):
            continue  # a sub-fleet files no report of its own
        if wake_grace(key, r, now):
            continue  # just revived (prewake / send / seen live): see WAKE_GRACE_S
        rep = reports.get(fleet)
        if rep and rep.get("manager") and rep["manager"] not in (r["name"], m.group(2)):
            continue  # the report names another manager as its owner: this row is not the one to chase
        kt = stale_kick_text(rep, now, fleet_active_since(fleet, stale_since(fleet, rep), rows, now))
        if (
            not kt
            or not kick_grace_ok(fleet, rep, now)
            or now - _NLAST.get(key, 0) < NUDGE_WIN_S
            or now - _SLAST.get(key, 0) < STALE_KICK_REPEAT_S
        ):
            continue
        if ctx is not None and (ctx["kicks"] >= KICK_PER_PASS or r["name"] in ctx["msgd"]):
            continue
        done.add(fleet)
        if ctx is not None:
            ctx["kicks"] += 1
            ctx["msgd"].add(r["name"])
        _NLAST[key] = _SLAST[key] = now
        try:
            code, res = send(r["name"], kt, False, False, False)
        except Exception as e:
            code, res = 500, {"ok": False, "rc": None, "error": repr(e)}
        note_kick(fleet, key, r["name"], kt, res, now)
        nudge_log(
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                "epoch": int(now),
                "name": r["name"],
                "key": key,
                "rc": res.get("rc"),
                "ok": bool(res.get("ok")),
                "label": res.get("label") or res.get("error") or "",
                "out": (res.get("out") or "")[:300],
                "payload": kt,
                "kind": "stale",
                "fleet": fleet,
                "remote": True,
                "sender": res.get("sender") or "cct-harness-system",
                "stamp_age_s": None,
                "moves": 0,
                "report_age_s": int(now - rep["ts"]) if rep and isinstance(rep.get("ts"), (int, float)) else None,   # how overdue the kick is
                "poll_age_s": int(now - _REMOTE["t"]) if _REMOTE["t"] else None,   # how old the remote poll behind this row was
            }
        )
        out.append(r["name"])
    return out


# ---------------------------------------------------------------------------
# REPORT TEMPLATES tab: what managers write reports with, and every prompt this dashboard sends them. Built from the LIVE constants/functions, so it cannot drift.
# ---------------------------------------------------------------------------
SCHEMA_CANDIDATES = [
    os.environ.get("CCT_DASH_SCHEMA", ""),
    os.path.expanduser("~/Agent/cct/FLEET-REPORT-SCHEMA.md"),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "FLEET-REPORT-SCHEMA.md"),
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "FLEET-REPORT-SPEC.md"
    ),
]
_TPL_CLI = {"t": 0, "text": ""}


def _cli_usage():
    if time.time() - _TPL_CLI["t"] < 600 and _TPL_CLI["text"]:
        return _TPL_CLI["text"]
    try:
        # rc ignored on purpose: this is a viewer of the command's own output, stderr included
        r = subprocess.run(
            [shutil.which("cct") or "cct", "fleet-report"],
            capture_output=True,
            text=True,
            timeout=8,
        )
        txt = ((r.stdout or "") + (r.stderr or "")).strip()
    except Exception as e:
        txt = f"(could not run `cct fleet-report`: {e!r})"
    _TPL_CLI.update(t=time.time(), text=txt)
    return txt


_PROF = {"t": 0.0, "v": None, "host_t": {}, "hosts": {}}


def _prof_rows(host):
    """The dash's agent rows for ONE host, names without the host prefix (remote rows are 'host:name')."""
    rows = (CACHE["data"] or {}).get("rows") or []
    if host is None:
        return [r for r in rows if ":" not in str(r.get("name", ""))]
    return [{**r, "name": r["name"].split(":", 1)[1]} for r in rows if str(r.get("name", "")).startswith(host + ":")]


def _prof_remote(h, mode, path=""):
    """Run profiles.py on host `h` over ssh (the module is piped in: nothing to install there). -> dict or {'error':...}."""
    try:
        r = subprocess.run(
            ["ssh", "-oBatchMode=yes", "-oConnectTimeout=5", "-oControlMaster=no", h, "nice -n 19 python3 - " + mode + (" " + shlex.quote(path) if path else "")],
            input=dashprofiles.remote_script(_prof_rows(h), h), capture_output=True, text=True, timeout=40,
        )
        if r.returncode:
            return {"error": "ssh/python failed: " + (r.stderr.strip().splitlines() or ["exit %d" % r.returncode])[-1][:160]}
        return json.loads(r.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError) as e:
        return {"error": "could not read " + h + ": " + str(e)[:160]}


_PROF_LOCK = threading.Lock()  # one rebuild at a time: a second tab waits for the first instead of running every ssh build again


def machines_view(now=None):
    """The Machines tab: one row per host from what the remote round already holds (no ssh here)."""
    meta = HOST_META["local"]
    mine = sum(1 for r in data()["rows"] if r.get("state") == "live" and not r.get("remote"))
    with _REMOTE_LOCK:
        rows, host_t = list(_REMOTE["rows"]), dict(_REMOTE["host_t"])
    return srv_machines.table(meta[1], LOCAL_LOC, mine, _remote_hosts(), rows, host_t, _host_loc, now)


def profiles_view(now=None, rebuild=True):
    """The 'Agent profiles' tab (read-only): THIS host and every host in ~/.cct/hosts, each with its roles / engines / runners, docs, skills, settings, agent counts and the gaps (profiles.py).
    Local memoized 20 s; a remote host 120 s (an ssh round trip each, hosts in parallel, under a lock). rebuild=False (opening one file) serves whatever is cached and never starts an ssh build."""
    now = now or time.time()
    out = {"hosts": []}
    with _PROF_LOCK:
        if _PROF["v"] is None or (rebuild and now - _PROF["t"] >= 20):
            roles, runner, lc, proj = dashprofiles.local_inputs()
            me = _disk_host_label()
            _PROF.update(t=now, v=dashprofiles.build(HOME, _prof_rows(None), roles, runner, host=me, cct_dir=f"{HOME}/.cct", project_dirs=sorted(set(proj + [os.path.dirname(os.path.dirname(os.path.abspath(__file__)))])), lifecycle_py=lc))
        hosts = _remote_hosts()
        if rebuild:
            stale = [h for h in hosts if now - _PROF["host_t"].get(h, 0) >= 120 or h not in _PROF["hosts"]]
            for h, d in _fan_out(stale, lambda h: _prof_remote(h, "build")).items():
                _PROF["hosts"][h] = d
                _PROF["host_t"][h] = now
        v = _PROF["v"]
    out["hosts"].append({"host": v["host"], "local": True, "ok": True, "data": v})
    for h in hosts:
        d = _PROF["hosts"].get(h)
        if d is None:
            continue  # rebuild=False and never built: not listed
        out["hosts"].append({"host": h, "local": False, "ok": "error" not in d, "error": d.get("error", ""), "data": d if "error" not in d else None})
    return out


PROMPT_MD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "CCT-AGENT-PROMPT.md")


# The role sheet every agent reads (cct/roles.py); /api/prompt shows it, PROMPT_MD only when it cannot be read.
SHEET_MD = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "etc", "roles", "cct-agent.md")


def agent_prompt():
    """(path, text) served by /api/prompt; empty text, never an error, when neither file can be read."""
    for p in (SHEET_MD, PROMPT_MD):
        try:
            with open(p, encoding="utf-8") as f:
                return p, f.read()
        except OSError:
            continue
    return SHEET_MD, ""


def templates_view(now=None):
    now = now or time.time()
    schema_path = next((c for c in SCHEMA_CANDIDATES if c and os.path.isfile(c)), "")
    schema = (
        open(schema_path).read()
        if schema_path
        else "(FLEET-REPORT-SCHEMA.md not found on this host)"
    )
    try:
        rules = "\n\n".join(
            l
            for l in open(PROMPT_MD).read().splitlines()
            if l.startswith(("- FLEET REPORT", "- REPORTS rule"))
        )
    except OSError:
        rules = ""
    old = now - STALE_KICK_S - 3 * 3600
    kicks = [
        (
            "activity",
            "Activity nudge",
            f"A live manager/agent has made moves in the last {NUDGE_WIN_S // 3600} h but its declared state is older than that and it was active SINCE that status. Max 1 per {NUDGE_REPEAT_S // 3600} h per agent; an idle agent whose status is still true never earns one.",
            NUDGE_TEXT,
        ),
        (
            "stale-none",
            "Stale-report kick: no report",
            f"A live manager (name ends -manager/-master) whose fleet has NO report, {NEWFLEET_GRACE_S // 60} min after the fleet's first live member appeared (a new fleet's manager is left alone while it starts). Max 1 per day per manager, and never within {NUDGE_WIN_S // 60} min of another nudge. Remote managers get the same text through the relay.",
            stale_kick_text(None, now),
        ),
        (
            "stale-old",
            "Stale-report kick: report too old",
            f"The fleet report is older than {STALE_KICK_S // 3600}h (this example: {int((STALE_KICK_S + 3 * 3600) // 3600)}h old).",
            stale_kick_text({"ts": old, "cooking": "x"}, now),
        ),
        (
            "stale-cooking",
            "Stale-report kick: no cooking line",
            "The report is fresh but its `cooking` line is empty.",
            stale_kick_text({"ts": now, "cooking": ""}, now),
        ),
        (
            "stale-ts",
            "Stale-report kick: unreadable ts",
            "The report has no readable timestamp.",
            stale_kick_text({"ts": None, "cooking": "x"}, now),
        ),
        (
            "stale-ask",
            "Stale ask: is it still valid?",
            f"A NEEDS HUMAN row or blocked roadmap row nobody re-confirmed for {ASK_STALE_S // 86400} days (its `checked` stamp), and its manager is live (never dormant/dead). One nudge per item per day, at most {ASK_PER_PASS} per pass.",
            stale_ask_text("needs", "<item text>", now - 5 * 86400, now),
        ),
        (
            "reply-nudge",
            "Reply nudge: the owner has not touched the item",
            f"{human_ref(True)} replied to a NEEDS HUMAN row and its live owner has not updated, re-confirmed or dropped the item {REPLY_NUDGE_S // 60} min later. ONE nudge per reply (a second reply re-arms it); a dormant/dead owner is never nudged, the row says so instead.",
            reply_nudge_text("<item text>", "<item text>", "<your reply>", now - 11 * 60, now),
        ),
        (
            "yn",
            "NEEDS HUMAN / roadmap row: YES or NO",
            "You press YES or NO on a row that declares answer_type yn. Sent once to the row's owner.",
            item_action_text("yn", "<item text>", "<fleet>", "yes"),
        ),
        (
            "reply",
            "Row reply (free text)",
            "You press reply on a row and send a note. Control characters are collapsed, capped at %d chars; repeatable."
            % REPLY_MAX,
            item_action_text("reply", "<item text>", "<fleet>", "<your reply>"),
        ),
        (
            "context",
            "Row: MORE CONTEXT",
            "You press more context on a row; the row shows as pending until the manager republishes it.",
            item_action_text("context", "<item text>", "<fleet>", ""),
        ),
        (
            "afk",
            f"{AFK_TAG} broadcast",
            f"The {AFK_TAG} button: one plain send to each ticked manager active in the last 4h. Nothing is sent until you confirm.",
            AFK_TEXT,
        ),
    ]
    mgr = [
        (
            "schema",
            "Fleet report schema (what a manager writes)",
            schema_path or "not found",
            schema,
        ),
        ("cli", "The writer verb: cct fleet-report", "run live on this host", _cli_usage()),
        ("rules", "Rules in the agent prompt (CCT-AGENT-PROMPT.md)", PROMPT_MD, rules),
    ]
    return {
        "managers": [{"id": i, "title": t, "src": src, "text": x} for i, t, src, x in mgr],
        "kicks": [{"id": i, "title": t, "when": w, "text": x} for i, t, w, x in kicks],
    }


# ---------------------------------------------------------------------------
# AFK BUTTON: The human clicks "I'm AFK / sleeping"; after a preview they confirm and every manager/master that was active in the last 4 h gets ONE plain
# `cct send` (as the human, never --high) telling them to carry on autonomously with reversible actions. Nothing is sent without that click.
# ---------------------------------------------------------------------------
AFK_FILE = os.environ.get(
    "CCT_DASH_AFK", f"{HOME}/.cct/dash-afk.json"
)  # {"sent_at", "names", "text"} of the last broadcast
AFK_WIN_S = 4 * 3600
AFK_TAG = f"{HUMAN_NAME or 'HUMAN'} AFK"
AFK_TEXT = (
    f"[{AFK_TAG}] {human_ref(True)} is sleeping / away from the keyboard and will not answer for a while. Keep going on your current work autonomously and make as much "
    "progress as you can, using only reversible actions (no deletes, no force-pushes, no merges to main, no outward sends, no new spend). Anything that "
    f"needs {human_ref()}: put it in your agent-status as a `| Q:` or HARD item and move on to the next unblocked work. If {human_ref()} recently gave you a token or cost "
    "constraint, it still applies: stay inside it (idle if it leaves nothing to do). (sent from the cct-dash AFK button)"
)


def afk_candidates(rows, pinned, now):
    """Live managers/masters (name ends -manager/-master, else a pinned fleet member where the fleet has no such name), local and remote, with whether they were active in the last 4 h."""
    named = {r["fleet"] for r in rows if r.get("fleet") and _MGR_NAME_RE.search(r["name"])}
    out = []
    for r in rows:
        if r.get("state") != "live":
            continue
        by_name = bool(_MGR_NAME_RE.search(r["name"]))
        if not (
            by_name
            or (
                not r.get("remote")
                and r.get("fleet")
                and r["fleet"] not in named
                and r.get("mapping_uuid") in pinned
            )
        ):
            continue
        act = r.get("msg_ts") or r.get("tx_mtime")
        act = act if isinstance(act, (int, float)) and not isinstance(act, bool) else None
        out.append(
            {
                "name": r["name"],
                "fleet": r.get("fleet") or "",
                "remote": bool(r.get("remote")),
                "active": bool(act and now - act <= AFK_WIN_S),
                "idle_s": None if act is None else int(max(0, now - act)),
            }
        )
    out.sort(key=lambda c: (not c["active"], c["name"]))
    return out


def _favs_list():
    """The pinned names; a missing, corrupt or non-dict favourites file means none (never raises)."""
    d = _json(FAVS_FILE) if os.path.isfile(FAVS_FILE) else None
    f = d.get("favs") if isinstance(d, dict) else None
    return f if isinstance(f, list) else []


def afk_api(req, human, send=None, device=None):
    send = send or send_message
    if not human:
        return 403, {"ok": False, "error": f"the AFK broadcast comes only from {human_ref()}'s browser"}
    now = time.time()
    rows = (data() or {}).get("rows") or []
    pinned = set(_favs_list())
    cands = afk_candidates(rows, pinned, now)
    last = _json(AFK_FILE) if os.path.isfile(AFK_FILE) else None
    if req.get("mode") == "preview":
        return 200, {
            "ok": True,
            "recipients": cands,
            "text": AFK_TEXT,
            "last": last if isinstance(last, dict) else None,
        }
    if req.get("mode") != "send":
        return 400, {"ok": False, "error": "bad mode"}
    text, names = req.get("text"), req.get("names")
    ok_names = {c["name"] for c in cands}
    if not isinstance(text, str) or not text.strip() or not isinstance(names, list):
        return 400, {"ok": False, "error": "text and names required"}
    names = [n for n in dict.fromkeys(names) if isinstance(n, str) and n in ok_names]
    if not names:
        return 400, {"ok": False, "error": "no eligible live manager selected"}
    from concurrent.futures import ThreadPoolExecutor

    def one(n):
        try:
            code, res = send(n, text, False, True, False, device=device)
        except Exception as e:
            code, res = 500, {"ok": False, "error": repr(e)}
        return n, {
            "ok": bool(res.get("ok")),
            "label": res.get("label") or res.get("error") or "",
            "rc": res.get("rc"),
        }

    with ThreadPoolExecutor(max_workers=6) as ex:
        results = dict(ex.map(one, names))
    sent = [n for n, v in results.items() if v["ok"]]
    if sent:
        try:
            os.makedirs(os.path.dirname(AFK_FILE) or ".", mode=0o700, exist_ok=True)
            with open(AFK_FILE, "w") as fh:
                json.dump({"sent_at": now, "names": sent, "text": text}, fh)
        except OSError as e:
            dasherr.record_exception("dash", e, where="afk file write failed", throttle_s=3600)
    return 200, {"ok": bool(sent), "results": results, "sent": sent}


# ---------------------------------------------------------------------------
# DIGEST (OFF by default): one `cct send-human` summary when the open HARD count exceeds N or the oldest open question is older than X.
# Hard cap: one per hour, whatever happens (the time is stored before the send). `cct send-human` has no --from, so the text names its origin.
# ---------------------------------------------------------------------------
DIGEST_CFG = os.environ.get(
    "CCT_DASH_DIGEST_CFG", f"{HOME}/.cct/dash-digest.json"
)  # {"enabled": true, "hard_over": 3, "oldest_q_min": 120}
DIGEST_STATE = os.environ.get("CCT_DASH_DIGEST_STATE", f"{HOME}/.cct/dash-digest-state.json")
DIGEST_MIN_GAP_S = 3600


def digest_cfg():
    d = _json(DIGEST_CFG) if os.path.isfile(DIGEST_CFG) else None
    d = d if isinstance(d, dict) else {}
    num = lambda k, dflt: (
        d[k]
        if isinstance(d.get(k), (int, float)) and not isinstance(d.get(k), bool) and d[k] > 0
        else dflt
    )
    return {
        "enabled": d.get("enabled") is True,
        "hard_over": num("hard_over", 3),
        "oldest_q_min": num("oldest_q_min", 120),
    }


def digest_text(view, cfg, now, last):
    """The message to send, or None. Pure. Triggers: more than `hard_over` open HARD items, or the oldest open question older than `oldest_q_min`."""
    if not cfg["enabled"] or (last is not None and now - last < DIGEST_MIN_GAP_S):
        return None
    opn = [x for x in view["items"] if x["status"] == "open"]
    hard = [x for x in opn if x["kind"] == "hard"]
    qs = [x for x in opn if x["kind"] == "q"]
    oldest = max((x["age_s"] for x in qs), default=0)
    if not (len(hard) > cfg["hard_over"] or oldest > cfg["oldest_q_min"] * 60):
        return None
    top = "; ".join(f"{x['name']}: {x['text'][:60]}" for x in sorted(hard, key=inbox_order)[:3])
    return (
        f"[cct-dash digest] {len(hard)} HARD blocker{'s' if len(hard) != 1 else ''} and {len(qs)} open question{'s' if len(qs) != 1 else ''}"
        + (
            f", oldest question {int(oldest // 3600)}h{int(oldest % 3600 // 60):02d}m old"
            if qs
            else ""
        )
        + (f". HARD: {top}" if top else "")
        + ". Answer in the dashboard Inbox tab."
    )


def digest_step(view, now, send=None):
    cfg = digest_cfg()
    st = _json(DIGEST_STATE) if os.path.isfile(DIGEST_STATE) else None
    last = (
        st.get("last")
        if isinstance(st, dict) and isinstance(st.get("last"), (int, float))
        else None
    )
    msg = digest_text(view, cfg, now, last)
    if not msg:
        return None
    os.makedirs(os.path.dirname(DIGEST_STATE) or ".", mode=0o700, exist_ok=True)
    with open(
        DIGEST_STATE, "w"
    ) as fh:  # the cap is written BEFORE sending: a crash or a failed send still waits an hour
        json.dump({"last": now}, fh)
    try:
        (send or (lambda m: _cct(["send-human", m], 60)))(msg)
    except Exception as e:
        dasherr.record_exception("dash", e, where="digest send"); print("digest send error:", repr(e), flush=True)
    return msg


def nudger():
    nudge_load_last()
    while True:
        try:
            if nudge_enabled():
                now = time.time()
                if CACHE["data"] is None or now - CACHE["t"] > NUDGE_SAMPLE_S:
                    data()
                rows = (CACHE["data"] or {}).get("rows") or []
                pinned = set(
                    _favs_list()
                )
                nudge_step(rows, load_status_files(), pinned, time.time())
            if digest_cfg()["enabled"] and nudge_enabled():
                now = time.time()
                digest_step(
                    inbox_view(current_declared(now), now, None, set(_RSTAT.get("ok") or ()), True),
                    now,
                )
        except Exception as e:
            dasherr.record_exception("dash", e, where="nudger"); print("nudger error:", repr(e), flush=True)
        time.sleep(NUDGE_SAMPLE_S)


# ---------------------------------------------------------------------------
# REMOTE ACCESS FOR CHAT/SEND/KILL: this machine, or a device that Tailscale says belongs to the SAME login as this node.
# Nobody else (LAN devices, other tailnet users, tagged nodes) gets in; any error fails closed.
# ---------------------------------------------------------------------------
_TS: dict = {"self": (0.0, None), "who": {}, "name": {}}


def ts_self():
    """{'uid','dns','host','ip4'} of this node from `tailscale status --json`, cached 5 min; None if Tailscale is unavailable."""
    t, v = _TS["self"]
    if time.time() - t < 300:
        return v
    v = None
    try:
        # rc ignored on purpose: a failed tailscale prints no JSON; json.loads raises into the except below
        r = subprocess.run(
            ["tailscale", "status", "--json"], capture_output=True, text=True, timeout=5
        )
        me = json.loads(r.stdout)["Self"]
        v = {
            "uid": me.get("UserID"),
            "dns": (me.get("DNSName") or "").rstrip(".").lower(),
            "host": (me.get("HostName") or "").lower(),
            "ip4": next((a for a in (me.get("TailscaleIPs") or []) if "." in a), ""),
        }
    except Exception:
        v = None
    _TS["self"] = (time.time(), v)
    return v


def _in_tailnet(ip):
    import ipaddress

    try:
        a = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    return a in ipaddress.ip_network("100.64.0.0/10") or a in ipaddress.ip_network(
        "fd7a:115c:a1e0::/48"
    )


WHOIS_OK_S, WHOIS_FAIL_S = 60.0, 5.0


def tailnet_owner_ok(ip):
    """True iff `ip` is a Tailscale address of a user-owned (not tagged) node signed in as the same user as this machine."""
    if not _in_tailnet(ip):
        return False
    hit = _TS["who"].get(ip)
    if hit and time.time() - hit[0] < (
        WHOIS_OK_S if hit[1] else WHOIS_FAIL_S
    ):  # #25: a failed whois (a blip) is re-asked soon
        return hit[1]
    ok = False
    me = ts_self()
    if me and me["uid"]:
        try:
            r = subprocess.run(
                ["tailscale", "whois", "--json", ip], capture_output=True, text=True, timeout=5
            )
            d = json.loads(r.stdout)
            _TS["name"][ip] = str((d.get("Node") or {}).get("ComputedName") or (d.get("Node") or {}).get("Name") or "")[:80]
            ok = (
                r.returncode == 0
                and not (d.get("Node") or {}).get("Tags")
                and (d.get("UserProfile") or {}).get("ID") == me["uid"]
            )
        except Exception:
            ok = False
    _TS["who"][ip] = (time.time(), ok)
    return ok


LOOPBACK_ADDRS = ("127.0.0.1", "::1")
PEER_LOG_EVERY_S = 600.0
PEER_FLUSH_S = 30.0
PEERS_FILE = os.environ.get("CCT_DASH_PEERS_FILE") or f"{HOME}/.cct/dash-peers.json"
_PEER = {"seen": {}, "lock": threading.Lock(), "peers": None, "spoofed": {}, "flushed": 0.0}


def peer_check_mode():
    """CCT_DASH_PEER_CHECK: log (default) | enforce | off. Anything else is log."""
    m = os.environ.get("CCT_DASH_PEER_CHECK", "log").strip().lower()
    return m if m in ("log", "enforce", "off") else "log"


def local_check_mode():
    """CCT_DASH_LOCAL_CHECK (env or cct profile): enforce (default) | report | off. Anything else is enforce."""
    m = _profile_value("CCT_DASH_LOCAL_CHECK").strip().lower()
    return m if m in ("report", "off") else "enforce"


def local_user_refusal(handler, cip, mine):
    """"" if this connection may go on: it is not from this machine, or its client socket belongs to the dash's own user or one
    listed in CCT_DASH_ALLOW_UIDS. Else why not. Unknown owner = refused. Looked up once per connection."""
    mode = local_check_mode()
    if mode == "off" or not peeruid.available():
        return ""
    server = handler.connection.getsockname()[:2]
    if not (cip in mine or cip.startswith("127.") or cip == server[0] or cip == (ts_self() or {}).get("ip4")):
        return ""  # another machine: the Tailscale check decides
    seen = getattr(handler, "_peer_uid", None)
    if seen is None:
        seen = handler._peer_uid = (peeruid.uid_of(handler.client_address[:2], server),)
    uid = seen[0]
    if uid == os.geteuid():
        return ""
    extra, unknown = peeruid.parse_uids(_profile_value("CCT_DASH_ALLOW_UIDS"))
    for name in unknown:
        peer_log_once(("u", name), f"cct-dash: CCT_DASH_ALLOW_UIDS names no such user: {name!r}")
    if uid in extra:
        return ""
    if uid is None:
        why = "cannot tell which local user this connection comes from (CCT_DASH_LOCAL_CHECK=report or off lifts this)"
    else:
        why = (f"this connection comes from local user {peeruid.label(uid)}, not the user running the dashboard "
               f"({peeruid.label(os.geteuid())}); if that is your own reverse proxy, add it to CCT_DASH_ALLOW_UIDS")
    verb = "would refuse" if mode == "report" else "refused"
    peer_log_once(("l", uid), f"cct-dash: {verb} a local connection: {why}")
    return "" if mode == "report" else f"refused: {why}"


def local_check_startup_line():
    """What to print at boot when local users are not (fully) kept out; "" when they are."""
    if not peeruid.available():
        return "cct-dash: no /proc/net/tcp on this system: local users are not told apart (any account on this machine can use this dashboard)"
    mode = local_check_mode()
    if mode == "enforce":
        return ""
    what = "only logged, not refused" if mode == "report" else "not checked"
    return f"cct-dash: CCT_DASH_LOCAL_CHECK={mode}: other local users are {what}"


def announce_local_check():
    """One boot line when local users are not (fully) kept out."""
    line = local_check_startup_line()
    if line:
        print(line, file=sys.stderr, flush=True)


def private_state_dirs():
    """Create a missing state dir 0700. An existing one is never changed (`cct doctor` warns about it)."""
    for raw in (f"{HOME}/.cct", _profile_value("CCT_DIR")):
        d = os.path.expanduser(raw)
        if d and not os.path.lexists(d):
            os.makedirs(d, mode=0o700, exist_ok=True)


def peer_allowlist():
    """(entries|None, broken). CCT_DASH_PEER_ALLOW names a JSON list of tailnet IPs and/or whois node names; unset = (None, False).
    A set but missing/unreadable/odd file = (None, True): the caller must not lock anyone out."""
    path = os.environ.get("CCT_DASH_PEER_ALLOW", "").strip()
    if not path:
        return None, False
    try:
        with open(os.path.expanduser(path)) as f:
            d = json.load(f)
        if not isinstance(d, list):
            raise ValueError("not a list")
        return {str(x).strip().lower() for x in d}, False
    except (OSError, ValueError):
        return None, True


def peer_header_verdict(value, mine):
    """(why, node_name, owner_ok): why is "" if the X-Cct-Peer value may use the dash. Never raises."""
    import ipaddress

    try:
        a = ipaddress.ip_address(value.strip().split("%")[0])
    except ValueError:
        return "not an ip address", "", False
    ip = str(a)
    if ip in mine or a.is_loopback:
        return "", "", True
    routeb = os.environ.get("CCT_DASH_PEER_ROUTE_B", "").strip()  # the human's own browser via the LAN proxy; empty = no route B
    if routeb and ip == routeb:
        return "", "", True
    ok = tailnet_owner_ok(ip)
    name = _TS["name"].get(ip, "")
    if not ok:
        return "not an owner-owned tailnet node (tagged, shared-in or outside the tailnet)", name, False
    allow, broken = peer_allowlist()
    if broken:
        peer_log_once("allow-broken", "CCT_DASH_PEER_ALLOW is set but unreadable: allowlist not applied (log-only), never locking anyone out")
    elif allow is not None and ip.lower() not in allow and name.lower().split(".")[0] not in allow and name.lower() not in allow:
        return "not on the device allowlist", name, True
    return "", name, True


def peer_is_owner(h):
    """True when the request comes from the owner: this machine or one of their own devices. For plugins that must not depend on the guard's check mode (log
    lets everyone through). Behind the front every socket is loopback and X-Cct-Peer names the real client: from a loopback socket a present header is judged
    by peer_header_verdict whatever CCT_DASH_PEER_CHECK says (even off); from any other socket the header is ignored and the socket address is judged."""
    cip = h.client_address[0]
    hdr = h.headers.get("X-Cct-Peer", "")
    if hdr and cip in LOOPBACK_ADDRS:
        return not peer_header_verdict(hdr, own_addrs())[0]
    return cip in own_addrs() or bool(tailnet_owner_ok(cip))


def peer_note(ip, name, owner_ok, rejected):
    """Record a distinct trusted-header peer (no message contents): ip, whois node name, owner-ok, would-reject count, last seen."""
    now = int(time.time())
    with _PEER["lock"]:
        if _PEER["peers"] is None:
            try:
                with open(PEERS_FILE) as f:
                    _PEER["peers"] = (json.load(f) or {}).get("peers", {})
            except (OSError, ValueError, AttributeError):
                _PEER["peers"] = {}
        e = _PEER["peers"].get(ip)
        new = e is None
        if new:
            e = _PEER["peers"][ip] = {"first_seen": now, "requests": 0, "would_reject": 0}
        e.update(name=name or e.get("name", ""), owner_ok=owner_ok, last_seen=now)
        e["requests"] += 1
        e["would_reject"] += bool(rejected)
        if not (new or now - _PEER["flushed"] >= PEER_FLUSH_S):
            return
        _PEER["flushed"] = now
        blob = json.dumps({"ts": now, "peers": _PEER["peers"], "spoofed": _PEER["spoofed"]})  # serialized under the lock
    try:
        tmp = f"{PEERS_FILE}.{threading.get_ident()}.tmp"
        with open(tmp, "w") as f:
            f.write(blob)
        os.replace(tmp, PEERS_FILE)
    except Exception:  # a bookkeeping failure must never fail the request
        pass


def peer_log_once(key, line):
    """Print one stderr line per key per PEER_LOG_EVERY_S. True if it printed."""
    now = time.time()
    with _PEER["lock"]:
        if now - _PEER["seen"].get(key, -1e9) < PEER_LOG_EVERY_S:
            return False
        _PEER["seen"][key] = now
    print(line, file=sys.stderr, flush=True)
    return True


# Private names a reverse proxy fronts for this dash: the only origins besides http://<Host>.
# CCT_DASH_ORIGINS (env or cct profile, comma-separated host names) sets them; unset = none (loopback and own tailnet name only).
PRIVATE_NAMES = tuple(n.strip().lower() for n in _profile_value("CCT_DASH_ORIGINS").split(",") if n.strip())


def origin_ok(origin, host):
    hname = host.rsplit(":", 1)[0].strip("[]").lower()
    return origin == f"http://{host}" or (
        hname in PRIVATE_NAMES and origin in (f"https://{host}", f"https://{hname}", f"http://{hname}")  # https://{host}: a front on another port, same host and port
    )


def host_allowed(hname, mine):
    me = ts_self() or {}
    return (
        hname in mine
        or hname in ("localhost",) + PRIVATE_NAMES + (os.uname().nodename.lower(),)
        or (hname and hname in (me.get("dns"), me.get("host")))
    )


RAW_PATH_RE = re.compile(
    r"/fleet/([^/]+)/raw(\.json)?"
)  # read-only raw fleet report: HTML view and bare JSON
SPA_PATH_RE = re.compile(
    r"/(?:(?:fleet|org|agent)/[^/]+|view/[^/]+/\d+/[^/]*|(?:inbox|saved|timeline|logs|prompt|prompts|templates|machines|profiles))/?"
    + "".join(f"|{p}/?" for p in PLUGINS.spa)
)  # client-routed paths (index.html, plus the loaded plugins'); everything else unknown stays 404


MAX_CONNS = 64  # #25 C7: concurrent handler threads; a flood of idle connections cannot grow the thread count without bound


srv_reports.bind(CACHE=CACHE, _RSTAT=_RSTAT, ICON_LINKS=ICON_LINKS, kick_view=kick_view)  # slice S4: the app-resident names srv.reports reads


srv_inbox.bind(  # slice S6b: the app-resident names srv.inbox reads
    CACHE=CACHE,
    NAME_RE=NAME_RE,
    NUDGE_LOG=NUDGE_LOG,
    NUDGE_TEXT=NUDGE_TEXT,
    REMOTE_NAME_RE=REMOTE_NAME_RE,
    _RSTAT=_RSTAT,
    _SP=_SP,
    _asleep=_asleep,
    _cct=_cct,
    _dash_proof=lambda: _dash_proof(),  # late: a test's or a reload's app._dash_proof is honoured
    known_rows=known_rows,
    send_message=send_message,
    transcript_index_cached=transcript_index_cached,
)
srv_wake.bind(  # slice S6b: the app-resident names srv.wake reads
    NAME_RE=NAME_RE,
    REMOTE_NAME_RE=REMOTE_NAME_RE,
    _asleep=_asleep,
    _cct=_cct,
    _human_stopped=_human_stopped,
    host_down=host_down,
    known_rows=known_rows,
    norevive=norevive,
)


class QuietServer(ThreadingHTTPServer):
    """A browser that disconnects mid-response is benign: no traceback in the journal for BrokenPipe/ConnectionReset.
    Also caps concurrent connections (MAX_CONNS): the rest are closed at once, the browser retries on its next poll."""

    daemon_threads = True
    _slots = threading.BoundedSemaphore(MAX_CONNS)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            return
        if sys.exc_info()[1] is not None:  # an exception that escaped a request handler: on record, then the stdlib traceback as before
            dasherr.record_exception("dash", sys.exc_info()[1], where="request")
        super().handle_error(request, client_address)


_FONTS: dict = {}  # path -> (mtime, bytes): the font files were re-read from disk on every request (#25)


def _font_bytes(fp):
    m = os.stat(fp).st_mtime
    hit = _FONTS.get(fp)
    if hit is None or hit[0] != m:
        with open(fp, "rb") as fh:
            hit = _FONTS[fp] = (m, fh.read())
    return hit[1]


GZIP_MIN = 1024
_LOGS_BODY: dict = {}  # the encoded /api/logs body of the current memoized snapshot


AGE_STAMPS = (
    "first_seen",
    "ts",
    "updated_ts",
    "started",
)  # the exact start time that rides next to an age (inbox first_seen, a report's ts)


def ram_step(v):
    """Per-process RAM jitters by MBs between any two scans; shown to ~10 MB (500+ MB: ~50 MB) so an idle poll's body (and ETag) does not change for noise."""
    if not isinstance(v, (int, float)) or v < 50:
        return v
    st = 10 if v < 500 else 50
    return int(round(v / st) * st)


_RAMQ: dict = {}  # row name -> the RAM figure last put on the wire for it (hysteresis, see ram_hold)


def ram_hold(key, v):
    """ram_step with memory: a value sitting on a rounding boundary (600 <-> 550 <-> 600 ...) flipped the quantized figure every poll, so /api/sessions never matched its ETag
    (M25b: 12 of 12 polls were 200). The figure on the wire only moves once the real value is a full step away from it."""
    q = ram_step(v)
    if not isinstance(v, (int, float)) or v < 50:
        _RAMQ.pop(key, None)
        return q
    last = _RAMQ.get(key)
    if last is not None and abs(v - last) < (10 if max(v, last) < 500 else 50):
        return last
    _RAMQ[key] = q
    return q


def stable_sessions(d):
    """/api/sessions on a COPY for the wire: `generated` leaves the body (X-Generated header) and RAM is quantized (with hysteresis), so a poll in which nothing real changed hashes the same (304)."""
    d = dict(d)
    gen = d.pop("generated", None)
    rows = []
    for r in d.get("rows") or []:
        if isinstance(r, dict) and "ram_mb" in r:
            r = {**r, "ram_mb": ram_hold(str(r.get("name")), r["ram_mb"])}
        rows.append(r)
    d["rows"] = rows
    if len(_RAMQ) > 4000:  # rows that left the list
        for k in [k for k in _RAMQ if k not in {str(r.get("name")) for r in rows if isinstance(r, dict)}]:
            _RAMQ.pop(k, None)
    if isinstance(d.get("counts"), dict) and "ram_mb" in d["counts"]:
        d["counts"] = {**d["counts"], "ram_mb": ram_hold("\x00total", d["counts"].get("ram_mb"))}
    return d, gen


_DETAIL_TOK = (
    (re.compile(r"(transcript (?:last write|written) )\d+s ago"), r"\1{tx_s}s ago", "tx_age"),
    (re.compile(r"(NO transcript write for )\d+ min"), r"\1{tx_m} min", "tx_age"),
    (re.compile(r"(no output for )\d+ min"), r"\1{idle_m} min", "pane_idle_s"),
)


def _detail_tokens(text, entry):
    """M22: a working agent's detail text embeds its transcript age in seconds ('transcript last write 7s ago'), so the body changed on every poll and /api/state never 304'd. On the wire the number is a
    token ({tx_s}, {tx_m}, {idle_m}) the page fills from the entry's own tx_age / pane_idle_s (index.html rehydrateAges), which it already renders from a start time. Only when that age is in the entry."""
    for rx, rep, key in _DETAIL_TOK:
        if isinstance(entry.get(key), (int, float)):
            text = rx.sub(rep, text)
    return text


TICK_KEYS = {
    "age_s": "age_t",
    "tx_age": "tx_age_t",
    "pane_idle_s": "pane_idle_t",
    "newest_summary_age_s": "newest_summary_age_t",
    "replica_age_s": "replica_age_t",
}  # ticking age -> epoch start (index.html rehydrateAges has the same table)
AT_HOLD_S = 2  # a derived start within this many seconds of the one sent last time is the same start (int-truncated ages wobble +-1 s)
_AT_PREV: dict = {}


def timestamp_ages(obj, now, _path="", _cur=None):
    """For /api/state only: every ticking age (TICK_KEYS) becomes its epoch START, so the body is identical between polls and the ETag can match (M21: 0 of 59 polls were 304 on the live
    dash: per-agent tx_age / pane_idle_s, the summarizer and replica ages all tick); the page computes the age from its own clock corrected by X-Server-Time. The exact start is taken
    from the timestamp next to `age_s` (first_seen, ts...) when it agrees; every other age has no source stamp and `now - age` wobbles by a second (int ages, memo reuse), so a derived start
    within AT_HOLD_S of the one sent last time for the same path is the same start (it only moves when the underlying event does). An age of ~0 (clamped / unknown) becomes null: the page
    reads it as 0. Returns a NEW structure (the payload is memoized and read by the nudge/digest code, which still wants the ages)."""
    top = _cur is None
    if top:
        _cur = {}
    if isinstance(obj, dict):
        out = {}
        base = obj.get(
            "at0"
        )  # a poller entry says when ITS ages were measured; any other dict's ages are as of `now` (the payload's own generation time)
        nw = base if isinstance(base, (int, float)) and not isinstance(base, bool) else now
        for k, v in obj.items():
            if k == "at0":
                continue
            if k == "detail" and isinstance(v, str):
                out[k] = _detail_tokens(v, obj)
            elif k in TICK_KEYS and isinstance(v, (int, float)) and not isinstance(v, bool):
                at = None
                now_ = nw
                if v > 1:
                    at = int(round(now_ - v))
                    for c in AGE_STAMPS if k == "age_s" else ():
                        t = obj.get(c)
                        if (
                            isinstance(t, (int, float))
                            and not isinstance(t, bool)
                            and abs((now_ - t) - v) <= SP_MEMO_S + 5
                        ):
                            at = int(t)
                            break
                    else:
                        prev = _AT_PREV.get(_path + "/" + k)
                        if prev is not None and abs(prev - at) <= AT_HOLD_S:
                            at = prev
                    _cur[_path + "/" + k] = at
                out[TICK_KEYS[k]] = at
            else:
                out[k] = timestamp_ages(v, now, _path + "/" + k, _cur)
        res = out
    elif isinstance(obj, list):
        res = [timestamp_ages(v, now, _path + "[]", _cur) for v in obj]
    else:
        return obj
    if top:
        _AT_PREV.clear()
        _AT_PREV.update(
            _cur
        )  # only the paths of this response are remembered (agents that left are forgotten)
    return res


_STORE_LOCK = threading.Lock()  # _SB, _SS and _GZ are touched by every request thread (ThreadingHTTPServer): next(iter(d)) racing a pop raised, and the size bounds could be overshot
_SB: dict = {}  # etag -> the /api/state body it was the ETag of (newest SB_KEEP): the base a delta is computed against
SB_KEEP = 6
DELTA_MIN_ENTRIES = 8  # a top-level dict with at least this many entries is diffed per entry; anything smaller travels whole when it changed


def state_delta(old, new):
    """What changed between two /api/state bodies, at the granularity of top-level keys and, for the big dicts of entries (fleet_reports, declared, states ...), single entries. M21: on a
    busy fleet some agent always writes, so the whole body never hashes the same twice; but a poll changes a handful of ENTRIES of a 450 KB body."""
    d = {"_delta": 1, "set": {}, "sub": {}, "gone": [k for k in old if k not in new]}
    for k, v in new.items():
        o = old.get(k)
        if k in old and o == v:
            continue
        if isinstance(v, dict) and isinstance(o, dict) and len(v) >= DELTA_MIN_ENTRIES:
            d["sub"][k] = {
                "set": {n: x for n, x in v.items() if n not in o or o[n] != x},
                "del": [n for n in o if n not in v],
            }
        else:
            d["set"][k] = v
    return d


_SS: dict = {}  # the same for /api/sessions


def sessions_delta(old, new, fields=False):
    """/api/sessions: `rows` is a list keyed by `name` (unique): changed/new rows travel whole, vanished ones by name, and the order only when the name sequence differs; every other
    top-level key (counts, map_dir) whole when it changed."""
    om = {r.get("name"): r for r in old.get("rows") or [] if isinstance(r, dict)}
    names = [r.get("name") for r in new.get("rows") or [] if isinstance(r, dict)]
    nm = {r.get("name"): r for r in new.get("rows") or [] if isinstance(r, dict)}
    d = {
        "_delta": 1,
        "set": {k: v for k, v in new.items() if k != "rows" and old.get(k) != v},
        "gone": [k for k in old if k not in new and k != "rows"],
        "rows": {
            "set": [r for n, r in nm.items() if om.get(n) != r],
            "del": [n for n in om if n not in nm],
        },
    }
    if fields:  # X-Delta-V: 2 (the page understands field patches): a row that exists on both sides travels as {name: {s: changed fields, d: vanished fields}}, only a NEW row whole. A busy fleet has a few
        # rows whose transcript grew every poll (tx_bytes/tx_mtime/msg_ts/age_ts/activity): ~60 B each instead of the ~480 B row.
        d["rows"]["set"] = [r for n, r in nm.items() if n not in om]
        d["rows"]["patch"] = {
            n: {"s": {k: v for k, v in r.items() if om[n].get(k) != v or k not in om[n]}, "d": [k for k in om[n] if k not in r]}
            for n, r in nm.items()
            if n in om and om[n] != r
        }
    if names != [r.get("name") for r in old.get("rows") or [] if isinstance(r, dict)]:
        d["rows"]["order"] = names
    return d


def _mark_stale(dv, r, now):
    """Display only: `status_stale` on a declared state that what is seen contradicts (cct/selfstate.py; badge, filters and counts stay).
    Only a live row of this computer: another one's rows are shown as they are. A private row carries no mark."""
    if dv.get("src") != "status-file" or r.get("remote") or r.get("state") != "live" or dashprivate.is_private_row(r):
        return
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the repo root
    if root not in sys.path:
        sys.path.insert(0, root)
    from cct import selfstate

    seen = (STATE.get(r["name"]) or {}).get("state")
    ago = (now - r["msg_ts"]) / 60 if r.get("msg_ts") else None
    by = selfstate.stale_by(dv["state"], dv["updated_at"], seen, ago, now)
    if by in ("pane", "activity"):
        dv["status_stale"], dv["status_stale_by"] = True, by


_GZ: dict = {}  # sha1 of the plain body -> its gzip (the same payload is asked for again and again): newest 8 kept


def wire_trim(st):
    """What /api/state does not send: the fields the page never reads and the copies of an agent's reason text (that one string was in a declared entry up to four times). `st` is the
    wire copy (timestamp_ages built it), changed in place; state_payload() keeps everything for the server's own readers (inbox, apiv1, private). The page's half is restoreState() in
    index.html: a missing `text` is `task`, else `reason`. tests/test_state_contract.py holds both halves to the same page."""
    st.pop("ring", None)   # the transition log: the page has no reader
    for d in (st.get("declared") or {}).values():
        d.pop("uuid", None)   # the row's own mapping_uuid (/api/sessions)
        if d.get("state") == d.get("raw_state"):
            d.pop("state", None)
        if d.get("badge"):
            d.pop("raw_state", None)   # shown only when there is no badge
        parsed = d.pop("parsed", None)
        if parsed and d.get("badge") == "blocked":   # the only rows whose parsed parts the page reads (hard/soft, the Blocked list)
            d["parsed"] = {k: parsed[k] for k in ("kind", "continuing", "blocker") if parsed.get(k) and not (k == "blocker" and parsed[k] == d.get("reason"))}
        if "text" in d and d["text"] == (d.get("task") or d.get("reason")):
            del d["text"]
    for s in (st.get("summaries") or {}).values():
        for k in ("source", "age_t"):
            s.pop(k, None)
    for rep in (st.get("fleet_reports") or {}).values():
        for it in (rep.get("roadmap") or []) + (rep.get("needs_human") or []):
            if it.get("ref") == it.get("item"):
                it.pop("ref", None)   # the click handlers take it from the server's own report
    return st


_SBODY: dict = {"e": (None, None)}  # (the payload object, its served form): ONE tuple, swapped in one step (see _state_body)
_SBODY_LOCK = threading.Lock()


def _state_body(sp):
    """D9: state_payload() is memoised for SP_MEMO_S, but every request still walked it (timestamp_ages), serialised it and hashed it, so N viewers paid N times for the same bytes.
    The served form is now kept next to the memo, for exactly that payload OBJECT (a new payload is a new object; every write resets the payload memo, so the next request has a new
    object and this misses). -> (the object as sent, the two header values, (body, ETag)).
    The pair is ONE tuple: kept as two fields, a request that came between the two assignments got the OLD body (and ETag) for the NEW payload, so the page's reload right after a
    write could be answered 304 / with the state from before the write."""
    e = _SBODY["e"]
    if e[0] is sp:
        return e[1]
    with _SBODY_LOCK:
        e = _SBODY["e"]
        if e[0] is not sp:
            st = timestamp_ages(sp, sp.get("generated") or time.time())  # the payload's own generation time: the memo is reused for 1.5 s, request time slid against it
            extra = {"X-State-T": str(st.pop("state_t", "")), "X-Generated": str(st.pop("generated", ""))}
            body = json.dumps(wire_trim(st)).encode()
            e = _SBODY["e"] = (sp, (st, extra, (body, '"' + hashlib.sha1(body).hexdigest()[:20] + '"')))
        return e[1]


def _gz(body, key=None):
    """`key`: a value that already names these exact bytes (the ETag of a full body), so they are not hashed again."""
    k = hashlib.sha1(body).digest() if key is None else key
    with _STORE_LOCK:
        hit = _GZ.get(k)
    if hit is None:
        hit = gzip.compress(
            body, 5, mtime=0
        )  # outside the lock: a slow compress must not stall the other pollers
        with _STORE_LOCK:
            while len(_GZ) >= 8:
                _GZ.pop(next(iter(_GZ)), None)
            _GZ[k] = hit
    return hit


# Slice S3: the names srv.usage / srv.humanlog use but app.py still owns. Injected as the very objects, so `app.X = ...` patches reach those
# modules through the facade (srv modules never import app).
from srv import humanlog as _srv_humanlog, usage as _srv_usage  # noqa: E402

_srv_usage._cct, _srv_usage.CACHE = _cct, CACHE
_srv_humanlog._ssh_out = _ssh_out


FRAME_ANCESTORS = embed.frame_ancestors(_profile_value("CCT_DASH_FRAME_LOCK"))


def announce_frame_lock():
    """One line at start while another site may frame the dash."""
    if FRAME_ANCESTORS != "'self'":
        print(f"cct-dash: CCT_DASH_FRAME_LOCK is not on: frame-ancestors {FRAME_ANCESTORS}", flush=True)


class H(BaseHTTPRequestHandler):
    timeout = 15  # #25 C7: the guard runs after the request line is read; a peer that connects and sends nothing held a thread forever

    def end_headers(self):
        """Every reply passes here (_emit, send_error, the hand-written ones): no browser may guess a type. Who may frame a page is said where the page is made (_emit, srv/embed.py,
        srv/cellframe.py, the preview plugin)."""
        if not any(h.lower().startswith(b"x-content-type-options:") for h in getattr(self, "_headers_buffer", ())):  # a reply that set it itself keeps one
            self.send_header("X-Content-Type-Options", "nosniff")
        super().end_headers()

    def _emit(self, code, ctype, body, cache=None, etag=False, extra=None, etag_over=None, own=True):
        """The one place a body leaves: gzip when the client accepts it and the body is text over GZIP_MIN (M19: 1.3 MB per page load, no compression at all; JSON shrinks ~10x),
        and, for the big polled payloads, an ETag over the PLAIN body with 304 on a match (the page sends If-None-Match itself, so Cache-Control stays no-store and nothing private
        lands in the browser's HTTP cache)."""
        if own and ctype.startswith("text/html") and "Content-Security-Policy" not in (extra or {}):
            extra = {**(extra or {}), "Content-Security-Policy": f"frame-ancestors {FRAME_ANCESTORS}"}  # no other site may frame the dash and lay its own buttons over it. Not on a plugin's raw answer (own=False)
        gz_pre, self._gz_pre = getattr(self, "_gz_pre", None), None  # taken and cleared here: it belongs to THIS response only (a connection is reused for later requests)
        tag = None
        known = getattr(self, "_full_tag", None)  # D9: _maybe_delta already hashed the full body
        if etag and code == 200:
            tag = known or (
                '"' + hashlib.sha1(body if etag_over is None else etag_over).hexdigest()[:20] + '"'
            )  # etag_over: the FULL body a delta response stands for
            if self.headers.get("If-None-Match") == tag:
                self.send_response(304)
                self.send_header("X-Server-Time", f"{time.time():.3f}")
                for hk, hv in (extra or {}).items():
                    self.send_header(hk, hv)
                self.send_header("ETag", tag)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
        enc = None
        if (
            len(body) >= GZIP_MIN
            and re.match(r"(application/json|text/)", ctype)
            and "gzip" in (self.headers.get("Accept-Encoding") or "")
        ):
            if gz_pre is not None and code == 200:  # D8: the page's gzip was made once at boot
                body = gz_pre
            else:
                body = _gz(body, known if known and etag and code == 200 and etag_over is None else None)  # the tag names the full body; a delta body is hashed
            enc = "gzip"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if enc:
            self.send_header("Content-Encoding", enc)
        self.send_header("Vary", "Accept-Encoding")
        if tag:
            self.send_header("ETag", tag)
            for hk, hv in (extra or {}).items():
                self.send_header(hk, hv)
            self.send_header(
                "X-Server-Time", f"{time.time():.3f}"
            )  # outside the body, so it never breaks an ETag match: the page corrects its clock with it
        else:
            for hk, hv in (extra or {}).items():  # e.g. /sw.js: Service-Worker-Allowed
                self.send_header(hk, hv)
        if cache:
            self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def _maybe_delta(self, obj, store, delta_fn, pre=None):
        """`pre`: (body, tag) of `obj` when the caller already has them (D9). The JSON body of `obj`, or (when the page sent X-Delta-Base: the ETag of a body `store` still holds, and the diff is under 60 % of the full size) only what changed. The ETag the
        response carries is always that of the FULL body (_etag_over), so the next poll still gets a 304 when nothing moved."""
        if pre is None:
            body = json.dumps(obj).encode()
            tag = '"' + hashlib.sha1(body).hexdigest()[:20] + '"'
        else:
            body, tag = pre
        self._full_tag = tag
        base = self.headers.get("X-Delta-Base")
        out = body
        with _STORE_LOCK:
            bobj = store.get(base) if base and base != tag else None
        if bobj is not None:
            db = json.dumps(
                delta_fn(bobj, obj)
            ).encode()  # the stored base is never mutated, so the diff runs outside the lock
            if len(db) < len(body) * 0.6:
                self._etag_over, out = body, db
                self._extra["X-Delta"] = "1"
        with _STORE_LOCK:
            store.pop(tag, None)
            store[tag] = obj
            while len(store) > SB_KEEP:
                store.pop(next(iter(store)), None)
        return out

    def _live_reply(self):
        """GET /api/chat/live?name=: Server-Sent Events with the reply as it is generated (flag CCT_DASH_LIVE_REPLY). 404 while the flag is off, 404 for an unknown or not-live agent, 429 when the
        remote-stream cap is used up (the page keeps its normal poll in all three cases)."""
        if not live_reply_on():
            return self._deny(404, "live reply is off")
        name = (urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("name") or [""])[0]
        src = live_reply_source(name) if (NAME_RE.fullmatch(name) or REMOTE_NAME_RE.fullmatch(name)) else None
        if not src:
            return self._deny(404, f"unknown or not running: {name!r}")
        remote = src[0] == "remote"
        if remote and not _LR_REMOTE.acquire(blocking=False):
            return self._deny(429, "too many live remote streams")
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("X-Accel-Buffering", "no")  # nginx (reverse proxy, buffering on by default) honours this per response
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

            def write(b):
                self.wfile.write(b)
                self.wfile.flush()

            try:
                live_reply_events(name, write, source=src)
            except (BrokenPipeError, ConnectionError, OSError):
                # silence is right: the browser closed the live stream
                pass
        finally:
            if remote:
                _LR_REMOTE.release()

    def _reply(self, code, obj):
        """One JSON reply: the status line, type, length and body (#25: five hand-copied blocks)."""
        self._emit(code, "application/json", json.dumps(obj).encode())

    def _deny(self, code, msg):
        self._reply(code, {"ok": False, "error": msg})

    def _guard(self, post, token_ok=None):
        """(True, "") if this request may read or change anything: same machine or one of the owner's own Tailscale devices, a host
        name that is this machine, and for POST also same-origin JSON. Blocks other LAN devices, CSRF and DNS rebinding.
        `token_ok`: the chat widget's own check in place of the page's token, which its page never gets (srv/embed.py)."""
        for h in ("X-Forwarded-For", "X-Real-IP", "Forwarded", "X-Forwarded-Host"):
            if self.headers.get(
                h, ""
            ):  # behind a reverse proxy every client looks like this machine: refuse rather than guess
                return (
                    False,
                    "refused: this request came through a proxy (chat/send/kill must reach the dashboard directly)",
                )
        mine = own_addrs()
        cip = self.client_address[0]
        why = local_user_refusal(self, cip, mine)
        if why:
            return False, why
        mode = peer_check_mode()
        hdr = self.headers.get("X-Cct-Peer", "")
        if mode != "off" and hdr:
            if cip in LOOPBACK_ADDRS:
                # nginx on host-b sets X-Cct-Peer to the real client; trusted only from a loopback socket
                bad, name, owner = peer_header_verdict(hdr, mine)
                peer_note(hdr.strip()[:64], name, owner, bool(bad))
                if bad:
                    who = f"{hdr.strip()[:64]}{f' ({name})' if name else ''}"
                    if mode == "enforce":
                        return False, f"only allowed from this machine or your own Tailscale devices ({bad}, you are {who})"
                    peer_log_once(("w", hdr), f"would reject {who} {bad}")
            else:
                with _PEER["lock"]:
                    _PEER["spoofed"][cip] = _PEER["spoofed"].get(cip, 0) + 1
                peer_log_once(("s", cip), f"ignored X-Cct-Peer {hdr[:64]!r} from non-loopback socket {cip}")
        if cip not in mine and not tailnet_owner_ok(cip):
            return (
                False,
                f"only allowed from this machine or your own Tailscale devices (you are {cip})",
            )
        host = self.headers.get("Host", "")
        hname = host.rsplit(":", 1)[0].strip("[]").lower()
        if not host_allowed(hname, mine):
            return False, f"unexpected Host {host!r}"
        if post:
            origin = self.headers.get("Origin", "")
            if origin and not origin_ok(origin, host):
                return False, f"cross-origin request refused ({origin})"
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return False, "content-type must be application/json"
            tok = self.headers.get("X-Dash", "")
            if not (token_ok() if token_ok else tok and hmac.compare_digest(
                tok, DASH_TOKEN
            )):  # #24 C1: the page's per-boot token, never a bare script's
                return False, "refused: missing or stale dashboard token (reload the page)"
        return True, ""

    def do_DELETE(self):
        if self.path.startswith("/api/v1/"):
            return apiv1.handle(self, "DELETE", self.path, BUILD)
        self.send_error(501, "Unsupported method ('DELETE')")  # as before: only /api/v1 takes DELETE

    def do_PATCH(self):
        if self.path.startswith("/api/v1/"):
            return apiv1.handle(self, "PATCH", self.path, BUILD)
        self.send_error(501, "Unsupported method ('PATCH')")

    def do_POST(self):
        if self.path.startswith("/api/v1/"):
            return apiv1.handle(self, "POST", self.path, BUILD)
        if self.path.startswith("/embed/"):
            return embed.post(self, sys.modules[__name__])
        if self.path not in (
            "/api/kill",
            "/api/send",
            "/api/model",
            "/api/rollback",
            "/api/answer-prompt",
            "/api/summarizer",
            "/api/favs",
            "/api/dock",
            "/api/client-error",
            "/api/prewake",
            "/api/wake-host",
            "/api/send-cancel",
            "/api/stop-list-repair",
            "/api/upload",
            "/api/transcribe",
            "/api/voice-send",
            "/api/voice-audio",
            "/api/speak",
            "/api/voice-prefs",
            "/api/answer",
            "/api/saved",
            "/api/afk",
            "/api/hidden",
            "/api/report-item",
            "/api/org-assign",
            "/api/needs-archive",
            "/api/cellview/ticket",
            "/api/push/state",
            "/api/push/subscribe",
            "/api/push/remove",
            "/api/push/test",
        ) and self.path not in PLUGINS.post:
            return self._deny(404, "not found")
        ok, why = self._guard(True)
        if ok and self.path.startswith("/api/push/"):  # behind the front the client must be named (the widget's check)
            why = embed.stranger(self, sys.modules[__name__])
            ok = not why
        if not ok:
            return self._deny(403, why)
        try:
            n = int(self.headers.get("Content-Length", "0"))
            limit = (
                voiceclient.VOICE_MAX * 4 // 3 + 4096
                if self.path in ("/api/transcribe", "/api/voice-send", "/api/voice-audio")
                else UPLOAD_MAX * 4 // 3 + 4096
                if self.path == "/api/upload"
                else 65536
                if self.path == "/api/answer"
                else SEND_BODY_MAX
                if self.path == "/api/send"
                else 16384
            )
            if n <= 0:
                return self._deny(400, "bad request body")
            if n > limit:
                return self._deny(
                    413,
                    f"image is larger than {UPLOAD_MAX // 1048576} MB"
                    if self.path == "/api/upload"
                    else "request body too large",
                )
            req = json.loads(self.rfile.read(n))
            apiv1.check_text(req)
            name = canon_host_name(str(req.get("name", "")))
            if isinstance(req.get("name"), str):
                req["name"] = name  # (the voice paths read it from the request)
        except (ValueError, TypeError, AttributeError, RecursionError):
            return self._deny(400, "bad request body")
        if self.path in (
            "/api/afk",
            "/api/report-item",
            "/api/answer",
            "/api/send",
            "/api/model",
            "/api/rollback",
            "/api/answer-prompt",
            "/api/voice-send",
            "/api/prewake",
            "/api/wake-host",
            "/api/send-cancel",
            "/api/stop-list-repair",
        ):
            human = browser_like(self.headers)
            device = browser_device(req, self.headers) if human else None
        try:
            if self.path == "/api/summarizer":
                code, res = set_summarizer(req.get("enabled"), req.get("interval_seconds"))
            elif self.path == "/api/dock":
                code, res = dock_set(req)
            elif self.path == "/api/send-cancel":
                code, res = send_cancel(str(req.get("id") or "")) if human else (403, {"ok": False, "error": "browser only"})
            elif self.path == "/api/stop-list-repair":
                code, res = norevive_repair(human)
            elif self.path == "/api/wake-host":
                code, res = wake_host(str(req.get("host") or "")) if human else (403, {"ok": False, "error": "browser only"})
            elif self.path == "/api/client-error":
                code, res = dasherr.client_error(req, browser_device(req, self.headers) if browser_like(self.headers) else "")
            elif self.path == "/api/prewake":
                code, res = prewake(req.get("name"), _wake_who(self, req, device)) if human else (403, {"ok": False, "error": "browser only"})
            elif self.path.startswith("/api/push/"):
                code, res = webpush.api(self.path, req, webpush.who(self, sys.modules[__name__]))
            elif self.path == "/api/favs":
                code, res = set_favs(
                    req.get("favs"),
                    req.get("active"),
                    f"{self.client_address[0]} {self.headers.get('Origin', '')} {self.headers.get('User-Agent', '')[:70]}",
                )
            elif self.path == "/api/upload":
                code, res = save_upload(name, req.get("data"))
                if code == 200 and browser_like(self.headers):  # a picture the human attached moves that chat up, sent or not (no `rc`: it is not a send for `cct human-log`)
                    _sendlog({"ts": int(time.time()), "name": name, "sender": browser_device(req, self.headers)["sender"], "reason": "upload"})
            elif self.path == "/api/transcribe":
                code, res = voiceclient.transcribe(
                    req.get("data"), req.get("mime"), preview=bool(req.get("preview"))
                )
            elif self.path == "/api/voice-send":
                code, res = voice_send(req, human, device)
            elif self.path == "/api/voice-audio":
                code, res = save_voice_audio(
                    name, req.get("clip"), req.get("seq"), bool(req.get("last")), req.get("data")
                )
            elif self.path == "/api/speak":
                code, res = voiceclient.speak(req.get("text"))
            elif self.path == "/api/voice-prefs":
                code, res = voiceprefs.save(req)
            elif self.path == "/api/hidden":
                code, res = set_hidden(req.get("mode"), req.get("key"))
            elif self.path == "/api/cellview/ticket":
                code, res = cellroutes.ticket(self, req, peer_check_mode())
            elif self.path == "/api/needs-archive":
                code, res = set_needs_archive(req.get("mode"), req.get("items"))
                if code == 200 and req.get("mode") == "archive" and browser_like(self.headers):
                    for it in req.get("items"):
                        if isinstance(it, dict):  # only a logged ask gets a row
                            _need_answered(str(it.get("fleet") or ""), str(it.get("item") or ""))
            elif self.path == "/api/org-assign":
                code, res = set_org_assign(req.get("fleet"), req.get("org"))
            elif self.path == "/api/afk":
                code, res = afk_api(req, human, device=device)
            elif self.path == "/api/saved":
                code, res = set_saved(req.get("mode"), req.get("id"))
            elif self.path == "/api/report-item":
                code, res = report_item_action(req, human, device=device)
            elif self.path == "/api/answer":
                code, res = answer_questions(req, human, asyncmode=True, device=device)
            elif self.path == "/api/answer-prompt":
                code, res = answer_prompt(req, human, device)
            elif self.path == "/api/model":
                code, res = model_switch(name, req.get("model"), human, device)
            elif self.path == "/api/rollback":
                code, res = rollback_apply(name, req.get("to"), req.get("why"), bool(req.get("wait_idle")), human)
            elif self.path == "/api/send":
                code, res = send_message(
                    name,
                    req.get("text"),
                    bool(req.get("now")),
                    human,
                    bool(req.get("park")),
                    asyncmode=True,
                    device=device,
                )
                if code < 300 and req.get("voice"):  # this text was dictated ('review before send'): its chat row gets the voice bubble
                    VNOTES.sent(name, req.get("voice"), req.get("text"))
            elif self.path == "/api/kill":
                code, res = kill_session(name)
            else:   # a plugin's route (core paths were all taken above); it answers ready-made JSON
                code, body = dashplugins.call(PLUGINS.post[self.path], sys.modules[__name__], self, req)
                _SP["t"] = 0.0
                return self._emit(code, "application/json", body, "no-store")
        except subprocess.TimeoutExpired:
            code, res = 504, {"ok": False, "error": "cct timed out"}
        _SP["t"] = (
            0.0  # a write happened: the memoised /api/state is stale, the client reloads it right after this reply
        )
        self._reply(code, res)

    def do_GET(self):
        self._extra = None
        self._etag_over = None
        self._gz_pre = None
        self._full_tag = None
        # D16: the URL is split ONCE. Every route below compares this exact path; it used to be a mix of startswith / split("?")[0] / urlsplit(...).path per branch (the URL was parsed up
        # to 20 times, and a prefix match served /api/statefoo as /api/state). Order no longer decides between /api/prompt and /api/prompts, /api/chat and /api/chat/live.
        path = urllib.parse.urlsplit(self.path).path
        if path.startswith("/api/v1/"):
            return apiv1.handle(self, "GET", self.path, BUILD)
        if (
            self.path != "/favicon.ico"
        ):  # every page and API read is private: the data names sessions, cwds, messages and chat
            ok, why = self._guard(False)
            if not ok:
                return self._deny(403, why)
        asked = None  # the asks this answer puts in front of the human (/api/state only)
        if path in ("/widget.js", "/embed", "/api/widget-apps") or path.startswith("/embed/"):
            return embed.get(self, sys.modules[__name__], path)
        if path == "/api/cellview/cell":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            return self._reply(200, cellroutes.cell((q.get("fleet") or [""])[0]))
        if path == "/cellview/frame":
            return cellroutes.frame(self)
        if path == "/cellview/ws":
            no = cellroutes.connect(self, peer_check_mode())
            return self._deny(*no) if no else None
        if path in ("/download", "/install.sh", "/install.ps1") or path.startswith("/download/"):
            return desktop_dl.serve(self, path)
        if path == "/api/fleet-repos":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            f = (q.get("fleet") or [""])[0]
            code, res = (
                (200, fleet_repos_view(f))
                if FLEET_NAME_RE.fullmatch(f)
                else (400, {"error": "bad fleet name"})
            )
            self._reply(code, res)
            return
        if path == "/api/tasks":
            body = json.dumps(tasks_view()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/api/roadmap-updates":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            f, item = (q.get("fleet") or [""])[0], (q.get("item") or [""])[0]
            code, res = (
                (200, roadmap_updates(f, item[:200]))
                if FLEET_NAME_RE.fullmatch(f) and item
                else (400, {"error": "need fleet and item"})
            )
            self._reply(code, res)
            return
        if path == "/api/fleet-history":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            f = (q.get("fleet") or [""])[0]
            code, res = (
                (200, history_view(f))
                if FLEET_NAME_RE.fullmatch(f)
                else (400, {"error": "bad fleet name"})
            )
            self._reply(code, res)
            return
        if path == "/api/voice-send-status":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            code, res = VOICESEND.status((q.get("id") or [""])[0])
            self._reply(code, res)
            return
        if path == "/api/send-status" or path == "/api/answer-status":
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            status_of = answer_status if path == "/api/answer-status" else send_status
            code, res = status_of((q.get("id") or [""])[0])
            self._reply(code, res)
            return
        if path == "/api/sessions":
            sd, gen = stable_sessions(data())
            self._extra = {"X-Generated": str(gen if gen is not None else "")}
            body, ctype = self._maybe_delta(sd, _SS, lambda o, n: sessions_delta(o, n, self.headers.get("X-Delta-V") == "2")), "application/json"
        elif re.fullmatch(r"/fonts/[A-Za-z0-9._-]+\.(woff2|txt)", path):
            fp = os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "fonts",
                os.path.basename(path),
            )
            if not os.path.isfile(fp):
                return self._deny(404, "not found")
            body = _font_bytes(fp)
            ctype = "font/woff2" if fp.endswith(".woff2") else "text/plain; charset=utf-8"
        elif re.fullmatch(r"/fleet-icons/[a-z0-9][a-z0-9._-]{0,79}\.svg", path):
            fp = os.path.join(FLEET_ICON_DIR, os.path.basename(path))
            if not os.path.isfile(fp):
                return self._deny(404, "no such icon")
            with open(fp, "rb") as fh:
                body = fh.read()
            ctype = "image/svg+xml"
        elif re.fullmatch(r"/screens/[a-z0-9][a-z0-9-]{0,39}/[a-z0-9][a-z0-9._-]{0,39}\.(?:html|js|css|json)", path):
            fp = os.path.join(SCREENS_DIR, path.split("/")[2], os.path.basename(path))
            if not os.path.isfile(fp) or not os.path.realpath(fp).startswith(os.path.realpath(SCREENS_DIR) + os.sep):
                return self._deny(404, "no such screen file")
            with open(fp, "rb") as fh:
                body = fh.read()
            ctype = SCREEN_TYPES[fp.rsplit(".", 1)[1]]
        elif path == "/api/fleet-icons":
            body, ctype = json.dumps({"icons": fleet_icon_names()}).encode(), "application/json"
        elif path == "/api/groups":
            body, ctype = json.dumps({"generated": time.time(), **dashgroups.build(sys.modules[__name__])}).encode(), "application/json"
        elif path == "/groupsview.js":
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "groupsview.js"), "rb") as fh:
                return self._emit(200, "text/javascript; charset=utf-8", fh.read(), "no-cache")
        elif path == "/api/prompts":
            pv = prompts_view()  # age_s ticks every second: the wire leaves it out (the page counts the wait from `since`) so an unchanged list keeps its ETag and answers 304
            pv = {**pv, "rows": [{k: v for k, v in r.items() if not (k == "age_s" and isinstance(r.get("since"), (int, float)))} for r in pv["rows"]]}
            body, ctype = json.dumps(pv).encode(), "application/json"
        elif path == "/api/draft":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            nm = (q.get("name") or [""])[0]
            body, ctype = (
                json.dumps(
                    {"ok": True, "draft": read_draft(nm) if nm in tmux_sessions() else None}
                ).encode(),
                "application/json",
            )
        elif path == "/api/favs":
            code, res = get_favs()
            body, ctype = json.dumps(res).encode(), "application/json"
        elif path == "/api/failed-sends":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            body, ctype = json.dumps({"items": failed_sends_view((q.get("name") or [""])[0])}).encode(), "application/json"
        elif path == "/api/dock":
            body, ctype = json.dumps(dock_payload()).encode(), "application/json"
        elif path == "/api/rollback":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            code, res = rollback_preview(canon_host_name((q.get("name") or [""])[0]), (q.get("to") or [""])[0], (q.get("turns") or [""])[0])
            body, ctype = json.dumps(res).encode(), "application/json"
            if code != 200:
                return self._deny(code, res.get("error", "error"))
        elif path == "/api/chat/live":
            return self._live_reply()
        elif path == "/api/chat-search":
            code, res = chat_search((urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("q") or [""])[0])
            body, ctype = json.dumps(res).encode(), "application/json"
            if code != 200:
                return self._deny(code, res["error"])
        elif path == "/api/chats":   # tiling: one request for N chats (see chat_batch); ?q=[[name,since,limit],...]&wait=25
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                its = [(str(x[0]), str(x[1] or ""), int(x[2] or 0)) for x in json.loads((q.get("q") or ["[]"])[0]) if x and x[0]]
            except (ValueError, TypeError, IndexError, KeyError):
                return self._deny(400, "bad q")
            try:
                wt = max(0.0, min(float((q.get("wait") or ["0"])[0] or 0), CHAT_HOLD_MAX_S))
            except ValueError:
                wt = 0.0
            res = chat_batch(its, wt, gone=lambda: client_gone(self.connection))
            for n, r in list(res.items()):
                if r.get("items"):
                    res[n] = {**r, "items": VNOTES.annotate(r.get("name") or n, r["items"])}
            body, ctype = json.dumps({"chats": res}).encode(), "application/json"
        elif path == "/api/chat":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                anc = float((q.get("anchor") or [""])[0] or 0) or None
            except ValueError:
                anc = None
            try:
                lim = int((q.get("limit") or ["0"])[0] or 0)
            except ValueError:
                lim = 0
            if (q.get("first") or [""])[0] == "1":
                lim = CHAT_LIMIT_FIRST
            try:
                wt = max(0.0, min(float((q.get("wait") or ["0"])[0] or 0), CHAT_HOLD_MAX_S))
            except ValueError:
                wt = 0.0
            code, res = chat_payload_wait(
                (q.get("name") or [""])[0],
                (q.get("view") or [""])[0],
                (q.get("since") or [""])[0],
                anc,
                lim,
                wt,
                gone=lambda: client_gone(self.connection),
                pushed=(q.get("es") or [""])[0] == "1",
            )
            if code == 200 and res.get("items"):
                res = {**res, "items": VNOTES.annotate(res.get("name") or (q.get("name") or [""])[0], res["items"])}
            body, ctype = json.dumps(res).encode(), "application/json"
            if code != 200:
                return self._deny(code, res.get("error", "error"))
        elif path == "/api/inbox/file":
            return self._review_file()
        elif path == "/api/saved":
            body, ctype = json.dumps(saved_view()).encode(), "application/json"
        elif path == "/api/inbox/history":
            body, ctype = json.dumps(inbox_history(time.time())).encode(), "application/json"
        elif path == "/api/peek":
            code, res = peek_text(
                urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("name", [""])[0]
            )
            body, ctype = json.dumps(res).encode(), "application/json"
        elif path == "/api/nudges":
            recs = []
            try:
                with open(NUDGE_LOG, errors="replace") as fh:
                    for x in fh.readlines()[-100:]:
                        try:
                            recs.append(json.loads(x)) if x.strip() else None
                        except ValueError:
                            pass  # one torn line must not empty the list
            except OSError:
                pass
            body, ctype = (
                json.dumps({"enabled": nudge_enabled(), "nudges": recs[::-1]}).encode(),
                "application/json",
            )
        elif path == "/api/timeline":
            body, ctype = json.dumps(timeline_payload(time.time())).encode(), "application/json"
        elif path == "/api/state":
            VIEW["t"] = time.time()
            try:
                note_viewer(max(0, min(int(self.headers.get("X-Viewer-Idle") or 0), 86400)))
            except ValueError:
                # silence is right: a bad X-Viewer-Idle header counts as no idle report
                pass
            if "fast=1" in self.path:
                VIEW["fast_t"] = VIEW["t"]
            st, extra, pre = _state_body(cold_payload() if self.headers.get("X-State-Cold") == "1" else state_payload())
            self._extra = dict(extra, **{"Server-Timing": server_timing_header()})  # the poller's own tick and the payload's generation time change every poll: they ride in headers, outside the body, so it never breaks an ETag match
            body, ctype = self._maybe_delta(st, _SB, state_delta, pre), "application/json"
            asked = _asks_tried(self.headers, st)
        elif path == "/api/img":  # a chat thumbnail / lightbox image (an upload named in a message). Wants the page's token (the page fetches it as a blob), like the voice notes
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if not hmac.compare_digest(self.headers.get("X-Dash", ""), DASH_TOKEN):
                return self._deny(403, "refused: missing or stale dashboard token (reload the page)")
            got = chat_image((q.get("f") or [""])[0], (q.get("host") or [""])[0])
            if not got:
                return self._deny(404, "no such image")
            body, ctype = got
        elif path == "/api/voice-note":  # one file of a kept voice note (the chat's voice bubble). Wants the page's token: a bare link does not play
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if not hmac.compare_digest(self.headers.get("X-Dash", ""), DASH_TOKEN):
                return self._deny(403, "refused: missing or stale dashboard token (reload the page)")
            try:
                got = VNOTES.read((q.get("clip") or [""])[0], int((q.get("part") or ["0"])[0]))
            except ValueError:
                got = None
            if not got:
                return self._deny(404, "no such voice note")
            body, ctype = got
        elif path == "/api/voice":
            body, ctype = json.dumps({**voiceclient.status(), **voiceprefs.load()}).encode(), "application/json"
        elif path == "/api/logs":
            snap = dashlogs.snapshot_nowait()
            if (
                _LOGS_BODY.get("snap") is not snap
            ):  # the snapshot is memoized: encode its 1.2 MB of JSON once per snapshot, not once per request
                _LOGS_BODY.update(snap=snap, body=json.dumps(snap).encode())
            body, ctype = _LOGS_BODY["body"], "application/json"
        elif path == "/api/profile-file":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            fp, fh = (q.get("path") or [""])[0], (q.get("host") or [""])[0]
            pv = profiles_view(rebuild=False)
            ent = next((h for h in pv["hosts"] if h["host"] == fh), None) if fh else pv["hosts"][0]
            if ent is None or not ent["ok"]:
                res = {"error": "unknown or unreachable host"}
            elif ent["local"]:
                res = dashprofiles.file_view(fp, ent["data"]["paths"])
            else:
                res = _prof_remote(fh, "file", fp)
            body, ctype = json.dumps(res).encode(), "application/json"
        elif path == "/api/machines":
            body, ctype = json.dumps(machines_view()).encode(), "application/json"
        elif path == "/api/profiles":
            pv = profiles_view()
            body, ctype = json.dumps({"hosts": [{**h, "data": ({k: v for k, v in h["data"].items() if k != "paths"} if h["data"] else None)} for h in pv["hosts"]]}).encode(), "application/json"
        elif path == "/api/templates":
            body, ctype = json.dumps(templates_view()).encode(), "application/json"
        elif path == "/api/prompt":
            path_, text = agent_prompt()
            body = json.dumps({"path": path_, "text": text}).encode()
            ctype = "application/json"
        elif path == "/api/master-state":
            body, ctype = json.dumps(master_state(time.time())).encode(), "application/json"
        elif path == "/api/disk" and "part=orgs" in (urllib.parse.urlsplit(self.path).query or ""):
            body, ctype = json.dumps(disk_orgs_slim(time.time())).encode(), "application/json"  # the Org panel's 'Disk:' line: what it shows and nothing that ticks, so the body (and its ETag) only changes when a disk pass finishes
        elif path == "/api/disk":
            _PROC_VIEWED[0] = time.time()
            body, ctype = json.dumps({**disk_view(time.time(), (CACHE.get("data") or {}).get("rows")), "proc": proc_view(time.time())}).encode(), "application/json"
        elif path == "/state":
            body, ctype = state_page().encode(), "text/html; charset=utf-8"
        elif RAW_PATH_RE.fullmatch(path):
            m = RAW_PATH_RE.fullmatch(path)
            fleet = urllib.parse.unquote(m.group(1))
            hit = raw_report(fleet, time.time()) if FLEET_NAME_RE.fullmatch(fleet) else None
            if hit is None:
                self.send_error(404, "no fleet report for that fleet")
                return
            if m.group(2) == ".json":
                body, ctype = (
                    json.dumps(hit[0], indent=2, ensure_ascii=False).encode(),
                    "application/json; charset=utf-8",
                )
            else:
                body, ctype = (
                    raw_report_page(fleet, hit[0], hit[1]).encode(),
                    "text/html; charset=utf-8",
                )
        elif path in ("/", "/index.html") or SPA_PATH_RE.fullmatch(
            path
        ):
            body, self._gz_pre = page_bytes()
            ctype = "text/html; charset=utf-8"  # SPA fallback: a direct visit or refresh of /fleet/x, /org/x, /agent/x, a tab path or /view/... loads the app, which routes off location.pathname
        elif path in ASSETS:  # the page's big <style>/<script>, named by their content hash: immutable, nothing per boot or private in them
            ctype, body, self._gz_pre = ASSETS[path]
            return self._emit(200, ctype, body, ASSET_CACHE)
        elif path == "/manifest.webmanifest":
            return self._emit(200, "application/manifest+json", PWA_MANIFEST, "no-cache")
        elif path == "/sw.js":
            return self._emit(200, "text/javascript; charset=utf-8", sw_body(), "no-cache", extra={"Service-Worker-Allowed": "/"})
        elif path in PWA_ICONS or path == APPLE_ICON:
            with open(os.path.join(PWA_DIR, os.path.basename(path)), "rb") as fh:
                return self._emit(200, "image/png", fh.read(), "public, max-age=86400")
        elif path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        elif path in PLUGINS.get:
            code, body = dashplugins.call(PLUGINS.get[path], sys.modules[__name__], self)
            return self._emit(code, "application/json", body, "no-store")
        elif any(path.startswith(k) for k in PLUGINS.raw):  # a plugin's raw prefix (its own bytes and headers, e.g. the preview proxy)
            key = next(k for k in PLUGINS.raw if path.startswith(k))
            code, ctype, body, hdrs = dashplugins.call_raw(PLUGINS.raw[key], sys.modules[__name__], self, self.path[len(key):])
            return self._emit(code, ctype, body, "no-store", extra=hdrs, own=False)
        else:
            self.send_error(404)
            return
        try:
            self._emit(
                200,
                ctype,
                body,
                "public, max-age=604800" if ctype.startswith("font/") else "public, max-age=3600" if ctype == "image/svg+xml" else "no-store",
                etag=path in ("/api/state", "/api/sessions", "/api/prompts", "/api/dock", "/api/favs", "/api/disk"),
                extra=getattr(self, "_extra", None),
                etag_over=getattr(self, "_etag_over", None),
            )
        except OSError:  # the page went away: not sent, the next poll tries again
            _asks_sent(asked, False)
            raise
        _asks_sent(asked, True)

    def _review_file(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        rid = (q.get("id") or [""])[0]
        rec = load_inbox_store().get(rid) or load_saved().get(rid)
        try:
            k = int((q.get("i") or ["0"])[0])
        except ValueError:
            k = -1
        if not rec or rec.get("kind") != "review":
            return self._deny(404, "no such review item")
        rel = (q.get("rel") or [""])[0]
        if rec.get("host"):   # the file is on the other host: fetched read-only over ssh, rendered like a local one
            body, kind, ctype, err = review_remote_get(rec, k, rel)
            if err:
                return self._deny(404, err)
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        path, kind, ctype, cap, err = review_rel(rec, k, rel) if rel else review_file(rec, k)
        if err:
            return self._deny(404, err)
        size = os.path.getsize(path)
        start, end, code = 0, size - 1, 200
        m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range", ""))
        if m and kind == "video" and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(size - 1, int(m.group(2))) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            code = 206
        if kind in ("md", "txt"):
            end = min(end, cap - 1)
        elif size > cap or start > end:
            return self._deny(
                413 if size > cap else 416, "too large to preview" if size > cap else "bad range"
            )
        with open(path, "rb") as fh:
            fh.seek(start)
            body = fh.read(end - start + 1)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Accept-Ranges", "bytes")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    if "--once" in sys.argv:
        print(json.dumps(collect(), indent=1))
        sys.exit(0)
    dashlogs.STATE_RING = RING
    SNAP_ON = (
        PRODUCTION or "CCT_DASH_SNAPSHOTS" in os.environ
    )  # test instances (other ports) never write the real store
    threading.Thread(target=poller, daemon=True).start()
    threading.Thread(target=remote_loop, daemon=True).start()
    threading.Thread(target=nudger, daemon=True).start()
    threading.Thread(target=state_warmer, daemon=True, name="state-warmer").start()
    convindex.start_thread(CONV_INDEX, conv_paths)
    _sendq_resume()  # before any listener: no send may come ahead of what the last process had accepted
    threading.Thread(target=VOICESEND.resume, daemon=True).start()
    threading.Thread(
        target=lambda: (time.sleep(5), dashlogs.snapshot_nowait()), daemon=True, name="logs-prewarm"
    ).start()  # the first Logs tab open finds it built
    # private by construction: loopback, plus this node's Tailscale address only with CCT_DASH_TAILNET=1; never 0.0.0.0
    extra = os.environ.get("CCT_DASH_BIND")  # test override: any value = loopback only, no background walks
    private_state_dirs()
    announce_local_check()
    announce_frame_lock()
    srv = QuietServer(("127.0.0.1", PORT), H)
    print(f"cct-dash on http://127.0.0.1:{PORT}", flush=True)

    def serve_tailnet():
        while True:  # Tailscale may come up after this service does
            ip = (ts_self() or {}).get("ip4")
            if ip:
                try:
                    t = QuietServer((ip, PORT), H)
                except OSError:
                    t = None
                if t:
                    print(f"cct-dash on http://{ip}:{PORT}", flush=True)
                    t.serve_forever()
            _TS["self"] = (0, None)  # re-read tailscale status next round
            time.sleep(10)

    if extra is None:
        if srv_listen.tailnet():
            threading.Thread(target=serve_tailnet, daemon=True).start()
        else:
            print("cct-dash: loopback only (CCT_DASH_TAILNET=1 also listens on this node's Tailscale address)", flush=True)
        threading.Thread(target=webpush.loop, daemon=True, name="web-push").start()  # idle unless CCT_PUSH=1
        if os.environ.get("CCT_DASH_DISK_WALK", "1") != "0":
            threading.Thread(target=disk_loop, daemon=True, name="disk-walk").start()
        if os.environ.get("CCT_DASH_PROC_SAMPLE", "1") != "0":
            threading.Thread(target=proc_loop, daemon=True, name="proc-sample").start()
            if os.environ.get("CCT_DASH_PROC_REMOTE", "1") != "0":
                threading.Thread(target=proc_remote_loop, daemon=True, name="proc-remote").start()
    page_bytes()  # D8: encode and compress the page now, not inside the first page load
    srv.serve_forever()
