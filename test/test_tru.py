"""TRU — SPAWN-TRUST: the engine's trust dialog must not park a spawn (unit H).

Two tiers. The unit tier drives the resolution, the dispositions and the race on a sandboxed
config, because none of those can be reached through a real dialog. The integration tier proves
the hook is WIRED and that a never-before-seen cwd reaches its brief with ZERO human keys, which
is the acceptance criterion and is not provable from the function alone.

EVERY PATH HERE IS SANDBOXED BY CONSTRUCTION, not by this file being careful: `base_env`
SANDBOXES HOME, and the engine's default-account config file is `$HOME/.claude.json` -- USER's live
226 KB config, written while his own sessions run -- so without that a suite exercising pre-trust
would rewrite it once per spawn test. TRU-11 pins the harness property, TRU-11b pins the gate that
enforces it, and TRU-15 pins the bug class a fake HOME masks.
(An earlier draft of this unit injected `CLAUDE_CONFIG_DIR` instead; it was reverted because a
config home also roots the transcript tree and because the product strips that var from the child
anyway. Said here only because three shipped comments survived that pivot describing the decoy --
if any remain, they are wrong and this is the correct account.)
"""

import json
import os

import pytest
from conftest import wait_for

from cct import trust
from cct.config import Config
from cct.engines import ENGINES

pytestmark = pytest.mark.srcscan  # source-scanning test: runs in `make prepush`

CLAUDE = ENGINES["claude"]
CODEX = ENGINES["codex"]


def _cfg(tmp_path, **env):
    """A Config whose HOME is inside tmp_path, which IS the engine's default-account config home:
    a resolution bug that falls back to $HOME then lands in the sandbox and fails a test instead of
    touching the real file."""
    base = {
        "HOME": str(tmp_path),
        "CCT_DIR": str(tmp_path / "cct"),
        "CCT_PROFILE": str(tmp_path / "no-such-profile"),
    }
    base.update(env)
    return Config.from_env(base)


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _fp(path):
    st = os.stat(path)
    return (st.st_ino, st.st_size, st.st_mtime_ns)


# ── resolution ──────────────────────────────────────────────────────────────
def test_tru_01_the_config_path_comes_from_the_env_the_engine_will_receive(tmp_path):
    """Three sources in precedence order, and the one that must NEVER be used.

    THE FALLBACK IS `$HOME`, NOT `cfg.claude_dir`, and that is the measurement this unit turns on:
    the live default-account file is `$HOME/.claude.json` while `<claude_dir>/.claude.json` existed
    and was FOUR DAYS STALE. Writing the latter would have been a pre-trust that reported success
    and trusted nothing, because the engine never reads it.
    FIX-REVERT: resolve from `cfg.claude_dir` -> the last assertion goes red.
    """
    cfg = _cfg(tmp_path)
    # 1. the ACCOUNT's config home wins (what _account_env puts in env_prefix)
    acct = {"CLAUDE_CONFIG_DIR": str(tmp_path / "claude-b")}
    assert trust.config_file(cfg, CLAUDE, acct) == str(tmp_path / "claude-b" / ".claude.json")
    # 2. else $HOME -- the DEFAULT account sets no override at all (ACC-04)
    assert trust.config_file(cfg, CLAUDE, {}) == str(tmp_path / ".claude.json")
    # ...and NOT the data dir, the stale decoy that started this
    assert trust.config_file(cfg, CLAUDE, {}) != os.path.join(cfg.claude_dir, ".claude.json")
    # 3. THERE IS NO AMBIENT RUNG, and that absence is the assertion: `_immunity_unset` strips the
    # config-home var from the child whenever the account does not set it (#40, test_auth_12), so
    # a default-account engine reads $HOME regardless of what cct was invoked with. Honouring an
    # ambient value would write a file the engine never reads.
    ambient = _cfg(tmp_path, CLAUDE_CONFIG_DIR=str(tmp_path / "ambient"))
    assert trust.config_file(ambient, CLAUDE, {}) == str(tmp_path / ".claude.json")


def test_tru_01b_an_engine_without_a_trust_surface_is_never_written(tmp_path):
    """codex and opencode declare no `trust_file`, so pre-trust is a no-op for them rather than a
    guess at a format cct does not own. codex's store IS writable (measured: config.toml carries
    `[projects."<path>"] trust_level`), and it is QUEUED, not half-done here."""
    cfg = _cfg(tmp_path)
    assert trust.config_file(cfg, CODEX, {}) == ""
    assert trust.pretrust(cfg, CODEX, {}, str(tmp_path)) == "unsupported"
    assert not list(tmp_path.glob("**/*.toml"))  # nothing written anywhere


def test_tru_02_the_key_is_the_physical_path(tmp_path):
    """claude is Node, `process.cwd()` goes through `getcwd()`, and that RESOLVES SYMLINKS --
    measured directly, with tmux's `pane_current_path` agreeing. So a logical cwd must be keyed by
    its target, or the entry is one the engine never looks up.
    FIX-REVERT: return `cwd` unchanged -> the symlink assertions go red.
    """
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    assert trust.trust_key(str(link)) == str(real)
    cfg = _cfg(tmp_path)
    assert trust.pretrust(cfg, CLAUDE, {}, str(link)) == "added"
    # the SAME directory reached by its other spelling is already trusted: ONE key, not two
    assert trust.pretrust(cfg, CLAUDE, {}, str(real)) == "already"
    path = trust.config_file(cfg, CLAUDE, {})
    assert list(_read(path)["projects"]) == [str(real)]


