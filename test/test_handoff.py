"""HOF: `cct handoff` gates, copy, notice and the offline queue, against fakes (no real ssh).

The one exception is the e2e test (test_hof_22): it runs the installed `cct` binary from argv
to the copied file through a FAKE ssh transport (a script that runs the "remote" command
locally, so real rsync copies into a local temp dir) — no host is ever reached.
"""

import io
import json
import os
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from types import SimpleNamespace

import pytest

from cct import handoff as H
from cct import items, netoutbox, payloadgate, remote, secretprov
from cct.config import Config
from cct.errors import (
    EXIT_BLOCKED,
    EXIT_FAILED,
    EXIT_OK,
    EXIT_QUEUED,
    EXIT_USAGE,
    CctError,
)

CP = subprocess.CompletedProcess
PY = sys.executable  # the interpreter the fake ssh transport runs on
_REAL_CLAIM = H._claim_remote  # before any fixture replaces it
_REAL_SH = H._sh  # ditto
_REAL_RSYNC = H._rsync  # ditto


@pytest.fixture
def ho(iso, monkeypatch, tmp_path):
    """A caller session, a report file, a recording transport, and happy-path defaults."""
    proj = tmp_path / "proj"
    proj.mkdir()
    report = proj / "report.md"
    report.write_text("# findings\nfirst line\n")
    name = iso.name("ho")
    iso.write_mapping(name, cwd=str(proj), fleet="fl")
    root = tmp_path / "handoff-root"
    env = dict(iso.env)
    env.update(
        CCT_HANDOFF_HOST="host-a",
        CCT_HANDOFF_ROOT=str(root),
        CCT_TEST_MODE="1",
    )
    cfg = Config.from_env(env)
    log = SimpleNamespace(sh=[], rsync=[], retriers=[], claims=[])
    st = SimpleNamespace(claim_rc=0, claim_out="", rsync_rc=0, rsync_err="")

    def claim(cfg_, host, root_, org, fleet, base, *, is_dir):
        """The happy-path _claim_remote contract: the claimed leaf path, or _OfflineError.

        The FAILURE shapes (a refused claim, an empty answer) are test 15's job, driven
        against the REAL `_claim_remote` — this fake only ever answers the happy path
        (and never touches the disk: the claim's on-disk shape is 14c/14d's job).
        """
        log.claims.append((host, root_, org, fleet, base, is_dir))
        if st.claim_rc == 255:
            raise H._OfflineError(f"'{host}' is unreachable")
        out = st.claim_out or os.path.join(root_, org, fleet, base)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        return out

    def rsync(cfg_, host, src, dst, *, is_dir):
        log.rsync.append((host, src, dst, is_dir))
        return CP([], st.rsync_rc, "", st.rsync_err)

    monkeypatch.setattr(H, "_claim_remote", claim)
    monkeypatch.setattr(H, "_rsync", rsync)
    monkeypatch.setattr(H.remote, "self_labels", lambda cfg_: set())
    monkeypatch.setattr(H.remote, "spawn_retrier", lambda cfg_, host: log.retriers.append(host))
    monkeypatch.setattr("cct.status.identity", lambda cfg_, world, n, verb: (n or name, n or name))
    return SimpleNamespace(
        cfg=cfg,
        name=name,
        proj=str(proj),
        report=str(report),
        root=str(root),
        log=log,
        st=st,
        env=env,
        run=lambda path=None, **kw: H.run(
            cfg, SimpleNamespace(), path or str(report), out=io.StringIO(), **kw
        ),
    )


def _unlock(path):
    import contextlib

    with contextlib.suppress(OSError):
        os.chmod(path, 0o755)


# ── config: host / root / sizes ────────────────────────────────────────────────────────


def test_hof_01_host_must_be_set_and_root_defaults(ho):
    env = {k: v for k, v in ho.env.items() if k != "CCT_HANDOFF_HOST"}
    cfg = Config.from_env(env)
    with pytest.raises(CctError) as e:
        H.run(cfg, SimpleNamespace(), ho.report, out=io.StringIO())
    assert e.value.exit_code == EXIT_USAGE and "CCT_HANDOFF_HOST" in str(e.value)
    with pytest.raises(CctError) as e:
        H.target_host(cfg)
    assert "no handoff host" in str(e.value)
    with pytest.raises(CctError, match="bad handoff host '-bad'"):
        H.target_host(Config.from_env({**env, "CCT_HANDOFF_HOST": "-bad"}))
    with pytest.raises(CctError, match="bad handoff host 'a b'"):
        H.target_host(Config.from_env({**env, "CCT_HANDOFF_HOST": "a b"}))
    assert H.target_host(ho.cfg) == "host-a"
    assert H.root(ho.cfg) == ho.root
    bare = Config.from_env({k: v for k, v in ho.env.items() if k != "CCT_HANDOFF_ROOT"})
    assert H.root(bare) == os.path.expanduser("~/Agent-human-handoff")


def test_hof_02_human_bytes_and_tree_bytes(tmp_path, monkeypatch):
    assert H._human(500) == "500 B"
    assert H._human(2048) == "2.0 KB"
    assert H._human(5 * 1024**2) == "5.0 MB"
    assert H._human(3 * 1024**3) == "3.0 GB"
    assert H._human(2 * 1024**4) == "2.0 TB"  # past the loop: the TB fallthrough
    f = tmp_path / "f"
    f.write_bytes(b"1234")
    d = tmp_path / "d"
    d.mkdir()
    (d / "g").write_bytes(b"12")
    assert H.tree_bytes(str(f)) == 4
    assert H.tree_bytes(str(d)) == 2
    monkeypatch.setattr(os.path, "getsize", lambda p: (_ for _ in ()).throw(OSError))
    assert H.tree_bytes(str(f)) == 0  # unreadable sizes count as 0, never fail the gate
    assert H.tree_bytes(str(d)) == 0


# ── path planning ─────────────────────────────────────────────────────────────────────


def test_hof_03_org_fleet_from_mapping_to_and_traversal(ho, monkeypatch):
    """R1-1/R1-6: mapping -> known org (else misc), --to validated as PLAIN names."""
    monkeypatch.setattr(H.orgs, "folders", lambda cfg: frozenset({"cct"}))
    m = {"cwd": os.path.join(ho.cfg.agent_root, "cct", "proj"), "fleet": "Fleet One"}
    assert H._org_fleet(ho.cfg, m, "") == ("cct", "fleet-one")
    # an UNREGISTERED org folder falls back to misc (the dead-variable fix), not its name
    stranger = {"cwd": os.path.join(ho.cfg.agent_root, "unknownorg", "proj"), "fleet": "fl"}
    assert H._org_fleet(ho.cfg, stranger, "") == ("misc", "fl")
    assert H._org_fleet(ho.cfg, {"cwd": "/elsewhere/x", "fleet": ""}, "") == ("misc", "misc")
    assert H._org_fleet(ho.cfg, {}, "") == ("misc", "misc")
    assert H._org_fleet(ho.cfg, m, "org x/fl 2") == ("org-x", "fl-2")
    # every traversal shape is a usage refusal: slug keeps dots and slashes, so the
    # validation must catch them after it
    for bad in (
        "../.ssh",  # org "..": copies would land NEXT TO the root
        "a/b/../../tmp",  # a fleet with slashes inside
        "a/b/c",  # three components
        "..",
        ".",
        "org/",
        "/abs",
        "org//fleet",
    ):
        with pytest.raises(CctError) as e:
            H._org_fleet(ho.cfg, m, bad)
        assert e.value.exit_code == EXIT_USAGE, bad
    # the belt-and-braces brace: even unvalidated components cannot escape the root
    # (a component with INNER dots like "b/../../tmp" normalizes back inside, so the
    # probes here are the shapes that really walk out: a leading "..")
    root = ho.root
    for org, fleet, base in (("..", ".ssh", "x"), ("..", "..", "x")):
        with pytest.raises(CctError) as e:
            H._check_inside(root, org, fleet, base)
        assert e.value.exit_code == EXIT_USAGE
    H._check_inside(root, "misc", "fl", "2026-12-21-x")  # a well-formed call never trips it


