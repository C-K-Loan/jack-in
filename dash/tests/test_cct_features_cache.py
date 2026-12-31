#!/usr/bin/env python3
"""`cct --version --json` is read by the dash for the model-switch / answer-prompts guards. It only changes on a deploy, so cct_features() caches it for 10 minutes and drops the cache when the cct binary's
mtime changes; a failed read is retried after a minute."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, subprocess, sys, tempfile, time, types
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app
bad = 0
def check(label, got, want=True):
    global bad
    ok = got == want; bad += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {label:100} -> {got!r}"[:210] + ("" if ok else f"   expected {want!r}"))

d = tempfile.mkdtemp(); fake = os.path.join(d, "cct"); open(fake, "w").write("#!/bin/sh\n"); os.chmod(fake, 0o755)
os.environ["PATH"] = d + os.pathsep + os.environ["PATH"]
OUT = ['{"features": ["model-switch"]}']; calls = []
def fake_run(cmd, **kw):
    calls.append(cmd)
    return types.SimpleNamespace(stdout=OUT[0], returncode=0)
_real_run = subprocess.run; subprocess.run = fake_run
app._CCT_FEATS.update(t=0.0)

check("first read runs `cct --version --json` once", (app.cct_features(), len(calls)), (["model-switch"], 1))
check("model_feature and prompts_feature share it", (app.model_feature(), app.prompts_feature(), len(calls)), (True, False, 1))
OUT[0] = '{"features": ["answer-prompts"]}'
check("a second read inside 10 min is served from the cache", (app.cct_features(), len(calls)), (["model-switch"], 1))
app._CCT_FEATS["t"] -= app.CCT_FEATS_TTL_S + 1
check("after 10 min it re-reads", (app.cct_features(), len(calls)), (["answer-prompts"], 2))

OUT[0] = '{"features": ["model-switch"]}'
st = os.stat(fake); os.utime(fake, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
check("a changed cct binary mtime (a deploy) drops the cache at once", (app.cct_features(), len(calls)), (["model-switch"], 3))
check("... and the new mtime is cached again", (app.cct_features(), len(calls)), (["model-switch"], 3))

OUT[0] = "not json"; app._CCT_FEATS["t"] -= app.CCT_FEATS_TTL_S + 1
check("an unreadable answer = no features", (app.cct_features(), app.model_feature()), ([], False))
n = len(calls); OUT[0] = '{"features": ["model-switch"]}'
check("a failed read is cached only briefly (not retried at once)", (app.cct_features(), len(calls) == n), ([], True))
app._CCT_FEATS["t"] -= app.CCT_FEATS_RETRY_S + 1
check("... retried after a minute", (app.cct_features(), len(calls) == n + 1), (["model-switch"], True))

os.remove(fake); os.environ["PATH"] = "/nonexistent"
check("no cct on PATH: mtime None, no crash", app._cct_mtime(), None)
subprocess.run = _real_run
sys.exit(1 if bad else 0)
