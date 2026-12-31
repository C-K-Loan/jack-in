"""M23 D13a: killing a sender mid-send left its `tmux -C` control client at ppid 1 for good.

The client ends only when it sees stdin EOF, and it does not always look (still attaching under
load). The kernel's parent-death signal does not depend on that, so the test holds the client's
stdin pipe open in a third process (EOF can never arrive) and kills the sender: the client must
still die with it.
"""

import os
import signal
import subprocess
import sys
import textwrap

from conftest import REPO, wait_for

SENDER = textwrap.dedent(
    """
    import subprocess, sys, time
    from cct.config import Config
    from cct.control import ControlChannel
    cfg = Config.from_env()
    ch = ControlChannel(cfg, sys.argv[1])
    # a third process inherits the write end of the client's stdin: EOF can never be seen
    keeper = subprocess.Popen(["sleep", "60"], stdin=ch.proc.stdin)
    print(ch.proc.pid, keeper.pid, flush=True)
    time.sleep(120)
    """
)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return open(f"/proc/{pid}/stat").read().split()[2] != "Z"


def test_ctl_pd_01_the_control_client_dies_with_its_sender(iso):
    name = iso.name("pd01")
    iso.raw_session(name, "sleep 120")
    p = subprocess.Popen(
        [sys.executable, "-c", SENDER, name],
        stdout=subprocess.PIPE,
        text=True,
        env={
            **iso.env,
            "PYTHONPATH": os.pathsep.join(filter(None, [REPO, os.environ.get("PYTHONPATH", "")])),
        },
        cwd=iso.agent_root,
    )
    client, keeper = (int(x) for x in p.stdout.readline().split())
    assert alive(client) and alive(keeper)
    p.send_signal(signal.SIGKILL)
    p.wait()
    wait_for(lambda: not alive(client), timeout=10, desc="the client died with its sender")
    os.kill(keeper, signal.SIGKILL)


def test_ctl_pd_02_the_preexec_asks_the_kernel_and_survives_a_dead_parent_race():
    """Run in a subprocess (it changes the calling process): the signal is armed, and a parent
    that changed under it (died before the prctl) ends the child instead of orphaning it."""
    code = textwrap.dedent(
        """
        import ctypes, os, sys
        from cct import control
        control._die_with_parent()
        buf = ctypes.c_int(0)
        ctypes.CDLL(None).prctl(2, ctypes.byref(buf))  # PR_GET_PDEATHSIG
        print(buf.value, flush=True)
        seq = iter([1, 2])
        os.getppid = lambda: next(seq)
        os._exit = sys.exit  # os._exit would skip the coverage data write
        control._die_with_parent()
        print("unreachable")
        """
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert r.stdout.split() == [str(int(signal.SIGKILL))] and r.returncode == 1, r
