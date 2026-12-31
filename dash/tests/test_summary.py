#!/usr/bin/env python3
"""Interim summarizer: the Summary column rules and the config writer (contract: CCTD-UNIT-INPUTS.md, 2026-10-08).
Run: python3 tests/test_summary.py"""
import _bootstrap  # isolate the host profile/DB before importing the app
import json, os, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
tmp = tempfile.mkdtemp()
os.environ["CCT_DASH_SUMMARIES_DIR"] = os.path.join(tmp, "sums")
os.environ["CCT_DASH_SUMMARIZER_CONFIG"] = os.path.join(tmp, "cfg", "summarizer-config.json")
import app
os.makedirs(app.SUMM_DIR)

NOW = 1_800_000_000.0
iso = lambda ago: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - ago))
def rec(summary="fixing the retry loop", ago=60, **kw):
    d = {"summary": summary, "source": "inferred", "model": "mlx-community/Qwen3.5-0.8B-MLX-4bit", "updated_at": iso(ago)}
    d.update(kw); return d
bad = 0
def check(label, got, want):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:84} -> {got!r}"[:210] + ("" if ok else f"  expected {want!r}"))
S = lambda row, sums: (app.summary_for(row, sums, NOW) or {}).get("summary")

check("matched by mapping uuid", S({"name": "a", "mapping_uuid": "u1"}, {"u1": rec("by uuid")}), "by uuid")
check("matched by session name when no uuid file", S({"name": "alice", "mapping_uuid": "u9"}, {"alice": rec("by name")}), "by name")
check("the uuid file wins over a name file", S({"name": "a", "mapping_uuid": "u1"}, {"u1": rec("uuid"), "a": rec("name")}), "uuid")
check("no file -> nothing", S({"name": "a", "mapping_uuid": "u1"}, {}), None)
check("an empty or blank summary string -> nothing", S({"name": "a"}, {"a": rec("   ")}), None)
check("a missing/garbled updated_at -> nothing (cannot judge staleness)", S({"name": "a"}, {"a": rec(updated_at="not a time")}), None)
T = NOW  # transcript mtime = now
check("summary 5 min older than the transcript is shown", S({"name": "a", "tx_mtime": T}, {"a": rec(ago=300)}), "fixing the retry loop")
check("exactly 15 min older than the transcript is still shown", S({"name": "a", "tx_mtime": T}, {"a": rec(ago=900)}), "fixing the retry loop")
check("15 min and 1 s older than the transcript is blank (stale)", S({"name": "a", "tx_mtime": T}, {"a": rec(ago=901)}), None)
check("a summary NEWER than the transcript is shown", S({"name": "a", "tx_mtime": T - 600}, {"a": rec(ago=10)}), "fixing the retry loop")
check("no transcript time (dormant / other engine): shown, nothing newer contradicts it", S({"name": "a"}, {"a": rec(ago=99999)}), "fixing the retry loop")
r = app.summary_for({"name": "a"}, {"a": rec(ago=120)}, NOW)
check("carries the marker facts: source, model, age", (r["source"], r["model"].startswith("mlx-community"), round(r["age_s"])), ("inferred", True, 120))
check("a file without a source field is still labelled inferred", app.summary_for({"name": "a"}, {"a": {k: v for k, v in rec().items() if k != "source"}}, NOW)["source"], "inferred")

# files on disk: bad ones are skipped, good ones keyed by file name
open(os.path.join(app.SUMM_DIR, "good-id.json"), "w").write(json.dumps(rec("from disk")))
open(os.path.join(app.SUMM_DIR, "broken.json"), "w").write("{not json")
open(os.path.join(app.SUMM_DIR, "empty.json"), "w").write(json.dumps({"summary": ""}))
open(os.path.join(app.SUMM_DIR, "list.json"), "w").write("[1,2]")
check("load_summaries skips broken/empty/non-object files and keys by identifier", sorted(app.load_summaries()), ["good-id"])

# config writer
st = app.summarizer_state(NOW)
check("default: disabled, 120 s, no config file", (st["enabled"], st["interval_seconds"], st["config_exists"]), (False, 120, False))
check("enable at 60 s", app.set_summarizer(True, 60), (200, {"ok": True, "enabled": True, "interval_seconds": 60}))
check("the file holds exactly the contract keys", json.load(open(app.SUMM_CFG)), {"enabled": True, "interval_seconds": 60})
check("state reads it back", (app.summarizer_state(NOW)["enabled"], app.summarizer_state(NOW)["interval_seconds"]), (True, 60))
app.set_summarizer(False, 300)
check("disable at 300 s", json.load(open(app.SUMM_CFG)), {"enabled": False, "interval_seconds": 300})
json.dump({"enabled": False, "interval_seconds": 120, "note": "keep me"}, open(app.SUMM_CFG, "w"))
app.set_summarizer(True, 120)
check("unknown keys written by the other side are preserved", json.load(open(app.SUMM_CFG)).get("note"), "keep me")
before = open(app.SUMM_CFG).read()
for label, args in [("interval 90", (True, 90)), ("interval as string", (True, "60")), ("enabled as string", ("true", 60)), ("enabled as 1", (1, 60)), ("interval True", (True, True)), ("None", (None, None))]:
    check(f"rejects {label} (400) and leaves the file untouched", (app.set_summarizer(*args)[0], open(app.SUMM_CFG).read() == before), (400, True))
check("no temp files left behind", [f for f in os.listdir(os.path.dirname(app.SUMM_CFG)) if f.endswith(".tmp")], [])
json.dump({"enabled": "yes", "interval_seconds": 7}, open(app.SUMM_CFG, "w"))
st = app.summarizer_state(NOW)
check("a hand-edited garbage config reads as disabled / 120 (never as enabled)", (st["enabled"], st["interval_seconds"]), (False, 120))
os.utime(os.path.join(app.SUMM_DIR, "good-id.json"), (NOW - 30, NOW - 30))
check("summarizer_state reports how fresh the newest summary file is", app.summarizer_state(NOW)["newest_summary_age_s"], 30)
print("\nFAILED:", bad) if bad else print("\nall passed")
sys.exit(1 if bad else 0)
