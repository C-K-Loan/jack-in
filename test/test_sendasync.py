"""#99: event-driven receipt (fswatch), the per-send turn ledger, `send --async/--status`, and the
CCT_DIR-mismatch fast-fail."""

import json
import os
import threading
import time
from types import SimpleNamespace

import pytest
from test_snd import send, spawn_ready

from cct import fswatch, messaging, outbox, provenance, sendasync, sendledger
from cct.config import Config
from cct.errors import EXIT_FAILED, EXIT_OK, EXIT_QUEUED, EXIT_USAGE, CctError

# ── fswatch ─────────────────────────────────────────────────────────────────


def test_fsw_01_wakes_on_own_file_only(tmp_path):
    f = tmp_path / "t.jsonl"
    w = fswatch.Watch(str(f))
    assert w.event
    assert w.wait(0.05) is False  # nothing happened: a timeout, not a hang

    def later():
        time.sleep(0.1)
        (tmp_path / "sibling.jsonl").write_text("x")  # another agent's transcript
        time.sleep(0.1)
        f.write_text("mine")

    t0 = time.monotonic()
    threading.Thread(target=later).start()
    assert w.wait(5) is True
    assert 0.15 < time.monotonic() - t0 < 2  # slept through the sibling, woke on ours
    w.close()
    w.close()  # idempotent
    assert w.event is False


def test_fsw_02_degrades_to_a_sleep(tmp_path, monkeypatch):
    slept = []
    monkeypatch.setattr(fswatch.time, "sleep", slept.append)
    w = fswatch.Watch(str(tmp_path / "no-such-dir" / "t.jsonl"))  # add_watch fails
    assert not w.event and w.wait(0.3) is False and slept == [0.3]
    monkeypatch.setattr(fswatch, "_libc", lambda: None)
    assert not fswatch.Watch(str(tmp_path / "x")).event
    lib = SimpleNamespace(inotify_init1=lambda flags: -1)
    monkeypatch.setattr(fswatch, "_libc", lambda: lib)
    assert not fswatch.Watch(str(tmp_path / "x")).event


def test_fsw_03_libc_probe(monkeypatch):
    monkeypatch.setattr(fswatch.sys, "platform", "darwin")
    assert fswatch._libc() is None
    monkeypatch.setattr(fswatch.sys, "platform", "linux")
    assert fswatch._libc() is not None
    monkeypatch.setattr(fswatch.ctypes, "CDLL", lambda *a, **k: object())  # no inotify symbol
    assert fswatch._libc() is None

    def boom(*a, **k):
        raise OSError("no libc")

    monkeypatch.setattr(fswatch.ctypes, "CDLL", boom)
    assert fswatch._libc() is None


# ── sendledger ──────────────────────────────────────────────────────────────


def test_led_01_plan_claim_and_ids():
    a = sendledger.plan()
    assert sendledger.valid_id(a) and sendledger.claim_id() == a
    assert sendledger.claim_id() != a  # consumed: the next is fresh
    sendledger.plan(a)
    sendledger.unplan()
    assert sendledger.claim_id() != a
    assert not sendledger.valid_id("../../etc/passwd") and not sendledger.valid_id("")


def test_led_02_lifecycle_record(iso):
    cfg = Config.from_env(iso.env)
    mid = sendledger.plan()
    sendledger.unplan()
    assert sendledger.load(cfg, mid) is None and sendledger.load(cfg, "bad") is None
    sendledger.entered(cfg, mid)  # no record yet: a no-op, never a crash
    sendledger.queued(cfg, mid)
    assert sendledger.load(cfg, mid)["state"] == "queued"
    sendledger.open_(cfg, mid, target="t", sender="s", kind="send", priority="normal")
    rec = sendledger.load(cfg, mid)
    assert rec["state"] == "open" and rec["to"] == "t" and "t_queued" in rec
    sendledger.entered(cfg, mid)
    sendledger.set_verify("event")
    sendledger.close(cfg, mid, "confirmed")
    sendledger.finish(cfg, mid, 0)
    rec = sendledger.load(cfg, mid)
    assert (rec["state"], rec["outcome"], rec["verify"], rec["rc"]) == (
        "done",
        "confirmed",
        "event",
        0,
    )
    assert rec["latency_ms"] >= 0 and rec["receipt_ms"] >= 0
    # a close with nothing before it (and no verify mode) still writes only what it knows
    other = sendledger.plan()
    sendledger.unplan()
    sendledger.set_verify("")
    sendledger.close(cfg, other, "refused:busy")
    assert sendledger.load(cfg, other) is None  # _update never creates
    sendledger.finish(cfg, other, 3, "boom" * 300, create=True)
    got = sendledger.load(cfg, other)
    assert got["rc"] == 3 and len(got["error"]) == 500
    sendledger.finish(cfg, "f" * 32, 1)  # unknown id, create=False: nothing written
    assert sendledger.load(cfg, "f" * 32) is None


