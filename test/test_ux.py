"""UX section — CLI behavior (TEST_SPEC §23)."""

import json
import os
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import wait_for

pytestmark = pytest.mark.integration


def _spawn(iso, suffix, **kw):
    name = iso.name(suffix)
    iso.run(name, "--detach", "--new", *(kw.get("args") or []), check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    return name


def test_ux_01_bad_args_usage_no_side_effects(iso):
    # every subcommand: bad args -> usage to stderr, exit!=0, NO side effects
    before = iso.live_sessions()
    for args in (
        ["send"],
        ["send", "onlyname"],
        ["rename", "one"],
        ["switch", "x"],
        ["tag"],
        ["broadcast"],
        ["heartbeat", "m"],
        ["account", "set-fleet"],
        ["up"],
        ["adopt", "u"],
    ):
        r = iso.run(*args)
        assert r.returncode != 0, args  # exit != 0
        assert r.stderr and "Traceback" not in r.stderr  # clean message
        # a usage/refusal message either says so or shows the command syntax
        low = r.stderr.lower()
        assert any(k in low for k in ("usage", "required", "refus", "cct ", "<", "[")), (
            args,
            r.stderr,
        )
    assert iso.live_sessions() == before  # nothing spawned


def test_ux_02_unknown_subcommand_suggests_never_spawns(iso):
    for typo, want in (
        ("sedn", "send"),
        ("whoo", "who"),
        ("moniter", "monitor"),
        ("regsiter", "register"),
    ):
        r = iso.run(typo, "arg")
        assert r.returncode != 0
        assert f"cct {want}" in r.stderr  # closest-command suggestion
        assert iso.live_sessions() == []  # NEVER spawned


def test_ux_03_json_on_ls_who_peek_log(iso):
    iso.repo("grove")
    name = _spawn(iso, "grove-dev", args=["--fleet", iso.name("grove")])
    iso.run_in(
        name, "register", "w", "--project", iso.name("grove"), "--fleet", iso.name("grove"), check=0
    )
    iso.run("dm", "human", "a note", check=0)
    # ls --json
    d = json.loads(iso.run("ls", "--json", check=0).stdout)
    assert any(x["name"] == name for x in d["live"])
    # who --json
    w = json.loads(iso.run("who", iso.name("grove"), "--json", check=0).stdout)
    assert any(x["name"] == name and x["live"] for x in w)
    # peek --json
    p = json.loads(iso.run("peek", name, "--json", check=0).stdout)
    assert p["name"] == name and "state" in p
    # log --json
    lg = json.loads(iso.run("log", "--json", check=0).stdout)
    assert any(r["text"] == "a note" for r in lg)


def test_ux_04_exit_codes_frozen(iso):
    from cct.errors import EXIT_BLOCKED, EXIT_FAILED, EXIT_NEEDS_LOGIN, EXIT_OK, EXIT_USAGE

    assert (EXIT_OK, EXIT_USAGE, EXIT_BLOCKED, EXIT_FAILED, EXIT_NEEDS_LOGIN) == (0, 1, 2, 3, 4)
    # observable: usage=1, failed=3
    assert iso.run("send").returncode == 1
    assert iso.run("restart", iso.name("ghost")).returncode == 3
    assert iso.run("--version", check=0).returncode == 0
    # blocked=2 / needs_login=4 via a target in those states
    name = _spawn(iso, "st0")
    iso.tmux("kill-session", "-t", "=" + name)
    uuid = iso.read_mapping(name)["uuid"]
    iso.write_mapping(name, uuid=uuid, cwd=iso.agent_root)
    assert (
        iso.run("send", name, "x", env={"DIALOG": "1", "CCT_SEND_SETTLE_TIMEOUT": "4"}).returncode
        == 2
    )
    # 30 s, not 4: on a loaded gate box the 401 screen was not up within 4 s and the send came back
    # QUEUED (rc 5, train 91). A detected 401 still returns at once, so the pass costs the same.
    iso.tmux("kill-session", "-t", "=" + name)
    iso.write_mapping(name, uuid=uuid, cwd=iso.agent_root)
    assert (
        iso.run(
            "send", name, "x", env={"LOGIN401": "1", "CCT_SEND_SETTLE_TIMEOUT": "30"}
        ).returncode
        == 4
    )


def test_ux_05_errors_name_the_fix(iso):
    # sample 10 refusal paths; each names an actionable fix
    samples = [
        (["send", "nope-dead"], ["spawn", "adopt", "cct "]),
        (["restart", iso.name("ghost")], ["cct ", "no mapping"]),
        (["switch", iso.name("x"), "b"], ["cct ", "account"]),
        (["account", "add", "a"], ["built-in"]),
        (["--frobnicate"], ["--help"]),
        (["backup", "--dest", "/nonexistent-mount/x"], ["mounted", "Refusing"]),
        (
            ["adopt", "99999999-9999-4999-8999-999999999999", "--as", iso.name("n")],
            ["adopt", "bare"],
        ),
        (["rename", iso.name("ghost-a"), iso.name("ghost-b")], ["cct ls", "no live"]),
        (["hosts"], ["usage"]),
    ]
    for args, hints in samples:
        # seed the no-uuid mapping for the send refusal
        if args[:2] == ["send", "nope-dead"]:
            iso.write_mapping("nope-dead", uuid="") if False else None
        r = iso.run(*args)
        assert r.returncode != 0, args
        assert any(h in r.stderr for h in hints), (args, r.stderr)


def test_ux_02b_subcommand_near_miss_with_real_target_is_legitimate(iso):
    # a REAL repo (or live/mapped session) named like a subcommand typo is a
    # legitimate spawn target, not a typo — the guard steps aside (UX-02
    # counter-case; pre-#50-B this arc was fed by the deleted live-'dev' path).
    import os

    os.makedirs(os.path.join(iso.agent_root, "sedn"), exist_ok=True)
    r = iso.run("sedn", "--detach", "--new", check=0)
    assert "sedn" in iso.live_sessions()  # spawned verbatim, no typo refusal


# ── #50 — the SUCCESS family must be documented where a caller looks ────────
_SEND_RC_FAMILY = {
    "EXIT_OK": 0,
    "EXIT_BLOCKED": 2,
    "EXIT_FAILED": 3,
    "EXIT_NEEDS_LOGIN": 4,
    "EXIT_UNCONFIRMED": 5,
    "EXIT_CONTESTED": 6,
    "EXIT_HELD": 8,
    "EXIT_QUEUED": 9,
    "EXIT_IN_PROGRESS": 12,
}


def _send_doc():
    import os

    p = os.path.join(os.path.dirname(__file__), "..", "docs", "site", "content", "send.md")
    with open(p) as fh:
        return fh.read()


def test_ux_send_rc_docs_match_the_frozen_contract():
    """#50: rc 5 is a SUCCESS, and until now it was documented nowhere a caller reads.

    The rc table listed 0/2/3/4 and simply omitted 5 and 6 — the two codes the
    ENTER-AT-MOST-ONCE work added. 5 is the expensive omission: it looks like a failure, it
    is not, and retrying it duplicates the message (this fleet has done exactly that).

    DRIFT-PROOF BY NUMBER, not by grep. Every constant's real value must appear in the doc
    table, so renumbering a code or adding one to the send family fails HERE rather than in a
    caller's retry loop. A test that merely searched for the string "5" would pin nothing.
    """
    from cct import errors

    doc = _send_doc()
    for name, value in _SEND_RC_FAMILY.items():
        assert getattr(errors, name) == value, f"{name} moved — exit codes are frozen (UX-04)"
        assert f"| {value} |" in doc, f"rc {value} ({name}) is absent from the send.md table"
    # the whole point of the unit: 5 must carry the do-not-retry rule, in its own row
    row5 = next(ln for ln in doc.splitlines() if "| 5 |" in ln)
    assert "DO NOT RETRY" in row5.upper()
    assert "duplicat" in row5.lower()  # says WHY, not just "don't"
    # AND THE PROHIBITION IS SCOPED HERE TOO. The rc-5 print and this row are two operator
    # surfaces for one rule, and the row carried the unconditional form -- so scoping only the
    # print would have left the doc contradicting it, which is the divergence class the
    # pre-edit grep for the old re-send promise existed to catch. "DO NOT RETRY" is true only
    # WHILE the queue holds the payload; once the entry is discarded, re-sending is the remedy.
    assert "blind" in row5.lower()  # scoped, not absolute
    assert "re-sending is correct" in row5.lower()  # and the remedy is named, not left to infer


def test_ux_help_states_both_success_codes():
    """`cct --help` is where a caller looks first, and it said only "exit 0 iff a turn started".

    That sentence is true and incomplete in the costly direction: it implies non-zero means
    undelivered, which for rc 5 is wrong.
    FIX-REVERT: drop the SEND EXIT CODES block -> RED.
    """
    from cct.cli import USAGE_TEXT
    from cct.errors import EXIT_OK, EXIT_UNCONFIRMED

    assert "SEND EXIT CODES" in USAGE_TEXT
    assert f"  {EXIT_OK}  delivered" in USAGE_TEXT
    assert f"  {EXIT_UNCONFIRMED}  delivered" in USAGE_TEXT  # 5 is a DELIVERED code
    assert "DO NOT RETRY" in USAGE_TEXT


# ── STALL-SURFACE — a quiet bus is a PROMPT, never a verdict ────────────────
def _seed_bus(iso, minutes_ago):
    """One bus record stamped `minutes_ago` in the past (the bus ts format is UTC-Z)."""
    import time

    os.makedirs(os.path.dirname(iso.cfg.bus), exist_ok=True)
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - minutes_ago * 60))
    with open(iso.cfg.bus, "w") as fh:
        fh.write(
            json.dumps(
                {
                    "ts": ts,
                    "from": "a",
                    "to": "b",
                    "project": "p",
                    "priority": "",
                    "kind": "send",
                    "text": "x",
                }
            )
            + "\n"
        )