def test_hof_04_leaf_name_rules(ho, tmp_path):
    assert H._leaf_name(ho.report) == time.strftime("%Y-%m-%d") + "-report.md"
    with pytest.raises(CctError, match="cannot use '' as a handoff name"):
        H._leaf_name("/")
    with pytest.raises(CctError, match="cannot use 'nnn"):
        H._leaf_name(str(tmp_path / ("n" * 120)))
    with pytest.raises(CctError, match=r"cannot use 'bad\\nname'"):
        H._leaf_name(str(tmp_path / "bad\nname"))


def test_hof_05_cell_refusal_keys_to_the_callers_own_cell(ho, monkeypatch):
    """R1-3: the cell gate is evaluated on the CALLER's own org/fleet, whatever --to says."""
    cells = set()

    def enabled(cfg, org, fleet, agent=""):
        return (org, fleet) in cells

    monkeypatch.setattr(H.isolation, "enabled", enabled)
    cells.add(("misc", "fl"))  # the caller's OWN pair (its cwd sits outside the agent root)
    with pytest.raises(CctError) as e:
        ho.run()
    assert e.value.exit_code == EXIT_BLOCKED and "sandbox cell" in str(e.value)
    # --to cannot steer the gate away from the caller's own cell
    with pytest.raises(CctError) as e:
        ho.run(to="otherorg/otherfleet")
    assert e.value.exit_code == EXIT_BLOCKED
    cells.clear()
    cells.add(("otherorg", "otherfleet"))  # a --to pair that is itself a cell: refused too
    with pytest.raises(CctError) as e:
        ho.run(to="otherorg/otherfleet")
    assert e.value.exit_code == EXIT_BLOCKED
    cells.clear()
    assert ho.run() == EXIT_OK


# ── gates: size, secrets, cwd ─────────────────────────────────────────────────────────


def test_hof_06_size_cap_and_max_mb(ho, tmp_path, monkeypatch):
    big = Path(ho.proj) / "big.bin"  # inside the session's cwd: the size gate is what fires
    big.write_bytes(b"x" * (H.MB + 1))
    monkeypatch.setattr(H, "MB", 1)  # the DEFAULT cap (200 x 1 byte now): the big file is over
    with pytest.raises(CctError) as e:
        ho.run(str(big))
    assert e.value.exit_code == EXIT_BLOCKED and "cap" in str(e.value)
    monkeypatch.setattr(H, "MB", 1024 * 1024)  # back to real megabytes for the --max-mb cases
    with pytest.raises(CctError) as e:
        ho.run(str(big), max_mb="1")
    assert e.value.exit_code == EXIT_BLOCKED and "--max-mb" in str(e.value)
    assert ho.run(str(big), max_mb="2") == EXIT_OK
    for bad in ("x", "0", "-3"):
        with pytest.raises(CctError) as e:
            ho.run(str(big), max_mb=bad)
        assert e.value.exit_code == EXIT_USAGE
    with pytest.raises(CctError) as e:
        ho.run(str(tmp_path / "nope"))
    assert e.value.exit_code == EXIT_USAGE


def test_hof_07_secret_names_and_content(tmp_path):
    d = tmp_path / "tree"
    d.mkdir()
    (d / "report.md").write_text("all clean here\n")
    assert H.scan_secrets(str(d / "report.md")) == []
    assert H.scan_secrets(str(d)) == []
    # name gate: .env, ssh identities, key files, token words (delimited, so keynotes is fine)
    for base, hit in (
        (".env", True),
        (".env.local", True),
        ("settings.env", True),
        ("id_rsa", True),
        ("server.pem", True),
        ("vault.kdbx", True),
        ("api-key.json", True),
        ("openrouter-token.txt", True),
        ("credentials", True),
        ("keynotes.md", False),
        ("identity.md", False),
        ("report.md", False),
    ):
        p = d / base
        p.write_text("plain text\n")
        assert bool(H.scan_secrets(str(p))) is hit, base
    # a secret-looking DIRECTORY name is caught without reading it
    (d / "tokens").mkdir()
    assert any("tokens" in g and "the name looks" in g for g in H.scan_secrets(str(d)))
    # content gate: the payload gate's token shapes (built at runtime, never as a literal)
    tok = d / "t.md"
    tok.write_text("key: gh" + "p_" + "A" * 33 + "\n")
    assert any("github-token" in g for g in H.scan_secrets(str(tok)))
    jwt = d / "j.md"
    jwt.write_text("auth ey" + "JhbGciOiJIUzI1NiJ9.ey" + "JzdWIiOiIxIn0.SflKxwRJSMeKKF2QT4")
    assert any("jwt" in g for g in H.scan_secrets(str(jwt)))
    pk = d / "k.md"
    pk.write_text("-----BEGIN " + "RSA PRIVATE KEY-----\nabc\n")
    assert any("private-key" in g for g in H.scan_secrets(str(pk)))
    kv = d / "a.md"
    kv.write_text("api_key = " + "v1w2x3y4z5" * 2 + "\n")
    assert any("assigned-secret" in g for g in H.scan_secrets(str(kv)))
    # R1-5: a FIFO in the tree is REFUSED, never opened (open on a writerless fifo hangs)
    fifo = d / "pipe"
    os.mkfifo(fifo)
    assert any("pipe" in g and "special file" in g for g in H.scan_secrets(str(d)))
    with pytest.raises(CctError) as e:  # a fifo as the SOURCE: a usage refusal, not a hang
        H._check_source(str(fifo), "")
    assert e.value.exit_code == EXIT_USAGE and "not a regular file" in str(e.value)
    fifo.unlink()
    # R1-9: a symlink whose TARGET name looks like a key is caught by NAME too
    (d / "id_rsa").write_text("zzz")
    link = d / "notes.txt"
    link.symlink_to(d / "id_rsa")
    assert any("links to id_rsa" in g for g in H.scan_secrets(str(link)))
    # 1344-r1 nit: a top-level SYMLINK source is refused like a special file — rsync -a
    # would ship the LINK (dangling on the target) while the local copy follows it
    with pytest.raises(CctError) as e:
        H._check_source(str(link), "")
    assert e.value.exit_code == EXIT_USAGE and "symbolic link" in str(e.value)
    link.unlink()
    (d / "id_rsa").unlink()
    leak = d / "l.md"
    leak.write_text("the password is hunter2-secret-value\n")
    assert H.scan_secrets(str(leak)) == []
    hs = payloadgate.SecretSet()
    hs.add("hunter2-secret-value")
    assert any("known stored secret value" in g for g in H.scan_secrets(str(leak), hs))