def test_led_03_prune_is_hourly_and_age_based(iso):
    cfg = Config.from_env(iso.env)
    root = os.path.join(cfg.cct_dir, "sends")
    mid = sendledger.plan()
    sendledger.unplan()
    sendledger.queued(cfg, mid)  # makes the dir; queued does not prune
    old, keep = os.path.join(root, "a" * 32 + ".json"), os.path.join(root, "b" * 32 + ".json")
    for p in (old, keep, os.path.join(root, "note.txt")):
        open(p, "w").write("{}")
    ancient = time.time() - 15 * 86400
    os.utime(old, (ancient, ancient))
    sendledger.open_(cfg, mid, target="t", sender="s", kind="send", priority="normal")
    assert not os.path.exists(old) and os.path.exists(keep)
    assert open(sendledger.kept_path(cfg, "a" * 32)).read() == "{}"  # moved, never deleted
    open(old, "w").write("{}")
    os.utime(old, (ancient, ancient))
    sendledger.open_(cfg, mid, target="t", sender="s", kind="send", priority="normal")
    assert os.path.exists(old)  # the stamp is fresh: not pruned again within the hour
    stale = time.time() - 7200
    os.utime(os.path.join(root, ".pruned"), (stale, stale))
    sendledger.open_(cfg, mid, target="t", sender="s", kind="send", priority="normal")
    assert not os.path.exists(old)  # an hour later it sweeps again


# ── sendasync ───────────────────────────────────────────────────────────────


def test_asy_01_take_splits_only_before_the_terminator():
    assert sendasync.take(["a", "hi"]) == ("", "", ["a", "hi"])
    assert sendasync.take(["--async", "--high", "a", "hi"]) == ("async", "", ["--high", "a", "hi"])
    assert sendasync.take(["--status", "x" * 32, "--json"]) == ("status", "x" * 32, ["--json"])
    assert sendasync.take(["--_async-run", "i", "a", "--", "--async"]) == (
        "child", "i", ["a", "--", "--async"],
    )  # fmt: skip
    for flag in ("--status", "--_async-run"):
        with pytest.raises(CctError, match="needs a message id"):
            sendasync.take([flag])


def test_asy_02_launch_prints_id_and_detaches(iso, monkeypatch, capsys):
    cfg = Config.from_env(iso.env)
    spawned = []
    from cct import lifecycle

    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda argv, env: spawned.append(argv))
    monkeypatch.setattr(provenance, "tree_name", lambda *_a: "")
    assert sendasync.launch(cfg, ["tgt", "hello"]) == EXIT_OK
    mid = capsys.readouterr().out.strip()
    assert sendledger.valid_id(mid) and sendledger.load(cfg, mid)["state"] == "queued"
    at = spawned[0].index("--_async-run")
    assert spawned[0][at : at + 2] == [
        "--_async-run",
        mid,
    ]
    monkeypatch.setattr(provenance, "tree_name", lambda *_a: "dev1")  # run inside a session
    sendasync.launch(cfg, ["--json", "tgt", "hi"])
    assert spawned[1][-4:] == ["--_tree", "dev1", "tgt", "hi"]
    assert sendledger.valid_id(json.loads(capsys.readouterr().out)["id"])
    with pytest.raises(CctError, match="usage"):
        sendasync.launch(cfg, [])