# ── dispositions ────────────────────────────────────────────────────────────
def test_tru_03_a_fresh_account_with_no_config_is_written_from_nothing(tmp_path):
    """ "A missing config file or missing projects map on a fresh account must work" (brief)."""
    cfg = _cfg(tmp_path)
    cwd = tmp_path / "work"
    cwd.mkdir()
    path = trust.config_file(cfg, CLAUDE, {})
    assert not os.path.exists(path)
    assert trust.pretrust(cfg, CLAUDE, {}, str(cwd)) == "added"
    assert _read(path) == {"projects": {str(cwd): {trust.TRUST_KEY: True}}}
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"  # account state is not world-readable


def test_tru_04_an_already_trusted_cwd_is_not_written_at_all(tmp_path):
    """IDEMPOTENT, and the architect made it required rather than nice: writes are then O(new
    cwds) instead of O(spawns), which is what bounds the exposure of a read-modify-swap against a
    file the engine replaces under us. Pinned on the INODE, because that is what a rewrite changes.
    FIX-REVERT: drop the `is True` early return -> the fingerprint changes and this goes red.
    """
    cfg = _cfg(tmp_path)
    cwd = tmp_path / "work"
    cwd.mkdir()
    trust.pretrust(cfg, CLAUDE, {}, str(cwd))
    path = trust.config_file(cfg, CLAUDE, {})
    before = _fp(path)
    assert trust.pretrust(cfg, CLAUDE, {}, str(cwd)) == "already"
    assert _fp(path) == before, "an already-trusted cwd rewrote the config"


def test_tru_05_an_explicit_false_is_flipped_and_an_untrusted_vocabulary_would_not_be(tmp_path):
    """ARCHITECT RULING, on a line my own codex measurement supplied: flip only values that CANNOT
    encode refusal. claude's `false` is measured-ambiguous INITIAL STATE -- 49 of 81 entries carry
    it and 33 of those have run telemetry, so sessions ran under it -- while codex's store uses an
    explicit `trust_level = "untrusted"` vocabulary, which IS a refusal and must never flip. A
    deliberate `--cwd` is fresher intent than an ambiguous old flag.
    The codex half is pinned by TRU-01b (no surface -> never written) until that unit lands.
    """
    cfg = _cfg(tmp_path)
    cwd = tmp_path / "work"
    cwd.mkdir()
    path = trust.config_file(cfg, CLAUDE, {})
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(
            json.dumps({"projects": {str(cwd): {trust.TRUST_KEY: False, "keep": 1}}}, indent=2)
        )
    assert trust.pretrust(cfg, CLAUDE, {}, str(cwd)) == "flipped"
    entry = _read(path)["projects"][str(cwd)]
    assert entry == {trust.TRUST_KEY: True, "keep": 1}  # flipped, and the siblings survive


def test_tru_06_a_torn_config_is_left_exactly_as_it_was(tmp_path):
    """NOT OURS TO REPAIR: rewriting an unparseable config from `{}` would destroy every project
    entry and credential pointer in a 226 KB file. The spawn may then ask; that is strictly better.
    """
    cfg = _cfg(tmp_path)
    path = trust.config_file(cfg, CLAUDE, {})
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("{not json")
    assert trust.pretrust(cfg, CLAUDE, {}, str(tmp_path)) == "unreadable"
    with open(path, encoding="utf-8") as fh:
        assert fh.read() == "{not json"


@pytest.mark.parametrize("payload", ["[1, 2, 3]", '"a string"', '{"projects": "oops"}'])
def test_tru_06b_a_config_of_the_wrong_shape_is_also_left_alone(tmp_path, payload):
    """Parseable JSON is not necessarily a CONFIG. A top-level array, a bare string, or a
    `projects` that is not a map all parse fine and would crash or be clobbered by a writer that
    only checks `json.load` succeeded. Same disposal as a torn file: this is a foreign file on
    uncontrolled input, so the shape is checked rather than assumed, and nothing is repaired.
    """
    cfg = _cfg(tmp_path)
    path = trust.config_file(cfg, CLAUDE, {})
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(payload)
    assert trust.pretrust(cfg, CLAUDE, {}, str(tmp_path)) == "unreadable"
    with open(path, encoding="utf-8") as fh:
        assert fh.read() == payload  # untouched, byte for byte


def test_tru_14b_the_mode_comes_from_the_one_stat_we_already_took(tmp_path):
    """A SIMPLIFICATION PINNED, not a branch covered. The first version read the mode with its own
    `os.stat` plus an `except OSError` fallback; that arc is reachable only if the config is
    DELETED between the fingerprint and the mode read, which tmp+rename has no window for, so the
    floor could only have been satisfied by a contrived patch. The mode now rides the fingerprint:
    one stat, no window, no branch. This pins the observable consequence -- a fresh file is 0600
    and an existing one keeps its own mode (TRU-14) -- plus the shape that makes it true.
    """
    cfg = _cfg(tmp_path)
    path = trust.config_file(cfg, CLAUDE, {})
    assert trust._fingerprint(path) is None  # absent -> no fingerprint, so 0600 by default
    assert trust.pretrust(cfg, CLAUDE, {}, str(tmp_path)) == "added"
    fp = trust._fingerprint(path)
    assert fp is not None and len(fp) == 4 and fp[3] == 0o600  # (ino, size, mtime, MODE)


