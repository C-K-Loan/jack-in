"""CLI dispatch coverage (QA-03): the argv-parse / usage-error / remote-dispatch
branches of cct/cli.py that the behavioural suites don't already hit.

Two tiers:
  * subprocess tier — bad-usage and flag-combination branches driven through the
    real `bin/cct` via the `iso` fixture (they return normally, so subprocess
    coverage is flushed). Every refusal asserts an observable message, never a
    bare exit code, so flipping the guard flips the test (fix-revert honest).
  * in-process tier — the attach/exec paths (`os.execvp` never returns, so a
    subprocess flushes NO coverage) and the top-level except handlers. These call
    cli functions directly with a sandboxed `iso.cfg`, stubbing the exec so the
    process survives and the post-exec return is observable.

X-07: every created name goes through iso.name(); remote dispatch uses the
argv-recorder ssh stub (CCT_SSH) — nothing reaches a real host or the real ~/.cct.
"""

import os

import pytest

from cct.errors import EXIT_FAILED, EXIT_OK, EXIT_USAGE, CctError

pytestmark = pytest.mark.integration


def rec_env(iso, **kw):
    """CCT_SSH argv-recorder stub (same as test_rmt): records ssh argv, exits 0."""
    return {"CCT_SSH": iso.ssh_recorder(**kw)}


# ── subprocess tier: usage-error dispatch branches ──────────────────────────
def test_cli_usage_branches_refuse(iso):
    """Each first-word dispatch whose bad-arg guard raises usage(): exit 1, a
    message that shows the command syntax, and NO traceback."""
    cases = [
        (["agent-status"], "agent-status"),  # 112
        (["agent-status", "--on"], "--on needs a target"),  # VOC: valueless flag
        (["agent-status", "--name"], "--name needs a session name"),  # VOC
        (["agent-status", "-x", "why"], "agent-status <state>"),  # VOC: flag as state
        (["set-task", "--ref"], "--ref needs a value"),  # STK: valueless flag
        (["set-task", "--done"], "--done needs a value"),  # STK
        (["set-task", "--name"], "--name needs a value"),  # STK
        (["task"], "usage: cct task"),  # #65: the cct-native verb's usage
        (["task", "bogus"], "usage: cct task"),
        (["project"], "usage: cct project"),
        (["project", "register"], "usage: cct project"),  # no --project
        (["branch", "topiconly"], "branch"),  # 173  (rest<2)
        (["account", "add"], "account add"),  # 316
        (["account", "bogus"], "account"),  # 322
        (["broadcast", "--all"], "empty message"),  # 361  (selector, blank msg)
        (["peek"], "peek"),  # 382
        (["rename-fleet", "onlyone"], "rename-fleet"),  # 433
        (["monitor", "--nope"], "unknown arg"),  # 462-463
        (["yolo", "bogus"], "yolo"),  # 608
        (["kill"], "kill"),  # 615
        (["grid"], "grid"),  # 664
        (["adopt", "target", "--nope"], "unknown argument"),  # 681 (677 then 681)
        (["restart"], "restart"),  # 798  (argv!=2)
        (["restore"], "restore"),  # 817  (no fleet, no tags)
        (["tile"], "not a cct command any more"),  # retired word
    ]
    before = iso.live_sessions()
    for args, needle in cases:
        r = iso.run(*args, check=None)
        assert r.returncode != 0, (args, r.stdout, r.stderr)
        assert "Traceback" not in r.stderr, (args, r.stderr)
        assert needle in r.stderr, (args, r.stderr)
    assert iso.live_sessions() == before  # no dispatch spawned anything


def test_deslop_1_doctor_is_a_read_only_verb_never_a_spawn(iso):
    """`cct doctor` was once dropped (and refused); it is a real read-only verb again, so it
    runs its checks and never spawns or attaches a session named doctor."""
    before = iso.live_sessions()
    r = iso.run("doctor", check=None)
    assert r.returncode in (0, 1), (r.returncode, r.stdout, r.stderr)
    assert "cct doctor (read-only):" in r.stdout
    assert iso.live_sessions() == before
    assert not os.path.exists(iso.mapping_path("doctor"))
    assert "doctor" in iso.run("--help", check=0).stdout


