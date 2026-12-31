"""LIVE section — real Claude Code sessions through cct, on the cheapest model. OPT-IN.

Every other suite drives the dummy engine: zero cost, deterministic, and blind to the one
thing that matters most -- whether the real TUI still behaves the way the dummy says it does.
This suite spawns REAL `claude` sessions through `cct` on an isolated tmux socket and a
sandboxed config home, and asks each of them for one short, fixed answer. It is the
regression net for the engine-facing contracts: ready/titler, the IPC socket delivery, the
mid-turn queue, revive + parked mail, broadcast.

RUN IT DELIBERATELY. It spends model turns: `CCT_LIVE=1 make test-live` (or
`pytest test/test_live.py`). Knobs:
  CCT_LIVE=1                 the gate; absent -> every case skips
  CCT_LIVE_MODEL=haiku       model passed as `--model` (default haiku: cheapest)
  CCT_LIVE_CLAUDE=<path>     the claude binary (default: `claude` on PATH)
  CCT_LIVE_CREDS_FROM=<dir>  a logged-in config home whose .credentials.json is COPIED into
                             the sandbox home (subscription auth); unset = env/API auth
Auth env (ANTHROPIC_*, CLAUDE_CODE_OAUTH_TOKEN) is passed through into the sandbox.

Each case is ONE spawn and at most two short turns; the whole file is a handful of cents on
haiku. Timeouts are generous (a cold claude boot is 5-15 s) and every wait carries the pane
as evidence, so a failure shows what the TUI was doing.
"""

import json
import os
import shutil
import subprocess
import sys
import time

import pytest
from conftest import RUNID, attached, wait_for

from cct import ipc
from cct import transcripts as T
from cct.config import Config
from cct.resolve import World

LIVE = os.environ.get("CCT_LIVE") == "1"
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not LIVE, reason="CCT_LIVE=1 spends model turns; opt in deliberately"),
]
MODEL = os.environ.get("CCT_LIVE_MODEL", "haiku")
BOOT = 60.0  # a cold claude boot; measured 5-15 s on a loaded box
TURN = 90.0  # one short haiku turn end to end, with API latency margin
AUTH_PASSTHROUGH = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_MODEL",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    # a box whose outbound HTTPS goes through an authenticating proxy (cloud containers)
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "SSL_CERT_FILE",
    "NODE_EXTRA_CA_CERTS",
)


@pytest.fixture
def live(iso):
    """The sandbox, pointed at the REAL claude: binary, auth, onboarding already answered."""
    claude = os.environ.get("CCT_LIVE_CLAUDE") or shutil.which("claude")
    if not claude:
        pytest.skip("no claude binary on PATH (set CCT_LIVE_CLAUDE)")
    iso.env["CCT_ENGINE_CMD_CLAUDE"] = claude
    iso.env["CCT_READY_TIMEOUT"] = str(int(BOOT))
    for k in AUTH_PASSTHROUGH:
        if k in os.environ:
            iso.env[k] = os.environ[k]
    home = iso.claude_dir  # the sandbox's default-account config home (CCT_CLAUDE_DIR)
    os.makedirs(home, exist_ok=True)
    # The REAL claude's default config home is $HOME/.claude, and the sandbox fakes HOME; cct
    # reads cfg.claude_dir. Make them the same tree, so transcripts land where cct looks.
    hidden = os.path.join(iso.env["HOME"], ".claude")
    os.makedirs(iso.env["HOME"], exist_ok=True)
    if not os.path.lexists(hidden):
        os.symlink(home, hidden)
    src = os.environ.get("CCT_LIVE_CREDS_FROM")
    if src and os.path.isfile(os.path.join(src, ".credentials.json")):
        shutil.copy2(
            os.path.join(src, ".credentials.json"), os.path.join(home, ".credentials.json")
        )
        os.chmod(os.path.join(home, ".credentials.json"), 0o600)
    # onboarding answered up front, in the file the engine reads for it: `$HOME/.claude.json`
    # (a SIBLING of ~/.claude, exactly where cct's SPAWN-TRUST writes project trust)
    with open(os.path.join(iso.env["HOME"], ".claude.json"), "w", encoding="utf-8") as fh:
        json.dump(_seasoned_home_flags(claude), fh)
    # the engine must deliver peer messages to a prompting session without a dialog
    with open(os.path.join(home, "settings.json"), "w", encoding="utf-8") as fh:
        json.dump({"crossSessionInbound": "accept"}, fh)
    # TOKEN AUTH (the fleet's shape): a setup token in CLAUDE_CODE_OAUTH_TOKEN. #40 immunity strips
    # that var from every child on purpose, so the passthrough is cct's OWN channel: the token
    # file `_auth_env` reads at launch for the resolved default account. CLAUDE_CONFIG_DIR stays
    # stripped (the sandbox refuses it).
    tok = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
    if tok:
        from cct.lifecycle import _resolved_token_account

        os.makedirs(iso.cfg.token_dir, exist_ok=True)
        tf = os.path.join(iso.cfg.token_dir, _resolved_token_account(iso.cfg, "") + ".token")
        with open(tf, "w", encoding="utf-8") as fh:
            fh.write(tok + "\n")
        os.chmod(tf, 0o600)
    iso.env["CCT_LIVE_RUN"] = RUNID  # every real claude this run spawns carries it (teardown key)
    return iso


