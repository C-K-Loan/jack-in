"""AUTH section — #40 token injection (TEST_SPEC §28).

Every claude-process (re)launch reads `<token_dir>/<account>.token` FRESH and
injects it into the CHILD env only (`new-session -e` / session-scoped
`set-environment`) — never the visible command string, never tmux -g, never
mapping/ids/registry JSON, never logs. FAKE tokens only; full Iso sandbox.
"""

import dataclasses
import os
import subprocess
import types

import pytest
from conftest import DUMMY, wait_for

from cct import engines
from cct.errors import CctError
from cct.lifecycle import _auth_env

pytestmark = pytest.mark.integration

FAKE1 = "sk-ant-oat01-FAKE-AUTH-T1"
FAKE2 = "sk-ant-oat01-FAKE-AUTH-T2"
FAKEB = "sk-ant-oat01-FAKE-AUTH-BB"
TOKEN_KEY = "CLAUDE_CODE_OAUTH_TOKEN"  # noqa: S105 env-var NAME, not a secret


def put_token(iso, acct, value):
    d = os.path.join(iso.cct_dir, "tokens")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, acct + ".token")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(value + "\n")  # trailing newline: the reader must strip
    return p


def spawn(iso, suffix, *args, env=None):
    name = iso.name(suffix)
    r = iso.run(name, "--detach", "--new", *args, env=env, check=0)
    iso.wait_ready(name)
    return name, r


def launch_env(iso):
    return iso.dummy_launches()[-1]["env"]


# ── the headline: restart re-reads FRESH (the literal field bug) ───────────


def test_auth_01_restart_picks_up_fresh_token(iso):
    # T1 at spawn -> rewrite the file to T2 -> restart -> the NEW process env
    # carries T2. This is the outage class: restart must never reuse cached
    # creds; the file is re-read AT LAUNCH, every launch.
    p = put_token(iso, "a", FAKE1)
    name, _ = spawn(iso, "au1")
    assert launch_env(iso).get(TOKEN_KEY) == FAKE1
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(FAKE2)
    iso.run("restart", name, check=0)
    wait_for(lambda: len(iso.dummy_launches()) == 2, desc="restarted launch record")
    iso.wait_ready(name)
    assert launch_env(iso).get(TOKEN_KEY) == FAKE2


def test_auth_02_switch_inplace_fresh_token_and_stale_unset(iso):
    # In-place switch (respawn-pane) injects the TARGET account's token via the
    # SESSION env, and a later switch with NO token file UNSETS the stale value
    # instead of letting the old session env leak into the new process.
    iso.setup_account("b")
    pa = put_token(iso, "a", FAKE1)
    put_token(iso, "b", FAKEB)
    name, _ = spawn(iso, "au2")
    assert launch_env(iso).get(TOKEN_KEY) == FAKE1
    iso.run("switch", name, "b", check=0)
    wait_for(lambda: iso.read_mapping(name).get("account") == "b", desc="account -> b")
    wait_for(lambda: len(iso.dummy_launches()) == 2, desc="respawned launch record")
    env = launch_env(iso)
    assert env.get(TOKEN_KEY) == FAKEB and env.get("CLAUDE_CONFIG_DIR", "").endswith("-b")
    # stale-unset arm: back to default with a's token file GONE
    os.unlink(pa)
    os.unlink(os.path.join(iso.cct_dir, "tokens", "b.token"))
    iso.run("switch", name, "a", check=0)
    wait_for(lambda: iso.read_mapping(name).get("account") == "", desc="account cleared")
    wait_for(lambda: len(iso.dummy_launches()) == 3, desc="third launch record")
    assert TOKEN_KEY not in launch_env(iso)  # unset, NOT the stale FAKEB


def test_auth_03_revive_reads_fresh_token(iso):
    # kill + `cct <name>` resume (the revive path USER uses when restart lied):
    # same fresh-read law.
    put_token(iso, "a", FAKE1)
    name, _ = spawn(iso, "au3")
    iso.tmux("kill-session", "-t", f"={name}:")
    wait_for(lambda: name not in iso.live_sessions(), desc="session dead")
    put_token(iso, "a", FAKE2)
    iso.run(name, "--detach", check=0)
    iso.wait_ready(name)
    launch = iso.dummy_launches()[-1]
    assert launch["resumed"] and launch["env"].get(TOKEN_KEY) == FAKE2


