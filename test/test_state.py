"""#77 slice 1: the pure state graph, the kernel probes, and the tail probe. No tmux, no sleeps."""

import os
import socket
import subprocess
import sys

import pytest

from cct import engines, probes, state
from cct.state import Machine, Obs, step

# ── step(): one arm per edge ────────────────────────────────────────────────────────────────

IDLE = {"net": False, "work": False, "tail": "prompt", "out_quiet": 9.0}
NET = {"net": True, "work": False, "tail": "prompt", "out_quiet": 0.1}
WORK = {"net": False, "work": True, "tail": "prompt", "out_quiet": 0.1}


def run(start, *obs_kw, t0=100.0):
    """Step a machine through the observations; return the list of states."""
    m, out = start, []
    for i, kw in enumerate(obs_kw):
        m = step(m, Obs(**kw), t0 + i)
        out.append(m.state)
    return out, m


def at(st, **kw):
    return Machine(state=st, since=50.0, **kw)


def test_dead_pane_and_exited_engine_win_over_everything():
    assert run(at(state.READY), {"pane_dead": True, **NET})[0] == [state.DEAD]
    assert run(at(state.READY), {"engine_alive": False, **NET})[0] == [state.EXITED]


def test_dialog_and_login_win_over_busy_readings():
    assert run(at(state.THINKING), {**NET, "tail": "dialog"})[0] == [state.DIALOG]
    assert run(at(state.READY), {**IDLE, "tail": "login"})[0] == [state.NEEDS_LOGIN]


def test_cap_is_capped_only_when_the_net_is_quiet():
    assert run(at(state.READY), {**IDLE, "tail": "cap"})[0] == [state.CAPPED]
    assert run(at(state.READY), {**IDLE, "tail": "rate"})[0] == [state.CAPPED]
    # a banner painted while the engine is still talking is not a cap
    assert run(at(state.THINKING), {**NET, "tail": "cap"})[0] == [state.THINKING]


def test_an_unanswered_probe_is_unknown_never_a_guess():
    assert run(at(state.READY), {"net": None, "work": False, "tail": "prompt"})[0] == [
        state.UNKNOWN
    ]
    assert run(at(state.READY), {"net": False, "work": None, "tail": "prompt"})[0] == [
        state.UNKNOWN
    ]
    assert run(at(state.READY), {**IDLE, "out_quiet": None})[0] == [state.UNKNOWN]
    # but a dialog is still a dialog when the process probes failed: the text is certain
    assert run(at(state.READY), {"net": None, "work": None, "tail": "dialog"})[0] == [state.DIALOG]


def test_boot_to_ready_needs_a_prompt_and_a_quiet_pane():
    assert run(Machine(), {"net": False, "work": False, "tail": "none"})[0] == [state.BOOTING]
    assert run(at(state.BOOTING), IDLE)[0] == [state.READY]
    assert run(at(state.BOOTING), {**IDLE, "out_quiet": 0.2})[0] == [state.SETTLING]


def test_ready_and_drafting_follow_the_draft_probe():
    assert run(at(state.READY), {**IDLE, "draft": True})[0] == [state.DRAFTING]
    assert run(at(state.DRAFTING), {**IDLE, "draft": False})[0] == [state.READY]
    # already READY: a brief output blip does not demote it to SETTLING
    assert run(at(state.READY), {**IDLE, "out_quiet": 0.2})[0] == [state.READY]


def test_a_turn_needs_two_busy_ticks_and_net_decides_thinking_vs_tooling():
    assert run(at(state.READY), NET)[0] == [state.READY]  # one busy tick is not a turn
    assert run(at(state.READY), NET, NET)[0] == [state.READY, state.THINKING]
    assert run(at(state.READY), WORK, WORK)[0] == [state.READY, state.TOOLING]
    # net reopening after tooling is THINKING again
    states, _m = run(at(state.READY), WORK, WORK, NET)
    assert states[-1] == state.THINKING
    # a first tick from a state with no "where we were" boots
    assert run(Machine(), NET)[0] == [state.BOOTING]
    assert run(at(state.UNKNOWN), NET)[0] == [state.BOOTING]