@pytest.fixture(scope="session", autouse=True)
def _live_teardown():
    """An interrupted run must not leave sandbox tmux servers and real claude processes alive.

    The per-test iso teardown handles a clean pass; a Ctrl-C or a killed runner left them
    running (architect, 2026-11-03). Session-scoped and atexit-registered, keyed on the run
    marker every live spawn carries, so nothing outside this run is touched.
    """
    import atexit

    yield
    _reap_live_run()
    atexit.register(_reap_live_run)


def _reap_live_run() -> None:
    import glob
    import signal
    import subprocess

    import conftest

    if conftest.X07 is not None:
        conftest._kill_sandbox_servers(conftest.X07.tmux_dir)
    marker = f"CCT_LIVE_RUN={RUNID}".encode()
    victims = []
    for env_path in glob.glob("/proc/[0-9]*/environ"):
        try:
            with open(env_path, "rb") as fh:
                if marker in fh.read():
                    victims.append(int(env_path.split("/")[2]))
        except OSError:
            continue
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in victims:
            if pid != os.getpid():
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass
        if sig == signal.SIGTERM and victims:
            time.sleep(2)
    subprocess.run(["true"], check=False)  # keeps the import used on hosts with no /proc


def _seasoned_home_flags(claude: str) -> dict:
    """The `.claude.json` of a config home that has seen every startup screen (#81).

    A FRESH home on 2.1.318+ stops at a release/announcement notice before the prompt, so a
    spawn never shows the prompt marker and a typed message lands on the notice. These are the
    flags a seasoned home carries; the release-notes version is the running binary's, read at
    fixture time.
    """
    try:
        out = subprocess.run(
            [claude, "--version"], capture_output=True, text=True, timeout=20
        ).stdout
        version = out.strip().split()[0]
    except (OSError, subprocess.TimeoutExpired, IndexError):
        version = "0.0.0"
    return {
        "hasCompletedOnboarding": True,
        "lastOnboardingVersion": version,
        "lastReleaseNotesSeen": version,
        "hasResetAutoModeOptInForDefaultOffer": True,
        "seenNotifications": ["api-credit-link", "rc-active-badge", "remote-control-auto-on"],
        "announcementImpressions": {},
        "projects": {},
    }


def _spawn(live, suffix, *extra):
    name = live.name(suffix)
    r = live.run(name, "--detach", "--new", "--model", MODEL, *extra, timeout=BOOT + 30, check=None)
    assert r.returncode == 0, r.stderr
    live.wait_ready(name, timeout=BOOT)
    return name


def _locate(cfg, m):
    """The session's transcript: `transcripts.locate` where the tree has it (TRL), else the
    stored uuid's file -- so this suite runs on either base."""
    fn = getattr(T, "locate", None)
    return fn(cfg, m) if fn else T.find_transcript(cfg, str(m.get("uuid") or ""))


def _transcript(live, name):
    m = live.read_mapping(name)
    return wait_for(lambda: _locate(live.cfg, m), desc=f"transcript of {name}", timeout=30)


