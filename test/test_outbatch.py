"""M24 #1 part 2 — the background drain delivers a backlog in ONE ssh hop per run of rows.

The script a hop runs is real POSIX sh, so it is executed here by a real `sh` with a stub `cct` on
PATH; the drain's batch plumbing is driven with scripted batch answers; one integration test
drives the whole `cct outbox --flush` path through a loopback ssh that runs the remote line in a
shell, and counts the hops.
"""

import dataclasses
import json
import os
import stat
import subprocess
import time
import types
from pathlib import Path

import pytest
from test_snd import arrivals, send, spawn_ready

from cct import errors, netoutbox, remote, version
from cct.config import Config
from cct.errors import CctError

CCT_BIN = os.path.join(os.path.dirname(__file__), "..", "bin", "cct")


def _row(n, name="a", msg=None):
    return {
        "name": name,
        "msg": msg if msg is not None else f"m{n}",
        "high": False,
        "origin": "",
        "fast": False,
    }


def _srow(n, name="a", msg=None):
    """A journal row as the drain sees it (with its id), for the scripted-hop tests."""
    return {**_row(n, name, msg), "id": netoutbox.new_id(), "ts": 0.0}


def _stub_cct(tmp_path):
    """A `cct` that answers by the message: refuse -> rc 3, usage -> rc 1, else 0 (and echoes)."""
    d = tmp_path / "bin"
    d.mkdir()
    exe = d / "cct"
    exe.write_text(
        '#!/bin/sh\necho "to=$2 id=$CCT_SEND_ID"\n'
        'case "$3" in *refuse*) echo "target busy" >&2; exit 3;; *usage*) exit 1;; esac\nexit 0\n'
    )
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return str(d)


def _run_script(cfg, rows, tmp_path, nonce="n0nce"):
    script = remote._batch_script(cfg, rows, "1.1.0-dev", nonce)
    assert script is not None
    env = {**os.environ, "PATH": _stub_cct(tmp_path) + os.pathsep + os.environ["PATH"]}
    out = subprocess.run(["sh", "-c", script], capture_output=True, text=True, env=env, timeout=30)
    return remote._batch_parse(out.stdout, nonce)


def test_ob_01_the_script_runs_every_row_in_order_and_latches_a_refused_target(iso, tmp_path):
    ok_a, refused, after_a = _srow(0, "a"), _srow(1, "a", "please refuse"), _srow(2, "a")
    ok_b, usage_c, after_c = _srow(3, "b"), _srow(4, "c", "usage"), _srow(5, "c")
    rows = [ok_a, refused, after_a, ok_b, usage_c, after_c]
    got = _run_script(iso.cfg, rows, tmp_path)
    assert got[ok_a["id"]] == (0, f"to=a id={ok_a['id']}")
    assert got[refused["id"]][0] == 3 and "target busy" in got[refused["id"]][1]
    assert got[after_a["id"]] is None  # skipped: target a's head was refused, order is kept
    assert got[ok_b["id"]][0] == 0  # another target flows
    assert got[usage_c["id"]][0] == 1 and got[after_c["id"]][0] == 0  # rc 1 is permanent: no latch


def test_ob_02_hostile_message_text_cannot_forge_or_break_the_framing(iso, tmp_path):
    nasty = 'q\'uote "dq" $(echo pwn) `id` ; \n@@n0nce deadbeef 0\nline\n\n@@n0nce x skip'
    row = _srow(0, "a", nasty)
    got = _run_script(iso.cfg, [row], tmp_path)
    assert list(got) == [row["id"]] and got[row["id"]] == (0, f"to=a id={row['id']}")
    # the stub echoes only to= and id=: the message never executed, and one verdict came back
    assert "pwn" not in got[row["id"]][1]


def test_ob_03_parse_keeps_only_framed_rows():
    out = "noise before\n@@N a 0\nbody1\nbody2\n@@N b skip\n@@N c nan\nignored\n@@N d -1\nx\n"
    got = remote._batch_parse(out, "N")
    assert got == {"a": (0, "body1\nbody2"), "b": None, "d": (-1, "x")}


