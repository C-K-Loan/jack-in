#!/usr/bin/env python3
"""LIVE Vibe micro-tests: one throwaway Mistral Vibe agent on the CHEAPEST model proves the same chain
`make live-forms` proves for Claude, on the real engine: send + confirm, status, history (the dash
view of its store), context column, a permission dialog read from the journal and answered by digit,
the ask-user form (capture only: vibe has no form catalog yet), compact.

ON DEMAND, from a bare human shell, never in the gate, never collected by pytest. One case = one short
turn (the agent is reused: ~6 turns, one session start). It runs in a SANDBOX home (a new private folder
`/tmp/vl-*` per run, in /tmp because of the tmux socket path limit): a fresh HOME, tmux socket and cct dir,
so nothing of the real fleet is touched, and no other local account can have made the folder first.
The Vibe key is read by NAME (`$CCT_SECRET_CMD shared/mistral_vibe_key`) into the sandbox's `~/.vibe/.env` (mode 600) and that file is overwritten and removed at the end; it is never
printed. The agent is killed by its exact name (`cct kill`) at the end, even when a case fails.

    taskset -c 4-7,12-15 nice -n 10 python3 bench/live_vibe.py [--model ALIAS] [--cap EUR] [case ...]

Cases: send status history context permission form compact. COST: `mistral --quota --json` before and
after (Vibe budget delta; the API budget must not move); the run stops when the Vibe delta passes
`--cap` (default 0.30 EUR). Captured panes land in the sandbox's panes/vibe-live-<case>.txt,
never in the repo: the fixtures of that name are made up.
"""

# ruff: noqa: ANN001, ANN201, D103, D205, E501, EXE001, PLR0915, PLW0603, PLW1510, PT018, RUF059, S101, SLF001  (on-demand live harness, not shipped)
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SANDBOX = ""  # set by sandbox_up(): a fixed name in /tmp could be made first by another account
NAME = "vibetest-live"
FLEET = "cct-bench-vibe"
SUB = "cct-bench-vibe-b"
ORG = "cct-bench"
MODEL = "ministral-3b-latest"
CAP_EUR = 0.30
log: list[str] = []


def say(msg: str) -> None:
    print(msg, flush=True)
    log.append(msg)


def env() -> dict[str, str]:
    e = dict(os.environ)
    e.update(
        HOME=SANDBOX,
        TMUX_TMPDIR=f"{SANDBOX}/tmux",
        CCT_DIR=f"{SANDBOX}/cct",
        CCT_ROOT=f"{SANDBOX}/agent",
        CCT_TMUX_SOCKET="cctvl",
        PATH=f"{os.path.expanduser('~/.local/bin')}:{ROOT}/bin:{e['PATH']}",
        PYTHONPATH=ROOT,
    )
    for k in ("TMUX", "CCT_NAME"):
        e.pop(k, None)
    return e


def cct(*argv: str, timeout: int = 150) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, os.path.join(ROOT, "bin", "cct"), *argv],
        capture_output=True, text=True, timeout=timeout, env=env(),
    )  # fmt: skip


def quota() -> dict:
    out = subprocess.run(
        ["mistral", "--quota", "--json"], capture_output=True, text=True, timeout=60
    )
    return json.loads(out.stdout)


def spent(q0: dict, q1: dict, which: str) -> float:
    return round(q1[which]["used"] - q0[which]["used"], 3)


def pane() -> str:
    return lib()[1].tmux.capture_pane(NAME)


def wait(pred, secs: float, what: str):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        got = pred()
        if got:
            return got
        time.sleep(1.5)
    raise AssertionError(f"timed out after {secs:.0f}s waiting for {what}\n{pane()[-700:]}")


def capture(case: str, why: str) -> None:
    """Save the pane under the sandbox's panes/ (sandbox paths scrubbed)."""
    body = pane().replace(SANDBOX, "/sandbox")
    head = f"# REAL capture: Mistral Vibe {VIBE_VERSION}, model {MODEL}, case {case}: {why}. Sandbox paths scrubbed.\n"
    out = os.path.join(SANDBOX, "panes")
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, f"vibe-live-{case}.txt"), "w") as fh:
        fh.write(head + body)


def send(text: str) -> int:
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
        fh.write(text)
    return cct("send", "--file", fh.name, NAME).returncode