def _assistant_said(live, name, word):
    """True once an ASSISTANT record containing `word` exists in the session's transcript."""
    jf = _locate(live.cfg, live.read_mapping(name))
    if not jf:
        return False
    with open(jf, encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            if '"assistant"' not in line or word not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("type") == "assistant" and word in T._record_text(rec):
                return True
    return False


def _send(live, name, text, *flags, timeout=TURN):
    return live.run(
        "send",
        *flags,
        "--",
        name,
        text,
        env={"CCT_SEND_SETTLE_TIMEOUT": "60", "CCT_SEND_TOTAL_TIMEOUT": str(int(timeout))},
        timeout=timeout + 15,
        check=None,
    )


# ── LIVE-01 spawn: ready, titled, mapped, transcript where cct looks ─────────
def test_live_01_spawn_is_ready_titled_and_located(live):
    name = _spawn(live, "boot")
    m = live.read_mapping(name)
    assert m["uuid"] and m["engine"] == "claude" and m.get("model") == MODEL
    assert live.cfg.tmux_socket  # sanity: the isolated socket, never the real server
    # a fresh claude writes its transcript on the FIRST turn, so one short turn is the price
    # of proving cct looks in the right tree, with the uuid cct chose at spawn
    r = _send(live, name, "Reply with exactly the word BOOTED and nothing else.")
    assert r.returncode == 0, r.stderr
    jf = _transcript(live, name)
    assert jf.endswith(m["uuid"] + ".jsonl")
    # the titler's /rename landed as the session's custom title, in the file cct reads
    wait_for(
        lambda: T.scan_transcript(jf)[0] == name,
        desc="titler landed",
        timeout=BOOT,
        diag=lambda: live.pane_text(name),
    )


# ── LIVE-02 the IPC socket: delivery beside an attached human's draft ───────
def test_live_02_ipc_delivery_leaves_an_attached_draft_intact(live):
    name = _spawn(live, "ipc")
    from cct import ipc
    from cct.resolve import World

    sock = wait_for(
        lambda: ipc.socket_for(live.cfg, World(live.cfg), name), desc="socket", timeout=30
    )
    assert sock
    draft = "half a thought the human is still typing"
    live.tmux("send-keys", "-t", f"={name}:", "-l", draft)
    wait_for(
        lambda: draft in live.pane_text(name),
        desc="draft visible",
        timeout=30,
        diag=lambda: live.pane_text(name),
    )
    with attached(live, name):
        r = _send(live, name, "Reply with exactly the word PONG and nothing else.")
        assert r.returncode == 0, r.stderr  # delivered AND confirmed, draft or no draft
        assert draft in live.pane_text(name)  # untouched
    wait_for(
        lambda: _assistant_said(live, name, "PONG"),
        desc="PONG",
        timeout=TURN,
        diag=lambda: live.pane_text(name),
    )
    # VISIBLE IN THE PANE, not only in the transcript (the operator's own acceptance case):
    # the delivered message is rendered by the TUI as a peer message, and the answer follows it
    # in the same scrollback -- a human attached to the pane sees the whole exchange.
    pane = live.pane_text(name)  # the capture already spans 200 rows of scrollback
    assert "Another Claude session sent a message" in pane, pane
    assert "Reply with exactly the word PONG" in pane, pane
    assert pane.index("Reply with exactly the word PONG") < pane.rindex("PONG"), pane
    assert draft in pane  # and the draft is STILL parked in the input box
    if os.environ.get("CCT_LIVE_SHOW_PANE") == "1":  # the operator's own acceptance view
        sys.stderr.write("\n──── pane after the delivery ────\n" + pane + "\n──── end ────\n")
    rows = [json.loads(ln) for ln in live.bus_lines() if '"kind": "send"' in ln]
    assert rows[-1]["target_state"] == "ipc"


# ── LIVE-03 a message sent mid-turn is queued by the engine, never typed ────
def test_live_03_mid_turn_send_is_queued_and_runs_after(live):
    name = _spawn(live, "busy")
    r = _send(live, name, "Count from 1 to 25, one number per line, slowly, then say DONE.")
    assert r.returncode in (0, 5), r.stderr
    t0 = time.time()
    r2 = _send(live, name, "Then reply with exactly the word PONG3.", timeout=60)
    assert r2.returncode in (0, 5), r2.stderr  # queued (5) or landed inside the window (0)
    assert time.time() - t0 < 60
    wait_for(
        lambda: _assistant_said(live, name, "PONG3"),
        desc="PONG3 after the count",
        timeout=TURN * 2,
        diag=lambda: live.pane_text(name),
    )


# ── LIVE-04 revive: parked mail first, then the message that woke it ───────
def test_live_04_revive_drains_parked_mail_before_the_payload(live):
    name = _spawn(live, "park")
    # one turn first: a session that never spoke has no transcript, and `--resume` of a uuid
    # with no file is refused by claude itself (nothing to revive)
    r = _send(live, name, "Reply with exactly the word FIRST and nothing else.")
    assert r.returncode == 0, r.stderr
    _transcript(live, name)
    live.tmux("kill-session", "-t", f"={name}:")
    r = live.run("send", "--on-wake", "--", name, "Reply with exactly the word WOKEN.", check=0)
    assert "PARKED" in r.stderr
    r = _send(live, name, "Then reply with exactly the word SECOND.", timeout=TURN + BOOT)
    assert r.returncode in (0, 5), r.stderr
    wait_for(
        lambda: _assistant_said(live, name, "SECOND"),
        desc="SECOND",
        timeout=TURN * 2,
        diag=lambda: live.pane_text(name),
    )
    jf = _locate(live.cfg, live.read_mapping(name))
    text = open(jf, encoding="utf-8", errors="ignore").read()
    assert text.index("WOKEN") < text.index("SECOND")  # parked first, then the wake-up


# ── LIVE-05 broadcast reaches every member and reports each verdict ─────────
def test_live_05_broadcast_reaches_two_live_members(live):
    a, b = _spawn(live, "bc-a"), _spawn(live, "bc-b")
    r = live.run(
        "broadcast", a, b, "Reply with exactly the word PONG5.", timeout=TURN * 2, check=None
    )
    assert r.returncode in (0, 5), r.stderr
    assert "2 ok" in r.stderr or "unconfirmed" in r.stderr
    for n in (a, b):
        wait_for(
            lambda n=n: _assistant_said(live, n, "PONG5"),
            desc=f"{n} answered",
            timeout=TURN,
            diag=lambda n=n: live.pane_text(n),
        )


# ── LIVE-06 the dummy's record shapes are the REAL claude's ───────────────
def test_live_06_the_real_claudes_records_meet_the_dummys_documented_shapes(live):
    """SHP-01 proves the dummy writes `DUMMY_SHAPES`; this proves the real claude still does.

    Every other suite trusts the dummy; the readers (`payload_ran`, `queue_events`, the titler
    scan) key on exactly these fields. If claude renames `customTitle`, drops `content` from a
    queue record or changes the `message` envelope, this is the test that goes red -- and the
    dummy would otherwise keep every green light on while the fleet's verifier read nothing.
    """
    from test_shape import assert_meets, record_shapes

    name = _spawn(live, "shape")
    r = _send(live, name, "Count from 1 to 25, one number per line, slowly, then say DONE.")
    assert r.returncode in (0, 5), r.stderr
    r2 = _send(live, name, "Then reply with exactly the word PONG6.", timeout=60)
    assert r2.returncode in (0, 5), r2.stderr  # queued mid-turn: a queue-operation record
    wait_for(
        lambda: _assistant_said(live, name, "PONG6"),
        desc="PONG6 after the count",
        timeout=TURN * 2,
        diag=lambda: live.pane_text(name),
    )
    jf = _locate(live.cfg, live.read_mapping(name))
    shapes = record_shapes(jf)
    assert_meets(shapes, "the real claude")
    # the real engine queued the mid-turn send, in the operation vocabulary the dummy models
    assert shapes["queue-operation"]["ops"] & {"enqueue", "dequeue", "remove"}, shapes
    # and the SAME readers the dummy is tested with read the real rows the same way
    assert T.payload_ran(jf, "Then reply with exactly the word PONG6.")
    assert T.user_line_count(jf) >= 2


# ── LIVE-07 the IPC wire format against a real claude socket (was IPC-10) ──
def test_live_07_wire_format_against_a_real_claude_socket(live, tmp_path):
    iso = live
    """Pins the wire format against the real engine (an API call, so opt-in). The socket dir
    is claude's own (not the sandbox), which is also what proves socket_for's default layout."""
    import shutil
    import subprocess
    import time

    claude = shutil.which("claude")
    assert claude
    cwd = tmp_path / "live"
    cwd.mkdir()
    cfg_home = tmp_path / "cfg"
    cfg_home.mkdir()
    (cfg_home / ".claude.json").write_text(
        json.dumps(
            {
                **_seasoned_home_flags(claude),
                "projects": {str(cwd): {"hasTrustDialogAccepted": True}},
            }
        )
    )
    name = iso.name("live")
    iso.raw_session(name, f"cd {cwd} && CLAUDE_CONFIG_DIR={cfg_home} {claude} --name {name}")

    def up():
        """Drive first-run dialogs the way a human would, until the prompt is painted."""
        pane = iso.pane_text(name)
        if "trust this folder" in pane:
            iso.tmux("send-keys", "-t", f"={name}:", "Down")
            iso.tmux("send-keys", "-t", f"={name}:", "Enter")
        elif "Press Enter to continue" in pane or "Dark mode (colorblind" in pane:
            iso.tmux("send-keys", "-t", f"={name}:", "Enter")
        return "\u276f " in pane  # the prompt glyph: the footer text varies with the width

    wait_for(up, desc="claude up", timeout=60, interval=1.0, diag=lambda: iso.pane_text(name))
    env = {k: v for k, v in iso.env.items() if k != "CCT_IPC_SOCK_DIR"}
    cfg = Config.from_env(env)
    sock = ipc.socket_for(cfg, World(cfg), name)
    assert sock and sock.startswith(ipc.socket_dir(cfg))
    ipc.deliver(sock, "Reply with exactly the word PONG and nothing else.")
    wait_for(lambda: "PONG" in iso.pane_text(name), desc="claude answered", timeout=60)
    assert "Another Claude session sent a message" in iso.pane_text(name)
    subprocess.run(
        ["tmux", "-L", iso.cfg.tmux_socket, "kill-session", "-t", f"={name}:"], check=False
    )
    time.sleep(0.5)