# ── the bytes, and the race ─────────────────────────────────────────────────
def test_tru_07_everything_outside_the_one_key_survives_byte_for_byte(tmp_path):
    """The brief asks for byte-for-byte preservation elsewhere, and that is achievable rather than
    approximate: `json.dumps(obj, indent=2, ensure_ascii=False)` with no trailing newline is
    BYTE-IDENTICAL to all three live configs (226511, 120700, 32157 bytes). So the file cct leaves
    behind is indistinguishable from one the engine wrote, which is also the acceptance criterion
    ("the trust flag afterwards is exactly what a hand-accepted dialog writes").
    FIX-REVERT: dump with jsonio's frozen bytes (ensure_ascii, no indent) -> the prefix/suffix
    comparisons go red while the semantic ones stay green.
    """
    cfg = _cfg(tmp_path)
    cwd = tmp_path / "work"
    cwd.mkdir()
    path = trust.config_file(cfg, CLAUDE, {})
    os.makedirs(os.path.dirname(path), exist_ok=True)
    original = {
        "numStartups": 7,
        "oauthAccount": {"emailAddress": "someone@example.com"},
        "unicode": "ü — ok",
        "projects": {"/other/project": {trust.TRUST_KEY: True, "lastCost": 0.5}},
        "tipsHistory": {"a": 1},
    }
    raw_before = json.dumps(original, indent=2, ensure_ascii=False)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(raw_before)
    assert trust.pretrust(cfg, CLAUDE, {}, str(cwd)) == "added"
    raw_after = open(path, encoding="utf-8").read()
    after = json.loads(raw_after)
    # every unrelated key, value and ORDER preserved, including the non-ascii one unescaped
    assert list(after) == list(original)
    assert "ü — ok" in raw_after and "\\u" not in raw_after
    for k in ("numStartups", "oauthAccount", "unicode", "tipsHistory"):
        assert after[k] == original[k]
    assert after["projects"]["/other/project"] == original["projects"]["/other/project"]
    # THE WHOLE FILE, NOT A PREFIX. The first version compared only up to `"projects"`, so every
    # byte AFTER the touched key was checked semantically and not textually -- and cct-rev-lastact
    # found a real counterexample that slipped through it: node writes `1e-7` where Python writes
    # `1e-07`, so a float sitting after `projects` is reserialised while all the semantic
    # assertions still pass. Comparing against the full expected dump is the same assertion with
    # no seam to hide in.
    expected = json.dumps(
        {**original, "projects": {**original["projects"], str(cwd): {trust.TRUST_KEY: True}}},
        indent=2,
        ensure_ascii=False,
    )
    assert raw_after == expected


def test_tru_07b_the_byte_claim_has_a_known_exponent_boundary(tmp_path):
    """THE LIMIT OF THE BYTE CLAIM, pinned as a measurement instead of left as a universal.

    claude is node, and node spells a single-digit negative exponent `1e-7` where Python spells it
    `1e-07`. So a config holding such a float is reserialised in that one position: the value
    round-trips, the engine re-reads it, the write is idempotent so nothing churns -- but
    "byte-for-byte, always" was false and `lastCost` (a real key, and my own fixture's) is exactly
    where such a float lives. None of the three live configs measured contains one.

    This case exists so the boundary is a RECORDED FACT rather than a surprise for the next
    reader: it asserts the mismatch is confined to the exponent spelling and that everything else,
    including the key order and the untouched entries, still survives.
    """
    cfg = _cfg(tmp_path)
    cwd = tmp_path / "work"
    cwd.mkdir()
    path = trust.config_file(cfg, CLAUDE, {})
    os.makedirs(os.path.dirname(path), exist_ok=True)
    node_spelling = '{\n  "projects": {},\n  "lastCost": 1e-7\n}'  # as node would write it
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(node_spelling)
    assert trust.pretrust(cfg, CLAUDE, {}, str(cwd)) == "added"
    raw_after = open(path, encoding="utf-8").read()
    assert "1e-07" in raw_after and "1e-7," not in raw_after  # the one position that changed
    after = json.loads(raw_after)
    assert after["lastCost"] == 1e-7  # same VALUE: the engine reads what it wrote
    assert list(after) == ["projects", "lastCost"]  # order survives
    assert after["projects"][os.path.realpath(cwd)] == {trust.TRUST_KEY: True}