def test_hof_08_run_refuses_secret_tree_with_a_count(ho):
    bad = Path(ho.proj) / "many"
    bad.mkdir()
    for i in range(4):
        (bad / f"t{i}-token.txt").write_text("x\n")
    with pytest.raises(CctError) as e:
        ho.run(str(bad))
    assert e.value.exit_code == EXIT_BLOCKED and "+1 more" in str(e.value)


STORED = "made-up stored value".replace(" ", "-")


@pytest.fixture
def stored(monkeypatch):
    """A secret store that holds STORED; `stored.error` makes it unreadable."""
    st = SimpleNamespace(error="", asked=0)

    def values():
        st.asked += 1
        if st.error:
            raise secretprov.SecretError(st.error)
        hs = payloadgate.SecretSet()
        hs.add(STORED)
        return hs

    monkeypatch.setattr(H.payloadgate, "real_secrets", values)
    return st


ASK = "CCT_PAYLOAD_REAL_SECRETS"


def _run(env, path, **kw):
    return H.run(Config.from_env(env), SimpleNamespace(), path, out=io.StringIO(), **kw)


def test_hof_09_the_stored_secret_check_is_an_opt_in(ho, stored, own):
    Path(ho.report).write_text(f"see {STORED}\n")
    assert ho.run() == EXIT_OK and stored.asked == 0
    with pytest.raises(CctError) as e:
        _run({**ho.env, ASK: "1"}, ho.report)
    assert e.value.exit_code == EXIT_BLOCKED and "known stored secret value" in str(e.value)
    assert STORED not in str(e.value)
    own(**{ASK: "1"})  # the account's own config asks: the caller cannot switch it off
    with pytest.raises(CctError):
        _run({**ho.env, ASK: "0"}, ho.report)


def test_hof_09b_a_store_that_cannot_be_read_refuses_the_handoff(ho, stored):
    stored.error = "CCT_SECRET_LIST_CMD is not set"
    with pytest.raises(CctError) as e:
        _run({**ho.env, ASK: "1"}, ho.report)
    assert e.value.exit_code == EXIT_BLOCKED and stored.error in str(e.value)
    assert ho.log.claims == ho.log.rsync == []


def test_hof_09c_a_queued_row_keeps_the_callers_question(ho, stored):
    """Asked for by environment, queued, then the file changes: the retrier has another env."""
    ho.st.claim_rc = 255
    assert _run({**ho.env, ASK: "1"}, ho.report) == EXIT_QUEUED
    row = netoutbox.pending(ho.cfg, "host-a")[0]
    assert row["real_secrets"] is True
    ho.st.claim_rc = 0
    Path(ho.report).write_text(f"see {STORED}\n")
    rc, detail = H.hop(ho.cfg, "host-a", row)
    assert rc == EXIT_USAGE and "known stored secret value" in detail and STORED not in detail
    assert ho.log.rsync == []


def test_hof_09d_a_row_can_only_switch_the_check_on(ho, stored, own):
    ho.st.claim_rc = 255
    assert ho.run() == EXIT_QUEUED
    row = netoutbox.pending(ho.cfg, "host-a")[0]
    assert row["real_secrets"] is False
    ho.st.claim_rc = 0
    Path(ho.report).write_text(f"see {STORED}\n")
    old = {k: v for k, v in row.items() if k != "real_secrets"}  # queued by an older cct
    assert H.hop(ho.cfg, "host-a", old)[0] == EXIT_OK and stored.asked == 0
    own(**{ASK: "1"})
    for r in (row, old):
        assert H.hop(ho.cfg, "host-a", r)[0] == EXIT_USAGE


def test_hof_09e_a_locked_store_keeps_the_row_and_the_outbox_says_why(ho, stored):
    from cct import cli

    ho.st.claim_rc = 255
    assert _run({**ho.env, ASK: "1"}, ho.report) == EXIT_QUEUED
    row = netoutbox.pending(ho.cfg, "host-a")[0]
    ho.st.claim_rc = 0
    stored.error = "secret grp/name: CCT_SECRET_CMD gave no value for it"
    res = H.hop(ho.cfg, "host-a", row)
    assert res[0] == EXIT_FAILED and ho.log.rsync == []
    assert netoutbox._settle(ho.cfg, "host-a", row, res, False, None) is None
    (shown,) = cli._net_queue_rows(ho.cfg)
    assert shown["state"] == "queued" and stored.error in shown["last"]
    stored.error = ""
    assert H.hop(ho.cfg, "host-a", row)[0] == EXIT_OK


@pytest.mark.parametrize("pad", [0, 1, 7, 20, 40])
def test_hof_09f_an_odd_secret_across_the_chunk_edge_is_found(tmp_path, monkeypatch, pad):
    value = "pässwörd & more!\nand a second line ✓"
    hs = payloadgate.SecretSet()
    hs.add(value)
    monkeypatch.setattr(H, "SCAN_CHUNK", 64)
    monkeypatch.setattr(H, "SCAN_OVERLAP", 1)
    for text in (value, json.dumps({"k": value}), urllib.parse.quote(value)):
        f = tmp_path / "r.md"
        f.write_text("x" * pad + text + "y" * 200, encoding="utf-8")
        assert H._scan_kinds(str(f), hs) == ["known stored secret value"], text


def test_hof_10_scan_chunks_and_unreadable(tmp_path):
    big = tmp_path / "big.md"
    big.write_text(("filler line\n" * 90000) + "gh" + "p_" + "B" * 33)
    assert any("github-token" in g for g in H.scan_secrets(str(big)))  # past the 1 MB boundary
    # unreadable file: no secrets either way (a root run reads 'clean' and still finds
    # nothing), so the asserts hold on any uid — no branch to cover
    locked = tmp_path / "locked.md"
    locked.write_text("clean\n")
    os.chmod(locked, 0o000)
    assert H.scan_secrets(str(locked)) == []
    assert H._scan_kinds(str(locked), payloadgate.SecretSet()) == []
    os.chmod(locked, 0o644)


def test_hof_11_outside_cwd_needs_force_path(ho, tmp_path, monkeypatch):
    outside = tmp_path / "outside.md"
    outside.write_text("someone else's file\n")
    with pytest.raises(CctError) as e:
        ho.run(str(outside))
    assert e.value.exit_code == EXIT_BLOCKED and "--force-path" in str(e.value)
    assert ho.run(str(outside), force_path=True) == EXIT_OK
    # a subfolder of the session's cwd and the cwd itself are allowed
    sub = Path(ho.proj) / "sub"
    sub.mkdir()
    (sub / "s.md").write_text("in project\n")
    assert ho.run(str(sub / "s.md")) == EXIT_OK
    assert ho.run(ho.proj) == EXIT_OK
    # a caller with no mapping (the human at a terminal) is restricted by nothing
    assert H._outside(ho.cfg, {}, "misc", str(outside)) == ""
    # R2-2: --to picks a DESTINATION, it never widens the path gate to another org —
    # a file under a known org's tree stays refused with --to <that org>, no --force-path
    monkeypatch.setattr(H.orgs, "folders", lambda cfg: frozenset({"career"}))
    victim = Path(ho.cfg.agent_root) / "career" / "otherproj" / "v.md"
    victim.parent.mkdir(parents=True)
    victim.write_text("another org's file\n")
    with pytest.raises(CctError) as e:
        ho.run(str(victim), to="career/fl")
    assert e.value.exit_code == EXIT_BLOCKED and "--force-path" in str(e.value)
    assert ho.run(str(victim), to="career/fl", force_path=True) == EXIT_OK  # the explicit override
    assert ho.run(to="career/fl") == EXIT_OK  # an OWN-cwd file lands at the --to pair...
    assert ho.log.claims[-1] == (
        "host-a",
        ho.root,
        "career",
        "fl",
        time.strftime("%Y-%m-%d") + "-report.md",
        False,  # vibe-bug: a FILE handoff claims its leaf as a file
    )