def test_auth_04_no_token_file_regression_arm(iso):
    # No tokens dir at all: spawn works untouched (file/keychain auth applies),
    # env carries NO token var, and cct NEVER creates the tokens dir (it is a
    # read-only consumer; minting is out of scope).
    name, r = spawn(iso, "au4")
    assert TOKEN_KEY not in launch_env(iso)
    assert not os.path.exists(os.path.join(iso.cct_dir, "tokens"))


def test_auth_05_env_only_no_leak(iso):
    # The token reaches EXACTLY the child env. It must not appear in: the
    # mapping/ids/registry/bus (any file under CCT_DIR), the tmux GLOBAL env,
    # the visible pane start command, or the spawn's own stdout/stderr.
    put_token(iso, "a", FAKE1)
    name, r = spawn(iso, "au5")
    assert launch_env(iso).get(TOKEN_KEY) == FAKE1  # positive control
    assert FAKE1 not in r.stdout + r.stderr
    for root, _dirs, files in os.walk(iso.cct_dir):
        if os.path.basename(root) == "tokens":
            continue  # the token file itself
        for f in files:
            with open(os.path.join(root, f), errors="replace") as fh:
                assert FAKE1 not in fh.read(), f"token leaked into {root}/{f}"
    assert FAKE1 not in iso.tmux("show-environment", "-g").stdout
    cmdline = iso.tmux("list-panes", "-t", f"={name}:", "-F", "#{pane_start_command}").stdout
    assert FAKE1 not in cmdline  # never the visible command string


def test_auth_06_multi_account_a_neq_b(iso):
    # -a b reads b.token; a default spawn reads a.token — never each other's.
    iso.setup_account("b")
    put_token(iso, "a", FAKE1)
    put_token(iso, "b", FAKEB)
    spawn(iso, "au6b", "--account", "b")
    assert launch_env(iso).get(TOKEN_KEY) == FAKEB
    spawn(iso, "au6a")
    assert launch_env(iso).get(TOKEN_KEY) == FAKE1


def test_auth_07_account_default_selects_full_account_home_and_token(iso):
    # CFG-08 — RESTORED-INVARIANT pin (CCT_ACCOUNT_DEFAULT, reuse-extended). The module
    # invariant (_auth_env FIELD FINDING 1) is "a token is a CREDENTIAL, not a SELECTOR — it
    # rides ALONGSIDE the resolved account's config home". Today's token-only default VIOLATED
    # it (b's token on the DEFAULT home = a credential without its home). CFG-08 makes
    # CCT_ACCOUNT_DEFAULT the LAST rung of the account LADDER, so a fleetless/-a-less spawn
    # resolves to b ENTIRELY: b's config-home (CLAUDE_CONFIG_DIR, the SELECTOR) AND b's token,
    # the SAME account. FIX-REVERT: drop the `or cfg.account_default` ladder rung ->
    # account="" -> no CLAUDE_CONFIG_DIR -> RED.
    acct_dir = iso.setup_account("b")
    put_token(iso, "b", FAKEB)
    spawn(iso, "au7", env={"CCT_ACCOUNT_DEFAULT": "b"})
    env = launch_env(iso)
    assert env.get("CLAUDE_CONFIG_DIR") == acct_dir  # b's config-home (the SELECTOR)...
    assert env.get(TOKEN_KEY) == FAKEB  # ...paired with b's token — one account, home+token


def test_auth_07b_malformed_account_default_refused(iso):
    # A malformed CCT_ACCOUNT_DEFAULT ('../evil' — path traversal shape) is REFUSED loudly at
    # spawn (RES-23 allowlist, validated string == path string), never silently read from
    # outside the config/token dirs. CFG-08: the knob now flows through the account LADDER, so
    # it is caught one rung earlier at _account_env's account-name validation ("invalid account
    # name") rather than _resolved_token_account's ("token account name") — still rc1, loud.
    name = iso.name("au7b")
    r = iso.run(name, "--detach", "--new", env={"CCT_ACCOUNT_DEFAULT": "../evil"})
    assert r.returncode == 1 and "account name" in r.stderr and "../evil" in r.stderr