def test_tru_08_a_concurrent_replace_aborts_the_swap_and_leaves_no_tmp(tmp_path, monkeypatch):
    """The engine writes by tmp+RENAME -- measured, the inode changed on all 6 observed writes --
    so a flock on the path protects nothing and the guard has to be a pre-swap re-stat.

    Driven deterministically rather than by racing a real engine: `_fingerprint` reports a
    different identity on the pre-swap check than it did at read time, which is exactly what a
    concurrent rename looks like. After `_ATTEMPTS` the disposition is `raced` -- honest, and the
    spawn then asks rather than silently losing the engine's delta.
    FIX-REVERT: drop the `_fingerprint(path) != before` check -> this returns `added`.
    """
    cfg = _cfg(tmp_path)
    cwd = tmp_path / "work"
    cwd.mkdir()
    path = trust.config_file(cfg, CLAUDE, {})
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"projects": {}}, indent=2))
    seq = iter(range(1000))
    # 4-tuple: (ino, size, mtime_ns, MODE) -- the mode rides the fingerprint so `_swap` needs no
    # second stat, so a stub that models a changing identity has to carry it too.
    monkeypatch.setattr(trust, "_fingerprint", lambda _p: (next(seq), 0, 0, 0o600))
    assert trust.pretrust(cfg, CLAUDE, {}, str(cwd)) == "raced"
    assert not [p for p in os.listdir(os.path.dirname(path)) if ".cct-trust." in p]
    assert _read(path) == {"projects": {}}  # untouched: we aborted rather than clobbered


def test_tru_09_a_failure_is_never_fatal_to_the_spawn(tmp_path, monkeypatch, capsys):
    """A parked spawn beats a FAILED spawn, so every error here is swallowed and surfaced. Same
    side-channel doctrine as the sentinel's: the feature must not take the operation down."""
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(trust, "_pretrust", lambda *_a: (_ for _ in ()).throw(OSError("disk")))
    assert trust.pretrust(cfg, CLAUDE, {}, str(tmp_path)) == "failed"
    assert "pre-trust" in capsys.readouterr().err


# ── the harness property itself ─────────────────────────────────────────────
def test_tru_11_the_suite_cannot_reach_the_real_config(iso):
    """A SAFETY PIN, not a formality: the engine's default-account config file is
    `$HOME/.claude.json`, so a real HOME means every spawn test rewrites USER's live config. §2 was
    revised for exactly this (architect ruling), and HOME is now sandboxed.

    Asserted on the ENV the suite hands cct AND on the resolved path, so either regressing fails,
    and on the real path explicitly so the test cannot pass by resolving somewhere else harmless.
    """
    home = iso.env["HOME"]
    assert home and home.startswith(iso.state_dir), home
    assert "CLAUDE_CONFIG_DIR" not in iso.env  # the injected mechanism is gone, not merely unused
    resolved = trust.config_file(Config.from_env(iso.env), CLAUDE, {})
    assert resolved.startswith(iso.state_dir)
    assert resolved != os.path.join(os.path.expanduser("~"), ".claude.json")


def test_tru_11b_the_pre_flight_gate_refuses_an_unsandboxed_home():
    """THE GUARD ITSELF, driven directly, because an arm on the harness cannot be scored any other
    way: removing the sandbox makes the pre-flight gate refuse the whole suite (rc 3, zero tests
    run), so a mutation whose named test is an ordinary test is UNSCORED rather than killed. The
    guard is louder than a test failure -- which is correct -- so the arm moves to where the guard
    is, the same rule unit G's unpinnable placement established.
    """
    import conftest as C

    roots = ["/sandbox/root"]
    sane = {
        "HOME": "/sandbox/root/home",
        "CCT_DIR": "/sandbox/root/cct",
        "CCT_ROOT": "/sandbox/root/agent",
        "CCT_CLAUDE_DIR": "/sandbox/root/claude",
        "CCT_TRANSCRIPTS_DEST": "/sandbox/root/transcript-backups",
        "CCT_HANDOFF_ROOT": "/sandbox/root/handoff",
        "CCT_PROFILE": "/sandbox/root/none",
        "TMUX_TMPDIR": "/sandbox/root/tmux",
    }
    assert C.assert_sandboxed(sane, roots, {}) == []
    # an ABSENT home is reported, not crashed on, and names itself
    missing = C.assert_sandboxed({k: v for k, v in sane.items() if k != "HOME"}, roots, {})
    assert any("HOME must be SET" in p for p in missing), missing
    # a REAL home is outside every sandbox root, which is the failure that matters
    real = C.assert_sandboxed({**sane, "HOME": os.path.expanduser("~")}, roots, {})
    assert any("HOME=" in p and "outside every sandbox root" in p for p in real), real