# ── the copy ──────────────────────────────────────────────────────────────────────────


def test_hof_12_run_happy_remote_notice_and_log(ho):
    assert ho.run(note="please look") == EXIT_OK
    host, root, org, fleet, base, is_dir = ho.log.claims[0]
    assert (host, org, fleet) == ("host-a", "misc", "fl")
    assert base == time.strftime("%Y-%m-%d") + "-report.md"
    assert len(ho.log.rsync) == 1 and ho.log.rsync[0][3] is False
    dest = ho.log.rsync[0][2]
    # vibe-bug: a file handoff claims a FILE — the reported path IS the delivered file
    assert dest.endswith(base) and is_dir is False
    row = H.rows(ho.cfg)[-1]
    assert row["from"] == ho.name and row["host"] == "host-a" and row["dest"] == dest
    assert row["org"] == "misc" and row["fleet"] == "fl" and row["note"] == "please look"
    rec = items.rows(ho.cfg)[-1]
    assert rec["kind"] == "fyi" and rec["from"] == ho.name and rec["status"] == "open"
    assert base in rec["text"] and f"host-a:{dest}" in rec["text"]
    assert "preview: # findings" in rec["text"] and "please look" in rec["text"]


def test_hof_13_dir_handoff_and_private_fleet_no_preview(ho, monkeypatch):
    monkeypatch.setattr(H.privacy, "is_private", lambda cfg, who: True)
    assert ho.run(ho.proj) == EXIT_OK
    assert ho.log.rsync[0][3] is True  # a directory rides a trailing "/"
    rec = items.rows(ho.cfg)[-1]
    assert "preview:" not in rec["text"]


def test_hof_14_local_self_copy_suffix_and_locked_root(ho, monkeypatch):
    monkeypatch.setattr(H.remote, "self_labels", lambda cfg: {"host-a"})
    try:
        assert ho.run() == EXIT_OK
        assert ho.log.rsync == []  # this host: no rsync, a plain local copy
        # vibe-bug: a single FILE is claimed as a FILE — the reported path IS the file
        first = Path(H.rows(ho.cfg)[-1]["dest"])
        assert first.is_file() and first.read_text() == "# findings\nfirst line\n"
        assert (first.stat().st_mode & 0o777) == (
            Path(ho.report).stat().st_mode & 0o777
        )  # the local copy keeps the source mode
        assert (Path(ho.root).stat().st_mode & 0o777) == 0o555  # the root is r-x, like ~/Agent
        assert ho.run(ho.proj) == EXIT_OK  # a whole tree: the mkdir claim, a copytree fills it
        tree = Path(H.rows(ho.cfg)[-1]["dest"])
        assert tree.is_dir() and (tree / "report.md").is_file()
        assert ho.run() == EXIT_OK
        second = Path(H.rows(ho.cfg)[-1]["dest"])
        assert second.name == first.name + "-2"  # never overwrites: the next free suffix
        assert second.is_file()  # ...and a file claim walks the suffix as a FILE
        # a NEW org under a locked root is the human's job, not an agent's — a PERMANENT refusal
        # (in the outbox it must fail once, not retry the same doomed claim for 24 h)
        with pytest.raises(CctError) as e:
            H.run(ho.cfg, SimpleNamespace(), ho.report, to="neworg/fl", out=io.StringIO())
        assert e.value.exit_code == EXIT_USAGE and "r-x like ~/Agent" in str(e.value)

        # a leaf create that fails for a REAL reason (the fleet dir locked r-x) is a
        # permanent refusal too — for a FILE claim (O_EXCL open) and a DIR claim (mkdir)
        fleetdir = Path(ho.root) / "misc" / "fl"
        os.chmod(fleetdir, 0o555)
        try:
            with pytest.raises(CctError) as e:
                H.run(ho.cfg, SimpleNamespace(), ho.report, out=io.StringIO())
            assert e.value.exit_code == EXIT_USAGE and "could not create" in str(e.value)
            with pytest.raises(CctError) as e:
                H.run(ho.cfg, SimpleNamespace(), ho.proj, out=io.StringIO())
            assert e.value.exit_code == EXIT_USAGE and "could not create" in str(e.value)
        finally:
            _unlock(fleetdir)

        # a local copy that fails is a failure, never a silent partial — and (1344-r1)
        # it drops the claim it just made: no zero-byte stub at the reported path
        real_copy2 = H.shutil.copy2

        def boom(src, dest, **kw):
            raise OSError("disk on fire")

        monkeypatch.setattr(H.shutil, "copy2", boom)
        with pytest.raises(CctError) as e:
            H.run(ho.cfg, SimpleNamespace(), ho.report, out=io.StringIO())
        assert e.value.exit_code == EXIT_FAILED
        stub = Path(ho.root) / "misc" / "fl" / (first.name + "-3")  # the next free suffix
        assert not stub.exists()  # the failed attempt left NOTHING behind
        monkeypatch.setattr(H.shutil, "copy2", real_copy2)
        assert H.run(ho.cfg, SimpleNamespace(), ho.report, out=io.StringIO()) == EXIT_OK
        again = Path(H.rows(ho.cfg)[-1]["dest"])
        assert again.name == stub.name  # the retry reuses the freed base, not a new suffix
        assert again.is_file() and again.read_text() == "# findings\nfirst line\n"
    finally:
        _unlock(ho.root)


def test_hof_14b_rsync_argv_shape(ho, monkeypatch):
    """One `rsync -a -s -e <cct ssh prefix>` per copy: no --delete, protect-args on."""
    seen = []
    monkeypatch.setattr(
        H.subprocess, "run", lambda argv, **kw: seen.append(argv) or CP([], 0, "", "")
    )
    _REAL_RSYNC(ho.cfg, "host-a", "/s/report.md", "/d/leaf", is_dir=False)
    _REAL_RSYNC(ho.cfg, "host-a", "/s/tree", "/d/leaf2", is_dir=True)
    file_argv, dir_argv = seen
    assert file_argv[:4] == ["rsync", "-a", "-s", "-e"] and "--delete" not in file_argv
    # vibe-bug: a file lands ON its claimed path, EXACTLY (no trailing slash, no basename)
    assert file_argv[-2:] == ["/s/report.md", "host-a:/d/leaf"]
    assert dir_argv[-2] == "/s/tree/" and dir_argv[-1] == "host-a:/d/leaf2/"  # a dir: INTO
    assert "BatchMode=yes" in file_argv[4]  # cct's own ssh settings, like cct move