@pytest.mark.parametrize("agent", ["dev1", ""])
def test_asy_02b_the_detached_child_is_not_handed_a_human_claim(
    iso, old_names, monkeypatch, capsys, agent
):
    """The child has no agent above it, so an agent's claim to be the human is replaced before the
    detach. With no agent above the caller either (the dash, a shell) the claim is left alone."""
    from cct import lifecycle

    spawned = []
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda argv, env: spawned.append((argv, env)))
    sig = SimpleNamespace(ancestry_name=agent)
    monkeypatch.setattr(provenance, "gather", lambda cfg, world, claim="": sig)
    monkeypatch.setattr(provenance, "tree_name", lambda *_a: agent)

    def launched(origin, *args):
        cfg = Config.from_env({**iso.env, "CCT_SEND_ORIGIN": origin})
        assert sendasync.launch(cfg, list(args)) == EXIT_OK
        argv, env = spawned.pop()
        tree, args = sendasync.handed_tree(argv[argv.index("--_async-run") + 2 :])
        assert tree == agent
        return args, env["CCT_SEND_ORIGIN"]

    me = agent or "oldhuman"
    assert launched("dev1", "--from", "oldhuman", "t", "hi") == (["--from", me, "t", "hi"], "dev1")
    twice = ("--from", "peer@mac", "--from", "oldhuman", "t", "hi")
    assert launched("dev1", *twice)[0] == ["--from", "peer@mac", "--from", me, "t", "hi"]
    assert launched("oldhuman", "t", "hi") == (["t", "hi"], me)
    tricky = ["--file", "--", "--from", "oldhuman", "t"]  # `--` is the file's name here
    assert launched("dev1", *tricky)[0] == ["--file", "--", "--from", me, "t"]
    # words of the message are not flags, and another agent's origin is a relay's to make
    body = ["t", "--", "--from", "oldhuman"]
    assert launched("dev1", *body) == (body, "dev1")
    assert launched("dev1", "--from", "peer@mac", "t", "hi")[0][1] == "peer@mac"


@pytest.mark.parametrize("real", ["dev1", "unknown-agent"])
def test_asy_02c_an_agent_the_environment_hides_is_not_handed_on_as_the_human(
    iso, monkeypatch, capsys, real
):
    """CCT_TMUX_SOCKET=x: `gather` names nobody, the kernel walk does (IDN-43)."""
    from cct import lifecycle

    spawned = []
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda argv, env: spawned.append((argv, env)))
    nobody = SimpleNamespace(ancestry_name="")
    monkeypatch.setattr(provenance, "gather", lambda cfg, world, claim="": nobody)
    monkeypatch.setattr(provenance, "tree_name", lambda *_a: "")
    monkeypatch.setattr(provenance, "kernel_agent", lambda cfg: real)
    cfg = Config.from_env({**iso.env, "CCT_SEND_ORIGIN": "human"})
    assert sendasync.launch(cfg, ["--from", "human", "t", "hi"]) == EXIT_OK
    ((argv, env),) = spawned
    assert argv[-4:] == ["--from", real, "t", "hi"] and env["CCT_SEND_ORIGIN"] == real


def test_asy_03_run_recorded_and_child(iso, capsys):
    cfg = Config.from_env(iso.env)
    mid = sendledger.plan()
    sendledger.unplan()
    assert sendasync.run_recorded(cfg, mid, lambda: 5, create=True) == 5
    assert sendledger.load(cfg, mid)["rc"] == 5

    def refuse():
        raise CctError("nope", 3)

    mid = sendledger.plan()  # an id is one send's: a done record keeps its first rc
    sendledger.unplan()
    with pytest.raises(CctError, match=r"^nope$"):
        sendasync.run_recorded(cfg, mid, refuse, create=True)
    assert sendledger.load(cfg, mid)["error"] == "nope"
    for body, rc in ((refuse, 3), (lambda: 0, 0)):
        mid = sendledger.plan()
        sendledger.unplan()
        sendledger.queued(cfg, mid)
        assert sendasync.run_child(cfg, mid, body) == rc == sendledger.load(cfg, mid)["rc"]
    assert "nope" in capsys.readouterr().err
    with pytest.raises(CctError, match="bad message id"):
        sendasync.run_child(cfg, "zz", lambda: 0)