def test_tru_15_the_home_derived_paths_in_cct_stay_an_allowlist():
    """THE COMPENSATING CONTROL for sandboxing HOME -- counting what HOME FEEDS, not how often it
    is mentioned.

    `x07-canary-spec.md` section 2 kept HOME REAL deliberately: "cct code paths that hardcode
    `$HOME/...` must be caught, not masked -- a fake HOME would hide exactly the bug class X-07
    exists to find." A sandboxed HOME masks that class from the RUNTIME sweep, so it is pinned
    statically here.

    THE FIRST VERSION OF THIS TEST COUNTED MENTIONS AND WAS A TRIPWIRE ON THE WRONG THING
    (cct-rev-lastact): config.py has ONE producer -- `home = env.get("HOME") or expanduser("~")`
    -- feeding **six** `os.path.join(home, ...)` defaults, and the mention count was 2. So a NEW
    HOME-derived write target could be added with ZERO new hits, by taking one more
    `get("CCT_X_DIR", os.path.join(home, ...))` default. That is precisely the class the real-HOME
    rule caught at runtime. The consumers are counted now, so a seventh default fails here.

    WHAT THIS CONTROL DOES AND DOES NOT ESTABLISH, stated because the earlier docstring overclaimed
    it: it is a tripwire on NEW `$HOME`-derived paths appearing in `cct/`. It does NOT establish
    that the existing ones are harmless -- cct writes into `cct_dir`, `claude_dir`, `codex_dir` and
    `opencode_dir` constantly, and the suite is safe there because every one of them is redirected
    by an explicit `CCT_*` var AND sandbox-checked by `assert_sandboxed`, not because of this list.
    The grep hits include the producer, a `~`-value expansion, a read-only opencode binary probe,
    display-only path abbreviation, and explicit relocate CLI argument expansion (no new write
    default). `trust.py` and `inbound.py` write Claude settings under its effective config home.
    Opted-in DB mirrors write to the legacy dashboard directory. The harness checks those paths.
    """
    import re

    producers = re.compile(r'expanduser\(|["\']HOME["\']')
    consumers = re.compile(r"os\.path\.join\(\s*home\b")
    found = {}
    root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cct")
    for name in sorted(os.listdir(root)):
        if not name.endswith(".py"):
            continue
        lines = [
            line
            for line in open(os.path.join(root, name), encoding="utf-8")
            if not line.strip().startswith("#")
        ]
        p = sum(bool(producers.search(line)) for line in lines)
        c = sum(bool(consumers.search(line)) for line in lines)
        if p or c:
            found[name] = (p, c)
    # Producers (`expanduser(` / "HOME" mentions) are pinned only as MEMBERSHIP: a file that starts
    # using HOME must be justified here, but another mention inside an allowlisted file is not a
    # new write target and no longer fails the gate (G-brittleness). The `join(home)` CONSUMERS
    # are the real tripwire and stay exact.
    consumers_only = {k: v[1] for k, v in found.items() if v[1]}
    assert consumers_only == {
        "clip.py": 1,
        # WRITES `cct-effort-<level>.config.toml` into the codex home the launch reads: the
        # account's CODEX_HOME, else $HOME/.codex (an ambient CODEX_HOME is stripped, so
        # CCT_CODEX_DIR would name a file codex never opens). Only if that dir already exists.
        "codexstart.py": 1,
        "config.py": 6,
        "daemon.py": 2,
        "historykeep.py": 2,  # the engine's own settings.json in a home it is given
        "hostcfg.py": 1,  # READ-only: the account's own ~/.cct/config, whatever HOME says
        "inbound.py": 1,
        "pluginmanifest.py": 2,  # READ-only isfile: a declared credential file and user unit
        "privacy.py": 1,  # READ-only: can the account's own ~/.cct/config be read at all
        "secretprov.py": 1,  # READ-only: <CCT_DIR default ~/.cct>/secrets/<NAME>, never written
        "tmuxctl.py": 1,  # READ-only: is CCT_DIR this account's own ~/.cct (a compare, no write)
        "trust.py": 2,  # the claude config file, and vibe's `$HOME/.vibe` list file (TRV-08)
    }, (
        f"a new join(home) default: {consumers_only}. Justify it, check whether it WRITES, "
        f"and if it is a new directory it needs a CCT_* override and an assert_sandboxed entry."
    )
    assert set(found) == {
        # `_record_error` (errors.jsonl, #849): the log's last-resort `~/.cct` when neither CCT_DIR
        # nor the profile names a dir. Best effort, never raises; every test sets CCT_DIR.
        # expands a `~` TYPED in the Bash command it judges, as the shell will: only to compare the
        # path with the live checkout. No default path, no read or write there. The hook loads
        # this file by path, without the cct package, so there is no Config to ask.
        "checkoutguard.py",
        "cli.py",
        # #83 install_user_shims: creates the xclip / wl-paste SYMLINKS in $HOME/.local/bin, only
        # when this host has no such tool. Reads HOME from cfg.env, which the sandbox redirects
        # (test_paste.py pins both the link and the never-shadow-a-real-tool rule).
        "clip.py",
        "codexstart.py",  # the effort profile, justified at its count above
        "config.py",  # 1 producer + 1 `~`-value expansion; 6 join(home) defaults
        # The dash's existing ~/.cct files may live outside CCT_DIR. Each path has a
        # CCT_DASH_* override; assert_sandboxed checks the resolved destinations.
        # cct-46 poll daemon: mirrors bin/cct's CCT_DIR derivation (HOME -> ~/.cct, profile
        # ~/.cct/config) so the client can find the socket without importing cct. The only write
        # is the 0600 socket inside that CCT_DIR (the sandbox redirects it via CCT_DIR) and its
        # makedirs; no other HOME-derived write target. 3 producers, 2 join(home) consumers.
        "daemon.py",
        "dbsmall.py",  # `~` expansion for explicit overrides
        "engines.py",  # read-only opencode binary probe
        "fleet.py",  # _abbrev_home, display only
        "historykeep.py",  # `~/.claude` expanded INSIDE a cell (python3 -I there), its own home
        "hostcfg.py",  # the read justified at its count above; HOME of a view is the home it reads
        # #130 reads live settings and writes the selected launch account's settings.json.
        # Both use Claude's existing config directory. The harness already checks HOME and
        # the account base, and the isolated tmux server inherits the sandbox HOME.
        "inbound.py",
        # `~` expansion of an explicit CCT_GH_TOKEN_FILE; READ-only, no default path, no write.
        "prverb.py",
        # human-log READS the dash's send log at its default ~/.cct/dash-sends.jsonl (override
        # CCT_DASH_SENDLOG, which the sandbox sets); read-only, no write, no new directory.
        "humanlog.py",
        # Explicit relocate CLI args only: expands ~ for path checks/mapping selection.
        # Writes stay under configured cfg.cct_dir / cfg.projects_dir (and account roots),
        # all redirected by the sandbox. No implicit HOME default or new write target.
        "relocate.py",
        # plugin.json checks: isfile() on a declared credential file or user unit; no write.
        "pluginmanifest.py",
        # HOF: the DEFAULT handoff root `~/Agent-human-handoff` is expanduser'd for the copy
        # destination on the TARGET host (CCT_HANDOFF_ROOT overrides it; when the target IS
        # this host the write goes into that root, operator-configured like ~/Agent itself).
        # Tests always set CCT_HANDOFF_ROOT, and conftest pins the derived default in the
        # `derived` dict (sandboxed HOME), so no test ever touches the real one.
        "handoff.py",
        # the standalone holder expands an explicit `~` in CCT_PTY_DIR like Config does (same
        # rule, pinned equal by test_ptyholder); every file it writes lives under pty_dir/cct_dir,
        # which the sandbox redirects. No implicit HOME default.
        # `stable_entry` (FACE-PATH): READ-only probe of ~/.local/bin/cct, the link a pane command
        # runs through so an install move cannot kill a face. Writes nothing.
        "ptyhost.py",
        # `helper_argv` (HELPER-PATH): the same READ-only probe of ~/.local/bin/cct for detached
        # helper children. Writes nothing.
        "lifecycle.py",
        "ptyholder.py",
        # user hooks: PASSES the HOME variable through to the hook command's trimmed environment
        # (an allowlist name list); it reads and writes nothing under HOME itself.
        "userhooks.py",
        # `cell_home` parses the HOME an `env` argv sets: no path of its own, reads/writes nothing.
        # The secret store's commands start in the account's own home: a working directory only.
        "payloadgate.py",
        # sets HOME inside its own throwaway box; never reads the real one
        "selfcheck.py",
        "privacy.py",  # that same read, justified at its count above
        # the secret provider READS `<CCT_DIR, else ~/.cct>/secrets/<NAME>` (mode 0600 enforced)
        "secretprov.py",
        # uninstall: HOME is the passwd-database home it hands to Config (the caller's HOME is
        # refused if it differs); it only moves the account's own cct files aside (privdirs).
        "uninstall.py",
        # `store_vouches` works out where CCT_DIR alone puts each part of the store, and whether
        # CCT_DIR is this account's own ~/.cct: compares paths, writes nothing
        "tmuxctl.py",
        # THE legitimate $HOME-derived write target: 1 producer mention plus the one
        # `join(home, engine.trust_file)` that IS the config path. Caught by this very pin on its
        # first run against the consumer count, which is the pin behaving correctly on its author.
        "trust.py",
    }, (
        f"the $HOME-derived allowlist changed: {sorted(found)} (files that mention HOME). A new "
        f"site -- or a new default hanging off the existing producer -- is exactly what the "
        f"real-HOME rule used to catch; justify it here, and check whether it WRITES, before "
        f"widening. If it is a new directory, it also needs a CCT_* override and an entry in "
        f"conftest.assert_sandboxed's `derived` dict."
    )


