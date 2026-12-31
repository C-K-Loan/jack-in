"""scripts/demo.sh runs a whole fake-engine demo, inside one throwaway folder and nothing else.

The run goes through a `sitecustomize` that every cct process and child loads: it points
`secretprov.own_home` (the account's own `~/.cct`, which cct reads on purpose) at a fake account,
the same replacement conftest makes in code, and an audit hook that REFUSES and records any `open`
or directory listing under the real account's dotfolders or a cell user's home, and records any
write outside the throwaway folder and the checkout. The test asserts both records stay empty.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "demo.sh"
needs_tmux = pytest.mark.skipif(shutil.which("tmux") is None, reason="no tmux")

_SITE = textwrap.dedent(
    """\
    import os, pwd, runpy, sys
    REPO, ACCOUNT, TMP, LOG = {repo!r}, {account!r}, {tmp!r}, {log!r}
    sys.path.insert(0, REPO)
    from cct import secretprov
    secretprov.own_home = lambda: ACCOUNT
    real = pwd.getpwuid(os.getuid()).pw_dir
    dots = (".cct", ".claude", ".codex", ".config", ".ssh", ".gnupg", ".local/share")
    denied = tuple(os.path.join(real, d) for d in dots)
    denied += ("/home/cct-org-",)
    allowed_writes = (TMP, REPO, "/dev/", "/proc/", "/sys/")

    def note(kind, path):
        with open(LOG, "a") as f:
            f.write(kind + " " + path + "\\n")

    def hook(event, args):
        watched = ("open", "os.listdir", "os.scandir")
        if event not in watched or not isinstance(args[0], (str, bytes)):
            return
        path = os.path.abspath(os.fsdecode(args[0]))
        if path.startswith(denied):
            note("DENIED", path)
            raise PermissionError(path)
        wflags = os.O_WRONLY | os.O_RDWR | os.O_CREAT
        writes = event == "open" and isinstance(args[2], int) and args[2] & wflags
        if writes and not path.startswith(allowed_writes):
            note("WRITE", path)

    sys.addaudithook(hook)
    runpy.run_path(os.path.join(REPO, "sitecustomize.py"))
    """
)


@needs_tmux
def test_the_demo_runs_on_the_fake_engine_and_stays_inside_its_folder(tmp_path):
    site, account = tmp_path / "site", tmp_path / "account"
    for d in (site, account):
        d.mkdir()
    work = Path(tempfile.mkdtemp(prefix="dm-", dir="/tmp"))  # short: a pty socket path must fit
    log = tmp_path / "audit.log"
    log.write_text("")
    (site / "sitecustomize.py").write_text(
        _SITE.format(repo=str(REPO), account=str(account), tmp=str(work), log=str(log))
    )
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path / "caller-home"),
        "TMPDIR": str(work),
        "PYTHONPATH": str(site),
    }
    done = subprocess.run(
        [str(SCRIPT)], env=env, capture_output=True, text=True, timeout=300, check=False
    )
    out = done.stdout
    assert done.returncode == 0, done.stdout + done.stderr
    assert "sent to 'alice' (turn confirmed)" in done.stderr + out
    assert "alice, bob" in out  # the dashboard listed both
    assert "# dormant (1)" in out  # kill kept the conversation
    assert "REVIVING" in done.stderr + out  # a send woke it again
    assert "demo finished: nothing is left outside" in out
    left = list(work.iterdir())
    work.rmdir()  # only if empty: the demo's folder is gone, with its tmux socket
    assert left == []
    assert log.read_text() == ""  # no read of the real account, no write outside
    assert list(account.iterdir()) == []  # the fake account home was only read


def test_the_demo_refuses_an_unknown_option_and_prints_its_help():
    bad = subprocess.run([str(SCRIPT), "--nope"], capture_output=True, text=True, check=False)
    assert bad.returncode == 2
    assert "unknown option" in bad.stderr
    helped = subprocess.run([str(SCRIPT), "--help"], capture_output=True, text=True, check=False)
    assert helped.returncode == 0
    assert "scripts/demo.sh" in helped.stdout