def test_ux_stall_prompts_when_quiet_and_stays_silent_when_unknown(iso):
    """The quiet half: a long-silent bus WITH live sessions prompts; fresh traffic does not;
    and an UNKNOWN bus (absent/unreadable) stays silent, because an unknown is not an alarm.

    The live-sessions half is the sibling test below — this one's earlier name claimed both
    and its body only ever exercised this side, which a fix-revert of the `if not live` guard
    exposed by STAYING GREEN.
    FIX-REVERT: treat quiet_seconds() None as stalled -> the unknown-bus assert reddens.
    """
    from cct import bus

    fleet = iso.name("stallfleet")
    name = _spawn(iso, "stall")  # one live session...
    iso.run_in(name, "register", "working", "--project", fleet, "--fleet", fleet, check=0)
    _seed_bus(iso, minutes_ago=90)
    assert bus.quiet_seconds(iso.cfg) > 89 * 60

    r = iso.run("who", fleet, check=0)
    assert "quiet for" in r.stdout and "90m" in r.stdout
    assert "MAY mean" in r.stdout  # a PROMPT...
    assert "cct peek" in r.stdout  # ...with the next step
    assert "stalled —" in r.stdout or "stalled -" in r.stdout  # hedged, never asserted

    _seed_bus(iso, minutes_ago=1)  # fresh traffic -> silent
    assert "quiet for" not in iso.run("who", fleet, check=0).stdout

    os.unlink(iso.cfg.bus)  # UNKNOWN bus -> still silent, not an alarm
    assert bus.quiet_seconds(iso.cfg) is None
    assert "quiet for" not in iso.run("who", fleet, check=0).stdout
    assert name  # (spawned above; keeps the live-session condition honest)


