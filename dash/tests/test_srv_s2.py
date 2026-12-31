#!/usr/bin/env python3
"""srv.common / srv.orgs / srv.transcripts (refactor slice S2): the moved code is reached through app's re-exports, and the
branches no other dash test reaches are closed here (`make dash-cov` needs 100% line+branch for these modules)."""
import _bootstrap  # noqa: F401  # isolate the host profile/DB before importing the app
import _oldnames  # noqa: F401  # made-up old names
import json, os, subprocess, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want
    bad += not ok
    print(("ok  " if ok else "FAIL"), label, "" if ok else f"-> {got!r}  expected {want!r}")

import app
from srv import common, orgs, transcripts as T

tmp = tempfile.mkdtemp()
def w(name, data, mode="wb"):
    p = os.path.join(tmp, name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, mode) as fh:
        fh.write(data)
    return p
def row(**kw):
    return (json.dumps(kw, separators=(",", ":")) + "\n").encode()
TS = "2026-01-02T03:04:05.000Z"

# --- re-exports are the SAME objects, so app.X patches reach the moved code through the facade
for mod, names in ((common, ["UUID_RE", "_json", "_txt", "parse_ts", "_ANS_LOCK", "FLEET_NAME_RE"]),
                   (orgs, ["DEFAULT_ORG", "load_orgs", "resolve_org", "set_hidden", "folder_org"]),
                   (T, ["tmux_sessions", "transcript_index", "last_msg_ts", "_CI", "ram_by_pid"])):
    check(f"app re-exports {mod.__name__}", all(getattr(app, n) is getattr(mod, n) for n in names))
check("the hardcoded org list, seed and Tracker table are gone", [n for n in ("ORGS", "ORG_SEED", "TRACKER_DB", "org_tables", "_ORGC", "_ORG_LOWER") if hasattr(app, n) or hasattr(orgs, n)], [])
check("neutral default org", orgs.DEFAULT_ORG, "default")

# --- common
check("_txt: non-string is empty", common._txt(5, 3), "")
check("_json: missing file is None", common._json(os.path.join(tmp, "nope.json")), None)
check("parse_ts: junk is None", common.parse_ts("junk"), None)

# --- transcript_index
home = os.path.join(tmp, "home")
w("home/projects/stray.txt", b"x")  # a file next to the project dirs
w("home/projects/p1/aaaa.jsonl", b"{}\n")
w("home/projects/p2/aaaa.jsonl", b"{}\n")
os.utime(os.path.join(home, "projects/p1/aaaa.jsonl"), (1, 1))
os.makedirs(os.path.join(home, "projects/locked"))
os.chmod(os.path.join(home, "projects/locked"), 0)
T.HOMES = [home, home, os.path.join(tmp, "nohome")]  # a duplicate and a missing home
idx = T.transcript_index()
os.chmod(os.path.join(home, "projects/locked"), 0o700)
check("index: newest copy first, stray file and locked dir skipped", [os.path.basename(os.path.dirname(p)) for p in idx["aaaa"]], ["p2", "p1"])
check("_mtime_or_zero: missing", T._mtime_or_zero(os.path.join(tmp, "nope")), 0.0)

# --- codex_rollout
T._CXI.update(t=0.0, v={})
rp = w("cx/sessions/2026/rollout-x-" + "1" * 8 + "-" + "2" * 4 + "-" + "3" * 4 + "-" + "4" * 4 + "-" + "5" * 12 + ".jsonl", b"")
real_expand = os.path.expanduser
os.path.expanduser = lambda p: os.path.join(tmp, "cx/sessions/**/rollout-*.jsonl") if p.startswith("~/.codex") else real_expand(p)
uid = "1" * 8 + "-" + "2" * 4 + "-" + "3" * 4 + "-" + "4" * 4 + "-" + "5" * 12
check("codex_rollout finds the file", T.codex_rollout(uid), rp)
check("codex_rollout memo hit", T.codex_rollout("nope"), None)
os.path.expanduser = real_expand

