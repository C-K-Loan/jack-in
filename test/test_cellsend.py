"""P1 2026-12-16: `cct send` to an opencode CELL pane stalled 120 s and bounced "NOT delivered".

Root cause (measured on a sandbox cell): opencode's busy marker was "• OpenCode", which is the
VERSION BADGE its session footer always paints, so every idle pane read `cooking` and `_settle`
waited out its stall window. Second half: a cell keeps its chat in the container's opencode.db, so
the host resolves no transcript even though the row carries a uuid, and delivery was never confirmed
(and the pane check judged by claude's rules, not opencode's).
"""

import os
import pathlib
import sys
import types

from conftest import wait_for

from cct import engines, messaging
from cct.config import Config

HERE = pathlib.Path(__file__).parent
FIX = HERE / "fixtures" / "opencode-cell-idle.txt"
FAST = {
    "CCT_SEND_SETTLE_TIMEOUT": "6",
    "CCT_SEND_TOTAL_TIMEOUT": "10",
    "CCT_SEND_VERIFY_TIMEOUT": "4",
    "CCT_SEND_MAX_ATTEMPTS": "2",
}


CELLPANE = r'''"""A fake opencode CELL pane: bracketed paste, version badge, busy row.

Run as the pane's command. Paints the real single-agent cell footer (see
test/fixtures/opencode-cell-idle.txt); an Enter that follows a paste writes the pasted text to
argv[1] and shows `esc interrupt` for a moment, like a turn. It keeps NO transcript the host could
read, which is the whole point of a cell.
"""

import os
import select
import sys
import time
import tty

OUT = sys.argv[1]
BADGE = "   /srv/cct-cells/x/project                29.3K  ctrl+p commands    • OpenCode 1.19.6"
BOX = "  ╹" + "▀" * 60


def paint(busy=False):
    rows = ["\x1b[2J\x1b[H", "  ┃", "  ┃  Build · model", BOX]
    if busy:
        rows.append("  ⬝⬝■■ esc interrupt")
    rows.append(BADGE)
    sys.stdout.write("\r\n".join(rows))
    sys.stdout.flush()


fd = sys.stdin.fileno()
tty.setraw(fd)
sys.stdout.write("\x1b[?2004h")
paint()
buf, busy_until = b"", 0.0
while True:
    if busy_until and time.monotonic() > busy_until:
        busy_until = 0.0
        paint()
    if not select.select([fd], [], [], 0.05)[0]:
        continue
    data = os.read(fd, 65536)
    buf += data
    pasting = buf.rfind(b"\x1b[200~") > buf.rfind(b"\x1b[201~")
    if b"\r" in buf.split(b"\x1b[201~")[-1] and not pasting:
        text = buf.replace(b"\x1b[200~", b"").replace(b"\x1b[201~", b"").rstrip(b"\r")
        open(OUT, "ab").write(text + b"\n--END--\n")
        buf, busy_until = b"", time.monotonic() + 3
        paint(busy=True)
'''


def _pane(name=FIX):
    return "".join(
        ln for ln in name.read_text().splitlines(keepends=True) if not ln.startswith("# ")
    )


def test_cs_01_the_idle_cell_footer_badge_is_not_a_busy_marker():
    pane = _pane()
    assert engines.classify("opencode", pane) == "idle"
    assert engines.classify("opencode", "\n".join(pane.splitlines()[-6:])) == "idle"


def test_cs_02_the_multi_agent_footer_is_still_idle():
    pane = "  ╹▀▀▀▀\n  /w/p   tab agents  ctrl+p commands   1.19.6\n"
    assert engines.classify("opencode", pane) == "idle"