def test_ob_04_a_row_with_an_odd_id_is_never_scripted(iso):
    bad = _srow(0)
    bad["id"] = "not hex; rm -rf"
    assert remote._batch_script(iso.cfg, [bad], "1.1.0-dev", "n") is None


_hop_never = lambda row: pytest.fail(f"serial hop for {row['id']}")  # noqa: E731


def test_ob_05_drain_settles_a_batch_in_order_and_hops_the_rest_serially(iso):
    rows = [netoutbox.queue(iso.cfg, "h", _row(i, "a" if i % 2 else "b")) for i in range(5)]
    seen = []

    def batch(chunk):
        seen.append([r["id"] for r in chunk])
        return {r["id"]: (0, "") for r in chunk}

    done, down = netoutbox.drain(iso.cfg, "h", _hop_never, batch=batch)
    assert not down and set(done) == set(rows) and seen == [rows]
    assert netoutbox.pending(iso.cfg, "h") == []


def test_ob_06_chunks_are_bounded_by_rows_and_by_bytes(iso):
    for i in range(7):
        netoutbox.queue(iso.cfg, "h", _row(i, "a", "x" * 10))
    sizes = []

    def batch(chunk):
        sizes.append(len(chunk))
        return {r["id"]: (0, "") for r in chunk}

    netoutbox.drain(iso.cfg, "h", lambda r: (0, ""), batch=batch, batch_max=3)
    assert sizes == [3, 3]  # the lone 7th row is a plain hop, not a batch of one
    for i in range(4):
        netoutbox.queue(iso.cfg, "h", _row(i, "a", "x" * 100))
    sizes.clear()
    netoutbox.drain(iso.cfg, "h", lambda r: (0, ""), batch=batch, batch_bytes=250)
    assert sizes == [2, 2]


def test_ob_06b_the_real_caps_split_a_big_backlog_in_order(iso):
    """70 queued rows with the shipped caps: 32 + 32 + 6 rows, each hop oldest-first, and a
    backlog past 40 KiB splits on bytes too (15 KB rows, two per hop)."""
    ids = [netoutbox.queue(iso.cfg, "h", _row(i, "a" if i % 2 else "b")) for i in range(70)]
    seen = []

    def batch(chunk):
        seen.append([r["id"] for r in chunk])
        return {r["id"]: (0, "") for r in chunk}

    kw = {"batch_max": remote.BATCH_MAX, "batch_bytes": remote.BATCH_MAX_BYTES}
    netoutbox.drain(iso.cfg, "h", _hop_never, batch=batch, **kw)
    assert [len(c) for c in seen] == [32, 32, 6]
    assert [i for c in seen for i in c] == ids  # whole backlog, oldest first, nothing twice
    big = [netoutbox.queue(iso.cfg, "h", _row(i, "a", "x" * 15_000)) for i in range(5)]
    seen.clear()
    netoutbox.drain(iso.cfg, "h", lambda r: (0, ""), batch=batch, **kw)
    assert seen == [
        big[:2],
        big[2:4],
    ]  # 15 KB rows: two fit under the 40 KiB cap; the lone 5th hops alone


def test_ob_07_a_skipped_or_refused_head_blocks_its_target_only(iso):
    a1 = netoutbox.queue(iso.cfg, "h", _row(0, "a"))
    a2 = netoutbox.queue(iso.cfg, "h", _row(1, "a"))
    b1 = netoutbox.queue(iso.cfg, "h", _row(2, "b"))

    def batch(chunk):
        return {a1: (errors.EXIT_FAILED, "busy"), a2: None, b1: (0, "")}

    done, down = netoutbox.drain(iso.cfg, "h", _hop_never, batch=batch)
    assert done == {b1: 0} and not down
    assert [r["id"] for r in netoutbox.pending(iso.cfg, "h")] == [a1, a2]  # a2 waits behind a1