def test_cli_c_unknown_flags_rejected_not_swallowed(iso):
    """CLI-HARDEN c: an unknown/malformed flag is a LOUD refusal, never silently
    swallowed as a positional (who) or silently ignored (ls). Per-flag: each flag
    present CHANGES the outcome to exit-nonzero + a naming message.

    Fix-revert 'who-flag-guard'  (drop the who elif)  -> `who --nope` swallowed as
      target -> not EXIT_USAGE -> RED.
    Fix-revert 'log-flag-guard'  (drop the log elif)  -> `log --nope` becomes project
      -> EXIT_OK -> RED.
    Fix-revert 'ls-flag-guard'   (drop the ls scan)   -> `ls --nope` silently ignored
      -> EXIT_OK -> RED.
    """
    before = iso.live_sessions()
    cases = [
        (["who", "--nope"], "who"),  # unknown flag, was: target='--nope'
        (["who", "--host"], "who"),  # --host w/o a value, was: target='--host'
        (["log", "--nope"], "log"),  # was: project='--nope'
        (["ls", "--nope"], "ls"),  # was: silently ignored -> EXIT_OK
        (["ls", "--josn"], "ls"),  # the classic --json typo, silently ignored before
    ]
    for args, needle in cases:
        r = iso.run(*args, check=None)
        assert r.returncode == EXIT_USAGE, (args, r.returncode, r.stdout, r.stderr)
        assert "unknown" in r.stderr and needle in r.stderr, (args, r.stderr)
        assert "Traceback" not in r.stderr, (args, r.stderr)
    # a KNOWN flag still works: bare `ls --json` is accepted (not caught by the guard)
    assert iso.run("ls", "--json", check=None).returncode == EXIT_OK
    # the option-terminator `--` is NOT an unknown flag: it passes through (covers the
    # `not in ("-", "--")` exclusion), never a usage refusal
    for args in (["who", "--"], ["log", "--"], ["ls", "--"]):
        assert iso.run(*args, check=None).returncode != EXIT_USAGE, args
    assert iso.live_sessions() == before  # nothing spawned by any refusal


def test_cli_monitor_interval_once(iso):
    """`monitor --once --interval N` parses the interval branch (459-461) and
    runs a single pass — a bad interval value would blow up the int() parse."""
    r = iso.run("monitor", "--once", "--interval", "5", check=None)
    assert r.returncode == EXIT_OK, r.stderr


def test_cli_restore_tag_parse(iso):
    """`restore --tag <t>` takes the tag branch (811-812) rather than reading a
    fleet positional — a dormant-less run is a clean no-op, not a usage error."""
    r = iso.run("restore", "--tag", iso.name("notag"), check=None)
    # took the tag branch (818-820), not the 'no fleet, no tags' usage (817):
    # the refusal names the tag it searched for, and it is NOT a usage error.
    assert r.returncode != EXIT_USAGE and "tag" in r.stderr and "Traceback" not in r.stderr


def test_cli_hb_status_short_is_ok(iso):
    """`_hb-status` with no name returns EXIT_OK (881) — the poll shim tolerates
    a missing arg rather than erroring."""
    r = iso.run("_hb-status", check=None)
    assert r.returncode == EXIT_OK, r.stderr


def test_cli_pinned_children_short_usage_after_pin(iso):
    """The argv-PINNED detached children strip --cct-dir, then hit their own
    arity guard: `_hb-loop` (871) and `_rename-when-ready` (894). Passing
    --cct-dir gets us past the X-07 refuse gate so the arity branch is reached."""
    r1 = iso.run("_hb-loop", "--cct-dir", iso.cct_dir, "onlyname", check=None)
    assert r1.returncode == EXIT_USAGE and "_hb-loop" in r1.stderr
    r2 = iso.run("_rename-when-ready", "--cct-dir", iso.cct_dir, check=None)
    assert r2.returncode == EXIT_USAGE and "_rename-when-ready" in r2.stderr