def test_compaction_is_a_model_call_even_without_net():
    comp = {"net": False, "work": True, "tail": "compacting", "out_quiet": 0.1}
    assert run(at(state.READY), comp, comp)[0][-1] == state.THINKING


def test_end_of_turn_is_debounced_then_settles_to_ready_on_a_quiet_prompt():
    states, m = run(at(state.THINKING), IDLE, IDLE)
    assert states == [state.THINKING, state.READY]  # 2nd quiet tick: SETTLING -> READY at once
    assert m.since == 101.0
    # output still flowing: SETTLING, not READY
    states, _m = run(at(state.THINKING), {**IDLE, "out_quiet": 0.3}, {**IDLE, "out_quiet": 0.3})
    assert states == [state.THINKING, state.SETTLING]
    # a net blip between two model calls resets the end of turn
    states, _m = run(at(state.THINKING), IDLE, NET, IDLE)
    assert states == [state.THINKING] * 3


def test_a_screen_we_cannot_name_after_boot_is_unknown():
    none = {"net": False, "work": False, "tail": "none", "out_quiet": 9.0}
    assert run(at(state.READY), none)[0] == [state.UNKNOWN]
    assert run(at(state.THINKING), none, none)[0][-1] == state.UNKNOWN


def test_since_moves_only_on_a_change_and_step_is_pure():
    m0 = at(state.READY)
    m1 = step(m0, Obs(**IDLE), 200.0)
    assert m1.since == 50.0 and m0 == at(state.READY)  # unchanged state keeps its timestamp
    m2 = step(m1, Obs(**{**IDLE, "tail": "dialog"}), 201.0)
    assert (m2.state, m2.since) == (state.DIALOG, 201.0)
    unk = step(at(state.READY), Obs(net=None), 300.0)
    assert (unk.state, unk.since) == (state.UNKNOWN, 300.0)
    again = step(unk, Obs(net=None), 301.0)
    assert again.since == 300.0  # still UNKNOWN: the clock does not restart
    assert step(m1, Obs(**IDLE), 5.0) == step(m1, Obs(**IDLE), 5.0)


# ── probes: a fake /proc ──────────────────────────────────────────────────────────────────────