def test_ob_07b_a_target_blocked_in_one_chunk_is_left_out_of_the_next(iso):
    a1 = netoutbox.queue(iso.cfg, "h", _row(0, "a"))
    b1 = netoutbox.queue(iso.cfg, "h", _row(1, "b"))
    b2 = netoutbox.queue(iso.cfg, "h", _row(2, "b"))
    a2 = netoutbox.queue(iso.cfg, "h", _row(3, "a"))  # NOT at the head of the next chunk
    b3 = netoutbox.queue(iso.cfg, "h", _row(4, "b"))
    chunks = []

    def batch(chunk):
        chunks.append([r["id"] for r in chunk])
        return {r["id"]: (errors.EXIT_FAILED, "busy") if r["id"] == a1 else (0, "") for r in chunk}

    done, _ = netoutbox.drain(iso.cfg, "h", _hop_never, batch=batch, batch_max=2)
    assert chunks == [[a1, b1], [b2, b3]]  # a2 (behind the refused a1) is left out mid-chunk
    assert set(done) == {b1, b2, b3}
    assert [r["id"] for r in netoutbox.pending(iso.cfg, "h")] == [a1, a2]


def test_ob_08_a_connection_that_died_mid_batch_leaves_the_rest_pending(iso):
    r1 = netoutbox.queue(iso.cfg, "h", _row(0, "a"))
    r2 = netoutbox.queue(iso.cfg, "h", _row(1, "b"))
    r3 = netoutbox.queue(iso.cfg, "h", _row(2, "c"))
    done, down = netoutbox.drain(iso.cfg, "h", _hop_never, batch=lambda chunk: {r1: (0, "")})
    assert down and done == {r1: 0}
    assert [r["id"] for r in netoutbox.pending(iso.cfg, "h")] == [r2, r3]
    # a batch that reached nobody: nothing settled, host unreachable, all still queued
    done, down = netoutbox.drain(iso.cfg, "h", _hop_never, batch=lambda chunk: {})
    assert down and done == {}


def test_ob_09_a_host_that_cannot_batch_falls_back_to_one_hop_per_row(iso):
    ids = [netoutbox.queue(iso.cfg, "h", _row(i, "a")) for i in range(3)]
    asked = []
    hopped = []

    def batch(chunk):
        asked.append(1)

    def hop(row):
        hopped.append(row["id"])
        return (0, "")

    done, _ = netoutbox.drain(iso.cfg, "h", hop, batch=batch)
    assert asked == [1] and hopped == ids and set(done) == set(ids)  # asked once, then serial


def test_ob_10_the_callers_own_row_is_never_batched(iso):
    netoutbox.queue(iso.cfg, "h", _row(0, "a"))
    own = netoutbox.queue(iso.cfg, "h", _row(1, "a"))
    hopped = []
    done, _ = netoutbox.drain(
        iso.cfg,
        "h",
        lambda r: hopped.append(r["id"]) or (0, ""),
        own=own,
        batch=lambda c: pytest.fail("the own row's output must reach the caller"),
    )
    assert hopped[-1] == own and own in done


def _cfg(iso, **env):
    return dataclasses.replace(iso.cfg, env={**iso.cfg.env, **env})


def test_ob_10b_a_foreground_send_batches_its_backlog_and_hops_only_itself(iso):
    """M24d: the first send after a heal drained its own target's backlog ONE HOP PER ROW
    (39/33/40 hops, 13-16 s). The backlog now rides batched hops; only its own row hops alone."""
    old = [netoutbox.queue(iso.cfg, "h", _row(i, "a")) for i in range(40)]
    other = netoutbox.queue(iso.cfg, "h", _row(99, "b"))  # another target: not this call's
    own = netoutbox.queue(iso.cfg, "h", _row(100, "a"))
    hopped, batches = [], []

    def hop(row):
        hopped.append(row["id"])
        return (0, "")

    def batch(chunk):
        batches.append([r["id"] for r in chunk])
        return {r["id"]: (0, "") for r in chunk}

    done, down = netoutbox.drain(iso.cfg, "h", hop, own=own, batch=batch, batch_max=32)
    assert not down and set(done) == {*old, own}
    assert batches == [old[:32], old[32:]]  # 2 batched hops, in order, nothing else in them
    assert hopped == [own]  # and ONE plain hop: 3 ssh hops, not 41
    assert [r["id"] for r in netoutbox.pending(iso.cfg, "h")] == [other]