# ── subprocess tier: flag-parse branches that fall through to a callee ───────
def test_cli_register_flag_ladder(iso, monkeypatch):
    """register consumes --engine (214-215), --also (220-221), --project/--fleet/-m
    as FLAGS — never as status words. Capture the fleet.register call and assert
    each landed in its slot (a broken elif would leak the value into `status`)."""
    from cct import cli, fleet

    got = {}
    monkeypatch.setattr(
        fleet,
        "register",
        lambda cfg, world, status, **kw: got.update(status=status, **kw) or EXIT_OK,
    )
    rc = cli.cmd_register(
        iso.cfg,
        [
            "some",
            "status",
            "--project",
            "p",
            "--fleet",
            "f",
            "--engine",
            "claude",
            "-m",
            "sonnet",
            "--also",
            "buddy",
        ],
    )
    assert rc == EXIT_OK
    assert got["engine"] == "claude" and got["also"] == "buddy" and got["model"] == "sonnet"
    assert got["project"] == "p" and got["fleet"] == "f"
    assert got["status"] == "some status"  # flags NOT swallowed into the status line


def test_cli_send_option_terminator(iso, monkeypatch):
    """`send -- ...` — after the `--` terminator (494-496) a following `--high` is
    LITERAL, not the flag. Capture messaging.send and assert the terminator made
    `--high` a positional target and high stayed False."""
    from cct import cli, messaging

    got = {}
    monkeypatch.setattr(
        messaging,
        "send",
        lambda cfg, world, target, msg, high, **kw: (
            got.update(target=target, msg=msg, high=high) or EXIT_OK
        ),
    )
    rc = cli.cmd_send(iso.cfg, ["--", "--high", "plainname", "the message"])
    assert rc == EXIT_OK
    # after `--`, `--high` is a literal positional target; high never flips
    assert got == {"target": "--high", "msg": "plainname the message", "high": False}


def test_cli_spawn_flag_needs_value(iso):
    """parse_spawn_args: a value-flag at end-of-argv (536-537) and --tag with no
    value (544-545) both refuse; --tag WITH a value is consumed (546-547) and the
    trailing value-less --engine then trips the same guard."""
    r1 = iso.run("--engine", check=None)
    assert r1.returncode == EXIT_USAGE and "--engine" in r1.stderr  # 537
    r2 = iso.run("--tag", check=None)
    assert r2.returncode == EXIT_USAGE and "--tag" in r2.stderr  # 545
    r3 = iso.run("--tag", iso.name("t"), "--engine", check=None)  # 546-547 then 537
    assert r3.returncode == EXIT_USAGE and "--engine" in r3.stderr


# ── subprocess tier: remote dispatch (argv-recorder ssh stub) ────────────────
def test_cli_remote_dispatch_paths(iso):
    """Every `host:name` / --host branch ships through ssh (recorder), never a
    real host: peek (383-389), kill (619-625), up --host (246-278), who --host
    (643-655)."""
    # peek host:name -> remote.simple(["peek","--",name])
    iso.run("peek", "somehost:rname", env=rec_env(iso), check=None)
    assert any("peek" in " ".join(a) for a in iso.ssh_argv_lines())

    # kill host:name -> remote.simple(["kill","--",name])
    iso.run("kill", "somehost:rname", env=rec_env(iso), check=None)
    assert any("kill" in " ".join(a) for a in iso.ssh_argv_lines())

    # up --host <h> <proj> <role> with the full flag ladder -> remote up. Every
    # up-flag branch (246-262) must be consumed as a flag: if one broke, it would
    # start with '-' and trip the unknown-flag guard (no ssh at all).
    iso.run(
        "up",
        "--host",
        "somehost",
        "--engine",
        "e",
        "-m",
        "m",
        "-a",
        "acct",
        "--fleet",
        "f",
        "--brief",
        "b",
        iso.name("proj"),
        "dev",
        env=rec_env(iso),
        check=None,
    )
    up_cmd = [" ".join(a) for a in iso.ssh_argv_lines() if "up " in " ".join(a)]
    assert up_cmd and iso.name("proj") in up_cmd[-1] and " dev" in up_cmd[-1]

    # who --host <h> <target> -> remote who (the target rides along)
    iso.run("who", "--host", "somehost", "sometarget", env=rec_env(iso), check=None)
    who_cmd = [" ".join(a) for a in iso.ssh_argv_lines() if "who " in " ".join(a)]
    assert who_cmd and "sometarget" in who_cmd[-1]