def test_auth_08_branch_fork_carries_default_token(iso):
    # A branch fork is a fresh claude process too: it launches under the
    # DEFAULT config-home, so it carries the default account's token.
    put_token(iso, "a", FAKE1)
    parent, _ = spawn(iso, "au8")
    iso.run_in(parent, "branch", "topic", "does the fork get auth?", check=0)
    wait_for(lambda: len(iso.dummy_launches()) == 2, desc="branch launch record")
    launch = iso.dummy_launches()[-1]
    # the branch launch, whichever fork mechanism produced it (FULL-HISTORY FORK resumes a
    # pre-seeded clone and carries no --fork-session); the SUBJECT here is the token env
    assert "--resume" in launch["argv"] and launch["env"].get(TOKEN_KEY) == FAKE1


def test_auth_08b_branch_honors_account_default(iso):
    # CFG-08 PIN 2 (fixes hole #2: `cct branch` was broken-on-arrival on the disabled
    # default): with CCT_ACCOUNT_DEFAULT=b a branch fork launches on b's config-home + b's
    # token. FIX-REVERT: branch.py back to `_auth_env(cfg, eng, "")` (default home, no
    # config-home prefix) -> no CLAUDE_CONFIG_DIR + default token -> RED.
    acct_dir = iso.setup_account("b")
    put_token(iso, "a", FAKE1)
    put_token(iso, "b", FAKEB)
    parent, _ = spawn(iso, "au8b")
    iso.run_in(
        parent, "branch", "topic", "honor the default?", env={"CCT_ACCOUNT_DEFAULT": "b"}, check=0
    )
    wait_for(lambda: len(iso.dummy_launches()) == 2, desc="branch launch record")
    env = iso.dummy_launches()[-1]["env"]
    assert env.get("CLAUDE_CONFIG_DIR") == acct_dir and env.get(TOKEN_KEY) == FAKEB


def test_auth_07c_explicit_account_beats_the_default_home(iso):
    # CFG-08 PIN 3: explicit -a WINS over CCT_ACCOUNT_DEFAULT for the config-home (not just the
    # token) — sa.account is the FIRST ladder rung, the knob the last. FIX-REVERT: if the knob
    # rung were placed before sa.account, the explicit account would lose -> this goes RED.
    c_dir = iso.setup_account("c")
    iso.setup_account("b")
    put_token(iso, "b", FAKEB)
    put_token(iso, "c", FAKE2)
    spawn(iso, "au7c", "--account", "c", env={"CCT_ACCOUNT_DEFAULT": "b"})
    env = launch_env(iso)
    assert env.get("CLAUDE_CONFIG_DIR") == c_dir  # explicit c, NOT the default-knob b
    assert env.get(TOKEN_KEY) == FAKE2  # c's token, paired with c's home


def test_auth_07d_knob_unset_is_byte_identical(iso):
    # CFG-08 PIN 4 (rollback = unset the knob): with CCT_ACCOUNT_DEFAULT unset a fleetless
    # spawn AND a branch are byte-identical to today — no CLAUDE_CONFIG_DIR prefix (the
    # ladder's `or cfg.account_default` is inert when account_default=="", falling to "").
    put_token(iso, "a", FAKE1)
    parent, _ = spawn(iso, "au7d")  # no knob, no -a, no fleet
    assert "CLAUDE_CONFIG_DIR" not in launch_env(iso)  # default account, unchanged
    iso.run_in(parent, "branch", "topic", "unset default?", check=0)
    wait_for(lambda: len(iso.dummy_launches()) == 2, desc="branch launch record")
    assert "CLAUDE_CONFIG_DIR" not in iso.dummy_launches()[-1]["env"]  # branch unchanged too


# ── [U] _auth_env as pure logic (branch-coverage arms) ─────────────────────


