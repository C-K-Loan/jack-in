#!/usr/bin/env python3
"""A state folder the dash creates is 0700 even under umask 002: every writer is run once against a folder that does not exist yet."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, stat, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app, apiv1, apiv1_chats, apiv1_inbox, apiv1_send, convindex, diskwalk, engview
from srv import declared, inbox, journal, orgs, wake

os.umask(0o002)
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:60} -> {got!r}" + ("" if ok else f"   expected {want!r}"))
def private(label, folder):
    check(label, stat.S_IMODE(os.stat(folder).st_mode) if os.path.isdir(folder) else "not created", 0o700)
def fresh(label, mod, attr):
    """Point `mod.attr` at a file in a new folder -> that folder."""
    folder = str(_bootstrap.ROOT / "private" / label)
    os.makedirs(os.path.dirname(folder), exist_ok=True)
    setattr(mod, attr, os.path.join(folder, "file"))
    return folder

app.smallstores.enabled = lambda *_a: False
ITEM = {"item": "x", "lane": "x", "owner": "a", "answer_type": "yn"}
REP = {"needs_human": [ITEM], "roadmap": [], "lanes": []}
app.fleet_reports = lambda *_a: {"f": REP}
app._row_owner = lambda *_a: ("a", "")
app.send_message = lambda *_a, **_k: (200, {"ok": True})
ok = (200, {"ok": True})

d = fresh("item-actions", app, "ACT_FILE")
app.report_item_action({"fleet": "f", "kind": "needs", "item": "x", "action": "context"}, True)
private("item action", d)

d = fresh("needs-archive", app, "NEEDS_ARCHIVE_FILE")
app.set_needs_archive("archive", [{"fleet": "f", "item": "x"}])
private("needs archive", d)

d = fresh("dock", app, "DOCK_FILE")
app._dock_write({})
private("dock", d)

d = fresh("favs", app, "FAVS_FILE")
app.set_favs(["a"])
private("favs", d)

d = fresh("norevive", app, "NOREVIVE_FILE")
app.norevive("a", True)
private("no-revive list", d)

d = fresh("sendq", app, "SENDQ_FILE")
app.SENDQ_ON = True
app._SENDJOBS["j"] = {"state": "queued"}
app._sendq_save()
app._SENDJOBS.clear()
private("send queue", d)

d = fresh("sendlog", app, "SENDLOG")
app._sendlog({"ok": True})
private("send log", d)

d = fresh("failed", app, "FAILED_SENDS")
app._fs_write([])
private("failed sends", d)

d = fresh("nudge-log", app, "NUDGE_LOG")
app.nudge_log({"ok": False})
private("nudge log", d)

now = time.time()
marker = {"action": "reply", "ts": now - app.REPLY_NUDGE_S - 1, "owner": "a", "answer": "y"}
app.load_acts = lambda: {"f": {"needs|x": dict(marker)}}
app.reply_updated = lambda *_a: False
d = fresh("nudge-marker", app, "ACT_FILE")
app._reply_nudges([{"name": "a", "state": "live"}], {"f": REP}, now, lambda *_a: ok)
private("reply nudge marker", d)

app.data = lambda: {"rows": []}
app.afk_candidates = lambda *_a: [{"name": "a"}]
d = fresh("afk", app, "AFK_FILE")
app.afk_api({"mode": "send", "text": "hi", "names": ["a"]}, True, lambda *_a, **_k: ok)
private("AFK record", d)

app.digest_text = lambda *_a: "digest"
d = fresh("digest", app, "DIGEST_STATE")
app.digest_step({}, now, lambda *_a: None)
private("digest state", d)

d = fresh("summarizer", declared, "SUMM_CFG")
declared.set_summarizer(True, declared.SUMM_INTERVALS[0])
private("summarizer settings", d)

d = fresh("wake", wake, "WAKE_LOG")
wake.wake_log({"name": "a"})
private("wake log", d)

d = fresh("hidden", orgs, "HIDDEN_FILE")
orgs.set_hidden("hide", "org:x")
private("hidden list", d)

inbox.load_inbox_store = lambda: {"i": {"kind": "review"}}
d = fresh("saved", inbox, "SAVED_FILE")
inbox.set_saved("save", "i")
private("saved reviews", d)

d = fresh("answers", inbox, "ANS_FILE")
inbox.save_inbox_store({})
private("answers", d)

journal.JOURNAL_DIR = d = str(_bootstrap.ROOT / "private" / "journal")
journal.journal_update({"f": {"ts": now, **REP}})
private("fleet journal", d)

for label, env, write in (
    ("devices", "CCT_DASH_DEVICES", lambda: apiv1._save([])),
    ("v1-sends", "CCT_DASH_V1_SENDS", apiv1_send._save),
    ("v1-inbox", "CCT_DASH_V1_INBOX_SENDS", apiv1_inbox._save),
    ("chat-prefs", "CCT_DASH_CHAT_PREFS", lambda: apiv1_chats.set_prefs("a", pinned=True)),
):
    d = str(_bootstrap.ROOT / "private" / label)
    os.environ[env] = os.path.join(d, "file")
    write()
    private(label, d)

source = _bootstrap.ROOT / "source.db"
source.write_text("x")
engview.VIEW_DIR = d = str(_bootstrap.ROOT / "private" / "engview")
engview._bounded = lambda *_a: [{"type": "user"}]  # the reader child
engview.ensure("goose", str(source))
private("engine views", d)

d = str(_bootstrap.ROOT / "private" / "convindex")
convindex.Index(os.path.join(d, "file")).save()
private("conversation index", d)

d = str(_bootstrap.ROOT / "private" / "diskwalk")
diskwalk.save_cache(os.path.join(d, "file"), {})
private("disk walk cache", d)

print("FAILED" if bad else "all passed")
sys.exit(1 if bad else 0)