def test_ob_10c_a_refused_backlog_row_keeps_the_foreground_send_queued(iso):
    first = netoutbox.queue(iso.cfg, "h", _row(1, "a"))
    second = netoutbox.queue(iso.cfg, "h", _row(2, "a"))
    own = netoutbox.queue(iso.cfg, "h", _row(3, "a"))
    done, down = netoutbox.drain(
        iso.cfg,
        "h",
        _hop_never,
        own=own,
        batch=lambda chunk: {first: (3, "busy"), second: None},
    )
    assert done == {} and not down  # per-target order: own waits behind the refused head
    assert [r["id"] for r in netoutbox.pending(iso.cfg, "h")] == [first, second, own]


def test_ob_11_batch_hop_answers_unreachable_fallback_and_success(iso, monkeypatch):
    rows = [_srow(0), _srow(1)]
    state = {}
    monkeypatch.setattr(remote, "version_handshake", lambda *a, **k: "1.1.0-dev")
    ran = {}

    def run(cfg, host, args, **kw):
        ran["script"] = kw["script"]
        return ran["reply"]

    monkeypatch.setattr(remote, "run", run)

    def reply(rc, out=""):
        return subprocess.CompletedProcess([], rc, out, "")

    nonce_seen = []
    real_hex = remote.uuid.uuid4

    class _U:
        def __init__(self):
            self.hex = real_hex().hex
            nonce_seen.append(self.hex)

    monkeypatch.setattr(remote.uuid, "uuid4", _U)
    ran["reply"] = reply(255)
    assert remote._batch_hop(iso.cfg, "h", rows, state) == {}  # dead link, nothing framed
    ran["reply"] = reply(0, "garbage with no frames")
    assert remote._batch_hop(iso.cfg, "h", rows, state) is None  # live shell, no frames: serial
    ran["reply"] = reply(255, "")
    framed = f"@@{{n}} {rows[0]['id']} 0\nok\n"

    def run2(cfg, host, args, **kw):
        return reply(255, framed.format(n=nonce_seen[-1]))

    monkeypatch.setattr(remote, "run", run2)
    got = remote._batch_hop(iso.cfg, "h", rows, state)
    assert got == {rows[0]["id"]: (0, "ok")}  # a connection that died after row 1: partial
    monkeypatch.setattr(remote, "run", lambda *a, **k: (_ for _ in ()).throw(CctError("hang")))
    assert remote._batch_hop(iso.cfg, "h", rows, state) is None  # a wedged hop: serial instead
    bad = dict(rows[0], id="zz")
    assert remote._batch_hop(iso.cfg, "h", [bad], state) is None
    # the sender-side deadline scales with the rows carried, and 0 stays unbounded
    seen = {}
    monkeypatch.setattr(remote, "run", lambda c, h, a, **k: seen.update(k) or reply(255))
    remote._batch_hop(dataclasses.replace(iso.cfg, remote_deadline=10), "h", rows, state)
    assert seen["deadline"] > 10
    remote._batch_hop(dataclasses.replace(iso.cfg, remote_deadline=0), "h", rows, state)
    assert seen["deadline"] == 0


def test_ob_12_a_dead_link_at_the_handshake_is_unreachable_not_a_fallback(iso, monkeypatch):
    def down(*a, **k):
        raise remote.HostDownError("h")

    monkeypatch.setattr(remote, "version_handshake", down)
    assert remote._batch_hop(iso.cfg, "h", [_srow(0), _srow(1)], {}) == {}