class TestAuthEnvUnit:
    def test_engine_without_token_env_is_inert(self, iso):
        put_token(iso, "a", FAKE1)
        assert _auth_env(iso.cfg, engines.ENGINES["opencode"], "") == {}

    def test_explicit_account_beats_default(self, iso):
        put_token(iso, "a", FAKE1)
        put_token(iso, "b", FAKEB)
        eng = engines.ENGINES["claude"]
        assert _auth_env(iso.cfg, eng, "b") == {TOKEN_KEY: FAKEB}
        # default-family synonyms all resolve to the same (default) token
        for a in ("", "a", "default", "main"):
            assert _auth_env(iso.cfg, eng, a) == {TOKEN_KEY: FAKE1}

    def test_account_default_fallback_chain(self, iso):
        put_token(iso, "b", FAKEB)
        eng = engines.ENGINES["claude"]
        cfg = dataclasses.replace(iso.cfg, account_default="b")
        assert _auth_env(cfg, eng, "") == {TOKEN_KEY: FAKEB}
        # explicit -a wins over the declared default
        put_token(iso, "c", FAKE2)
        assert _auth_env(cfg, eng, "c") == {TOKEN_KEY: FAKE2}

    def test_missing_and_empty_files_fall_back(self, iso):
        eng = engines.ENGINES["claude"]
        assert _auth_env(iso.cfg, eng, "") == {}  # no dir at all
        put_token(iso, "a", "")  # empty file
        assert _auth_env(iso.cfg, eng, "") == {}
        put_token(iso, "a", "  \n")  # whitespace-only strips to empty
        assert _auth_env(iso.cfg, eng, "") == {}

    def test_token_is_stripped_verbatim_otherwise(self, iso):
        put_token(iso, "a", "  " + FAKE1)
        assert _auth_env(iso.cfg, engines.ENGINES["claude"], "") == {TOKEN_KEY: FAKE1}

    def test_malformed_account_raises_usage(self, iso):
        with pytest.raises(CctError) as e:
            _auth_env(
                dataclasses.replace(iso.cfg, account_default="../evil"),
                engines.ENGINES["claude"],
                "",
            )
        assert "token account name" in str(e.value)


# ── FOLDED FIELD FINDINGS + TMUX-GLOBAL IMMUNITY (2026-07-31) ──────────────


def test_auth_09_token_rides_alongside_config_dir_never_replaces_it(iso):
    # FIELD FINDING 1: a token is an account-scoped CREDENTIAL, not a SELECTOR.
    # Account 'b' launches with BOTH the resolved account's config home AND
    # b's token — the token never stands in for CLAUDE_CONFIG_DIR.
    acct_dir = iso.setup_account("b")
    put_token(iso, "a", FAKE1)
    put_token(iso, "b", FAKEB)
    spawn(iso, "au9", "--account", "b")
    env = launch_env(iso)
    assert env.get("CLAUDE_CONFIG_DIR") == acct_dir  # resolved account's home
    assert env.get(TOKEN_KEY) == FAKEB  # paired with ITS token
    assert env.get(TOKEN_KEY) != FAKE1  # never the default account's


def test_auth_10_mismatch_fails_loud_never_borrows_another_token(iso):
    # ARCHITECT RULING (never auto-correct): the resolved account has NO token
    # and NO creds, while another account's token sits on disk. cct must refuse
    # LOUD, name the resolved account, and never run it on the other token.
    # FIX-REVERT: return {} here instead of raising -> a session launches
    # unauthenticated (silent 401s) -> this arm goes RED.
    iso.setup_account("b")
    put_token(iso, "b", FAKEB)  # only B has a token; A is the resolved account
    name = iso.name("au10")
    r = iso.run(name, "--detach", "--new", check=None)
    assert r.returncode != 0
    err = r.stdout + r.stderr
    assert "'a'" in err and "no token" in err  # names the RESOLVED account
    assert "b" in err and "never run" in err  # refuses to borrow B's token
    assert FAKEB not in err  # and never echoes the token itself
    assert name not in iso.live_sessions()  # nothing launched
    # AND NOTHING RECORDED: the refusal used to come AFTER mapping.upsert, so every refused
    # spawn left an orphan dormant mapping (a uuid with no transcript) in `cct ls` forever.
    assert not os.path.exists(iso.mapping_path(name))


def test_auth_10b_a_refused_resume_leaves_the_mapping_untouched(iso):
    """The resume half of the same defect: a dormant session whose launch is refused used to
    have its mapping rewritten first (started_at bumped, resume_status flipped) although it
    never moved. The record must read byte-for-byte as it did before the refusal."""
    from test_rsm import seed_dormant

    iso.setup_account("b")
    put_token(iso, "b", FAKEB)  # only B has a token; the member resolves to A (default)
    name, _uuid = seed_dormant(iso, "au10b")
    with open(iso.mapping_path(name), "rb") as fh:
        before = fh.read()
    r = iso.run(name, "--detach", check=None)
    assert r.returncode != 0 and "never run" in (r.stdout + r.stderr)
    assert name not in iso.live_sessions()
    with open(iso.mapping_path(name), "rb") as fh:
        assert fh.read() == before  # not rewritten, not even started_at