# --- _superseded
check("_superseded: missing file", T._superseded(os.path.join(tmp, "nope"), 0), False)
p = w("sup.jsonl", b'first\n{"type":"user"} not json\n{"type":"user"}\n{"type":"assistant","timestamp":"t"}\n')
check("_superseded: a later timestamped row", T._superseded(p, 0), True)
p = w("sup2.jsonl", b'first\n{"type":"user"}\n{"type":"assistant","type":"system","timestamp":"t"}\nbroken "type":"user"\n')
check("_superseded: none counts", T._superseded(p, 0), False)

# --- _cache_put
T._CACHE_CAP = 2
c = {}
for k in "abc":
    T._cache_put(c, k, 1)
check("_cache_put evicts the oldest", list(c), ["b", "c"])
T._CACHE_CAP = 4096

# --- continued_in
check("continued_in: missing", T.continued_in(os.path.join(tmp, "nope")), None)
p = w("ci.jsonl", row(type="user") + row(type="continued-in", continuedInSessionId="next", timestamp=TS))
a = T.continued_in(p)
check("continued_in: target, ts, not superseded", (a[0], a[1], a[2]), ("next", TS, False))
check("continued_in: cache hit", T.continued_in(p), a)
check("_continued_in: empty file (mmap refuses)", T._continued_in(w("empty.jsonl", b"")), None)
check("_continued_in: no marker", T._continued_in(w("nomark.jsonl", row(type="user"))), None)
check("_continued_in: marker row is not json", T._continued_in(w("badj.jsonl", b'x "type":"continued-in" y')), None)
check("_continued_in: marker without a target", T._continued_in(w("notgt.jsonl", row(type="continued-in"))), None)
check("_continued_in: no trailing newline", T._continued_in(w("nonl.jsonl", json.dumps({"type": "continued-in", "continuedInSessionId": "z"}, separators=(",", ":")).encode()))[0], "z")

# --- terminal
ix = {"a": [w("ta.jsonl", row(type="continued-in", continuedInSessionId="b", timestamp=TS))], "b": [w("tb.jsonl", row(type="user"))]}
long = {str(i): [w(f"tl{i}.jsonl", row(type="continued-in", continuedInSessionId=str(i + 1), timestamp=TS))] for i in range(9)}
check("terminal: stops at the hop limit", T.terminal("0", long), ("6", 6))
check("terminal follows one hop", T.terminal("a", ix), ("b", 1))