def test_cli_broadcast_high_all(iso, monkeypatch):
    """`broadcast --high --all <msg>`: the --high (336-337) and --all (338-339)
    branches set the flags and the bare words become the message. Capture the
    call and assert each flag landed (a broken elif would drop it)."""
    from cct import broadcast, cli

    got = {}
    monkeypatch.setattr(
        broadcast,
        "broadcast",
        lambda cfg, world, msg, **kw: got.update(msg=msg, **kw) or EXIT_OK,
    )
    rc = cli.cmd_broadcast(iso.cfg, ["--high", "--all", "hello", "all"])
    assert rc == EXIT_OK
    assert got["high"] is True and got["all_live"] is True and got["msg"] == "hello all"


# ── in-process tier: attach/exec paths + top-level except handlers ───────────
class _Exec(Exception):
    """Stand-in for os.execvp 'never returns' so the driving test regains control."""


def test_cli_spawn_remote_attach_execs(iso, monkeypatch):
    """A single `host:name` positional attaches over ssh (562-567). remote.attach
    execvp's in prod (never returns); we stub it to record + raise so the process
    survives and we can assert the parsed host/name."""
    from cct import cli, remote

    rec = []

    def fake_attach(cfg, host, name):
        rec.append((host, name))
        raise _Exec

    monkeypatch.setattr(remote, "attach", fake_attach)
    with pytest.raises(_Exec):
        cli.cmd_spawn(iso.cfg, ["somehost:sessname"])
    assert rec == [("somehost", "sessname")]


def test_cli_spawn_colon_parse_none_falls_through(iso, monkeypatch):
    """cmd_spawn remote-attach guard: a ':'-bearing positional whose parse_target
    returns None (defensive: the type is tuple|None) falls through (566->568) to
    the normal resolve/attach path. Inject None to exercise the fall-through edge."""
    from cct import cli, remote, tmuxctl
    from cct.resolve import Resolution

    monkeypatch.setattr(remote, "parse_target", lambda t: None)
    rec = []
    monkeypatch.setattr(tmuxctl.Tmux, "attach", lambda self, name: rec.append(name))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)  # #48a: tty attach path
    name = iso.name("colony")
    monkeypatch.setattr(
        cli, "resolve", lambda cfg, world, sa: Resolution(name=name, mode="attach", notes=[])
    )
    rc = cli.cmd_spawn(iso.cfg, ["host:withcolon"])
    assert rc == EXIT_OK and rec == [name]


def test_cli_spawn_attach_mode_returns_ok(iso, monkeypatch):
    """resolve()==attach + no --detach -> world.tmux.attach then return EXIT_OK
    (576-577). Stub attach to record + return so the trailing return runs."""
    from cct import cli, tmuxctl
    from cct.resolve import Resolution

    rec = []
    monkeypatch.setattr(tmuxctl.Tmux, "attach", lambda self, name: rec.append(name))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)  # #48a: tty attach path
    name = iso.name("attachme")
    monkeypatch.setattr(
        cli,
        "resolve",
        lambda cfg, world, sa: Resolution(name=name, mode="attach", notes=["a note"]),
    )
    rc = cli.cmd_spawn(iso.cfg, [name])
    assert rc == EXIT_OK and rec == [name]


def test_cli_spawn_fresh_attach_returns_ok(iso, monkeypatch):
    """resolve()==fresh + no --detach -> create_session then attach + return
    EXIT_OK (582-583). Stub create_session (no real spawn) and attach."""
    from cct import cli, tmuxctl
    from cct.resolve import Resolution

    created = []
    rec = []
    monkeypatch.setattr(cli.lifecycle, "create_session", lambda *a, **k: created.append(1))
    monkeypatch.setattr(tmuxctl.Tmux, "attach", lambda self, name: rec.append(name))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)  # #48a: tty attach path
    name = iso.name("freshme")
    monkeypatch.setattr(cli, "resolve", lambda cfg, world, sa: Resolution(name=name, mode="fresh"))
    rc = cli.cmd_spawn(iso.cfg, [name])
    assert rc == EXIT_OK and created == [1] and rec == [name]