def test_ob_13_the_kill_switch_turns_batching_off(iso, monkeypatch):
    for i in range(3):
        netoutbox.queue(iso.cfg, "h", _row(i, "a"))
    seen = []
    monkeypatch.setattr(remote, "_batch_hop", lambda *a: seen.append("batch") or {})
    monkeypatch.setattr(remote, "_hop", lambda *a, **k: seen.append("hop") or (0, ""))
    remote._drain(_cfg(iso, CCT_OUTBOX_BATCH="0"), "h")
    assert seen == ["hop", "hop", "hop"]
    seen.clear()
    remote._drain(_cfg(iso), "h")
    assert seen == []  # nothing pending any more: the defaults batch, and there was nothing to do
    for i in range(3):
        netoutbox.queue(iso.cfg, "h", _row(i, "a"))
    remote._drain(_cfg(iso), "h")
    assert seen == ["batch"]  # the default drain asks the batch path first


def test_ob_13b_the_profile_file_can_turn_batching_off(iso, tmp_path, monkeypatch):
    prof = tmp_path / "config"
    prof.write_text("CCT_OUTBOX_BATCH=0\n")
    cfg = Config.from_env({**iso.cfg.env, "CCT_PROFILE": str(prof)})
    assert cfg.env["CCT_OUTBOX_BATCH"] == "0"
    for i in range(3):
        netoutbox.queue(cfg, "h", _row(i, "a"))
    seen = []
    monkeypatch.setattr(remote, "_batch_hop", lambda *a: seen.append("batch") or {})
    monkeypatch.setattr(remote, "_hop", lambda *a, **k: seen.append("hop") or (0, ""))
    remote._drain(cfg, "h")
    assert seen == ["hop", "hop", "hop"]


def _link_sh(iso, old=False):
    """Loopback ssh that runs the remote line through `sh -c` (a real remote shell), link-cuttable,
    logging one line per ssh invocation so the hops can be counted."""
    wrap = Path(iso.state_dir, "wrapbin")
    wrap.mkdir()
    starts = Path(iso.state_dir, "far-starts.log")
    old_peer = (  # an old cct: its --version --json has no `features`, and it knows no _batch-recv
        'if [ "$1" = "--version" ] && [ "$2" = "--json" ]; then '
        'echo \'{"name": "cct", "version": "1.1.0-dev", "contract": "v1"}\'; exit 0; fi\n'
        'if [ "$1" = "_batch-recv" ]; then echo "old cct: spawned a session" >&2; exit 99; fi\n'
        if old
        else ""
    )
    (wrap / "cct").write_text(f'#!/bin/sh\necho "$1" >> {starts}\n{old_peer}exec {CCT_BIN} "$@"\n')
    (wrap / "cct").chmod(0o755)
    script = Path(iso.state_dir, "peer-ssh-sh")
    down = Path(iso.state_dir, "link-down")
    log = Path(iso.state_dir, "peer-hops.jsonl")
    script.write_text(
        "#!/usr/bin/env python3\nimport json, os, sys\n"
        f"if os.path.exists({str(down)!r}):\n"
        "    sys.stderr.write('ssh: connect to host peer: Network is unreachable\\n')\n"
        "    sys.exit(255)\n"
        f"with open({str(log)!r}, 'a') as f: f.write(json.dumps(sys.argv[-1]) + '\\n')\n"
        f"env = dict(os.environ, PATH={str(wrap)!r} + os.pathsep + os.environ['PATH'])\n"
        "os.execve('/bin/sh', ['sh', '-c', sys.argv[-1]], env)\n"
    )
    script.chmod(0o755)
    return {"CCT_SSH": str(script)}, down, log


