"""Nothing of a dash test stays in the temp dir: the fixture server's HOME, and a test file's own mkdtemp dirs, also when it fails."""
import os, signal, subprocess, sys, tempfile

import _bootstrap  # noqa: F401
from _port import free_port, wait_listening

HERE = os.path.dirname(os.path.abspath(__file__))
box = tempfile.mkdtemp()
env = dict(os.environ, TMPDIR=box)

port = free_port()
srv = subprocess.Popen([sys.executable, os.path.join(HERE, "..", "fixture.py"), "--port", str(port)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    wait_listening(port, srv)
    served = sorted(os.listdir(box))
finally:
    srv.send_signal(signal.SIGTERM)
    srv.wait(30)
assert any(n.startswith("cctdash-fixture-") for n in served), served
assert not [n for n in os.listdir(box) if n.startswith("cctdash-fixture-")], os.listdir(box)

# a failing test file: run from a file in this folder's name, as the tracker only counts the tests' own calls
code = "import _bootstrap, tempfile\nprint(tempfile.mkdtemp(prefix='left-'))\nraise SystemExit(3)\n"
runner = f"import sys; sys.path.insert(0, {HERE!r}); exec(compile({code!r}, {os.path.join(HERE, 'test_failing.py')!r}, 'exec'))"
p = subprocess.run([sys.executable, "-c", runner], env=env, capture_output=True, text=True, timeout=60, check=False)
assert p.returncode == 3, p.stderr
assert p.stdout.strip().startswith(os.path.join(box, "left-")), p.stdout
assert not os.path.exists(p.stdout.strip())
print("ok test_tmp_cleanup")