def test_cli_send_parse_target_none_falls_through(iso, monkeypatch):
    """cmd_send remote guard: a `host:name` target whose parse_target returns None
    (defensive: the type is tuple|None) falls through to the LOCAL send (519->526).
    Inject None to exercise the fall-through edge."""
    from cct import cli, messaging, remote

    monkeypatch.setattr(remote, "parse_target", lambda t: None)
    sent = []
    monkeypatch.setattr(
        messaging,
        "send",
        lambda cfg, world, target, msg, high, **kw: sent.append((target, msg, high)) or EXIT_OK,
    )
    rc = cli.cmd_send(iso.cfg, ["somehost:rname", "body text"])
    assert rc == EXIT_OK and sent == [("somehost:rname", "body text", False)]


def test_cli_oserror_handler_is_clean(iso):
    """A filesystem error (CCT_DIR under a non-directory) surfaces as OSError to
    main's handler (910-917): a clean 'filesystem error' message + EXIT_FAILED,
    never a traceback. `yolo forever` writes state, so it reaches ensure_dirs."""
    notdir = os.path.join(iso.state_dir, "iam-a-file")
    with open(notdir, "w") as fh:
        fh.write("x")
    r = iso.run("yolo", "forever", env={"CCT_DIR": os.path.join(notdir, "cct")}, check=None)
    assert r.returncode == EXIT_FAILED, (r.returncode, r.stderr)
    assert "filesystem error" in r.stderr and "Traceback" not in r.stderr


def test_cli_main_no_argv_opens_picker_and_kbint_returns_130(monkeypatch):
    """Two top-level branches in one honest drive:
      * no argv -> main dispatches picker.bare_cct(cfg) (PICK-01, the bare-cct entry);
      * a KeyboardInterrupt bubbling out of dispatch -> main returns 130 (cli.py 931-932).
    Config.from_env is stubbed to a sentinel so no real env/fs is touched."""
    from cct import cli, picker

    monkeypatch.setattr(cli.Config, "from_env", lambda *a, **k: object())
    calls = []

    def boom(cfg):
        calls.append(cfg)
        raise KeyboardInterrupt

    monkeypatch.setattr(picker, "bare_cct", boom)
    rc = cli.main([])
    assert len(calls) == 1  # bare cct dispatched to the picker with the cfg
    assert rc == 130  # 931-932: KeyboardInterrupt -> 130


def _bcast_capture(monkeypatch):
    from cct import broadcast

    got = {}
    monkeypatch.setattr(
        broadcast, "broadcast", lambda cfg, world, msg, **kw: got.update(msg=msg, **kw) or EXIT_OK
    )
    return got


def test_broadcast_names_form_refuses_an_unquoted_message(iso, monkeypatch):
    """Fable #6: `broadcast a b hello world` used to message a and b "world" and treat hello as
    a third target; now unknown targets are refused with the three fixes named."""
    from cct import cli

    got = _bcast_capture(monkeypatch)
    a, b = iso.name("bca"), iso.name("bcb")
    iso.write_mapping(a, uuid="11111111-1111-4111-8111-111111111111", engine="claude")
    iso.write_mapping(b, uuid="22222222-2222-4222-8222-222222222222", engine="claude")
    with pytest.raises(CctError, match=r"not a known session.*Quote the message"):
        cli.cmd_broadcast(iso.cfg, [a, b, "hello", "world"])
    assert got == {}
    assert cli.cmd_broadcast(iso.cfg, [a, b, "hello world"]) == EXIT_OK  # the quoted form
    assert got["msg"] == "hello world" and got["names"] == [a, b]
    assert cli.cmd_broadcast(iso.cfg, ["somehost:far", "hi"]) == EXIT_OK  # host:name is not checked
    with pytest.raises(CctError, match="<message>"):
        cli.cmd_broadcast(iso.cfg, [a])  # no message


