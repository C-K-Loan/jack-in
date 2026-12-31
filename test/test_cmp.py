"""CMP section — frozen contracts (COMPAT_MAP C1-C6) (TEST_SPEC §21). The
reviewer's goldens in test/fixtures/cmp/ are the reference.

RE-HOMED #50-B (cert ruling 3): the dead-tree cross-tree side-by-side runs are
RETIRED with the cert build; these goldens are v1.1-INTERNAL legacy/external-
compat contracts now — they pin the maintained MIRROR format (c2 legacy
mapping shapes) and the external-consumer surfaces (vendored read_fleets,
agent-status golden, C1 bus bytes, C8 path encoding) for the whole #50 window.
Nothing here is deleted before its successor is green."""

import importlib.util
import json
import os
import subprocess
import time

import pytest
from conftest import REPO, wait_for

from cct import status

pytestmark = pytest.mark.integration

FIX = os.path.join(REPO, "test", "fixtures", "cmp")


def _vendored(name, sym):
    spec = importlib.util.spec_from_file_location(name, os.path.join(FIX, name))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return getattr(mod, sym)


# ── CMP-01 — bus byte-schema vs the vendored writer, ALL kinds ──────────────
def test_cmp_01_bus_bytes_match_vendored_writer(iso, tmp_path):
    from cct.bus import log_message
    from cct.config import Config

    writer = os.path.join(FIX, "c1-writer-vendored.py")
    cases = [
        ("tracker-manager", "tracker-dev", "tracker", "normal", "send", "status?"),
        ("acorn-manager", "user", "acorn", "high", "dm", "ship v2 now? → decide"),
        ("cct-monitor", "gpu-doc-dev", "global", "normal", "reap", "idle 14460s → reaped"),
        ("cct", "tracker-dev", "tracker", "normal", "restart", "session restarted (engine=claude)"),
        (
            "cct",
            "web-app-ocdev",
            "web-app",
            "high",
            "resume_fallback",
            "dropped uuid=abc; started fresh",
        ),
        ("tracker-manager", "tracker-dev", "tracker", "normal", "broadcast", "standup in 5 🚨"),
    ]
    for frm, to, proj, prio, kind, text in cases:
        # vendored writer output (the byte contract of record)
        vend_bus = str(tmp_path / "vend.jsonl")
        subprocess.run(["python3", writer, vend_bus, frm, to, proj, prio, kind, text], check=True)
        vend_line = open(vend_bus).readlines()[-1]
        # our writer, same inputs
        env = dict(iso.env)
        env["CCT_BUS"] = str(tmp_path / "ours.jsonl")
        cfg = Config.from_env(env)
        log_message(cfg, frm, to, proj, prio, kind, text)
        our_line = open(cfg.bus).readlines()[-1]
        # ts differs by wall clock — compare everything else byte-for-byte
        v, o = json.loads(vend_line), json.loads(our_line)
        v.pop("ts"), o.pop("ts")
        assert list(v) == list(o)  # field ORDER identical
        assert v == o
        # separators + ensure_ascii identical (strip ts value, compare shape)
        assert our_line.count(": ") == vend_line.count(": ")
        assert ("\\u" in our_line) == ("\\u" in vend_line)