@pytest.mark.integration
def test_ob_14_a_backlog_flushes_in_one_hop_in_order_exactly_once(iso):
    """The headline, end to end: 5 sends queued during an outage (plus one to a target that does
    not exist there) arrive in order, once each, and the flush costs ONE send hop."""
    name, uuid = spawn_ready(iso, "bat")
    env, down, log = _link_sh(iso)
    down.write_text("")
    for i in range(5):
        send(iso, f"peer:{name}", f"one-{i}", env=env, check=errors.EXIT_QUEUED)
        if i == 2:
            send(iso, "peer:nosuch-ghost", "lost", env=env, check=errors.EXIT_QUEUED)
    assert len(netoutbox.pending(iso.cfg, "peer")) == 6
    down.unlink()
    iso.run("outbox", "--flush", env=env, check=0)
    assert netoutbox.pending(iso.cfg, "peer") == []
    assert len(netoutbox.failed(iso.cfg, "peer")) == 1  # the ghost failed for good, alone
    assert [len(arrivals(iso, uuid, f"one-{i}")) for i in range(5)] == [1] * 5
    texts = [r["text"] for r in iso.dummy_received(uuid) if "one-" in r["text"]]
    assert [t.split("one-")[1][0] for t in texts] == ["0", "1", "2", "3", "4"]
    hops = [json.loads(ln) for ln in log.read_text().splitlines()]
    batched = [h for h in hops if "@@" in h]
    assert len(batched) == 1, f"expected ONE batched send hop, got {len(hops)} hops: {hops}"
    assert not [h for h in hops if "@@" not in h and "send" in h]  # and no per-row send hops
    iso.run("outbox", "--flush", env=env, check=0)  # a second flush types nothing twice
    assert [len(arrivals(iso, uuid, f"one-{i}")) for i in range(5)] == [1] * 5


def _starts(iso):
    p = Path(iso.state_dir, "far-starts.log")
    return p.read_text().split() if p.exists() else []


def _flush_backlog(iso, n, old=False):
    name, uuid = spawn_ready(iso, "rcv")
    env, down, _log = _link_sh(iso, old=old)
    down.write_text("")
    for i in range(n):
        send(iso, f"peer:{name}", f"row-{i}", env=env, check=errors.EXIT_QUEUED)
    down.unlink()
    Path(iso.state_dir, "far-starts.log").unlink(missing_ok=True)
    iso.run("outbox", "--flush", env=env, check=0)
    assert netoutbox.pending(iso.cfg, "peer") == []
    assert [len(arrivals(iso, uuid, f"row-{i}")) for i in range(n)] == [1] * n
    texts = [r["text"] for r in iso.dummy_received(uuid) if "row-" in r["text"]]
    assert [int(t.split("row-")[1].split()[0]) for t in texts] == list(range(n))
    return _starts(iso)


@pytest.mark.integration
def test_ob_15_a_batch_runs_in_one_far_side_process(iso):
    """M24f: ~0.21 s per batched row was the far side starting one `cct send` per row. A backlog of
    ten rows now costs the version probe, the feature check and ONE `_batch-recv` process, not ten
    `send` processes."""
    starts = _flush_backlog(iso, 10)
    assert starts == ["--version", "--version", "_batch-recv"], starts


@pytest.mark.integration
def test_ob_16_an_old_peer_runs_the_sh_script_and_is_never_sent_the_new_verb(iso):
    starts = _flush_backlog(iso, 4, old=True)
    assert "_batch-recv" not in starts  # an old cct would read it as a session name to spawn
    assert starts.count("send") == 4, starts


def _recv_out(monkeypatch, capsys, rows, send):
    import json as _json

    from cct import batchrecv, cli

    monkeypatch.setattr(cli, "cmd_send", send)
    batchrecv.run(None, ["N0NCE", _json.dumps(rows)])
    return remote._batch_parse(capsys.readouterr().out, "N0NCE")


def _prow(i, name, *args, **env):
    return {"id": f"{i:032x}", "name": name, "args": list(args), "env": env}