def test_hof_14c_remote_claim_is_atomic_two_claims_never_share_a_leaf(ho, monkeypatch, tmp_path):
    """R1-4 + vibe-bug: the claim CREATES the leaf — a dir with mkdir, a FILE with an
    O_EXCL noclobber create — so two claims for the same base can never both take it,
    and the leaf's on-disk SHAPE matches the payload. Run for real against the script."""
    import subprocess as sp

    def sh(cfg_, host, script, timeout=120):  # run the REAL claim script locally
        r = sp.run(["sh", "-c", script], capture_output=True, text=True, check=False)
        return CP([], r.returncode, r.stdout, r.stderr)

    monkeypatch.setattr(H, "_sh", sh)
    base = "2026-12-21-report.md"
    for is_dir in (True, False):  # the same protocol must hold for BOTH claim shapes
        root = tmp_path / ("r" if is_dir else "rf")
        kind = "dir" if is_dir else "file"
        try:
            first = _REAL_CLAIM(ho.cfg, "host-a", str(root), "misc", "fl", base, is_dir=is_dir)
            second = _REAL_CLAIM(ho.cfg, "host-a", str(root), "misc", "fl", base, is_dir=is_dir)
            assert first != second and second.endswith(base + "-2")
            # the claim's SHAPE matches the payload — a file claims a FILE, a tree a dir
            assert (Path(first).is_dir(), Path(second).is_dir()) == (
                (True, True) if is_dir else (False, False)
            ), kind
            # an occupied candidate (a FILE at the name) walks the suffix for both shapes
            Path(root, "misc", "fl", base + "-3").write_text("occupied")
            third = _REAL_CLAIM(ho.cfg, "host-a", str(root), "misc", "fl", base, is_dir=is_dir)
            assert third.endswith(base + "-4"), kind
            # R2-3: a DANGLING SYMLINK at the next candidate fails the create (EEXIST)
            # while -e is false — it must walk the suffix, not exit 1 as a permanent refusal
            os.symlink("/gone", Path(root, "misc", "fl", base + "-5"))
            fourth = _REAL_CLAIM(ho.cfg, "host-a", str(root), "misc", "fl", base, is_dir=is_dir)
            assert fourth.endswith(base + "-6"), kind
        finally:
            _unlock(root)  # the claim script locks the root r-x


def test_hof_14d_live_path_a_file_lands_as_a_file_a_dir_as_a_dir(ho, tmp_path):
    """vibe-bug, LIVE PATH: the REAL claim script and the REAL rsync over the local fake
    transport — a single file lands AS A FILE at the reported path, a tree as a directory,
    and two concurrent file claims never share a leaf."""
    fake_ssh = tmp_path / "fake-ssh.py"
    fake_ssh.write_text(
        "import subprocess, sys\n"
        "args = sys.argv[1:]\n"
        "i = 0\n"
        "while i < len(args) and (args[i] == '-o' or args[i].startswith('-o')):\n"
        "    i += 2 if args[i] == '-o' else 1\n"
        "host, rest = args[i], args[i + 1:]\n"  # the fake 'host' is dropped: all local
        "if not rest:\n"
        "    sys.exit(0)\n"
        "if len(rest) == 1 and '\\n' in rest[0]:\n"  # the one-word claim script
        "    sys.exit(subprocess.run(['sh', '-c', rest[0]]).returncode)\n"
        "sys.exit(subprocess.run(rest).returncode)\n"
    )
    os.chmod(fake_ssh, 0o755)
    cfg = Config.from_env(dict(ho.env, CCT_SSH=f"{PY} {fake_ssh}"))
    root = tmp_path / "live"
    src = tmp_path / "handoff-smoke-test.txt"
    src.write_text("the answer is 42\n")
    pack = tmp_path / "pack"
    pack.mkdir()
    (pack / "a.md").write_text("A\n")
    (pack / "b.md").write_text("B\n")
    base, dbase = "2026-12-21-smoke.txt", "2026-12-21-pack"
    try:
        # a FILE: claim as a file, rsync ONTO the exact claimed path
        dest = _REAL_CLAIM(cfg, "host-a", str(root), "misc", "fl", base, is_dir=False)
        assert dest == str(root / "misc" / "fl" / base)
        r = _REAL_RSYNC(cfg, "host-a", str(src), dest, is_dir=False)
        assert r.returncode == 0, r.stderr
        got = root / "misc" / "fl" / base
        assert os.path.isfile(got) and got.read_text() == "the answer is 42\n"
        # a DIR: the mkdir claim, rsync fills it
        ddest = _REAL_CLAIM(cfg, "host-a", str(root), "misc", "fl", dbase, is_dir=True)
        assert os.path.isdir(ddest)
        r = _REAL_RSYNC(cfg, "host-a", str(pack), ddest, is_dir=True)
        assert r.returncode == 0, r.stderr
        assert os.path.isdir(root / "misc" / "fl" / dbase)
        assert (root / "misc" / "fl" / dbase / "a.md").read_text() == "A\n"
        assert (root / "misc" / "fl" / dbase / "b.md").read_text() == "B\n"
        # the suffix RACE for files: two concurrent claims never share a leaf
        import threading

        outs: list[str] = []
        claims = [
            threading.Thread(
                target=lambda: outs.append(
                    _REAL_CLAIM(cfg, "host-a", str(root), "misc", "fl", base, is_dir=False)
                )
            )
            for _ in range(2)
        ]
        for t in claims:
            t.start()
        for t in claims:
            t.join()
        assert len(outs) == 2 and outs[0] != outs[1]
        assert all(os.path.isfile(o) for o in outs)  # both claims hold FILES
    finally:
        _unlock(root)


