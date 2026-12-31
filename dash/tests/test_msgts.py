"""last_msg_ts: the age comes from the last real user/assistant row, not the file's mtime (footer rewrites move mtime)."""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, tempfile, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app

fails = 0
def check(label, got, want):
    global fails
    ok = got == want
    fails += not ok
    print(("ok   " if ok else "FAIL ") + label, "" if ok else f"-> {got!r} expected {want!r}")

d = tempfile.mkdtemp()
def write(name, rows, mtime=None):
    p = os.path.join(d, name)
    with open(p, "w") as fh:
        for r in rows:
            fh.write(json.dumps(r, separators=(",", ":")) + "\n")
    if mtime:
        os.utime(p, (mtime, mtime))
    return p

U = {"type": "user", "timestamp": "2026-10-18T03:16:13.560Z"}
A = {"type": "assistant", "timestamp": "2026-10-18T03:16:16.018Z"}
want = app.parse_ts("2026-10-18T03:16:16.018Z")
foot = [{"type": "custom-title", "customTitle": "x"}, {"type": "last-prompt"}, {"type": "mode"}]
p = write("a.jsonl", [U, A] + foot, mtime=time.time())
check("footer rows and a fresh mtime do not change it", app.last_msg_ts(p), want)
p = write("b.jsonl", [U, A, {"type": "system", "timestamp": "2026-10-19T10:00:00Z"}, {"type": "api-request", "timestamp": "2026-10-19T10:00:01Z"}])
check("system / api-request rows with timestamps are not messages", app.last_msg_ts(p), want)
p = write("c.jsonl", [U, A, {**A, "timestamp": "2026-10-19T10:00:00Z", "isSidechain": True}])
check("a sidechain (subagent) row does not count", app.last_msg_ts(p), want)
p = write("c2.jsonl", [U, A, {"type": "user", "isCompactSummary": True, "timestamp": "2026-10-19T10:00:00Z", "message": {"role": "user", "content": "This session is being continued from a previous conversation"}},
                       {"type": "system", "subtype": "compact_boundary", "timestamp": "2026-10-19T10:00:01Z"}])
check("an idle-compaction summary row (isCompactSummary) and its compact_boundary are not messages", app.last_msg_ts(p), want)
p = write("d.jsonl", [{"type": "last-prompt"}])
check("no message row -> None", app.last_msg_ts(p), None)
p = write("e.jsonl", [U, A, {"type": "api-request-blob", "blob": "x" * 600000}] + foot)
check("a last message behind >256 KB of other rows is still found (tail widens)", app.last_msg_ts(p), want)
CX = lambda ts, typ: {"timestamp": ts, "type": "event_msg", "payload": {"type": typ}}
p = write("f.jsonl", [CX("2026-10-15T10:00:00.000Z", "agent_message"), CX("2026-10-15T23:25:06.064Z", "task_complete"),
                      {"timestamp": "2026-10-19T10:00:00Z", "type": "token_usage_record", "payload": {}}, CX("2026-10-19T10:00:01Z", "token_count")])
check("codex: last speaking/turn-end event, not the token-count rows after it", app.last_msg_ts(p, codex=True), app.parse_ts("2026-10-15T23:25:06.064Z"))
check("missing file -> None", app.last_msg_ts(os.path.join(d, "nope.jsonl")), None)
# tx_facts (feeds the working/stuck heuristics): age is the newest in-file timestamp, so touching the file cannot make it look busy
now = time.time()
iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
p = write("g.jsonl", [{"type": "assistant", "timestamp": iso(now - 7200)}, {"type": "mode"}], mtime=now)
f = app.tx_facts(p, None)
check("tx_facts: freshly touched file with 2 h old records is ~2 h old, not 0 s", 7100 < f["age"] < 7300, True)
check("tx_facts: last conversation row type still reported", f["last"], "assistant")
p = write("h.jsonl", [{"type": "assistant", "timestamp": iso(now - 5)}], mtime=now - 9000)
check("tx_facts: a recent record under an old mtime is recent", app.tx_facts(p, None)["age"] < 60, True)
p = write("i.jsonl", [{"type": "mode"}], mtime=now - 4000)
check("tx_facts: no timestamped row in the tail falls back to mtime", 3900 < app.tx_facts(p, None)["age"] < 4100, True)
print("all passed" if not fails else f"FAILED: {fails}")
sys.exit(1 if fails else 0)