def test_ob_17_batch_recv_frames_each_row_latches_a_target_and_survives_a_crash(
    iso, monkeypatch, capsys
):
    seen_env = []

    def send(cfg, args):
        seen_env.append((args[0], os.environ.get("CCT_SEND_ID")))
        if args[0] == "boom":
            raise RuntimeError("bug in one row")
        if args[0] == "refused":
            raise CctError("cct send: busy", errors.EXIT_FAILED + 2)
        print("typed", args[0])
        return 3 if args[0] == "flaky" else 0

    rows = [
        _prow(1, "ok", "ok", CCT_SEND_ID="a" * 32),
        _prow(2, "flaky", "flaky"),
        _prow(3, "flaky", "flaky"),  # its target answered rc 3: skipped, not run
        _prow(4, "other", "other"),  # another target is unaffected
        _prow(5, "boom", "boom"),
        _prow(6, "refused", "refused"),
    ]
    for key, value in iso.env.items():
        monkeypatch.setenv(key, value)
    got = _recv_out(monkeypatch, capsys, rows, send)
    assert got[f"{1:032x}"] == (0, "typed ok")
    assert got[f"{2:032x}"] == (3, "typed flaky") and got[f"{3:032x}"] is None
    assert got[f"{4:032x}"] == (0, "typed other")
    assert got[f"{5:032x}"][0] == errors.EXIT_FAILED and "bug in one row" in got[f"{5:032x}"][1]
    assert got[f"{6:032x}"] == (errors.EXIT_FAILED + 2, "cct send: busy")
    assert seen_env[0] == ("ok", "a" * 32) and "CCT_SEND_ID" not in os.environ  # per row, restored
    assert ("flaky", None) in seen_env and seen_env.count(("flaky", None)) == 1


def test_ob_18_batch_recv_refuses_bad_input_and_an_fs_error_is_a_clean_rc(iso, monkeypatch, capsys):
    from cct import batchrecv

    with pytest.raises(CctError, match="_batch-recv <nonce> <json>"):
        batchrecv.run(None, ["only-one-arg"])
    with pytest.raises(CctError, match="the rows are not JSON"):
        batchrecv.run(None, ["N", "not json"])

    def send(cfg, args):
        raise OSError(13, "Permission denied")

    for key, value in iso.env.items():
        monkeypatch.setenv(key, value)
    got = _recv_out(monkeypatch, capsys, [_prow(1, "x", "x")], send)
    assert got[f"{1:032x}"][0] == errors.EXIT_FAILED and "filesystem error" in got[f"{1:032x}"][1]


def test_ob_19_the_batch_command_carries_both_paths_and_refuses_an_odd_row(iso):
    rows = [dict(_srow(i, "a"), id=netoutbox.new_id()) for i in range(2)]
    cmd = remote._batch_command(_cfg(iso), rows, "1.1.0-dev", "NONCE")
    assert cmd.startswith("if cct --version --json") and "_batch-recv" in cmd and "else " in cmd
    assert remote._batch_command(_cfg(iso), [{**rows[0], "id": "x y"}], "1.1.0-dev", "N") is None


def test_ob_20_a_batch_whose_command_would_overflow_one_argv_element_is_not_batched(
    iso, monkeypatch
):
    """B1: 32 rows x 3 KB is 96 KB of text, but the command carries it twice plus escaping
    (> the 128 KB single-argument limit): the hop must go one row at a time, never reach ssh."""
    monkeypatch.setattr(remote, "version_handshake", lambda *a, **k: "1.1.0-dev")
    ran = []
    monkeypatch.setattr(remote, "run", lambda *a, **k: ran.append(k["script"]) or None)
    big = [_srow(i, "a", "x" * 3000) for i in range(32)]
    assert len(remote._batch_command(iso.cfg, big, "1.1.0-dev", "n").encode()) > 131072
    assert remote._batch_hop(iso.cfg, "h", big, {}) is None and ran == []  # serial instead
    # a batch that fits still goes in one hop, and the shipped byte cap keeps chunks under it
    small = [_srow(i, "a", "x" * 100) for i in range(8)]
    monkeypatch.setattr(remote, "run", lambda *a, **k: subprocess.CompletedProcess([], 255, "", ""))
    assert remote._batch_hop(iso.cfg, "h", small, {}) == {}
    chunk, _ = netoutbox._batch_chunk(big, set(), remote.BATCH_MAX, remote.BATCH_MAX_BYTES)
    cmd = remote._batch_command(iso.cfg, chunk, "1.1.0-dev", "n")
    assert len(cmd.encode()) <= remote.BATCH_CMD_MAX