# ── integration: wired, and the acceptance criterion ────────────────────────
def _trusted(iso, cwd, account=""):
    """The trust flag the ENGINE would read, for this account, or None."""
    cfg = Config.from_env(iso.env)
    prefix = {"CLAUDE_CONFIG_DIR": cfg.claude_dir + "-" + account} if account else {}
    # default account -> $HOME/.claude.json, which base_env now sandboxes (§2 revised)
    path = trust.config_file(cfg, ENGINES["dummy"], prefix)
    if not os.path.exists(path):
        return None
    return (_read(path).get("projects") or {}).get(os.path.realpath(cwd), {}).get(trust.TRUST_KEY)


def test_tru_10_a_spawn_into_an_unseen_cwd_is_pre_trusted_and_the_brief_survives(iso):
    """THE ACCEPTANCE CRITERION, end to end: a never-before-seen cwd, zero human keys, brief intact.

    The incident this unit exists for is a spawn that PARKED on the trust modal until USER pressed
    Enter. Here the flag is written BEFORE launch, so the question is answered before it is asked.
    The brief assertion is the other half of the acceptance text -- a fix that suppressed the
    dialog but ate the brief would pass a liveness check and still have failed.
    FIX-REVERT: remove the site-1 hook -> the flag is None.
    """
    fresh = os.path.join(iso.state_dir, "never-seen-before")
    os.makedirs(fresh, exist_ok=True)
    assert _trusted(iso, fresh) is None  # nothing has trusted it yet
    name = iso.name("tru")
    iso.run(name, "--detach", "--cwd", fresh, "--brief", "hello from the brief", check=0)
    iso.wait_ready(name)
    assert _trusted(iso, fresh) is True
    uuid = iso.read_mapping(name)["uuid"]
    wait_for(
        lambda: any("hello from the brief" in x["text"] for x in iso.dummy_received(uuid)),
        desc="the brief reached the engine, not the dialog",
    )


