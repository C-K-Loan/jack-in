"""etc/calls/migrate-to-user.sh, `--apply` and then `--back`, as root of a throwaway container.

test_calls_migrate.py runs it on a fake root with stand-ins for chown and find. Here the script and
the seven files are the reviewed bytes, unchanged, and the paths, users, owners and modes are real:
root in a rootless podman container with no network, which sees one read-only folder of this host.
Only loginctl, systemd-tmpfiles and pgrep are stubs that log their calls. Skipped where there is no
podman or no local ubuntu image (nothing is pulled); in pyproject's coverage omit for that reason.
"""

from __future__ import annotations

import os
import pwd
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ETC = Path(__file__).resolve().parent.parent / "etc" / "calls"
IMAGE = "docker.io/library/ubuntu:24.04"
FILES = (
    "migrate-to-user.sh",
    *(f"cct-call-{p}" for p in ("press", "recal", "host", "mcp", "smoke-ticket")),
    "cct-call-host.service",
    "cct-call.tmpfiles.conf",
)
LIBEXEC = "/usr/local/libexec/cct-call-"
NEVER_REACHED = (
    LIBEXEC + "host",
    LIBEXEC + "mcp",
    LIBEXEC + "smoke-ticket",
    "/etc/systemd/user/cct-call-host.service",
    "/etc/tmpfiles.d/cct-call.conf",
)

# A host before the move: some of the files are there (one with its own group and mode), the others
# are new, and the call folders hold files of the old user, of the new one and of root.
HOST = r"""
set -euo pipefail
useradd -M cct-voice
useradd -M human
printf '[press]\ntitle = x\nuser = cct-voice\ndash_user = human\n' >/etc/cct-call-press.conf
mkdir -p /root/d /stubs /usr/local/libexec /etc/systemd/user /etc/tmpfiles.d
mkdir -p /var/lib/cct-call/ask /run/cct-call/host/sub /run/cct-call/dash /run/cct-call/smoke
chmod 777 /var/lib/cct-call/ask
cp /src/* /root/d/
chmod 700 /root/d
for f in press recal mcp; do echo "old $f" >"/usr/local/libexec/cct-call-$f"; done
chmod 755 /usr/local/libexec/cct-call-*
chown root:cct-voice /usr/local/libexec/cct-call-recal
chmod 750 /usr/local/libexec/cct-call-recal
echo "old unit" >/etc/systemd/user/cct-call-host.service
cd /run/cct-call
touch host/sock host/sub/deep dash/page smoke/ticket /var/lib/cct-call/ask/request
chown cct-voice:cct-voice host/sock host/sub/deep dash/page smoke/ticket \
  /var/lib/cct-call/ask/request
touch host/mine host/roots
chown human:human host/mine
cd /
for p in loginctl systemd-tmpfiles pgrep; do
  printf '#!/bin/sh\necho "%s $*" >>/log\n' "$p" >"/stubs/$p"
done
printf '[ "$1" = -c ] && echo 0\nexit 1\n' >>/stubs/pgrep
chmod 755 /stubs/*
export PATH="/stubs:$PATH"
: >/log
DIRS="/etc /usr/local/libexec /var/lib/cct-call /run/cct-call"
snap() {
  echo "=== $1"
  find $DIRS -printf '%p|%y %u:%g %m %l\n'
  find $DIRS -type f -exec sha256sum {} + | sed -E 's/^([0-9a-f]+)  (.*)/\2|sha256 \1/'
}
"""

RUN = r"""
snap before
bash /root/d/migrate-to-user.sh --user human --from cct-voice --apply >/out 2>&1 && rc=0 || rc=$?
snap applied
echo "=== apply"; echo "rc $rc"; cat /out
echo "=== record"; cat /etc/cct-call-migrated.*
echo "=== apply-log"; cat /log; : >/log
rm -f /stubs/install
line="$(grep -- --back /out)"
bash /root/d/migrate-to-user.sh ${line##*migrate-to-user.sh } >/out2 2>&1 && rc=0 || rc=$?
snap back
echo "=== undo"; echo "rc $rc"; cat /out2
echo "=== back-log"; cat /log
"""

# the disk is full at the third file: the config, press, and then recal
THIRD_FAILS = r"""
cat >/stubs/install <<'STUB'
#!/bin/sh
echo x >>/installs
[ "$(wc -l </installs)" -ne 3 ] && exec /usr/bin/install "$@"
for last; do :; done
cat >/dev/null
echo half >"$last"
exit 1
STUB
chmod 755 /stubs/install
"""