def test_cmp_01_shadow_mark_additive_only_when_set(iso, tmp_path):
    from cct.bus import log_message
    from cct.config import Config

    # UNSET: record is byte-identical to the current C1 shape (no `via`)
    env = dict(iso.env)
    env["CCT_BUS"] = str(tmp_path / "unset.jsonl")
    cfg = Config.from_env(env)
    log_message(cfg, "a", "b", "p", "normal", "send", "hi")
    rec = json.loads(open(cfg.bus).readline())
    assert "via" not in rec
    assert list(rec.keys()) == ["ts", "from", "to", "project", "priority", "kind", "text"]
    # SET (profile-only var): additive `via` field, appended AFTER text
    env2 = dict(iso.env)
    env2["CCT_BUS"] = str(tmp_path / "set.jsonl")
    env2["CCT_SHADOW_MARK"] = "cct2"
    cfg2 = Config.from_env(env2)
    log_message(cfg2, "a", "b", "p", "normal", "send", "hi")
    rec2 = json.loads(open(cfg2.bus).readline())
    assert rec2["via"] == "cct2"
    assert list(rec2.keys())[-1] == "via"  # additive, last field

    # typed_ts OBEYS THE SAME ONLY-IF-SET RULE, pinned HERE because that rule has one home
    # (architect ruling) rather than a test of its own. All three conditions in one place: the
    # UNSET case above already proves the falsy default keeps it out of the frozen key list, and
    # these two prove it is emitted when set and lands AFTER the six base fields. An
    # unconditional field would have broken the key-list assertion above, which is how a new bus
    # field silently breaks the vendored-writer comparison.
    env3 = dict(iso.env)
    env3["CCT_BUS"] = str(tmp_path / "typed.jsonl")
    cfg3 = Config.from_env(env3)
    log_message(cfg3, "a", "b", "p", "normal", "send", "hi", typed_ts="2026-10-23T01:02:03Z")
    rec3 = json.loads(open(cfg3.bus).readline())
    assert rec3["typed_ts"] == "2026-10-23T01:02:03Z"
    base = ["ts", "from", "to", "project", "priority", "kind", "text"]
    assert list(rec3.keys())[: len(base)] == base, list(rec3.keys())
    assert "typed_ts" in list(rec3.keys())[len(base) :]

    # AND THE TWO STAMPS SHARE ONE FORMAT, which is the point of bus.stamp() existing: typed_ts
    # is produced by the send path and compared against `ts` by readers, so two strftime calls in
    # two modules would be a drift waiting to happen.
    from datetime import datetime

    from cct.bus import stamp

    fmt = "%Y-%m-%dT%H:%M:%SZ"
    assert datetime.strptime(stamp(), fmt) and datetime.strptime(rec["ts"], fmt)


def test_cmp_01_byte_offset_cursor_after_storm(iso):
    from cct.bus import log_message

    cfg = iso.cfg
    log_message(cfg, "a", "b", "p", "normal", "send", "first")
    cursor = os.path.getsize(cfg.bus)  # bridge records offset
    for i in range(50):  # 50-op append storm
        log_message(cfg, "a", "b", "p", "normal", "send", f"m{i}")
    # tail from the recorded byte offset still parses cleanly (no replay/skip)
    with open(cfg.bus) as fh:
        fh.seek(cursor)
        tail = [json.loads(l) for l in fh if l.strip()]
    assert len(tail) == 50 and tail[0]["text"] == "m0" and tail[-1]["text"] == "m49"


# ── CMP-02 — bus never rewritten (inode + leading bytes stable) ─────────────
def test_cmp_02_bus_append_only_inode_stable(iso):
    name = _spawn(iso, "busstable")
    _send(iso, name, "one")
    ino = os.stat(iso.cfg.bus).st_ino
    n = os.path.getsize(iso.cfg.bus)  # freeze the prefix length
    head = open(iso.cfg.bus, "rb").read(n)
    _send(iso, name, "two")
    iso.run("dm", "human", "three", check=0)
    assert os.stat(iso.cfg.bus).st_ino == ino  # never recreated
    assert open(iso.cfg.bus, "rb").read(n) == head  # leading bytes frozen


# ── CMP-03 — old-cct mappings parse + resume (incl legacy branch) ───────────
def test_cmp_03_old_mapping_parses_and_resumes(iso):
    from cct import mapping

    # full-shape golden (old cct written)
    full = json.load(open(os.path.join(FIX, "c2-mapping-full.json")))
    branch = json.load(open(os.path.join(FIX, "c2-mapping-branch-legacy.json")))
    # both parse through our loader
    name = iso.name("acorn-dev")
    iso.setup_account("b")  # fixture account = 'b'
    os.makedirs(os.path.dirname(iso.mapping_path(name)), exist_ok=True)
    repo = iso.repo("acorn")
    uuid, _ = iso.seed_transcript(repo)
    full["uuid"] = uuid
    full["cwd"] = repo
    with open(iso.mapping_path(name), "w") as fh:
        json.dump(full, fh)
    m = mapping.load(iso.cfg, name)
    assert m["uuid"] == uuid and m["account"] == "b"  # full shape intact
    # resume works from the old-shape mapping
    iso.run(name, "--detach", check=0)
    launch = wait_for(lambda: iso.launch_or_none(uuid, resumed=True), desc="resume")
    assert launch["sid"] == uuid
    # legacy branch shape (compact, no uuid/engine/...) parses without crash
    bname = iso.name("demo-dev-branch-cache")
    with open(iso.mapping_path(bname), "w") as fh:
        json.dump(branch, fh)
    bm = mapping.load(iso.cfg, bname)
    assert bm["is_branch"] is True and bm["parent"] == "demo-dev"
    assert "uuid" not in bm  # legacy shape preserved