def test_auth_11_missing_token_with_creds_falls_back_warn_once(iso):
    # FIELD FINDING 2: a missing token must NEVER hard-fail when the account
    # has its own file/keychain auth — fall back, warn ONCE, and say tokens are
    # per-host. FIX-REVERT: hard-fail on a missing token -> this arm goes RED.
    with open(os.path.join(iso.claude_dir, ".credentials.json"), "w") as fh:
        fh.write("{}")  # the resolved (default) account HAS its own creds
    name, r = spawn(iso, "au11")
    out = r.stdout + r.stderr
    assert TOKEN_KEY not in launch_env(iso)  # nothing injected
    assert "no token for account 'a'" in out and "PER-HOST" in out  # warned + operator note
    name2, r2 = spawn(iso, "au11b")  # a second spawn in the same hour
    assert "no token for account" not in (r2.stdout + r2.stderr)  # warn-ONCE, not per spawn
    assert name2 in iso.live_sessions()  # and it still launched fine


def test_auth_12_tmux_global_token_is_never_inherited(iso):
    # TMUX-GLOBAL IMMUNITY: a token planted in the tmux server's GLOBAL env
    # (stale experiment, or anything that can talk to the socket) must never
    # reach a cct-spawned child. Every launch SETS or STRIPS both identity vars.
    # FIX-REVERT: drop the `unset` argument -> the planted value leaks -> RED.
    planted = "sk-ant-oat01-FAKE-PLANTED-GLOBAL"
    spawn(iso, "au12seed")  # a live session FIRST: `set-environment -g` needs a running server
    assert iso.tmux("set-environment", "-g", TOKEN_KEY, planted).returncode == 0
    assert iso.tmux("set-environment", "-g", "CLAUDE_CONFIG_DIR", "/tmp/planted").returncode == 0
    assert planted in iso.tmux("show-environment", "-g").stdout  # the plant is REALLY there
    spawn(iso, "au12a")  # no token file: the var must be ABSENT, not inherited
    env = launch_env(iso)
    assert TOKEN_KEY not in env, env.get(TOKEN_KEY)
    assert "CLAUDE_CONFIG_DIR" not in env
    put_token(iso, "a", FAKE1)  # with a token: OURS wins, never the planted one
    spawn(iso, "au12b")
    assert launch_env(iso).get(TOKEN_KEY) == FAKE1


def test_auth_12b_ssh_markers_in_the_tmux_global_env_never_reach_a_pane(iso):
    # claude refuses a pasted screenshot ("no image over SSH") when SSH_CONNECTION / SSH_CLIENT /
    # SSH_TTY are set; a tmux server started over ssh carries them in its global env.
    # FIX-REVERT: drop _SSH_ENV_UNSET from _immunity_unset -> the planted values arrive -> RED.
    spawn(iso, "au12cseed")
    for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"):
        assert iso.tmux("set-environment", "-g", k, "1.2.3.4 1 5.6.7.8 22").returncode == 0
    spawn(iso, "au12c")
    env = launch_env(iso)
    assert not [k for k in env if k.startswith("SSH_")], env


def test_auth_14_warn_stamp_failure_never_blocks_a_spawn(iso):
    # The warn-once stamp is a courtesy, not a gate: an unwritable state dir
    # must still let the fallback spawn proceed (and still warn).
    import dataclasses

    from cct.lifecycle import _warn_once

    cfg = dataclasses.replace(iso.cfg, cct_dir="/proc/nonexistent-cct-dir")
    _warn_once(cfg, "unwritable-stamp-arm", "cct: WARN — unwritable stamp arm")  # must not raise


def test_auth_16_tokenless_engine_switch_touches_no_session_env(iso):
    # The switch path's in-place respawn is shared with TOKEN-LESS engines:
    # codex has no token env, so the session-env transport must be skipped
    # entirely (nothing to set, nothing to unset) while the account home still
    # moves. Live session -> exercises the in-place respawn, not the dormant
    # relaunch (ACC-09 covers that one).
    iso.setup_codex_account("b")
    name = iso.name("au16")
    env = {"CCT_ENGINE_CMD_CODEX": DUMMY}
    iso.run(name, "--engine", "codex", "--detach", env=env, check=0)
    wait_for(iso.dummy_launches, desc="codex up")
    before = len(iso.dummy_launches())
    iso.run("switch", name, "b", env=env, check=0)
    launch = wait_for(
        lambda: iso.dummy_launches()[-1] if len(iso.dummy_launches()) > before else None,
        desc="codex respawn",
    )
    assert launch["env"].get("CODEX_HOME") == iso.codex_dir + "-b"  # account moved
    assert TOKEN_KEY not in launch["env"]  # and no claude token rode along