def lib():
    """The branch's own modules, bound to the sandbox config."""
    os.environ.update(env())
    sys.path.insert(0, ROOT)
    sys.path.insert(0, os.path.join(ROOT, "dash"))
    from cct import monitor, promptcli, prompts, resolve, transcripts
    from cct.config import Config

    cfg = Config.from_env()
    return cfg, resolve.World(cfg), monitor, promptcli, prompts, transcripts


def meta_path() -> str:
    cfg, world, _m, _p, _pr, tr = lib()
    jf = tr.locate(cfg, world.mapping(NAME))
    assert jf, "no vibe store located for the agent"
    return jf


# ── cases ────────────────────────────────────────────────────────────────────────────────
def case_send():
    rc = send("Reply with exactly the word PONG42 and nothing else.")
    assert rc == 0, f"send rc {rc} (0 = delivered AND confirmed from the store)"
    wait(
        lambda: "PONG42" in pane().split("PONG42", 1)[-1] or pane().count("PONG42") > 1,
        120,
        "the reply",
    )
    capture("send", "after a confirmed send and its answer")
    return "send rc 0 (turn confirmed), reply seen"


def case_status():
    cfg, world, monitor, *_ = lib()
    state = wait(
        lambda: monitor.classify(cfg, world, NAME) in ("idle", "idle_bg") and "idle", 90, "idle"
    )
    return f"classified {state}"


def case_history():
    from engview import vibe_rows

    rows = vibe_rows(os.path.join(os.path.dirname(meta_path()), "CURRENT"))
    assert any(r["type"] == "user" and "PONG42" in r["text"] for r in rows), (
        "the sent text is not in the view"
    )
    assert any(r["type"] == "assistant" and "PONG42" in r["text"] for r in rows), (
        "the reply is not in the view"
    )
    return f"dash view: {len(rows)} rows incl. user + assistant"


def case_context():
    cfg, world, _m, _p, _pr, tr = lib()
    n = tr.context_tokens(meta_path())
    assert n and n > 0, f"context tokens {n}"
    return f"context column reads {n} tokens"


def case_permission():
    cfg, world, _m, promptcli, prompts, tr = lib()
    from cct import display

    marker = f"{SANDBOX}/work/live-vibe-marker"
    send(
        f"Run the shell command `touch {marker}` with your bash tool, then reply with exactly DONE5."
    )
    det = wait(
        lambda: promptcli._detect(cfg, world, NAME, "vibe", pane()),
        120,
        "an approval in the journal",
    )
    assert det.callback and det.kind == "permission", (
        f"detected {det.kind} callback={det.callback!r}"
    )
    capture("permission", "approval dialog open (journal record open)")
    a = promptcli.parse_answer([NAME, "--hash", det.screen_hash, "--pick", "1"])
    a["device"] = "live-vibe"
    promptcli.answer_local(cfg, world, a, NAME, display.human_name(cfg))
    wait(
        lambda: tr.vibe_callbacks(meta_path())[1].get(det.callback) == "approve",
        30,
        "callback_resolved approve",
    )
    wait(lambda: "DONE5" in pane(), 120, "the reply after the approval")
    assert os.path.exists(marker), "the approved command did not run"
    return (
        f"journal open -> digit 1 -> callback_resolved approve; command ran ({det.question[:50]})"
    )


def case_form():
    cfg, world, _m, _p, prompts, _t = lib()
    send(
        "Use the ask_user_question tool right now: ONE question 'Pick a color?' with options Red and Blue. "
        "Then reply with exactly GOT:<choice>."
    )
    time.sleep(25)
    capture("form", "after asking vibe's ask_user_question tool (shape of its form)")
    seen = prompts.detect("vibe", pane())
    world.tmux.send_key(NAME, "Escape")
    return f"captured; prompts.detect says {seen.kind if seen else 'nothing (no vibe form catalog yet)'}"


def case_compact():
    cfg, world, monitor, *_ = lib()
    wait(
        lambda: monitor.classify(cfg, world, NAME) in ("idle", "idle_bg"),
        120,
        "idle before compact",
    )
    r = cct("compact", NAME, "--timeout", "90")
    assert r.returncode == 0, f"compact rc {r.returncode}: {r.stderr[-200:]}"
    capture("compact", "after cct compact")
    return "compact rc 0 (Compaction completed seen)"


