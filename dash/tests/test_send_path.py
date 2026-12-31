"""A bare systemd PATH must not make `cct` resolve to /usr/bin/cct; a failed send must be logged with rc and output."""
import _bootstrap  # isolate the host profile/DB before importing the app
import os, subprocess, sys, tempfile, json
d = os.path.dirname(os.path.abspath(__file__)) + "/.."
t = tempfile.mkdtemp()
fake = os.path.join(t, "bin"); os.makedirs(fake)
code = f'''
import os,sys
os.environ["PATH"]="/usr/bin:/bin"; os.environ["HOME"]={t!r}
os.makedirs({t!r}+"/.local/bin",exist_ok=True)
open({t!r}+"/.local/bin/cct","w").write("#!/bin/sh\\necho boom-from-fake >&2\\nexit 1\\n"); os.chmod({t!r}+"/.local/bin/cct",0o755)
os.environ["CCT_DASH_SENDLOG"]={t!r}+"/sends.jsonl"
sys.path.insert(0,{d!r}); sys.argv=["app"]
import app
print(os.environ["PATH"].split(":")[0])
device=app.browser_device({{}},{{}})
print(app._deliver("zz","hi",False,True,False,None,device["sender"],device)[1]["rc"] if app._SENDING.add("zz") is None else "")
'''
r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
out = r.stdout.split("\n")
fails = 0
def ck(n, c):
    global fails
    print(("PASS " if c else "FAIL ") + n); fails += 0 if c else 1
ck("~/.local/bin first on PATH", out[0] == t + "/.local/bin")
ck("failed send returns rc 1", out[1] == "1")
try:
    rec = json.loads(open(t + "/sends.jsonl").read().splitlines()[-1])
except Exception:
    rec = {}
raw = open(t + "/sends.jsonl").read()
ck("failed send logged with rc + whitelisted reason", rec.get("rc") == 1 and rec.get("reason") == "error")
ck("no message content in the log: no head, no cct output, not the text", "head" not in rec and "out" not in rec and "boom-from-fake" not in raw and '"hi"' not in raw and rec.get("chars") == 2)
if r.returncode: print(r.stderr[-500:])
sys.exit(1 if fails else 0)