def test_asy_03b_a_send_that_crashes_is_not_recorded_as_delivered(iso):
    cfg = Config.from_env(iso.env)
    mid = sendledger.plan()
    sendledger.unplan()

    def crash():
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        sendasync.run_recorded(cfg, mid, crash, create=True)
    rec = sendledger.load(cfg, mid)
    assert rec["rc"] == 3 and rec["state"] == "done"


def test_asy_04_status_codes_and_wait(iso, capsys):
    cfg = Config.from_env(iso.env)
    with pytest.raises(CctError) as e:
        sendasync.status(cfg, "e" * 32, [])
    assert e.value.exit_code == EXIT_USAGE
    mid = sendledger.plan()
    sendledger.unplan()
    sendledger.queued(cfg, mid)
    assert sendasync.status(cfg, mid, []) == EXIT_QUEUED  # in flight, nothing waited
    assert mid in capsys.readouterr().out
    t0 = time.monotonic()
    assert sendasync.status(cfg, mid, ["--wait", "0.4"]) == EXIT_QUEUED
    assert time.monotonic() - t0 >= 0.35

    def finish_later():
        time.sleep(0.2)
        sendledger.finish(cfg, mid, 5)

    threading.Thread(target=finish_later).start()
    t0 = time.monotonic()
    assert sendasync.status(cfg, mid, ["--wait", "10", "--json"]) == 5
    assert time.monotonic() - t0 < 3  # woke on the file change, not the 10 s budget
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["rc"] == 5
    assert sendasync.status(cfg, mid, []) == 5
    for bad in (["--wait"], ["--wait", "x"]):
        with pytest.raises(CctError, match="--wait needs"):
            sendasync.status(cfg, mid, bad)


# ── the ticker (how the verify loop waits) ──────────────────────────────────


class _Obs(messaging.ScrapeObserver):
    def __init__(self):
        self.ticks = 0

    def wait_tick(self):
        self.ticks += 1


def test_tik_01_modes(tmp_path, monkeypatch):
    f = tmp_path / "t.jsonl"
    t = messaging._Ticker(_Obs())
    assert t.mode == "poll"
    t.tick(None)  # no transcript yet: the observer's own tick
    assert t.obs.ticks == 1 and t.watch is None
    t.tick(str(f))
    assert t.mode == "event" and t.obs.ticks == 1  # now it blocks on the file instead
    t.close()
    monkeypatch.setattr(fswatch, "_libc", lambda: None)  # no inotify: stays on the sleep tick
    t2 = messaging._Ticker(_Obs())
    t2.tick(str(f))
    assert t2.mode == "poll" and t2.obs.ticks == 1
    t2.close()
    ctrl = messaging._Ticker(object.__new__(messaging.ControlObserver))
    assert ctrl.mode == "control"


# ── the CCT_DIR mismatch ────────────────────────────────────────────────────


def test_dir_01_mismatch_refuses_before_typing(iso, tmp_path):
    name = iso.name("mm")
    home = tmp_path / "home"
    (home / ".cct" / "sessions").mkdir(parents=True)
    other = tmp_path / "elsewhere"
    env = {**iso.env, "HOME": str(home), "CCT_DIR": str(other)}
    env.pop("CCT_MAP_DIR", None)
    cfg = Config.from_env(env)
    default = Config.from_env({**env, "CCT_DIR": str(home / ".cct")})
    from cct import mapping

    mapping.upsert(default, name, cwd=str(tmp_path), uuid="u", engine="claude")
    with pytest.raises(CctError) as e:
        messaging._refuse_dir_mismatch(cfg, name)
    assert e.value.exit_code == EXIT_USAGE and str(home / ".cct") in str(e.value)
    messaging._refuse_dir_mismatch(cfg, "nobody-knows-me")  # not in the default dir either
    messaging._refuse_dir_mismatch(default, name)  # already IN the default dir
    off = Config.from_env({**env, "CCT_SEND_DIRCHECK": "off"})
    messaging._refuse_dir_mismatch(off, name)