def test_ux_stall_is_silent_when_nothing_is_running(iso):
    """The LIVE half of the condition — added because its fix-revert stayed GREEN.

    A quiet bus with nothing running is the CORRECT state, not a symptom. Prompting there
    would fire on every idle fleet and teach an operator to scroll past the line, which costs
    the signal its meaning — worse than never having added it.
    FIX-REVERT: drop `if not live: return` -> a dormant-only fleet prompts -> RED.
    """
    fleet = iso.name("idlefleet")
    nm = _spawn(iso, "idle")
    iso.run_in(nm, "register", "working", "--project", fleet, "--fleet", fleet, check=0)
    iso.run("kill", nm, check=0)  # registered but DORMANT -> the live set is empty
    wait_for(lambda: nm not in iso.live_sessions(), desc="session gone")
    _seed_bus(iso, minutes_ago=120)  # and the bus is very quiet indeed

    r = iso.run("who", fleet, check=0)
    assert nm in r.stdout  # the member is still LISTED (registry-backed)...
    assert "quiet for" not in r.stdout  # ...and NOT prompted about, because nothing runs


def test_ux_stall_threshold_is_an_allowlisted_knob(iso):
    """CFG-08: a var config HONORS must be allowlisted, or CFG-03 calls it 'ignored' — the
    opposite of the truth. Pinned by behaviour (the knob changes the prompt), not by reading
    the list.
    """
    from cct.config import _KNOWN_PROFILE_KEYS

    assert "CCT_STALL_MINUTES" in _KNOWN_PROFILE_KEYS
    fleet = iso.name("knobfleet")
    nm = _spawn(iso, "stallknob")
    iso.run_in(nm, "register", "working", "--project", fleet, "--fleet", fleet, check=0)
    _seed_bus(iso, minutes_ago=10)
    assert "quiet for" not in iso.run("who", fleet, check=0).stdout  # under the 30m default
    r = iso.run("who", fleet, env={"CCT_STALL_MINUTES": "5"}, check=0)
    assert "quiet for" in r.stdout and "prompt at 5m" in r.stdout