def test_hof_14e_failed_copy_drops_its_claim_the_retry_lands_at_base(ho, tmp_path, monkeypatch):
    """1344-r1 SHOULD: a FAILED copy leaves no zero-byte stub at the reported path — the
    claim is dropped (only while it is still the empty file/dir the claim made), the retry
    lands at the base name, and a name that is not our empty claim is never touched.
    The real claim script and the real cleanup script over the local fake transport."""
    fake_ssh = tmp_path / "fake-ssh.py"
    fake_ssh.write_text(
        "import subprocess, sys\n"
        "args = sys.argv[1:]\n"
        "i = 0\n"
        "while i < len(args) and (args[i] == '-o' or args[i].startswith('-o')):\n"
        "    i += 2 if args[i] == '-o' else 1\n"
        "host, rest = args[i], args[i + 1:]\n"
        "if not rest:\n"
        "    sys.exit(0)\n"
        "if len(rest) == 1 and '\\n' in rest[0]:\n"
        "    sys.exit(subprocess.run(['sh', '-c', rest[0]]).returncode)\n"
        "sys.exit(subprocess.run(rest).returncode)\n"
    )
    os.chmod(fake_ssh, 0o755)
    cfg = Config.from_env(dict(ho.env, CCT_SSH=f"{PY} {fake_ssh}"))
    monkeypatch.setattr(H, "_claim_remote", _REAL_CLAIM)  # the ho fixture fakes it; this
    # test is about the REAL claim + REAL cleanup over the fake transport
    root = tmp_path / "live"
    fl = root / "misc" / "fl"
    src = tmp_path / "r.md"
    src.write_text("payload\n")
    pack = tmp_path / "pack"
    pack.mkdir()
    (pack / "a.md").write_text("A\n")
    base, dbase = "2026-12-21-r.md", "2026-12-21-pack"
    pp = {"src": str(src), "root": str(root), "org": "misc", "fleet": "fl", "base": base}
    try:
        # the copy FAILS: the just-claimed leaf is dropped — no zero-byte stub
        monkeypatch.setattr(H, "_rsync", lambda *a, **k: CP([], 23, "", "rsync: read error"))
        with pytest.raises(CctError) as e:
            H._deliver(cfg, "host-a", pp)
        assert e.value.exit_code == EXIT_FAILED and "rsync rc 23" in str(e.value)
        assert not (fl / base).exists()  # nothing at the reported path
        # the retry, healthy again, lands AT THE BASE NAME — not a stacked -2 stub
        monkeypatch.setattr(H, "_rsync", _REAL_RSYNC)
        dest = H._deliver(cfg, "host-a", pp)
        assert dest == str(fl / base) and (fl / base).read_text() == "payload\n"
        # a DIR claim is dropped the same way (rmdir of the still-empty dir)
        pd = {"src": str(pack), "root": str(root), "org": "misc", "fleet": "fl", "base": dbase}
        monkeypatch.setattr(H, "_rsync", lambda *a, **k: CP([], 23, "", "boom"))
        with pytest.raises(CctError, match="copy to host-a:"):
            H._deliver(cfg, "host-a", pd)
        assert not (fl / dbase).exists()
        # the guards: only OUR still-empty claim goes — a symlink stays, a file with
        # bytes stays, a filled dir stays (the name is not ours to drop any more)
        keep_link = fl / (base + "-L")
        os.symlink(src, keep_link)
        H._drop_remote_claim(cfg, "host-a", str(keep_link), is_dir=False)
        assert keep_link.is_symlink()
        keep_full = fl / "full.md"
        keep_full.write_text("not ours\n")
        H._drop_remote_claim(cfg, "host-a", str(keep_full), is_dir=False)
        assert keep_full.read_text() == "not ours\n"
        keep_dir = fl / "fulldir"
        keep_dir.mkdir()
        (keep_dir / "x").write_text("x\n")
        H._drop_remote_claim(cfg, "host-a", str(keep_dir), is_dir=True)
        assert keep_dir.is_dir() and (keep_dir / "x").exists()
        # the LOCAL mirror's guards: the same three shapes, plus a swallowed failure
        H._drop_local_claim(str(keep_link), is_dir=False)
        assert keep_link.is_symlink()
        H._drop_local_claim(str(keep_full), is_dir=False)
        assert keep_full.exists()
        H._drop_local_claim(str(keep_dir), is_dir=True)
        assert keep_dir.is_dir()
        H._drop_local_claim(str(fl / "not-there"), is_dir=True)  # OSError swallowed

        # and a cleanup that itself FAILS (the host died mid-cleanup) masks nothing
        def dead_sh(*a, **k):
            raise CctError("ssh: no route to host", EXIT_FAILED)

        monkeypatch.setattr(H, "_sh", dead_sh)
        H._drop_remote_claim(cfg, "host-a", str(fl / base), is_dir=False)  # no raise
        assert (fl / base).is_file()  # untouched — the failure was swallowed
    finally:
        _unlock(root)


def test_hof_15_claim_remote_offline_refused_and_broken(ho, monkeypatch):
    """The REAL `_claim_remote` over a scripted `_sh`: every answer shape it must sort."""

    def sh(rc, out, err):
        return lambda cfg_, host, script, timeout=120: CP([], rc, out, err)

    monkeypatch.setattr(H, "_sh", sh(255, "", "no route to host"))
    with pytest.raises(H._OfflineError):
        _REAL_CLAIM(ho.cfg, "host-a", ho.root, "misc", "fl", "x", is_dir=True)
    with pytest.raises(H._OfflineError):  # the same answers for a FILE claim
        _REAL_CLAIM(ho.cfg, "host-a", ho.root, "misc", "fl", "x", is_dir=False)
    monkeypatch.setattr(H, "_sh", sh(1, "", "mkdir: Permission denied"))
    with pytest.raises(CctError) as e:
        _REAL_CLAIM(ho.cfg, "host-a", ho.root, "neworg", "fl", "x", is_dir=True)
    assert e.value.exit_code == EXIT_USAGE and "r-x like ~/Agent" in str(e.value)
    monkeypatch.setattr(H, "_sh", sh(0, "", ""))  # the host answered nothing usable
    with pytest.raises(CctError) as e:
        _REAL_CLAIM(ho.cfg, "host-a", ho.root, "misc", "fl", "x", is_dir=False)
    assert e.value.exit_code == EXIT_USAGE and "could not create" in str(e.value)
    monkeypatch.setattr(H, "_sh", sh(0, "/r/x\n/r/x-2\n", ""))  # multi-line: the LAST leaf
    assert _REAL_CLAIM(ho.cfg, "host-a", ho.root, "misc", "fl", "x", is_dir=True) == "/r/x-2"
    # a hung or missing ssh is a named failure, never a silent hang
    for boom in (subprocess.TimeoutExpired(["ssh"], 5), OSError("no ssh today")):

        def raise_it(*a, _boom=boom, **kw):
            raise _boom

        monkeypatch.setattr(H.subprocess, "run", raise_it)
        with pytest.raises(CctError) as e:
            _REAL_SH(ho.cfg, "host-a", "true")
        assert e.value.exit_code == EXIT_FAILED and "host-a" in str(e.value)


def test_hof_16_rsync_failures_offline_vs_copy_error(ho):
    ho.st.rsync_rc = 23
    ho.st.rsync_err = "rsync: error: some files could not be transferred"
    with pytest.raises(CctError) as e:
        ho.run()
    assert e.value.exit_code == EXIT_FAILED and "rsync rc 23" in str(e.value)
    # the link dying MID-copy (a healthy claim, then ssh noise) queues, not fails
    ho.st.rsync_rc = 255
    ho.st.rsync_err = "ssh: connect to host host-a: connection refused"
    assert ho.run() == EXIT_QUEUED
    ho.st.rsync_rc = 23
    ho.st.rsync_err = "no route to host"
    assert ho.run() == EXIT_QUEUED


# ── the offline queue and the retrier hop ─────────────────────────────────────────────


def test_hof_17_offline_queues_in_the_net_outbox_then_hop_delivers(ho):
    ho.st.claim_rc = 255
    assert ho.run(note="for review") == EXIT_QUEUED
    assert ho.log.retriers == ["host-a"]
    row = netoutbox.pending(ho.cfg, "host-a")[0]
    assert row["kind"] == H.KIND and row["name"] == H.KIND
    assert row["who"] == ho.name and row["note"] == "for review"
    assert "leaf" not in row  # R1-7: the hop re-derives the leaf at DELIVERY time, not queue time
    assert row["origin"] == f"{ho.name}@{ho.cfg.host_label}"
    assert row["max_mb"] == ""  # R2-6: the row keeps the cap, delivery re-runs the size gate
    out = io.StringIO()
    assert H.ls(ho.cfg, out=out) == EXIT_OK and "none yet" in out.getvalue()
    # delivery by the retrier's hop: copied, logged, noticed — under TODAY'S date
    ho.st.claim_rc = 0
    rc, detail = H.hop(ho.cfg, "host-a", row)
    assert rc == EXIT_OK and "the human notified" in detail
    assert H.rows(ho.cfg)[-1]["dest"].endswith(
        time.strftime("%Y-%m-%d") + "-report.md"
    )  # the copy is faked here (see 14c/23)
    assert items.rows(ho.cfg)[-1]["kind"] == "fyi"