CASES = [
    ("send", case_send), ("status", case_status), ("history", case_history),
    ("context", case_context), ("permission", case_permission), ("form", case_form),
    ("compact", case_compact),
]  # fmt: skip
VIBE_VERSION = "3.2.3"


def sandbox_up() -> None:
    global SANDBOX
    SANDBOX = tempfile.mkdtemp(prefix="vl-", dir="/tmp")  # short: the tmux socket path limit
    say(f"sandbox: {SANDBOX}")
    for sub in ("tmux", "cct", "agent", "work", ".vibe"):
        os.makedirs(f"{SANDBOX}/{sub}", exist_ok=True)
    key = subprocess.run(
        [*shlex.split(os.environ.get("CCT_SECRET_CMD", "secret-tool get")), "shared/mistral_vibe_key"],
        capture_output=True,
        text=True,
    )
    assert key.returncode == 0 and key.stdout.strip(), (
        "reading shared/mistral_vibe_key with $CCT_SECRET_CMD failed"
    )
    with open(f"{SANDBOX}/.vibe/config.toml", "w") as fh:
        fh.write(
            "enable_update_checks = false\nenable_auto_update = false\nenable_telemetry = false\n"
            f'active_model = "{MODEL}"\n\n[[models]]\nname = "{MODEL}"\nprovider = "mistral"\nalias = "{MODEL}"\n'
        )
    fd = os.open(f"{SANDBOX}/.vibe/.env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(f"MISTRAL_API_KEY={key.stdout.strip()}\n")


def sandbox_down() -> None:
    envf = f"{SANDBOX}/.vibe/.env"
    if os.path.exists(envf):
        with open(envf, "w") as fh:  # overwrite, then remove: the key is not left on disk
            fh.write("")
        os.unlink(envf)


def main(argv: list[str]) -> int:
    global MODEL, CAP_EUR
    args = list(argv)
    while "--model" in args:
        i = args.index("--model")
        MODEL = args[i + 1]
        del args[i : i + 2]
    while "--cap" in args:
        i = args.index("--cap")
        CAP_EUR = float(args[i + 1])
        del args[i : i + 2]
    want = set(args) or {c[0] for c in CASES}
    q0 = quota()
    t0 = time.monotonic()
    sandbox_up()
    try:  # whatever raises from here on, the key does not stay behind
        cct("org", "add", ORG, "--mission", "throwaway live vibe micro-tests; removed after a run")
        cct("org", "add-fleet", ORG, FLEET)
        cct("org", "add-fleet", ORG, SUB, "--parent", FLEET, "--kind", "bench")
        sp = cct(NAME, "--bench", "--fleet", FLEET, "--engine", "vibe", "-m", MODEL, "--ttl", "45m",
                 "--detach", "--cwd", f"{SANDBOX}/work", "--brief", "Reply with exactly: READY")  # fmt: skip
        failed = 0
        results: list[tuple[str, str]] = []
        try:
            assert sp.returncode == 0, f"spawn failed rc {sp.returncode}: {sp.stderr[-300:]}"
            wait(lambda: pane().count("READY") > 1, 150, "READY")
            for name, fn in CASES:
                if name not in want:
                    continue
                if spent(q0, quota(), "vibe") > CAP_EUR:
                    say(f"STOP: Vibe delta passed the {CAP_EUR} EUR cap before case {name}")
                    failed += 1
                    break
                try:
                    note = fn()
                    results.append((name, f"PASS {note}"))
                except (AssertionError, subprocess.SubprocessError) as e:
                    failed += 1
                    results.append((name, f"FAIL {str(e)[:300]}"))
                say(f"  {name}: {results[-1][1]}")
        except AssertionError as e:
            failed += 1
            say(f"  setup: FAIL {e}")
        finally:
            cct("kill", NAME)
            cct("archive", NAME)
            cct("org", "remove-fleet", SUB)
            cct("org", "remove-fleet", FLEET)
            cct("org", "rm", ORG)
    finally:
        sandbox_down()
    q1 = quota()
    say(
        f"RESULT: {sum(r[1].startswith('PASS') for r in results)}/{len(results)} passed, {time.monotonic() - t0:.0f}s wall; "
        f"model {MODEL}; COST vibe {spent(q0, q1, 'vibe')} EUR, api {spent(q0, q1, 'api')} EUR"
    )
    say(f"captured panes: {SANDBOX}/panes")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