def test_tru_12_the_revive_path_is_pre_trusted_too(iso):
    """ "restart/auto-revive path too: a resume into an untrusted cwd parks the same way" (brief).
    `restart` routes through create_session, so one hook covers it -- asserted rather than assumed,
    because "it goes through the same function" is the kind of claim that stops being true.
    """
    fresh = os.path.join(iso.state_dir, "revive-cwd")
    os.makedirs(fresh, exist_ok=True)
    name = iso.name("truv")
    iso.run(name, "--detach", "--cwd", fresh, check=0)
    iso.wait_ready(name)
    # drop the trust the spawn just wrote, so the RESTART is what has to re-establish it
    cfg = Config.from_env(iso.env)
    path = trust.config_file(cfg, ENGINES["dummy"], {})
    obj = _read(path)
    obj["projects"].pop(os.path.realpath(fresh))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, indent=2, ensure_ascii=False))
    assert _trusted(iso, fresh) is None
    iso.run("restart", name, check=0)
    iso.wait_ready(name)
    assert _trusted(iso, fresh) is True


def test_tru_13_a_switch_pre_trusts_in_the_new_accounts_config(iso):
    """The case the account machinery exists for: a switch moves the session to a DIFFERENT config
    home, so a cwd trusted under the old account is unknown to the new one and the respawn parks
    exactly like a fresh spawn. Site 2 is the only reason this passes.
    FIX-REVERT: remove the site-2 hook -> the account-b flag stays None while default stays True.
    """
    iso.setup_account("b")
    fresh = os.path.join(iso.state_dir, "switch-cwd")
    os.makedirs(fresh, exist_ok=True)
    name = iso.name("trusw")
    iso.run(name, "--detach", "--new", "--cwd", fresh, check=0)
    iso.wait_ready(name)
    assert _trusted(iso, fresh) is True  # default account, from site 1
    assert _trusted(iso, fresh, account="b") is None  # the new account knows nothing of it
    iso.run("switch", name, "b", check=0)
    wait_for(lambda: iso.read_mapping(name).get("account") == "b", desc="account -> b")
    assert _trusted(iso, fresh, account="b") is True


@pytest.mark.parametrize("umask", [0o002, 0o027, 0o077])
@pytest.mark.parametrize("mode", [0o600, 0o644])
def test_tru_14_an_existing_config_keeps_its_own_permissions(tmp_path, mode, umask):
    """`os.replace` carries the TMP's mode, not the destination's, so the mode has to be set before
    the swap or every pre-trust silently re-permissions the engine's config. Preserve what the
    owner chose; only a file cct CREATES gets 0600."""
    cfg = _cfg(tmp_path)
    path = trust.config_file(cfg, CLAUDE, {})
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"projects": {}}, indent=2))
    os.chmod(path, mode)
    # PARAMETRISED OVER UMASK BECAUSE THAT IS WHY THIS WAS GREEN FOR THE WRONG REASON: `os.open`'s
    # mode argument is MASKED, so a 0644 config came back 0640 at umask 0027 and 0600 at 0077 --
    # silently NARROWED, the exact failure this case exists to prevent -- and the interactive umask
    # on this box is 0002, which hid it. The fix is `os.fchmod` after the open; 0o027 alone scores
    # it, and all three are kept so the direction of any future regression is visible.
    previous = os.umask(umask)
    try:
        assert trust.pretrust(cfg, CLAUDE, {}, str(tmp_path)) == "added"
    finally:
        os.umask(previous)
    assert os.stat(path).st_mode & 0o777 == mode


# ── #81: startup-notice flags ───────────────────────────────────────────────
def _no_version(monkeypatch, v="2.1.318"):
    calls = []
    monkeypatch.setattr(trust, "_version_of", lambda argv: calls.append(argv) or v)
    return calls


def test_tru_20_a_fresh_home_gets_the_notice_flags_and_only_those(tmp_path, monkeypatch):
    calls = _no_version(monkeypatch)
    cfg = _cfg(tmp_path)
    path = trust.config_file(cfg, CLAUDE, {})
    assert trust.seed_notices(cfg, CLAUDE, {}) == "seeded"
    assert _read(path) == {
        "hasResetAutoModeOptInForDefaultOffer": True,
        "seenNotifications": list(trust.NOTICE_SEEN),
        "lastReleaseNotesSeen": "2.1.318",
    }  # no onboarding flag: that one also gates login
    assert calls == [["claude"]]
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    before = _fp(path)
    assert trust.seed_notices(cfg, CLAUDE, {}) == "already"
    assert _fp(path) == before and len(calls) == 1  # no rewrite, no second version probe