@pytest.fixture(scope="module")
def podman(tmp_path_factory):
    """Run a script in a container that is gone afterwards -> the sections it printed."""
    exe = shutil.which("podman")
    if not exe:
        pytest.skip("no podman")
    # Podman's storage is that of the real user, whatever HOME the tests run with, and real cells
    # share it: nothing else of the test's environment reaches podman (CONTAINER_HOST, proxies, a
    # foreign XDG_RUNTIME_DIR that makes it take its state for one from before a reboot).
    env = {
        "HOME": pwd.getpwuid(os.getuid()).pw_dir,
        "PATH": os.environ["PATH"],
        "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
    }
    # --timeout ends the container; subprocess's own ends only the client
    base = [exe, "run", "--rm", "--pull=never", "--network=none", "--timeout=110"]

    def run(*argv):
        return subprocess.run(
            [*base, *argv], env=env, capture_output=True, text=True, timeout=120, check=False
        )

    if run(IMAGE, "true").returncode:
        pytest.skip(f"podman cannot run a container of {IMAGE} here")
    src = tmp_path_factory.mktemp("calls-src")
    for name in FILES:
        shutil.copy(ETC / name, src)

    def box(script):
        r = run(f"--volume={src}:/src:ro", IMAGE, "bash", "-c", script)
        assert r.returncode == 0, r.stdout + r.stderr
        parts = re.split(r"^=== (\S+)\n", r.stdout, flags=re.MULTILINE)
        return dict(zip(parts[1::2], parts[2::2], strict=True))

    return box


def state(text):
    """One snapshot -> {(path, "kind owner:group mode" or "sha256 ...")}."""
    return {tuple(line.split("|", 1)) for line in text.splitlines()}


def owners(text):
    return {p: what.split()[1] for p, what in state(text) if not what.startswith("sha256")}


def test_apply_and_back_leave_every_file_and_owner_as_before(podman):
    got = podman(HOST + RUN)
    assert got["apply"].startswith("rc 0\n"), got["apply"]
    assert got["undo"].startswith("rc 0\n"), got["undo"]

    # the run did something: all seven are installed and the old user's files changed hands
    applied = owners(got["applied"])
    assert set(NEVER_REACHED) | {LIBEXEC + "press", LIBEXEC + "recal"} <= set(applied)
    handed = ["/run/cct-call/host/sock", "/run/cct-call/dash/page", "/var/lib/cct-call/ask/request"]
    assert [applied[p] for p in handed] == ["human:human"] * 3
    # never smoke/ or deeper
    for p in ("/run/cct-call/smoke/ticket", "/run/cct-call/host/sub/deep"):
        assert applied[p] == "cct-voice:cct-voice"

    record = got["record"].splitlines()
    assert record[:2] == ["user human", "from cct-voice"]
    assert f"file {LIBEXEC}recal" in record
    changed = [ln.split(" ", 2) for ln in record if ln.startswith("owner ")]
    assert sorted(path for _, _, path in changed) == sorted(handed)
    assert all(re.fullmatch(r"\d+:\d+", ids) for _, ids, _ in changed)  # the old owner, by number

    # back byte for byte, with owner and mode
    before, back = state(got["before"]), state(got["back"])
    assert before - back == set()
    # what is new: copies, the record, the switch (calls are off), and folders
    added = {p for p, _ in back - before}
    date = re.search(r"cct-call-migrated\.(\d{8}T\d{6})", " ".join(added)).group(1)
    rest = {p for p in added if not re.search(rf"\.{date}$|\.\d{{8}}T\d{{6}}\.back$", p)}
    assert rest == {"/var/lib/cct-call/ask/off"}
    # what was new before the run is not there any more
    for p in (LIBEXEC + "host", LIBEXEC + "smoke-ticket", "/etc/tmpfiles.d/cct-call.conf"):
        assert p not in owners(got["back"])

    assert [ln for ln in got["apply-log"].splitlines() if ln.startswith("loginctl")] == [
        "loginctl disable-linger cct-voice",
        "loginctl terminate-user cct-voice",
    ]
    assert got["back-log"].splitlines() == ["loginctl enable-linger cct-voice"]


def test_back_after_a_stop_halfway_leaves_the_untouched_files_alone(podman):
    got = podman(HOST + THIRD_FAILS + RUN)
    assert got["apply"].startswith("rc 1\n"), got["apply"]
    assert "did not reach its end" in got["apply"]
    assert got["undo"].startswith("rc 0\n"), got["undo"]
    before, stopped, back = (state(got[k]) for k in ("before", "applied", "back"))

    def of(snapshot, path):
        return {what for p, what in snapshot if p == path}

    assert of(stopped, LIBEXEC + "recal") != of(before, LIBEXEC + "recal")  # it was half written
    assert before - back == set()
    for p in NEVER_REACHED:
        assert of(before, p) == of(stopped, p) == of(back, p)
        assert not [q for q, _ in back if q.startswith(p + ".")]  # no copy: nobody wrote it
    assert got["back-log"].splitlines() == ["loginctl enable-linger cct-voice"]