# ── SECURITY: a token never rides argv (`ps -ef` is readable by every local user) ──


def _argv_leaks(needle):
    """Every live process whose argv contains `needle` (the whole table, not just tmux)."""
    out = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True, text=True).stdout
    return [ln for ln in out.splitlines() if needle in ln and "ps -eo" not in ln]


def test_auth_argv_never_carries_the_token(iso):
    put_token(iso, "a", FAKE1)
    name, _ = spawn(iso, "auargv")
    assert launch_env(iso).get(TOKEN_KEY) == FAKE1  # the child STILL gets it
    assert not _argv_leaks("sk-ant"), "a token reached a process argv"
    # switch/restart go through set_session_env: also off argv
    put_token(iso, "a", FAKE2)
    iso.run("restart", name, check=0)
    wait_for(lambda: len(iso.dummy_launches()) == 2, desc="restarted launch record")
    iso.wait_ready(name)
    assert launch_env(iso).get(TOKEN_KEY) == FAKE2
    assert not _argv_leaks("sk-ant")
    # the one-shot env file is gone once the pane has sourced it
    d = os.path.join(iso.cct_dir, "launch-env")
    assert not os.path.isdir(d) or not os.listdir(d)


def test_auth_tmuxctl_secret_helpers(tmp_path):
    from cct import tmuxctl

    assert tmuxctl.is_secret_env("CLAUDE_CODE_OAUTH_TOKEN", "x")
    assert tmuxctl.is_secret_env("WHATEVER", "sk-ant-x")
    assert not tmuxctl.is_secret_env("CCT_SEND_ORIGIN", "n")
    assert tmuxctl._tq('a"b$c\\d\ne') == '"a\\"b\\$c\\\\d\\ne"'
    tmuxctl._unlink_quiet("")
    tmuxctl._unlink_quiet(str(tmp_path / "absent"))  # missing: no raise


def _fake_tmux(tmp_path, rc=0, boom=False):
    from cct import tmuxctl

    class Cfg:
        cct_dir = str(tmp_path)
        tmux_socket = ""
        tmux_bin = "tmux"
        tmux_timeout = 0
        spawn_lock_wait = 600.0  # the spawn lock bound (the lock is real, in tmp_path)
        env = types.MappingProxyType({})  # titles (#560) read cfg.env

    t = tmuxctl.Tmux(Cfg())
    calls = []

    def run(*args, check=False, stdin=None):
        calls.append((args, stdin))
        if boom and args[0] == "new-session":
            raise RuntimeError("boom")
        return subprocess.CompletedProcess(args, rc if args[0] == "new-session" else 0, "", "e")

    t.run = run
    return t, calls


def test_auth_new_session_secret_off_argv(tmp_path):
    t, calls = _fake_tmux(tmp_path)
    t.new_session_detached("n", "/", "cmd", {TOKEN_KEY: FAKE1, "PLAIN": "v"})
    flat = repr(calls)
    assert "-e', 'PLAIN=v'" in flat and FAKE1 in flat  # FAKE1 only via stdin
    assert all(FAKE1 not in " ".join(a) for a, _ in calls)
    assert any(a[:2] == ("source-file", "-") and FAKE1 in (s or "") for a, s in calls)
    # the file is written 0600 and referenced (not inlined) by the command
    shell = calls[0][0][-1]
    assert shell.startswith(". ") and shell.endswith("; cmd") and FAKE1 not in shell
    path = shell.split()[1].rstrip(";").strip("'")
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"


def test_auth_new_session_failure_removes_secret_file(tmp_path):
    t, _ = _fake_tmux(tmp_path, rc=1)
    with pytest.raises(Exception, match="new-session"):
        t.new_session_detached("n", "/", "cmd", {TOKEN_KEY: FAKE1})
    assert os.listdir(tmp_path / "launch-env") == []
    t, _ = _fake_tmux(tmp_path, boom=True)
    with pytest.raises(RuntimeError):
        t.new_session_detached("n", "/", "cmd", {TOKEN_KEY: FAKE1})
    assert os.listdir(tmp_path / "launch-env") == []