def test_tru_21_an_existing_value_is_never_overwritten(tmp_path, monkeypatch):
    calls = _no_version(monkeypatch)
    cfg = _cfg(tmp_path)
    path = trust.config_file(cfg, CLAUDE, {})
    mine = {
        "hasResetAutoModeOptInForDefaultOffer": False,
        "lastReleaseNotesSeen": "1.0.0",
        "seenNotifications": ["mine", "rc-active-badge"],
        "numStartups": 3,
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(mine, fh)
    assert trust.seed_notices(cfg, CLAUDE, {}) == "seeded"  # only the two missing ids are added
    got = _read(path)
    assert got["hasResetAutoModeOptInForDefaultOffer"] is False
    assert got["lastReleaseNotesSeen"] == "1.0.0" and got["numStartups"] == 3
    assert got["seenNotifications"] == [
        "mine",
        "rc-active-badge",
        "api-credit-link",
        "remote-control-auto-on",
    ]
    assert calls == []  # lastReleaseNotesSeen was present: the binary is never run


def test_tru_22_a_seenNotifications_of_another_shape_is_left_alone(tmp_path, monkeypatch):  # noqa: N802
    _no_version(monkeypatch)
    cfg = _cfg(tmp_path)
    path = trust.config_file(cfg, CLAUDE, {})
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"seenNotifications": {"x": 1}}, fh)
    assert trust.seed_notices(cfg, CLAUDE, {}) == "seeded"
    assert _read(path)["seenNotifications"] == {"x": 1}


def test_tru_23_no_readable_version_still_seeds_the_rest(tmp_path, monkeypatch):
    _no_version(monkeypatch, v="")
    cfg = _cfg(tmp_path)
    assert trust.seed_notices(cfg, CLAUDE, {}) == "seeded"
    assert "lastReleaseNotesSeen" not in _read(trust.config_file(cfg, CLAUDE, {}))


def test_tru_24_an_overridden_launch_command_is_never_run_for_its_version(tmp_path, monkeypatch):
    calls = _no_version(monkeypatch)
    cfg = _cfg(tmp_path, CCT_ENGINE_CMD_CLAUDE="/some/fake-claude --flag")
    assert trust.seed_notices(cfg, CLAUDE, {}) == "seeded"
    assert calls == [] and "lastReleaseNotesSeen" not in _read(trust.config_file(cfg, CLAUDE, {}))


def test_tru_25_unsupported_unreadable_raced_and_failed_never_raise(tmp_path, monkeypatch, capsys):
    _no_version(monkeypatch)
    cfg = _cfg(tmp_path)
    assert trust.seed_notices(cfg, CODEX, {}) == "unsupported"  # no notice surface
    dummy = ENGINES["dummy"]
    assert trust.seed_notices(cfg, dummy, {}) == "unsupported"  # trust file, but no notice_seed
    path = trust.config_file(cfg, CLAUDE, {})
    for payload in ("{torn", "[1, 2]"):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(payload)
        assert trust.seed_notices(cfg, CLAUDE, {}) == "unreadable"
        assert open(path, encoding="utf-8").read() == payload  # not ours to repair
    os.unlink(path)
    monkeypatch.setattr(trust, "_swap", lambda *a: False)
    assert trust.seed_notices(cfg, CLAUDE, {}) == "raced"
    monkeypatch.setattr(trust, "_swap", lambda *a: (_ for _ in ()).throw(OSError("disk")))
    assert trust.seed_notices(cfg, CLAUDE, {}) == "failed"
    assert "seeding startup notices failed (disk)" in capsys.readouterr().err


def test_tru_26_the_spawn_hook_seeds_and_says_so_once(tmp_path, monkeypatch, capsys):
    from cct import lifecycle

    _no_version(monkeypatch)
    cfg = _cfg(tmp_path)
    cwd = tmp_path / "work"
    cwd.mkdir()
    assert lifecycle._pretrust_cwd(cfg, CLAUDE, {}, str(cwd)) == "added"
    err = capsys.readouterr().err
    assert "pre-seeded claude startup-notice flags" in err and "pre-trusted" in err
    assert lifecycle._pretrust_cwd(cfg, CLAUDE, {}, str(cwd)) == "already"
    assert capsys.readouterr().err == ""  # steady state is silent


def test_tru_30_a_config_linked_into_a_dotfiles_tree_stays_a_link(tmp_path):
    cfg = _cfg(tmp_path)
    real = tmp_path / "dotfiles" / "claude.json"
    real.parent.mkdir()
    real.write_text('{"lastReleaseNotesSeen": "2.1.0"}')
    link = tmp_path / ".claude.json"
    link.symlink_to(real)
    assert trust.pretrust(cfg, CLAUDE, {}, str(tmp_path)) == "added"
    assert trust.seed_notices(cfg, CLAUDE, {}) == "seeded"
    assert link.is_symlink()
    got = _read(real)
    assert got["projects"][os.path.realpath(tmp_path)] == {trust.TRUST_KEY: True}
    assert got["seenNotifications"]