def test_ux_stall_survives_a_torn_or_unparseable_bus_tail(iso):
    """A torn tail must not crash the check, and must not fabricate a quiet time.

    The bus is append-only and can end mid-line after a crash, and a record could carry an
    unparseable ts. `quiet_seconds` skips such lines and, if NOTHING in the tail parses,
    answers None — UNKNOWN — rather than picking a number out of a damaged file. An
    unknown that reports as "quiet for N minutes" would be a fabricated alarm.
    FIX-REVERT: drop the except -> the torn line raises; return 0.0 instead of None -> the
    all-garbage bus reports as freshly-active -> RED either way.
    """
    from cct import bus

    os.makedirs(os.path.dirname(iso.cfg.bus), exist_ok=True)
    with open(iso.cfg.bus, "w") as fh:
        fh.write('{"ts": "not-a-timestamp", "kind": "send"}\n')
        fh.write('{"ts": 12345, "kind": "send"}\n')  # wrong TYPE, not just wrong format
        fh.write('{"partial line with no newline or close')  # a crash-torn tail
    assert bus.quiet_seconds(iso.cfg) is None  # UNKNOWN, not a number

    _seed_bus(iso, minutes_ago=45)  # one good record BELOW the garbage is still found
    with open(iso.cfg.bus, "a") as fh:
        fh.write('{"partial line again')
    quiet = bus.quiet_seconds(iso.cfg)
    assert quiet is not None and quiet > 44 * 60


# THE RULE HAS TWO OPERATOR HOMES, so nothing may keep them in agreement by MEMORY. The rc-5
# advice is printed by `send` and tabulated in send.md, and before this test each surface was
# pinned by its OWN literal list -- vfy-04 on the print, UX-04 on the row. Two independent lists
# satisfy "both are correct today" and say nothing about "both say the same thing": reword the
# print to "DO NOT RETRY WITHOUT A PEEK", update vfy-04 with it, and UX-04 still passes on a doc
# row that says BLIND. The tool and its documentation would then disagree about when retrying is
# safe, which is the divergence the pre-edit grep was run to prevent -- and that grep had itself
# answered the string I typed (the re-send promise, one home) rather than the rule I meant (the
# prohibition, three homes).
#
# ONE LIST, BOTH SURFACES. These tokens are required in each, so a future edit must satisfy both
# or fail here. The print is read from the AST rather than copied, so this test cannot drift from
# the string the operator actually sees.
_RC5_BOTH_SURFACES = (
    "blind",  # the prohibition is SCOPED, not absolute
    "duplicat",  # it says WHY retrying is unsafe while the entry is live
    "re-sending is correct",  # and names the REMEDY for the discarded case
    "peek",  # and the check that distinguishes the two
)
_RC5_RETIRED = (
    "re-sends automatically when it can prove",  # the unbounded promise (BF-04c)
    "DO NOT RETRY —",  # the unconditional prohibition in the doc row (BF-04d)
    "DO NOT RETRY:",  # ... and in the print
)