def test_auth_set_session_env_secret_via_stdin(tmp_path):
    t, calls = _fake_tmux(tmp_path)
    t.set_session_env("n", TOKEN_KEY, FAKE1)
    t.set_session_env("n", "PLAIN", "v")
    t.set_session_env("n", TOKEN_KEY, None)
    assert calls[0][0] == ("source-file", "-") and FAKE1 in calls[0][1]
    assert calls[1] == (("set-environment", "-t", "=n", "PLAIN", "v"), None)
    assert calls[2][0] == ("set-environment", "-t", "=n", "-u", TOKEN_KEY)


def test_auth_secret_name_heuristic_is_broad():
    from cct import tmuxctl

    for k in ("OPENAI_KEY", "DB_PASSWD", "X_BEARER", "SESSION_COOKIE", "MY_PRIVATE", "APIKEY"):
        assert tmuxctl.is_secret_env(k, "v"), k
    for v in ("ghp_x", "github_pat_x", "AKIAX", "eyJx", "xoxb-x"):
        assert tmuxctl.is_secret_env("PLAIN", v), v
    assert not tmuxctl.is_secret_env("DISPLAY", ":0")
    assert not tmuxctl.is_secret_env("XAUTHORITY", "/home/x/.Xauthority")


def test_auth_secret_file_dir_forced_0700_and_stale_files_swept(tmp_path):
    d = tmp_path / "launch-env"
    d.mkdir(mode=0o755)
    stale = d / "env-stale"
    stale.write_text("export A=b\n")
    os.utime(stale, (1, 1))  # a pane died before it sourced this one
    fresh = d / "env-fresh"
    fresh.write_text("export A=b\n")
    t, _ = _fake_tmux(tmp_path)
    path = t._write_secret_file({TOKEN_KEY: FAKE1})
    assert oct(os.stat(d).st_mode & 0o777) == "0o700"
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    assert not stale.exists() and fresh.exists()
    # an unreadable stale entry never fails the write (the sweep is best effort)
    os.unlink(fresh)
    os.mkdir(fresh)
    os.utime(fresh, (1, 1))
    t._write_secret_file({TOKEN_KEY: FAKE1})


def test_auth_secret_name_must_be_an_identifier(tmp_path):
    t, calls = _fake_tmux(tmp_path)
    with pytest.raises(CctError, match="not an identifier"):
        t.new_session_detached("n", "/", "cmd", {"X; rm -rf ~; TOKEN": FAKE1})
    with pytest.raises(CctError, match="not an identifier"):
        t.set_session_env("n", "BAD TOKEN", FAKE1)
    assert not calls


_TMUX_SHIM = """#!/bin/sh
# records every tmux argv (NUL-separated, one record per line) then runs the real tmux
printf '%s\\0' "$@" >> "$CCT_TEST_ARGV_LOG"; printf '\\n' >> "$CCT_TEST_ARGV_LOG"
exec {real} "$@"
"""


def test_auth_every_tmux_argv_is_secret_free_across_launch_paths(iso, tmp_path):
    """Spawn, restart (revive) and switch with a FAKE token: no recorded tmux argv holds it."""
    import shutil

    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    shim = shim_dir / "tmux"
    shim.write_text(_TMUX_SHIM.format(real=shutil.which("tmux")))
    shim.chmod(0o755)
    log = tmp_path / "argv.log"
    env = {"PATH": f"{shim_dir}:{os.environ['PATH']}", "CCT_TEST_ARGV_LOG": str(log)}
    put_token(iso, "a", FAKE1)
    name, _ = spawn(iso, "auscan", env=env)
    put_token(iso, "a", FAKE2)
    iso.run("restart", name, env=env, check=0)
    wait_for(lambda: len(iso.dummy_launches()) == 2, desc="restarted launch record")
    iso.wait_ready(name)
    assert launch_env(iso).get(TOKEN_KEY) == FAKE2  # the child still gets the secret
    recorded = log.read_bytes().decode()
    assert recorded.count("new-session") >= 2  # the scan really saw both launches
    assert "sk-ant" not in recorded and FAKE1 not in recorded and FAKE2 not in recorded
    d = os.path.join(iso.cct_dir, "launch-env")
    assert not os.path.isdir(d) or not os.listdir(d)  # every launch file was consumed