def test_dir_02_send_refuses_a_live_target_it_has_no_mapping_for(iso, tmp_path):
    """The call site, not the helper: `send()` itself asks the question for a LIVE target with
    no mapping here, before anything is typed. No pane exists, so reaching one would raise."""
    name = iso.name("mm2")
    home = tmp_path / "home"
    (home / ".cct" / "sessions").mkdir(parents=True)
    env = {**iso.env, "HOME": str(home), "CCT_DIR": str(tmp_path / "elsewhere")}
    env.pop("CCT_MAP_DIR", None)
    cfg = Config.from_env(env)
    from cct import mapping

    default = Config.from_env({**env, "CCT_DIR": str(home / ".cct")})
    mapping.upsert(default, name, cwd=str(tmp_path), uuid="u", engine="claude")
    live_unmapped = SimpleNamespace(mapping=lambda n: None, has_live=lambda n: True)
    with pytest.raises(CctError) as e:
        messaging.send(cfg, live_unmapped, name, "hello")
    assert e.value.exit_code == EXIT_USAGE and "is live but unknown in CCT_DIR" in str(e.value)


# ── end to end against a dummy agent ────────────────────────────────────────


def test_e2e_01_sync_send_leaves_a_ledger_record(iso):
    name, _uuid = spawn_ready(iso, "led")
    assert send(iso, name, "ledger please").returncode == 0
    cfg = Config.from_env(iso.env)
    recs = [
        json.load(open(os.path.join(cfg.cct_dir, "sends", f)))
        for f in os.listdir(os.path.join(cfg.cct_dir, "sends"))
        if f.endswith(".json")
    ]
    rec = next(r for r in recs if r.get("to") == name)
    assert (rec["state"], rec["outcome"], rec["rc"]) == ("done", "confirmed", 0)
    assert rec["verify"] in ("control", "event", "poll") and rec["latency_ms"] > 0
    out = iso.run("send", "--status", rec["id"], "--json", check=0)
    assert json.loads(out.stdout)["id"] == rec["id"]


def test_e2e_02_async_send_returns_an_id_then_completes(iso):
    name, uuid = spawn_ready(iso, "asy")
    t0 = time.monotonic()
    r = send(iso, "--async", name, "async hello")
    assert r.returncode == 0
    mid = r.stdout.strip()
    assert sendledger.valid_id(mid)
    assert time.monotonic() - t0 < 5  # returned before the delivery would have confirmed
    w = iso.run("send", "--status", mid, "--wait", "40", check=None)
    assert w.returncode == 0, (w.stdout, w.stderr)
    assert mid in w.stdout and "confirmed" in w.stdout
    from test_snd import arrivals

    assert len(arrivals(iso, uuid, "async hello")) == 1


def test_e2e_03_async_refusal_is_an_rc_in_the_ledger(iso):
    r = send(iso, "--async", "no-such-agent-xyz", "hi")
    mid = r.stdout.strip()
    w = iso.run("send", "--status", mid, "--wait", "30", check=None)
    assert w.returncode != 0 and mid in w.stdout


def _sends(cfg, name):
    d = os.path.join(cfg.cct_dir, "sends")
    recs = [json.load(open(os.path.join(d, f))) for f in os.listdir(d) if f.endswith(".json")]
    return [r for r in recs if r.get("to") == name]