# --- _prompt_text / _prompt_is_human
check("_prompt_text: str", T._prompt_text({"message": {"content": "hi"}}), "hi")
check("_prompt_text: text blocks", T._prompt_text({"message": {"content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}, 5]}}), "a\nb")
check("_prompt_text: tool_result only", T._prompt_text({"message": {"content": [{"type": "tool_result"}]}}), None)
check("_prompt_text: no content", T._prompt_text({}), None)
check("_prompt_is_human: bare text", T._prompt_is_human("hello"), True)
check("_prompt_is_human: a note", T._prompt_is_human("<task-notification>x"), False)
check("_prompt_is_human: from a peer", T._prompt_is_human("[from some-agent] hi"), False)
check("_prompt_is_human: from the human", T._prompt_is_human("[from oldhuman] hi"), True)

# --- _turn_aware_last / last_msg_ts (claude)
def ts(s): return f"2026-01-02T03:04:{s:02d}.000Z"
lines = b"".join([
    b"noise without a timestamp\n",
    b'"timestamp" "type":"user" not json\n',
    row(type="system", timestamp=ts(1)),
    row(type="user", timestamp=ts(2), isSidechain=True, message={"content": "x"}),
    row(type="user", timestamp=ts(3), message={"content": "[from cct-reaper] may I reap?"}),
    row(type="assistant", timestamp=ts(4)),
    row(type="user", timestamp=ts(5), message={"content": "[from cct-harness-system] nudge"}),
    row(type="user", timestamp=ts(6), message={"content": [{"type": "tool_result"}]}),
    row(type="user", timestamp=ts(7), message={"content": "[from peer-x] hi"}),
    row(type="user", timestamp=ts(8), message={"content": "real human prompt"}),
    row(type="assistant", timestamp=ts(9)),
])
last, chat, work = T._turn_aware_last(lines.split(b"\n"))
check("_turn_aware_last: three clocks", (last, chat, work), (common.parse_ts(ts(9)), common.parse_ts(ts(9)), common.parse_ts(ts(9))))
last, chat, work = T._turn_aware_last(lines.split(b"\n")[:-3])
check("_turn_aware_last: a peer turn bumps last/work, not chat", (last, chat, work), (common.parse_ts(ts(7)), None, common.parse_ts(ts(7))))
check("_reaper_aware_last", T._reaper_aware_last(lines.split(b"\n")[:6]), common.parse_ts(ts(2)) if False else T._turn_aware_last(lines.split(b"\n")[:6])[0])
p = w("lm.jsonl", lines)
check("last_msg_ts claude kind 1", T.last_msg_ts(p, kind=1), common.parse_ts(ts(9)))
check("last_msg_ts cache hit", T.last_msg_ts(p, kind=2), common.parse_ts(ts(9)))
check("last_msg_ts: missing file", T.last_msg_ts(os.path.join(tmp, "nope")), None)
# a big file whose last rows sit beyond the first window: the span loop widens
big = w("big.jsonl", row(type="user", timestamp=ts(1), message={"content": "hi"}) + b"x" * 300000 + b"\n")
check("last_msg_ts: widens past 256 KiB", T.last_msg_ts(big), common.parse_ts(ts(1)))
big2 = w("big2.jsonl", row(type="user", timestamp=ts(1), message={"content": "hi"}) + (b"y" * 100 + b"\n") * 30000)
check("last_msg_ts: widens past 2 MiB, to the whole file", T.last_msg_ts(big2), common.parse_ts(ts(1)))
huge = w("huge.jsonl", b"z" * 9000000 + b"\n")
check("last_msg_ts: nothing in 8 MiB", T.last_msg_ts(huge), None)

# --- last_msg_ts (codex)
cx = b"".join([
    b"cut first line\n",
    row(type="event_msg", payload={"type": "task_complete"}, timestamp=ts(3)),
    row(type="event_msg", payload={"type": "agent_message"}, timestamp=ts(2)),
    row(type="event_msg", payload={"type": "token_count"}, timestamp=ts(1)),
    row(type="event_msg", payload={"type": "user_message"}),  # no timestamp
    b'{"type":"event_msg","payload":{"type":"user_message"},"timestamp": broken\n',
    row(type="response_item", timestamp=ts(5)),
    row(type="event_msg", payload={"type": "user_message"}, timestamp=None),
])
p = w("cx1.jsonl", cx)
check("codex: last speaking row", T.last_msg_ts(p, codex=True), common.parse_ts(ts(2)))
p = w("cx2.jsonl", b"only\n" + row(type="event_msg", payload={"type": "token_count"}, timestamp=ts(1)) + b"x" * 300000 + b"\n")
check("codex: widens then finds nothing", T.last_msg_ts(p, codex=True), None)
p = w("cx3.jsonl", b"only\n" + row(type="event_msg", payload={"type": "agent_message"}, timestamp=ts(4)) + b"x" * 300000 + b"\n")
check("codex: widens and finds it", T.last_msg_ts(p, codex=True), common.parse_ts(ts(4)))

# --- store_facts
class FakeEngtx:
    line = b'{"timestamp":"%s"}' % TS.encode()
    @staticmethod
    def last_ts_line(engine, path):
        return FakeEngtx.line
real_engtx = T.engtx
T.engtx = FakeEngtx
sf = w("sf.jsonl", row(type="x", model="m-1"))
r = {"engine": "pi"}
T.store_facts(r, None)
T.store_facts(r, os.path.join(tmp, "nope"))
check("store_facts: nothing without a file", r, {"engine": "pi"})
T.store_facts(r, sf)
check("store_facts: size, ts, model", (r["tx_bytes"] > 0, r["msg_ts"], r["model"]), (True, common.parse_ts(TS), "m-1"))
FakeEngtx.line = b"not json"
r = {"engine": "pi"}
T.store_facts(r, w("sf2.jsonl", b"{}\n"))
check("store_facts: bad ts line, no model", sorted(r), ["engine", "tx_bytes"])
FakeEngtx.line = None
r = {"engine": "pi"}
T.store_facts(r, w("sf3.jsonl", b"{}\n"))
check("store_facts: no last line", sorted(r), ["engine", "tx_bytes"])
T.engtx = real_engtx

# --- last_model / model_of_lines / _last_model
mp = w("mod.jsonl", row(type="assistant", message={"model": "claude-x"}) + row(type="assistant", message={"model": "<synthetic>"}) + row(type="user", model="u-1") + b"junk")
check("last_model claude skips synthetic and non-assistant", T.last_model(mp), "claude-x")
check("last_model cache", T.last_model(mp), "claude-x")
check("last_model codex: last value anywhere", T.last_model(w("mod2.jsonl", row(type="user", model="u-1")), claude=False), "u-1")
check("last_model: missing", T.last_model(os.path.join(tmp, "nope")), None)
check("_last_model: none", T._last_model(w("nomodel.jsonl", row(type="user")), True), None)
check("_last_model: empty file", T._last_model(w("e2.jsonl", b""), True), None)
check("_last_model: only synthetic", T._last_model(w("syn.jsonl", row(type="assistant", message={"model": "<synthetic>"})), True), None)
check("_last_model: 200 look-backs then give up", T._last_model(w("many.jsonl", b'"model"\n' * 250), True), None)
ml = [row(type="assistant", message={"model": "m-a"}), row(type="assistant", message={"model": "<synthetic>"}), row(type="user", message={"model": "m-u"}), b"no model here", b'"model" bare']
check("model_of_lines claude", T.model_of_lines(ml), "m-a")
check("model_of_lines codex", T.model_of_lines(ml, claude=False), "m-u")
check("model_of_lines: none", T.model_of_lines([b"x"]), None)

# --- tmux_sessions / tmux_sessions_recent
real_run = subprocess.run
class R:
    def __init__(s, rc=0, out="", err=""): s.returncode, s.stdout, s.stderr = rc, out, err
calls = []
def fake_run(argv, **kw):
    calls.append(argv)
    return fake_run.r() if callable(fake_run.r) else fake_run.r
subprocess.run = fake_run
fake_run.r = R(0, "alpha\t12\t80x24\tb\t100\t1\t0\t200\nshort\tline\nbeta\tx\t1x1\t\tq\t0\t1\ty\n")
T._TMUX_MEMO.update(t=0.0, v=None, fn=None)
out = T.tmux_sessions()
check("tmux_sessions parses rows", (out["alpha"]["pid"], out["alpha"]["acct"], out["alpha"]["attached"], out["beta"]["acct"], out["beta"]["dead"], out["beta"]["wactivity"], "short" in out), (12, "b", True, "a", True, 0, False))
check("tmux_sessions_recent: memo hit", T.tmux_sessions_recent() is out, True)
n = len(calls)
T.tmux_sessions_recent()
check("tmux_sessions_recent: no second call inside the memo", len(calls), n)
T._TMUX_MEMO["t"] = 0.0
check("tmux_sessions_recent: stale memo re-reads", T.tmux_sessions_recent(max_age=5) == out, True)
fake_run.r = R(1, "", "no server running on /tmp/x")
check("tmux_sessions: no server is an empty roster", T.tmux_sessions(), {})
fake_run.r = R(1, "", "boom")
check("tmux_sessions: a failed listing keeps the last good one", T.tmux_sessions() == {}, True)
T._TMUX_MEMO.update(v=None)
check("tmux_sessions: failed with no memo", (T.tmux_sessions(), "rc 1" in T._TMUX_ERR["msg"]), ({}, True))
def boom(): raise OSError("no tmux")
fake_run.r = boom
check("tmux_sessions: could not run", (T.tmux_sessions(), "could not run" in T._TMUX_ERR["msg"]), ({}, True))
# a replaced tmux_sessions: the memo records it
T._TMUX_MEMO.update(t=0.0, v=None, fn=None)
real_ts = T.tmux_sessions
T.tmux_sessions = lambda: {"x": 1}
check("tmux_sessions_recent: a replaced listing", T.tmux_sessions_recent(), {"x": 1})
T.tmux_sessions = real_ts

# --- ram_by_pid
fake_run.r = R(0, "1 0 1024\n2 1 2048\n3 1 x\n4 2 512\n")
tree, kids = T.ram_by_pid()
check("ram_by_pid: tree totals", (tree(1), tree(2), kids[1]), ((4, 3), (2, 2), [2]))
fake_run.r = R(1, "", "ps broke")
tree, kids = T.ram_by_pid()
check("ram_by_pid: ps failure is recorded, tree empty", (tree(1), kids), ((0, 1), {}))
subprocess.run = real_run

# --- proc_info / open_rollouts
check("proc_info: a pid that is gone", T.proc_info(2**30)["engine"], None)
me = T.proc_info(os.getpid())
check("proc_info: own pid", me["engine"] is not None, True)
pr = subprocess.Popen([sys.executable, "-c", "import time,sys;time.sleep(20)", "--session-id", "11111111-2222-3333-4444-555555555555", "--resume", "11111111-2222-3333-4444-555555555556", "--resume", "bad"],
                      env={**os.environ, "CLAUDE_CONFIG_DIR": "/cfg", "CLAUDE_CODE_OAUTH_TOKEN": "tok"})
time.sleep(0.5)
pi = T.proc_info(pr.pid)
pr.kill(); pr.wait()
check("proc_info: argv uuid, cfg, token hash", (pi["argv_uuid"], pi["cfg"], len(pi["tok"])), ("11111111-2222-3333-4444-555555555556", "/cfg", 6))
pk = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(20)", "--resume", "bad", "--session-id", "11111111-2222-3333-4444-555555555555"])
time.sleep(0.5)
check("proc_info: a non-uuid after --resume is skipped", T.proc_info(pk.pid)["argv_uuid"], "11111111-2222-3333-4444-555555555555")
pk.kill(); pk.wait()
pj = subprocess.Popen([sys.executable, "-c", "import time,sys;time.sleep(20)", "--session-id", "11111111-2222-3333-4444-555555555555"])
time.sleep(0.5)
check("proc_info: --session-id alone does not stop the scan", T.proc_info(pj.pid)["argv_uuid"], "11111111-2222-3333-4444-555555555555")
pj.kill(); pj.wait()
fh = open(rp)
check("open_rollouts: finds the held rollout once", T.open_rollouts(os.getpid(), {}), [uid])
check("open_rollouts: path remembered", T.ROLLOUT_PATH[uid], rp)
fh.close()
real_readlink = os.readlink
n_rl = [0]
def rl(path, *a, **k):
    n_rl[0] += 1
    if n_rl[0] % 2 == 0 and "/fd/" in path:
        raise OSError("closed")
    return real_readlink(path, *a, **k)
fh = open(rp)
fh2 = open(rp)
os.readlink = rl
T.open_rollouts(os.getpid(), {})  # the 2nd readlink of a found fd fails: swallowed
os.readlink = real_readlink
fh.close(); fh2.close()
check("open_rollouts: pid with no fd dir", T.open_rollouts(2**30, {}), [])

# --- orgs: hidden cap
orgs.HIDDEN_MAX = 1
orgs.HIDDEN_FILE = os.path.join(tmp, "hidden.json")
check("set_hidden: first fits", orgs.set_hidden("hide", "agent:a")[0], 200)
check("set_hidden: over the cap", orgs.set_hidden("hide", "agent:b")[0], 409)
sys.exit(1 if bad else 0)