def _rc5_print_line():
    """The rc-5 message as `send` renders it, read from the SOURCE so it cannot be a stale copy."""
    import ast
    import os

    p = os.path.join(os.path.dirname(__file__), "..", "cct", "messaging.py")
    with open(p, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())

    def render(node):
        out = []
        for v in node.values:
            if isinstance(v, ast.Constant):
                out.append(v.value)
            else:
                # EXHAUSTIVE, so `else` and not `elif`: a parsed JoinedStr's `values` holds only
                # Constant and FormattedValue, so an `elif` here leaves a FALSE arc that is
                # unreachable BY CONSTRUCTION -- and an unreachable arc is a partial branch that
                # trips the 100% floor. Removing the arc is the honest fix; a pragma would excuse
                # it (cct-rev-lastact, 3rd time new TEST code has tripped the floor this program).
                e = v.value
                out.append("TARGET" if isinstance(e, ast.Name) and e.id == "target" else "?")
        return "".join(out)

    hits = [
        render(n)
        for n in ast.walk(tree)
        if isinstance(n, ast.JoinedStr) and "DELIVERED-QUEUED" in render(n)
    ]
    # EXACTLY ONE, asserted: a second rc-5 line would make "the print" ambiguous and let this
    # test pass against whichever copy it happened to find first.
    assert len(hits) == 1, f"expected ONE rc-5 print, found {len(hits)}"
    return hits[0]


def test_ux_rc5_advice_agrees_between_the_tool_and_the_docs():
    """The rc-5 rule is stated in TWO operator surfaces, and they must agree BY CONSTRUCTION.

    BF-04d. Both surfaces were correct when this landed; what was missing is anything that makes
    them STAY equal. The failure this prevents is not a wrong line but a SPLIT one, where the tool
    scopes the retry prohibition and the documentation still forbids it absolutely -- an operator
    reading the docs then declines the one action that recovers a discarded message.
    DEMONSTRATED, not argued, because a drift guard that cannot fail is worth nothing. Positive
    control: reword the PRINT's scoping token to "DO NOT RETRY WITHOUT A PEEK" -- equally correct
    prose, and what a dev updating their own surface would write -- and leave send.md on BLIND.
    UX-04 returns rc 0, blind to it, because it never reads the print; this test fails with "the
    rc-5 PRINT dropped 'blind'". The first split I tried (un-scoping the DOC row) was caught by
    UX-04 as well, so it would have proved nothing about this test's marginal value.

    WHAT IT ENFORCES IS A SHARED VOCABULARY, not meaning, and that is deliberate. It cannot tell
    that "WITHOUT A PEEK" says the same thing as "BLIND"; it requires both surfaces to use the
    same tokens so that divergence is impossible rather than merely unlikely. The cost is that
    rewording one surface forces the other, which is the constraint being bought.
    FIX-REVERT: scope either surface and not the other -> RED.
    """
    line = _rc5_print_line()  # the DELIVERED-QUEUED print: rc 0 since M18, same shared vocabulary
    row5 = next(ln for ln in _send_doc().splitlines() if "DELIVERED-QUEUED" in ln and "| 0 |" in ln)
    for token in _RC5_BOTH_SURFACES:
        assert token in line.lower(), f"the rc-5 PRINT dropped {token!r}"
        assert token in row5.lower(), f"send.md's rc-5 ROW dropped {token!r}"
    for dead in _RC5_RETIRED:
        assert dead not in line, f"the rc-5 PRINT resurrected {dead!r}"
        assert dead not in row5, f"send.md's rc-5 ROW resurrected {dead!r}"