# ── CMP-04 — vendored read_fleets parses new-cct registries ─────────────────
def test_cmp_04_read_fleets_parses_new_registry(iso):
    from pathlib import Path

    from cct import registry

    read_fleets = _vendored("c3-read-fleets-vendored.py", "read_fleets")
    # new cct writes registries under agents.json (Tracker profile)
    env = dict(iso.env)
    env["CCT_REGISTRY_FILE"] = "agents.json"
    from cct.config import Config

    cfg = Config.from_env(env)
    iso.repo("acorn")
    registry.upsert(
        cfg,
        iso.name("acorn"),
        iso.name("acorn-dev"),
        fleet=iso.name("acorn"),
        engine="claude",
        session_id="3f2a9c74-1b6e-4d8a-9e0f-5c7d2a4b8e1c",
        working_on="checkout v2",
    )
    fleets = read_fleets(Path(cfg.agent_root), {iso.name("acorn-dev")})
    assert fleets
    agents = fleets[0]["agents"]
    assert any(a["name"] == iso.name("acorn-dev") and a["live"] for a in agents)


# ── CMP-05 — tmux naming facts ──────────────────────────────────────────────
def test_cmp_05_tmux_naming_facts(iso):
    name = _spawn(iso, "acorn-dev")
    uuid = iso.read_mapping(name)["uuid"]
    # identity chain: tmux name == mapping filename == mapping tmux_name
    assert name in iso.live_sessions()
    assert iso.read_mapping(name)["tmux_name"] == name
    wait_for(lambda: _title(iso, uuid) == name, desc="customTitle == name")
    # the exact list-sessions -F line Tracker scrapes parses into 4 fields
    r = iso.tmux(
        "list-sessions",
        "-F",
        "#{session_name}\t#{pane_pid}\t#{pane_current_path}\t#{session_created}",
    )
    line = [l for l in r.stdout.splitlines() if l.startswith(name)][0]
    n, pid, cwd, created = line.split("\t")
    assert n == name and pid.isdigit() and created.isdigit()
    assert os.path.isdir(cwd)


# ── CMP-06 — agent-status vs golden shape ───────────────────────────────────
def test_cmp_06_agent_status_golden_shape(iso):
    golden = json.load(open(os.path.join(FIX, "c5-agent-status.json")))
    name = _spawn(iso, "acorn-dev")
    iso.run_in(name, "agent-status", "working", "implementing TASK-162", check=0)
    uuid = iso.read_mapping(name)["uuid"]
    rec = json.load(open(os.path.join(iso.cfg.status_dir, uuid + ".json")))
    assert list(rec.keys()) == list(golden.keys())  # field order exact
    # VOC: the golden's own state must stay a word the CLI accepts, or this fixture documents
    # an example `cct agent-status` would refuse (it held "cooking", from before the enum).
    assert golden["state"] in status.STATES
    assert rec["session_name"] == name and rec["identifier"] == uuid
    assert rec["state"] == "working"
    # updated_at canonical format (D2 ruling)
    time.strptime(rec["updated_at"], "%Y-%m-%dT%H:%M:%SZ")


# ── CMP-07 — API client header + status map + 409 import ────────────────────
# ── CMP-08 — path-encoding property vs vendored encoder (1000) ──────────────
def test_cmp_08_encoding_property_1000(iso):
    import random
    import string

    encode_v = _vendored("c8-path-encoding-vendored.py", "encode")
    from cct.transcripts import encode

    rng = random.Random(20260711)
    alpha = string.ascii_letters + string.digits + "/._- "
    for _ in range(1000):
        p = "/" + "".join(rng.choice(alpha) for _ in range(rng.randint(1, 60)))
        assert encode(p) == encode_v(p), p