def test_hof_18_hop_permanent_and_transient_answers(ho):
    who = {"who": ho.name, "org": "misc", "fleet": "fl", "note": "", "private": False, "size": 10}
    # a source that vanished is PERMANENT (usage): the row fails for good, sender told
    rc, detail = H.hop(ho.cfg, "host-a", {**who, "src": "/gone"})
    assert rc == EXIT_USAGE and "no longer exists" in detail
    # a source whose name cannot make a leaf any more is permanent too
    rc, detail = H.hop(ho.cfg, "host-a", {**who, "src": "/"})
    assert rc == EXIT_USAGE and "unusable" in detail
    # a source that became secret-looking since queueing is permanent too
    secret = Path(ho.proj) / "s.env"
    secret.write_text("X=y\n")
    rc, detail = H.hop(ho.cfg, "host-a", {**who, "src": str(secret)})
    assert rc == EXIT_USAGE and "secret" in detail
    # a source that became a SYMLINK since queueing is permanent too (the copy would ship
    # the link, not the content — and the secret scan reads the followed file either way)
    real = Path(ho.proj) / "real.md"
    real.write_text("fine\n")
    lnk = Path(ho.proj) / "l.md"
    lnk.symlink_to(real)
    rc, detail = H.hop(ho.cfg, "host-a", {**who, "src": str(lnk)})
    assert rc == EXIT_USAGE and "symbolic link" in detail
    lnk.unlink()
    real.unlink()
    # R2-1: a source swapped for a FIFO since queueing is PERMANENT, never a hang — the
    # delivery re-runs _check_source, so the retrier's drain can never wedge on _preview
    fif = Path(ho.proj) / "f.pipe"
    os.mkfifo(fif)
    try:
        rc, detail = H.hop(ho.cfg, "host-a", {**who, "src": str(fif)})
        assert rc == EXIT_USAGE and "not a regular file" in detail
    finally:
        fif.unlink()
    # R2-6: the size cap re-runs at DELIVERY, on the cap the row kept from queue time —
    # a source that grew past it is permanent too (a retry cannot shrink a file)
    big = Path(ho.proj) / "big.bin"
    big.write_bytes(b"x" * (H.MB + 1))
    ho.st.rsync_rc = 0
    # the row keeps the cap the CALLER asked for at queue time ("1"): grown past it -> permanent
    rc, detail = H.hop(ho.cfg, "host-a", {**who, "src": str(big), "max_mb": "1"})
    assert rc == EXIT_USAGE and "cap" in detail
    # under the DEFAULT cap the same file still delivers: the gate re-ran, it did not guess
    rc, detail = H.hop(ho.cfg, "host-a", {**who, "src": str(big)})
    assert rc == EXIT_OK
    big.unlink()
    # R2-5: a poisoned row (slashes/dots in org/fleet) is a PERMANENT (rc, detail)
    # answer, never a raise — a raise would count as transient and retry until MAX_AGE
    for bad in ("../.ssh", "a/b", "..", "misc/../.ssh"):
        rc, detail = H.hop(ho.cfg, "host-a", {**who, "src": ho.report, "fleet": bad})
        assert rc == EXIT_USAGE, bad
        rc, detail = H.hop(ho.cfg, "host-a", {**who, "src": ho.report, "org": bad})
        assert rc == EXIT_USAGE, bad
    # offline stays queued (None); a copy failure is a transient rc 3
    ho.st.claim_rc = 255
    assert H.hop(ho.cfg, "host-a", {**who, "src": ho.report}) is None
    ho.st.claim_rc = 0
    ho.st.rsync_rc = 23
    ho.st.rsync_err = "disk full"
    rc, detail = H.hop(ho.cfg, "host-a", {**who, "src": ho.report})
    assert rc == EXIT_FAILED and "rsync rc 23" in detail


def test_hof_19_drain_dispatches_handoff_rows_and_never_batches_them(ho, monkeypatch):
    """The outbox retrier's hop: a handoff row reaches handoff.hop, a send row still _hop."""
    called = []

    def fake_hop(cfg, host, row):
        called.append(("handoff", row["id"]))
        return (EXIT_OK, "copied")

    def fake_send_hop(cfg, host, row, state, *, own):
        called.append(("send", row["id"]))
        return (0, "ok")

    def fake_batch(cfg, host, rows, state):
        called.append(("batch", len(rows)))
        return {r["id"]: (0, "ok") for r in rows}

    monkeypatch.setattr(H, "hop", fake_hop)
    monkeypatch.setattr(remote, "_hop", fake_send_hop)
    monkeypatch.setattr(remote, "_batch_hop", fake_batch)
    hrow = netoutbox.queue(
        ho.cfg, "host-a", {"kind": H.KIND, "name": H.KIND, "msg": "m1", "origin": "a@h"}
    )
    srow = netoutbox.queue(
        ho.cfg, "host-a", {"kind": "", "name": "t", "msg": "m2", "origin": "a@h"}
    )
    done, down = remote.replay(ho.cfg, "host-a", io.StringIO())
    assert done == {hrow: EXIT_OK, srow: EXIT_OK} and not down
    # the handoff row answered None to the batch lambda: batching off for the WHOLE pass,
    # both rows hopped one at a time (_batch_hop itself never ran)
    assert ("handoff", hrow) in called and ("send", srow) in called
    assert not any(c[0] == "batch" for c in called)
    # a send-only pass still batches
    called.clear()
    s2 = netoutbox.queue(ho.cfg, "host-a", {"kind": "", "name": "t", "msg": "m3", "origin": "a@h"})
    s3 = netoutbox.queue(ho.cfg, "host-a", {"kind": "", "name": "t", "msg": "m4", "origin": "a@h"})
    done, _ = remote.replay(ho.cfg, "host-a", io.StringIO())
    assert done == {s2: EXIT_OK, s3: EXIT_OK} and ("batch", 2) in called
    assert ("handoff", hrow) not in called
    # the kill switch: CCT_OUTBOX_BATCH=0 keeps every row on the one-hop path
    called.clear()
    cfg = Config.from_env({**ho.env, "CCT_OUTBOX_BATCH": "0"})
    s4 = netoutbox.queue(cfg, "host-a", {"kind": "", "name": "t", "msg": "m5", "origin": "a@h"})
    done, _ = remote.replay(cfg, "host-a", io.StringIO())
    assert done == {s4: EXIT_OK} and called == [("send", s4)]


# ── the notice's preview, and `ls` ────────────────────────────────────────────────────