def test_broadcast_dashdash_and_file_carry_the_message(iso, monkeypatch, tmp_path):
    from cct import cli

    got = _bcast_capture(monkeypatch)
    a = iso.name("bcc")
    assert cli.cmd_broadcast(iso.cfg, [a, "--", "two", "words", "--high"]) == EXIT_OK
    assert got["msg"] == "two words --high" and got["names"] == [a] and got["high"] is False
    f = tmp_path / "m.txt"
    f.write_text("from a file\n")
    assert cli.cmd_broadcast(iso.cfg, [a, "--file", str(f)]) == EXIT_OK
    assert got["msg"] == "from a file" and got["names"] == [a]
    # selector form + --file / --: names are not mixed in, the message still comes from there
    assert cli.cmd_broadcast(iso.cfg, ["--all", "--file", str(f)]) == EXIT_OK
    assert got["msg"] == "from a file" and got["names"] is None and got["all_live"] is True
    assert cli.cmd_broadcast(iso.cfg, ["--fleet", "f", "--", "x", "y"]) == EXIT_OK
    assert got["msg"] == "x y" and got["names"] is None


def test_free_text_verbs_refuse_a_leading_unknown_flag(iso, monkeypatch):
    """Fable #17: `cct set-task --json` set the task to the text "--json"."""
    from cct import cli, status

    seen = []
    monkeypatch.setattr(status, "set_task", lambda cfg, w, text, **kw: seen.append(text) or 0)
    with pytest.raises(CctError, match=r"unknown flag '--json'.*put -- before"):
        cli.cmd_set_task(iso.cfg, ["--json"])
    assert seen == []
    assert cli.cmd_set_task(iso.cfg, ["--", "--json", "is", "the", "text"]) == 0
    assert cli.cmd_set_task(iso.cfg, ["fixed", "the", "--dry", "path"]) == 0  # later: text
    assert cli.cmd_set_task(iso.cfg, ["a", "--", "b"]) == 0  # a mid-text `--` is text too
    assert seen == ["--json is the text", "fixed the --dry path", "a -- b"]
    monkeypatch.setattr(
        status, "agent_status", lambda cfg, w, st, reason, **kw: seen.append(reason) or 0
    )
    with pytest.raises(CctError, match="unknown flag '--oops'"):
        cli.cmd_agent_status(iso.cfg, ["working", "--oops"])
    assert cli.cmd_agent_status(iso.cfg, ["working", "--", "--ok"]) == 0 and seen[-1] == "--ok"
    from cct import fleet

    monkeypatch.setattr(fleet, "register", lambda cfg, w, text, **kw: seen.append(text) or 0)
    with pytest.raises(CctError, match="unknown flag '--bogus'"):
        cli.cmd_register(iso.cfg, ["--bogus", "desc"])


def test_who_host_relays_json_and_every_tag(iso, monkeypatch):
    """Fable #11: `cct who --host h --json --tag a --tag b` used to print the plain table."""
    from cct import cli, remote

    got = []
    monkeypatch.setattr(
        remote, "simple", lambda cfg, host, argv, **kw: got.append((host, argv)) or 0
    )
    assert (
        cli.cmd_who(iso.cfg, ["--host", "host-b", "--json", "--tag", "a", "--tag", "b", "t"]) == 0
    )
    assert cli.cmd_who(iso.cfg, ["--host", "host-b"]) == 0
    assert got == [
        ("host-b", ["who", "t", "--json", "--tag", "a", "--tag", "b"]),
        ("host-b", ["who"]),
    ]


def test_broadcast_channel_labels_are_not_unquoted_words(iso, monkeypatch):
    """The #44 incident (test_shv_10) needs `broadcast human <msg>` to reach send()'s gate."""
    from cct import cli

    got = _bcast_capture(monkeypatch)
    for label in ("human", "projects"):
        assert cli.cmd_broadcast(iso.cfg, [label, "a message"]) == EXIT_OK
        assert got["names"] == [label] and got["msg"] == "a message"


def test_a_removed_verb_is_refused_with_its_drop_date(monkeypatch):
    """The REMOVED table is empty today (doctor came back), but the mechanism must still refuse."""
    from cct import cli

    monkeypatch.setitem(cli.REMOVED, "oldverb", "2026-01-01")
    with pytest.raises(CctError, match="'oldverb' was removed \\(dropped 2026-01-01\\)") as ei:
        cli._dispatch(object(), ["oldverb"])  # type: ignore[arg-type]
    assert ei.value.exit_code == EXIT_USAGE