def test_cs_03_an_interrupt_row_on_or_above_the_footer_is_cooking():
    above = _pane().replace(
        "   /srv/cct-cells/demo--agent-a-0a1b2c/project", "  ⬝⬝■■ esc interrupt\n   /srv/x"
    )
    assert engines.classify("opencode", above) == "cooking"
    same_row = (
        "  ╹▀▀▀▀\n  ⬝⬝■■ esc interrupt                 ctrl+p commands    • OpenCode 1.19.6\n"
    )
    assert engines.classify("opencode", same_row) == "cooking"


def test_cs_04_the_approval_dialog_is_still_blocked():
    body = (HERE / "fixtures" / "opencode-approval.txt").read_text()
    pane = "".join(ln for ln in body.splitlines(keepends=True) if not ln.startswith("# "))
    assert engines.classify("opencode", pane) == "blocked"


def _obs(pane):
    return types.SimpleNamespace(pane_text=lambda: pane)


class _Tmux:
    def __init__(self, pane):
        self.pane = pane

    def has_session(self, n):
        return True

    def pane_dead(self, n):
        return False

    def capture_pane(self, n):
        return self.pane

    capture_pane_esc = capture_pane

    def cursor(self, n):
        return None


def test_cs_05_pane_proof_uses_the_targets_own_engine(iso):
    cfg = Config.from_env(iso.env)
    m = {"engine": "opencode", "uuid": "ses_x"}
    busy = "  ╹▀▀▀▀\n  ⬝⬝■■ esc interrupt     ctrl+p commands    • OpenCode 1.19.6\n"
    for pane, m_, want in ((busy, m, True), (_pane(), m, False), ("❯ \n", None, False)):
        w = types.SimpleNamespace(tmux=_Tmux(pane))
        assert messaging._pane_took_payload(cfg, m_, _obs(pane), w, "n") is want


def _cell(iso, suffix):
    name = iso.name(suffix)
    out = os.path.join(iso.cct_dir, f"{suffix}.got")
    iso.write_mapping(name, engine="opencode", uuid="ses_cellsend01", cwd=iso.agent_root)
    script = pathlib.Path(iso.cct_dir, "cellpane.py")
    script.write_text(CELLPANE)
    iso.raw_session(name, f"{sys.executable} {script} {out}")
    wait_for(lambda: "ctrl+p commands" in iso.pane_text(name), timeout=10)
    return name, out


def test_cs_06_a_long_multiline_file_send_reaches_a_cell_and_is_confirmed(iso):
    name, out = _cell(iso, "cellsend")
    body = "\n".join(f"line {i}: " + "x" * 70 for i in range(77)) + "\n"
    f = pathlib.Path(iso.cct_dir, "brief.txt")
    f.write_text(body)
    r = iso.run("send", "--file", str(f), name, env=dict(FAST), timeout=60)
    assert r.returncode == 0, r.stderr
    got = pathlib.Path(out).read_bytes().decode().replace("\r", "\n")
    assert all(f"line {i}: " in got for i in (0, 38, 76)) and got.count("--END--") == 1


def test_cs_07_verify_confirms_a_storeless_opencode_target_from_its_busy_pane(iso):
    cfg = Config.from_env(dict(iso.env, CCT_SEND_VERIFY_TIMEOUT="1"))
    busy = "  ╹▀▀▀▀\n  ⬝⬝■■ esc interrupt     ctrl+p commands    • OpenCode 1.19.6\n"
    w = types.SimpleNamespace(tmux=_Tmux(busy))
    obs = types.SimpleNamespace(pane_text=lambda: busy, wait_tick=lambda: None)
    m = {"engine": "opencode", "uuid": "ses_x"}
    got = messaging._verify_turn(cfg, w, "n", obs, None, "payload", 0.0, m, True)
    assert got[0] == messaging.CONFIRMED

    idle = _pane()
    w = types.SimpleNamespace(tmux=_Tmux(idle))
    obs = types.SimpleNamespace(pane_text=lambda: idle, wait_tick=lambda: None)
    assert messaging._verify_turn(cfg, w, "n", obs, None, "payload", 0.0, m, True)[0] == "unknown"