def test_led_04_in_process_sender_closes_its_record_with_the_cli_rc(iso, monkeypatch):
    """Error hunt group E: the reaper / harness call messaging.send directly (no CLI wrapper), so
    their record was closed with an outcome and NO rc. It now carries the rc the CLI would print."""
    from cct.resolve import World

    name, _uuid = spawn_ready(iso, "inproc")
    assert messaging.send(iso.cfg, World(iso.cfg), name, "in-process, delivered") == 0
    (rec,) = _sends(iso.cfg, name)
    assert (rec["state"], rec["outcome"], rec["rc"]) == ("done", "confirmed", 0)

    # a message the target's harness holds: the CLI prints rc 8, so the record says 8
    monkeypatch.setattr(
        messaging, "_verify_turn", lambda cfg, w, t, o, jf, *a, **k: (messaging.HELD, jf)
    )
    assert messaging.send(iso.cfg, World(iso.cfg), name, "in-process, held") == 8
    assert sorted(r["rc"] for r in _sends(iso.cfg, name)) == [0, 8]


def test_led_06_a_send_that_fails_after_typing_ends_its_record_with_rc_5(iso, monkeypatch):
    """W3/W6: the text may be in the pane, so the record says 5 (unproven), not "nothing sent"."""
    from cct.resolve import World

    name, _uuid = spawn_ready(iso, "typed")

    def broken(*_a, **_k):
        raise CctError("cct send: the pane went away", EXIT_FAILED)

    monkeypatch.setattr(messaging, "_verify_turn", broken)
    with pytest.raises(CctError) as err:
        messaging.send(iso.cfg, World(iso.cfg), name, "typed, then an error")
    assert err.value.exit_code == messaging.EXIT_UNCONFIRMED
    (rec,) = _sends(iso.cfg, name)
    assert (rec["state"], rec["outcome"], rec["rc"]) == ("done", "delivered-unconfirmed", 5)
    assert not outbox.inflight(iso.cfg, name)


def test_led_07_an_interrupted_send_ends_its_record_and_leaves_the_row(iso, monkeypatch):
    """Ctrl-C mid-verify: no verdict, so the record says unproven and the replayer keeps the row."""
    from cct.resolve import World

    name, _uuid = spawn_ready(iso, "ctrlc")

    def ctrl_c(*_a, **_k):
        raise KeyboardInterrupt

    monkeypatch.setattr(messaging, "_verify_turn", ctrl_c)
    with pytest.raises(KeyboardInterrupt):
        messaging.send(iso.cfg, World(iso.cfg), name, "typed, then Ctrl-C")
    (rec,) = _sends(iso.cfg, name)
    assert (rec["state"], rec["outcome"], rec["rc"]) == ("done", "interrupted", 5)
    assert [r["id"] for r in outbox.inflight(iso.cfg, name)] == [rec["id"]]


def test_led_08_giving_up_on_a_stuck_head_never_rewrites_what_its_caller_saw(iso, monkeypatch):
    """The head is another process's row: its open record ends with rc 3, a finished one keeps 5."""
    from cct import items
    from cct.resolve import World

    cfg, name = iso.cfg, iso.name("head")
    monkeypatch.setattr(items, "post", lambda *_a, **_k: None)
    ids = [
        outbox.open_row(cfg, name, sender="s", text=text, pane_text=text)
        for text in ("caller gone", "caller answered")
    ]
    sendledger.finish(cfg, ids[1], 5)
    for row in outbox.inflight(cfg, name):
        messaging._give_up_head(cfg, World(cfg), name, row)
    gone, answered = (sendledger.load(cfg, i) for i in ids)
    assert (gone["state"], gone["outcome"], gone["rc"]) == ("done", "undelivered-final", 3)
    assert (answered["state"], answered["rc"], answered["replay"]["rc"]) == ("done", 5, 3)
    assert not outbox.inflight(cfg, name)


def test_led_05_a_wrapped_caller_still_finishes_with_its_own_rc(iso):
    cfg = Config.from_env(iso.env)
    mid = sendledger.plan()
    sendledger.unplan()
    sendledger.queued(cfg, mid)
    sendledger.open_(cfg, mid, target="t", sender="s", kind="send", priority="normal")
    with sendledger.wrapped():
        sendledger.close(cfg, mid, "confirmed", 0)
    assert "rc" not in sendledger.load(cfg, mid)  # the wrapper owns the rc: finish() sets it
    sendledger.finish(cfg, mid, 0)
    assert sendledger.load(cfg, mid)["state"] == "done"