def test_ob_21_ssh_that_cannot_start_is_a_failure_not_a_crash(iso, monkeypatch):
    """B1: subprocess.run raising OSError (E2BIG) escaped the drain and crash-looped the retrier."""

    def boom(*a, **k):
        raise OSError(7, "Argument list too long")

    monkeypatch.setattr(remote.subprocess, "run", boom)
    with pytest.raises(CctError, match="could not start ssh"):
        remote.run(iso.cfg, "h", ["ls"])


def test_ob_22_a_retrier_pass_that_raises_does_not_respawn_itself(iso, monkeypatch):
    spawned = []
    monkeypatch.setattr(remote.subprocess, "Popen", lambda argv, **kw: spawned.append(argv))
    netoutbox.queue(iso.cfg, "h", _row(0))
    monkeypatch.setattr(netoutbox, "nap", lambda *a: False)

    def boom(*a):
        raise RuntimeError("pass blew up")

    monkeypatch.setattr(remote, "replay", boom)
    with pytest.raises(RuntimeError):
        remote.retry_loop(iso.cfg, "h")
    assert spawned == []  # a row is still pending, but a respawn would just crash again


def test_ob_23_a_warm_probe_cache_drops_the_remote_version_check_and_the_second_copy(
    iso, monkeypatch
):
    """S4: with the peer's features cached (fresh), the batch command is the bare `_batch-recv`;
    cold, expired, featureless or a different host keeps the far-side guard + the sh fallback."""
    cfg = dataclasses.replace(iso.cfg, env={**iso.cfg.env, "CCT_REMOTE_PROBE_TTL": "60"})
    rows = [dict(_srow(i, "a"), id=netoutbox.new_id()) for i in range(2)]
    guarded = remote._batch_command(cfg, rows, "1.1.0", "NN", "h1")
    assert guarded.startswith("if cct --version --json")  # cold: guarded
    monkeypatch.setattr(
        remote,
        "run",
        lambda *a, **k: types.SimpleNamespace(
            returncode=0,
            stdout='{"name":"cct","version":"1.1.0","contract":"%s","features":["batch-recv"]}'
            % version.CONTRACT,
            stderr="",
        ),
    )
    remote._probe(cfg, "h1")  # a real probe: stores contract, version AND features
    warm = remote._batch_command(cfg, rows, "1.1.0", "NN", "h1")
    assert warm.count("_batch-recv") == 1 and "--version" not in warm and "else" not in warm
    assert len(warm) < len(guarded) * 0.6  # one copy of the rows, not two
    assert remote._batch_command(cfg, rows, "1.1.0", "NN", "h2").startswith("if cct --version")
    assert remote._batch_command(cfg, rows, "1.1.0", "NN").startswith("if cct --version")
    off = dataclasses.replace(cfg, env={**cfg.env, "CCT_REMOTE_PROBE_TTL": "0"})
    assert remote._batch_command(off, rows, "1.1.0", "NN", "h1").startswith("if cct --version")
    ent = remote.read_json(remote._probe_path(cfg))["h1"]
    ent["features"] = ["other"]  # a peer without the feature: guarded
    remote.write_json_atomic(remote._probe_path(cfg), {"h1": ent})
    assert remote._batch_command(cfg, rows, "1.1.0", "NN", "h1").startswith("if cct --version")
    ent.update(features=["batch-recv"], at=time.time() - 3600)  # expired: guarded
    remote.write_json_atomic(remote._probe_path(cfg), {"h1": ent})
    assert remote._batch_command(cfg, rows, "1.1.0", "NN", "h1").startswith("if cct --version")