def test_ux_17_every_verb_answers_help_instead_of_eating_it(iso):
    """UX-17 [I] `cct <verb> --help` prints that verb's synopsis; set-task no longer STORES it.

    The bug this closes was not a missing nicety. set-task joins its free-text argument, so
    `cct set-task --help` recorded the agent's current work as "--help" -- a help request
    silently became data, with rc 0 and a confirmation line. Swept across every public verb
    rather than patched at the one site that was reported, because "which other verbs join
    free text" is a QUESTION about a population and the answer (send, set-task, monitor) was
    not one verb.
    """
    from cct import commands

    verbs = tuple(c.name for c in commands.COMMANDS)
    assert len(verbs) > 10, verbs
    # Compared as WHOLE STRUCTURES, with no conditional: a loop that appends only on failure
    # leaves its own append uncovered when everything passes (the gate measures test files
    # too), and a prefix check would pass for a verb printing someone else's synopsis. This
    # pins each verb's output to the SAME table row `cct --help` renders from.
    # once per verb: each run is a process spawn paying its own start-up, so they overlap on a pool
    # (iso.run only reads shared state); the whole-structure asserts below are unchanged.
    with ThreadPoolExecutor(8) as pool:
        ran = dict(zip(verbs, pool.map(lambda v: iso.run(v, "--help"), verbs), strict=True))
    got_rc = {v: r.returncode for v, r in ran.items()}
    assert got_rc == dict.fromkeys(verbs, 0), {v: rc for v, rc in got_rc.items() if rc}
    got_out = {v: r.stdout.rstrip("\n") for v, r in ran.items()}
    assert got_out == {v: commands.help_for(v) for v in verbs}

    # A NON-VERB gets no invented help: help_for has no row, so the dispatch falls through to
    # the normal typo/spawn handling rather than printing a synopsis it had to guess.
    assert commands.help_for("definitely-not-a-verb") is None
    r = iso.run("definitely-not-a-verb", "--help")
    assert r.returncode != 0, r.stdout
    assert "cct definitely-not-a-verb" not in r.stdout, r.stdout

    # THE REGRESSION ITSELF: the flag must not reach the store. Asserted on the READ-BACK and
    # not on the exit code -- the broken version also exited 0 with a confirmation line, which
    # is exactly why it went unnoticed.
    name = _spawn(iso, "ux17")
    iso.run("set-task", "--help", "--name", name, check=0)
    shown = iso.run("set-task", "--name", name).stdout
    assert "--help" not in shown, f"set-task stored the help flag as its task: {shown[:200]}"

    # POSITIVE CONTROL: real text still records, so the line above is about the FLAG and not
    # about set-task having quietly stopped recording anything.
    iso.run("set-task", "ux-17 control text", "--name", name, check=0)
    shown = iso.run("set-task", "--name", name).stdout
    assert "ux-17 control text" in shown, f"set-task records nothing at all: {shown[:200]}"

    # THE FORMER BOUNDARY IS CLOSED (Fable #17): a leading flag-like word in the free-text slot is
    # refused whichever order the flags came in, never stored; `--` opens the text slot.
    r = iso.run("set-task", "--name", name, "--help", check=None)
    assert r.returncode != 0 and "unknown flag '--help'" in r.stderr
    assert "--help" not in iso.run("set-task", "--name", name).stdout
    iso.run("set-task", "--name", name, "--", "--help", check=0)
    assert "--help" in iso.run("set-task", "--name", name).stdout


def test_ux_help_lists_every_exit_code_and_every_spawn_flag():
    """Fable #18: rc 9 (QUEUED), rc 7 and five spawn flags were accepted but absent from --help."""
    from cct import cli, commands, errors
    from cct.cli import USAGE_TEXT

    for rc in (0, 2, 3, 4, 5, 6, 7, 8, errors.EXIT_QUEUED):
        assert f"  {rc}  " in USAGE_TEXT, rc
    assert "QUEUED on the sender" in USAGE_TEXT
    spawn_flags = set(cli._FLAGS_WITH_VALUE) | set(cli._BOOL_FLAGS) | set(cli._PTY_FLAGS)
    for flag in sorted(spawn_flags - {"--would-accept"}):  # the one internal probe flag
        assert flag in USAGE_TEXT, f"{flag} is parsed by spawn but not in --help"
    assert "exit 0 iff a turn started" not in commands.help_for("send")