# ── CMP-09 — shared state dir: foreign lockers + external bus appenders ─────
def test_cmp_09_shadow_shared_lock_and_no_corruption(iso, tmp_path):
    # RE-HOMED (#50-B cert ruling 3): the old-bash-cct half is retired with the
    # dead tree. The surviving contracts on a Tracker-shaped shared state dir:
    # (1) throttle() flocks the EXACT profile-pinned cfg.send_lock so ANY
    #     foreign flock-holder (bash `flock 8>lock`, the Tracker pattern)
    #     interlocks — FIX-REVERT proof below guards the exact-path property;
    # (2) an EXTERNAL writer (the vendored C1 byte-contract writer standing in
    #     for every non-cct appender) and our bus writer append to ONE bus
    #     under LOCK_EX: every line parses, the inode never changes (C1).
    home = tmp_path / "shadowhome"
    claude = home / ".claude"
    (claude / "tmux-sessions").mkdir(parents=True)
    (claude / "projects").mkdir(parents=True)
    (home / "Agent").mkdir()
    lock = str(claude / ".cct-send.lock")
    stamp = str(claude / ".cct-send.last")

    from cct.config import Config
    from cct.throttle import throttle

    # new cct pinned to the SAME legacy paths (Tracker profile behavior via env)
    new_env = {
        "HOME": str(home),
        "CCT_MAP_DIR": str(claude / "tmux-sessions"),
        "CCT_BUS": str(claude / "bus-messages.jsonl"),
        "CCT_SEND_LOCK": lock,
        "CCT_SEND_STAMP": stamp,
        "CCT_SEND_THROTTLE": "0",
        "CCT_ROOT": str(home / "Agent"),
        "CCT_CLAUDE_DIR": str(claude),
        "CCT_DIR": str(home / ".cct"),
    }
    cfg = Config.from_env(new_env)

    # SHARED LOCK — F3 (not an OS truism): hold the lock via the PRODUCT path,
    # throttle(cfg), in a thread; a bash `flock 8>cfg.send_lock` counterpart must
    # BLOCK until throttle releases. FIX-REVERT PROOF: revert throttle to flock
    # `cfg.send_lock + '.lock'` (its old bug) and bash flocks a DIFFERENT file →
    # does NOT block → `held_after_release` is False → this assertion FAILS. So
    # this guards the exact shadow-week interlock, not flock(2) itself.
    import threading

    entered, release = threading.Event(), threading.Event()

    def python_holder():
        with throttle(cfg):  # THE product code takes cfg.send_lock
            entered.set()
            release.wait(5)

    holder = threading.Thread(target=python_holder)
    holder.start()
    assert entered.wait(5)

    bash_done = {}

    def bash_contender():
        t0 = time.time()
        subprocess.run(
            ["bash", "-c", f'exec 8>"{lock}"; flock 8; echo done'], capture_output=True, timeout=10
        )
        bash_done["elapsed"] = time.time() - t0
        bash_done["at"] = time.time()

    contender = threading.Thread(target=bash_contender)
    contender.start()
    time.sleep(1.0)
    # while python holds the throttle lock, bash must NOT have completed yet
    held_during = "elapsed" not in bash_done
    release.set()  # throttle releases (with-block exits)
    holder.join(timeout=5)
    contender.join(timeout=10)
    assert held_during, (
        "bash acquired the lock while throttle() held it — "
        "throttle is NOT locking cfg.send_lock (shadow-week "
        "interlock broken)"
    )
    assert bash_done.get("elapsed", 0) >= 0.9  # bash waited on us

    # our writer + an EXTERNAL appender on the same bus -> valid JSONL, inode
    # stable (the vendored C1 writer is the external byte-contract of record)
    bus = claude / "bus-messages.jsonl"
    from cct.bus import log_message

    log_message(cfg, "newcct", "x", "p", "normal", "send", "from new")
    ino = os.stat(bus).st_ino  # log_message just created the bus
    subprocess.run(
        [
            "python3",
            os.path.join(FIX, "c1-writer-vendored.py"),
            str(bus),
            "tracker-manager",
            "projects",
            "tracker",
            "normal",
            "dm",
            "from external",
        ],
        capture_output=True,
        timeout=15,
        check=True,
    )
    # every bus line parses; our line intact after the external append
    lines = [json.loads(l) for l in open(bus) if l.strip()]
    assert any(r["text"] == "from new" for r in lines)
    assert any(r["text"] == "from external" for r in lines)
    assert os.stat(bus).st_ino == ino  # nobody rewrote it (same inode)


# ── helpers ─────────────────────────────────────────────────────────────────
def _spawn(iso, suffix):
    name = iso.name(suffix)
    iso.run(name, "--detach", "--new", check=0)
    iso.wait_ready(name)
    wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    return name


def _send(iso, name, msg):
    return iso.run(
        "send",
        name,
        msg,
        env={
            "CCT_SEND_SETTLE_TIMEOUT": "8",
            "CCT_SEND_TOTAL_TIMEOUT": "12",
            "CCT_SEND_VERIFY_TIMEOUT": "3",
            "CCT_SEND_TRANSPORT": "scrape",
        },
        check=0,
        timeout=40,
    )


def _title(iso, uuid):
    from cct.transcripts import find_transcript, scan_transcript

    jf = find_transcript(iso.cfg, uuid)
    if not jf:
        return None
    return scan_transcript(jf)[0]


def test_cmp_cov_title_helper_guard(iso):
    # deterministic coverage of the polling helper's guard branch
    assert _title(iso, "no-such-uuid-0000") is None  # find_transcript None -> None