def fake_proc(tmp_path, procs, fds=None, tcp=None, tcp6=None):
    """Build a /proc: procs {pid: (comm, ppid, utime, stime)}, fds {pid: [inode]}, tcp rows."""
    root = tmp_path / "proc"
    for pid, (comm, ppid, ut, st) in procs.items():
        d = root / str(pid)
        d.mkdir(parents=True)
        fields = ["S", str(ppid)] + ["0"] * 9 + [str(ut), str(st)] + ["0"] * 20
        (d / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n")
        (d / "fd").mkdir()
        for i, inode in enumerate((fds or {}).get(pid, [])):
            os.symlink(f"socket:[{inode}]", d / "fd" / str(i))
        os.symlink("/dev/null", d / "fd" / "99")  # a non-socket fd
    (root / "net").mkdir(exist_ok=True)
    head = (
        "sl local_address rem_address st tx_queue rx_queue tr tm->when retrnsmt uid timeout inode\n"
    )
    for name, rows in (("tcp", tcp), ("tcp6", tcp6)):
        if rows is not None:
            body = "".join(
                f"   0: 0100007F:1F90 {rem} {st} 00000000:00000000 00:00000000 "
                f"00000000  1000        0 {inode} 1 0\n"
                for inode, rem, st in rows
            )
            (root / "net" / name).write_text(head + body)
    return str(root)


GOOGLE = "6E0200C0:01BB"  # 192.0.2.110:443 (little-endian hex)
LOOP = "0100007F:0050"  # 127.0.0.1:80
V6_EXT = "B80D0120000000000000000001000000:01BB"  # 2001:db8::1 (little-endian words)
V6_MAPPED_LOOP = "0000000000000000FFFF00000100007F:0050"  # ::ffff:127.0.0.1


def test_snapshot_parses_stat_even_when_comm_has_spaces_and_parens(tmp_path):
    root = fake_proc(tmp_path, {10: ("a) (b c", 1, 7, 5), 11: ("node", 10, 1, 1)})
    (tmp_path / "proc" / "notapid").mkdir()
    (tmp_path / "proc" / "12").mkdir()  # a pid dir with no stat: skipped
    (tmp_path / "proc" / "13").mkdir()
    (tmp_path / "proc" / "13" / "stat").write_text("13 (x) S")  # truncated: skipped
    snap = probes.snapshot(root)
    assert snap.procs == {10: (1, 12), 11: (10, 2)}
    assert probes.tree(snap, 10) == [10, 11] and probes.tree(snap, 99) is None
    assert probes.snapshot(str(tmp_path / "missing")).procs == {}


def test_work_is_a_transient_child_or_a_baseline_child_burning_cpu(tmp_path):
    root = fake_proc(tmp_path, {1: ("sh", 0, 0, 0), 2: ("mcp", 1, 10, 0), 3: ("make", 1, 0, 0)})
    snap = probes.snapshot(root)
    assert probes.work_of(snap, [1, 2], None, {}) is None  # no baseline yet
    assert probes.work_of(snap, [1, 2], {2}, {2: 10}) is False  # quiet baseline child
    assert probes.work_of(snap, [1, 2, 3], {2}, {2: 10}) is True  # transient child 3
    assert probes.work_of(snap, [1, 2], {2}, {2: 4}) is True  # baseline child burned 6 ticks
    assert probes.work_of(snap, [1, 2], {2}, {}) is False  # no previous sample: nothing grew
    assert probes.work_of(snap, [1, 2], {2}, {2: 8}) is False  # grew by 2 ticks: below threshold


def test_net_open_counts_established_external_sockets_only(tmp_path):
    root = fake_proc(
        tmp_path,
        {1: ("sh", 0, 0, 0), 2: ("claude", 1, 0, 0), 3: ("idle", 1, 0, 0)},
        fds={2: [111, 222], 3: [333]},
        tcp=[(111, LOOP, "01"), (222, GOOGLE, "06"), (333, GOOGLE, "01")],
        tcp6=[],
    )
    snap = probes.snapshot(root)
    assert probes.net_open(snap, [1, 2]) is False  # loopback + TIME_WAIT only
    assert probes.net_open(snap, [1, 2], loopback=True) is False  # table cached: loopback fixed
    snap = probes.snapshot(root)
    assert probes.net_open(snap, [1, 2], loopback=True) is True  # a local model socket counts
    snap = probes.snapshot(root)
    assert probes.net_open(snap, [1, 3]) is True  # ESTABLISHED to 192.0.2.110
    assert probes.net_open(snap, [999]) is False  # a pid that vanished holds nothing


def test_net_open_handles_ipv6_unreadable_tables_and_bad_rows(tmp_path):
    root = fake_proc(
        tmp_path,
        {1: ("sh", 0, 0, 0), 2: ("c", 1, 0, 0)},
        fds={2: [5, 6]},
        tcp=[(7, "ZZ:01", "01")],
        tcp6=[(5, V6_MAPPED_LOOP, "01"), (6, V6_EXT, "01")],
    )
    snap = probes.snapshot(root)
    assert probes.net_open(snap, [2]) is True  # the 2001:db8::1 socket
    root2 = fake_proc(tmp_path / "b", {1: ("sh", 0, 0, 0)}, tcp=None, tcp6=None)
    assert probes.net_open(probes.snapshot(root2), [1]) is None  # no table: UNKNOWN
    root3 = fake_proc(tmp_path / "c", {1: ("sh", 0, 0, 0)}, tcp=[(1, "00000000:0", "01")])
    assert probes.net_open(probes.snapshot(root3), [1]) is False  # unspecified peer
    os.symlink("nowhere", tmp_path / "c" / "proc" / "1" / "fd" / "5")  # dangling: skipped
    assert probes.net_open(probes.snapshot(root3), [1]) is False


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="needs Linux /proc")
def test_net_open_sees_a_real_loopback_connection_open_and_close():
    """The dummy 'model' socket: a real TCP connection in this process, observed from /proc."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    cli = socket.create_connection(srv.getsockname())
    conn, _ = srv.accept()
    pid = os.getpid()
    assert probes.net_open(probes.snapshot(), [pid], loopback=True) is True
    assert probes.net_open(probes.snapshot(), [pid]) is False  # loopback is not "the network"
    for s in (cli, conn, srv):
        s.close()
    assert probes.net_open(probes.snapshot(), [pid], loopback=True) is False


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="needs Linux /proc")
def test_work_sees_a_real_transient_child():
    me = os.getpid()
    before = probes.tree(probes.snapshot(), me)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        snap = probes.snapshot()
        pids = probes.tree(snap, me)
        assert child.pid in pids
        assert probes.work_of(snap, pids, set(before[1:]), {}) is True  # transient
        assert probes.work_of(snap, pids, set(pids[1:]), {}) is False  # now baseline
    finally:
        child.kill()
        child.wait()


# ── the tail probe (engines.tail_kind) ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("tail", "kind"),
    [
        ("", "none"),
        ("   \n\n", "none"),
        ("please run /login to continue", "login"),
        ("Claude usage limit reached. try later", "cap"),
        ("API Error: overloaded", "rate"),
        ("Do you want to proceed?\n ❯ 1. Yes\n   2. No", "dialog"),
        ("● working\n✻ Compacting conversation…", "compacting"),
        ("some output\n❯ \n  ⏵⏵ bypass permissions on (shift+tab to cycle)", "prompt"),
        ("just output, no prompt, no markers", "none"),
    ],
)
def test_tail_kind(tail, kind):
    assert engines.tail_kind("claude", tail) == kind


_CX_FOOT = "\u203a \n  gpt-5.5 medium\n"


@pytest.mark.parametrize(
    ("engine", "tail", "kind"),
    [
        ("codex", "\u2022 Reconnecting... 2/5 (12s \u2022 esc to interrupt)\n" + _CX_FOOT, "retry"),
        (
            "codex",
            "\u26a0 stream disconnected - retrying turn (1/5)\n"
            "\u25e6 Working (1s \u2022 esc to interrupt)\n" + _CX_FOOT,
            "retry",
        ),
        ("codex", "\u26a0 stream disconnected - retrying turn (1/5)\nDone.\n" + _CX_FOOT, "prompt"),
        ("codex", "  I saw: stream disconnected - retrying\n" + _CX_FOOT, "prompt"),
        ("opencode", "[retrying attempt #3]  esc interrupt   ctrl+p commands", "retry"),
        ("claude", "[retrying attempt #3]\n\u276f ", "prompt"),
    ],
)
def test_tail_kind_retry_only_while_the_turn_runs(engine, tail, kind):
    assert engines.tail_kind(engine, tail) == kind


def test_a_retrying_turn_is_thinking_without_a_socket():
    m = state.Machine(state=state.THINKING)
    obs = state.Obs(net=False, work=True, tail="retry", out_quiet=0.1)
    assert state.step(m, obs, 1.0).state == state.THINKING


def test_tail_kind_ignores_the_busy_glyph_and_unknown_engines_fall_back_to_claude():
    # the busy marker is the kernel probes' business now: it does not make a tail "busy"
    assert engines.tail_kind("claude", "✻ thinking… (esc to interrupt)\n❯ ") == "prompt"
    assert engines.tail_kind(None, "❯ ") == "prompt"
    assert engines.tail_kind("nonesuch", "❯ ") == "prompt"