def test_hof_20_preview_shapes(tmp_path):
    text = tmp_path / "t.md"
    text.write_text("\n\nthe first real line\n")
    assert H._preview(str(text)) == "the first real line"
    long = tmp_path / "l.md"
    long.write_text("x" * 300 + "\n")
    assert len(H._preview(str(long))) == H.PREVIEW_CHARS
    binary = tmp_path / "b.bin"
    binary.write_bytes(b"ab\x00cd")
    assert H._preview(str(binary)) == ""
    assert H._preview(str(tmp_path)) == ""  # a directory: no preview
    # R2-1: a FIFO is not opened either — open() on a writerless fifo blocks forever, so
    # the probe is a deadline: the call must ANSWER, not hang (daemon so a bug cannot
    # wedge the suite; the join timing out is the failure)
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    import threading

    got: list[str] = []
    t = threading.Thread(target=lambda: got.append(H._preview(str(fifo))), daemon=True)
    t.start()
    t.join(3)
    assert not t.is_alive() and got == [""]
    fifo.unlink()
    empty = tmp_path / "e.md"
    empty.write_text("\n \n")
    assert H._preview(str(empty)) == ""
    # unreadable: '' — but ONLY because the gate runs as non-root (root reads through
    # 000 and would preview 'x'), so the root side of the guard is platform-exclusive
    locked = tmp_path / "locked.md"
    locked.write_text("x\n")
    os.chmod(locked, 0o000)
    if os.geteuid() != 0:  # pragma: no cover  # platform-exclusive
        assert H._preview(str(locked)) == ""
    os.chmod(locked, 0o644)


def test_hof_21_ls_skips_torn_lines_and_shows_note(ho):
    log = Path(ho.cfg.cct_dir) / "handoff" / "log.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(
        "123\n"  # valid JSON, not a record: skipped like a torn line
        "{torn json\n"
        + json.dumps(
            {
                "v": 1,
                "ts": "2026-12-21T10:00:00Z",
                "from": ho.name,
                "host": "host-a",
                "dest": "/d/x",
                "note": "n",
                "size": 10,
            }
        )
        + "\n"
        + json.dumps(
            {
                "v": 1,
                "ts": "2026-12-21T10:01:00Z",
                "from": ho.name,
                "host": "host-a",
                "dest": "/d/y",
                "note": "",
                "size": 10,
            }
        )
        + "\n"
    )
    out = io.StringIO()
    assert H.ls(ho.cfg, out=out) == EXIT_OK
    got = out.getvalue()
    assert ho.name in got and "host-a:/d/x" in got and "— n" in got
    yline = next(ln for ln in got.splitlines() if "/d/y" in ln)
    assert "—" not in yline  # a row without a note gets no dash
    out = io.StringIO()
    assert H.ls(ho.cfg, json_out=True, out=out) == EXIT_OK
    rows = json.loads(out.getvalue())["rows"]
    assert rows[0]["dest"] == "/d/y" and rows[1]["dest"] == "/d/x"  # newest first
    log.unlink()
    assert H.rows(ho.cfg) == []  # no log yet: no rows, never an error


def test_hof_22_cli_dispatch(iso, monkeypatch):
    from cct import cli

    calls = []

    monkeypatch.setattr(H, "run", lambda cfg, world, path, **kw: calls.append((path, kw)) or 0)
    monkeypatch.setattr(H, "ls", lambda cfg, **kw: calls.append(("ls", kw)) or 0)
    usage_err = 0
    for argv in (
        [],  # no path
        ["a", "b"],  # two paths
        ["ls", "extra"],  # a word after ls
        ["f", "--note"],  # a valueless flag lands in the remainder
        ["f", "--name", "s"],  # R1-2: --name is GONE, a stray flag pair is a usage error
    ):
        try:
            cli.cmd_handoff(iso.cfg, argv)
        except CctError as e:
            usage_err += e.exit_code == EXIT_USAGE
    assert usage_err == 5
    assert cli.cmd_handoff(iso.cfg, ["ls", "--json"]) == 0
    assert calls[-1] == ("ls", {"json_out": True})
    ok = cli.cmd_handoff(
        iso.cfg,
        ["f.md", "--note", "n", "--to", "o/f", "--max-mb", "5", "--force-path"],
    )  # fmt: skip
    assert ok == 0
    path, kw = calls[-1]
    assert path == "f.md" and kw == {
        "note": "n",
        "to": "o/f",
        "force_path": True,
        "max_mb": "5",
    }


# ── e2e: argv -> copied file + inbox row, through a fake transport ─────────────────────


def test_hof_23_e2e_argv_to_copied_file_and_inbox_row(iso, tmp_path):
    """The installed cct binary, a fake ssh that runs the 'remote' side locally, real rsync."""
    fake_ssh = tmp_path / "fake-ssh.py"
    fake_ssh.write_text(
        "import subprocess, sys\n"
        "args = sys.argv[1:]\n"
        "i = 0\n"
        "while i < len(args) and (args[i] == '-o' or args[i].startswith('-o')):\n"
        "    i += 2 if args[i] == '-o' else 1\n"
        "host, rest = args[i], args[i + 1:]\n"  # the fake 'host' is dropped: all local
        "if not rest:\n"
        "    sys.exit(0)\n"
        "if len(rest) == 1 and '\\n' in rest[0]:\n"  # the one-word claim script
        "    sys.exit(subprocess.run(['sh', '-c', rest[0]]).returncode)\n"
        "sys.exit(subprocess.run(rest).returncode)\n"
    )
    os.chmod(fake_ssh, 0o755)
    root = tmp_path / "remote-root"
    proj = Path(iso.agent_root) / "e2e" / "proj"
    proj.mkdir(parents=True)
    report = proj / "report.md"
    report.write_text("# e2e findings\nthe answer is 42\n")
    name = iso.name("e2e")
    iso.raw_session(name)  # a live pane: run_in's TMUX_PANE must resolve to this session
    iso.write_mapping(name, cwd=str(proj), fleet="fl")
    env = {
        "CCT_HANDOFF_HOST": "host-a",
        "CCT_HANDOFF_ROOT": str(root),
        "CCT_SSH": f"{PY} {fake_ssh}",
    }
    try:
        r = iso.run_in(name, "handoff", str(report), "--note", "please review",
                       env=env, check=0)  # fmt: skip
        leaf = time.strftime("%Y-%m-%d") + "-report.md"
        org = H._org_fleet(iso.cfg, {"cwd": str(proj), "fleet": "fl"}, "")[0]
        # vibe-bug: a single FILE is claimed AS A FILE — the reported path IS the file
        dest = root / org / "fl" / leaf
        assert dest.is_file() and dest.read_text() == "# e2e findings\nthe answer is 42\n"
        assert (root.stat().st_mode & 0o777) == 0o555  # the root locked r-x like ~/Agent
        assert f"{leaf} -> host-a:{dest}" in r.stdout and "the human is notified" in r.stdout
        recs = items.rows(iso.cfg)
        assert recs and recs[-1]["kind"] == "fyi" and recs[-1]["from"] == name
        assert "preview: # e2e findings" in recs[-1]["text"]
        assert "please review" in recs[-1]["text"]
        r = iso.run("handoff", "ls", env=env, check=0)
        assert f"host-a:{dest}" in r.stdout and "please review" in r.stdout
        # the never-overwrite suffix, end to end: the SECOND claim makes leaf-2
        r = iso.run_in(name, "handoff", str(report), env=env, check=0)
        second = root / org / "fl" / f"{leaf}-2"
        assert r.returncode == 0 and second.is_file()  # a file claim walks suffixes as FILES
        assert second.read_text() == "# e2e findings\nthe answer is 42\n"
    finally:
        _unlock(root)
