"""NL: the egress limits and request log (permission profiles S7): the pure policy, fake clocks."""

import json
import os

import pytest

from cct import netlimits as nl

LIM = {"rate": 60, "hostrate": 20, "conns": 16, "down": 1000, "up": 100}
DAY0 = 1_700_000_000.0  # 2023-11-14 22:13:20 UTC


class Clock:
    def __init__(self):
        self.m = 1000.0
        self.w = DAY0

    def mono(self):
        return self.m

    def wall(self):
        return self.w

    def tick(self, s):
        self.m += s
        self.w += s


def _limits(tmp_path, clk=None, lines=None):
    clk = clk or Clock()
    lines = [] if lines is None else lines
    lim = nl.Limits(
        str(tmp_path / "egress" / "c.budget.json"), "c", lines.append, clk.mono, clk.wall
    )
    return lim, clk, lines


def test_nl_01_registrable_domain_and_host_cleaning():
    for host, want in [
        ("a.b.example.com", "example.com"),
        ("EXAMPLE.com.", "example.com"),
        ("example.com", "example.com"),
        ("localhost", "localhost"),
        ("x.bbc.co.uk", "bbc.co.uk"),
        ("co.uk", "co.uk"),
        ("a.b.org.uk", "b.org.uk"),
        ("api.example.io", "example.io"),
        ("93.184.216.34", "93.184.216.34"),
        ("[2001:db8::1]", "[2001:db8::1]"),
    ]:
        assert nl.registrable(host) == want, host
    assert nl.clean_host("Evil.com/secret/path?token=1") == "evil.com"
    assert nl.clean_host("a.io?x=1#f") == "a.io"
    assert nl.clean_host("user@example.com") == "user"
    assert nl.clean_host("a" * 400) == "a" * 253


def test_nl_02_token_bucket_bursts_then_refills():
    b = nl.Bucket(0.0)
    for _ in range(3):  # a burst of `rate`
        assert b.wait(3, 0.0) == 0.0
        b.take()
    assert b.wait(3, 0.0) == pytest.approx(20.0)  # 3/min: one token every 20 s
    assert b.wait(3, 10.0) == pytest.approx(10.0)  # half a token back
    assert b.wait(3, 20.0) == 0.0
    b.take()
    assert b.wait(3, 1e6) == 0.0  # never above the burst
    assert b.tokens == 3.0
    assert b.full(3, 1e6)
    b.take()
    assert not b.full(3, 1e6 + 1)


def test_nl_03_rate_limit_is_per_cell_and_refills(tmp_path):
    lim, clk, _ = _limits(tmp_path)
    small = {**LIM, "rate": 3, "hostrate": 100}
    tickets = [lim.admit(f"h{i}.com", 443, small) for i in range(3)]
    assert [t.code for t in tickets] == [0, 0, 0]
    t = lim.admit("h9.com", 443, small)
    assert (t.code, t.retry) == (429, 20)
    assert t.verdict == "DENY" and t.why.startswith("rate: ")
    clk.tick(20)
    assert lim.admit("h9.com", 443, small).code == 0  # one token came back


def test_nl_04_hostrate_groups_subdomains_and_spares_other_sites(tmp_path):
    lim, _, _ = _limits(tmp_path)
    small = {**LIM, "hostrate": 2}
    assert lim.admit("a.example.com", 443, small).code == 0
    assert lim.admit("b.example.com", 443, small).code == 0
    t = lim.admit("c.example.com", 443, small)
    assert (t.code, t.retry) == (429, 30)
    assert t.why.startswith("hostrate: ") and "example.com" in t.why
    assert lim.admit("other.org", 443, small).code == 0  # another site is untouched


def test_nl_05_a_refused_connection_costs_no_token(tmp_path):
    lim, clk, _ = _limits(tmp_path)
    small = {**LIM, "rate": 2, "hostrate": 1}
    assert lim.admit("a.com", 1, small).code == 0
    for _ in range(5):  # the host bucket refuses: the cell bucket must not drain
        assert lim.admit("a.com", 1, small).code == 429
    assert lim.admit("b.com", 1, small).code == 0  # still one cell token left
    assert lim.admit("c.com", 1, small).code == 429
    clk.tick(60)
    assert lim.admit("c.com", 1, small).code == 0


def test_nl_06_concurrent_cap_and_release(tmp_path):
    lim, _, _ = _limits(tmp_path)
    small = {**LIM, "conns": 2}
    a, b = lim.admit("a.com", 1, small), lim.admit("b.com", 1, small)
    assert lim.live() == 2
    t = lim.admit("c.com", 1, small)
    assert t.code == 503 and t.why.startswith("conns: ")
    t.close()  # a refused ticket holds no slot: closing it frees nothing
    assert lim.live() == 2
    a.close()
    a.close()  # idempotent
    assert lim.live() == 1
    assert lim.admit("c.com", 1, small).code == 0
    b.close()


def test_nl_07_daily_budget_refuses_until_midnight_and_resets(tmp_path):
    lim, clk, _ = _limits(tmp_path)
    t = lim.admit("a.com", 443, LIM)
    assert t.charge(1000, False) == ""  # exactly the budget is fine
    assert t.charge(1, False).startswith("down: ")  # one byte over cuts
    t.close()
    refused = lim.admit("a.com", 443, LIM)
    assert refused.code == 429 and refused.why.startswith("down: ")
    assert refused.retry == 86400 - int(DAY0) % 86400
    clk.tick(refused.retry)  # 00:00 UTC
    assert lim.admit("a.com", 443, LIM).code == 0
    up = lim.admit("b.com", 443, LIM)
    assert up.charge(100, True) == "" and up.charge(1, True).startswith("up: ")
    up.close()
    assert lim.admit("a.com", 443, LIM).why.startswith("up: ")


def test_nl_08_budget_persists_across_a_restart_and_a_new_day_starts_at_zero(tmp_path):
    lim, clk, _ = _limits(tmp_path)
    t = lim.admit("a.com", 443, LIM)
    t.charge(600, False)
    t.charge(40, True)
    t.close()
    path = tmp_path / "egress" / "c.budget.json"
    assert json.loads(path.read_text()) == {"day": "2023-11-14", "down": 600, "up": 40}
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert [p.name for p in path.parent.iterdir()] == ["c.budget.json"]  # no temp file left
    again, _, _ = _limits(tmp_path, clk)  # the broker restarted
    assert nl.used(str(path), clk.wall()) == {"down": 600, "up": 40}
    t2 = again.admit("a.com", 443, LIM)
    assert t2.charge(401, False).startswith("down: ")  # 600 + 401 > 1000: it remembered
    t2.close()
    clk.tick(86400)
    assert nl.used(str(path), clk.wall()) == {"down": 0, "up": 0}
    third, _, _ = _limits(tmp_path, clk)
    assert third.admit("a.com", 443, LIM).code == 0


def test_nl_09_day_rolls_while_the_broker_runs_and_counters_survive_bad_files(tmp_path):
    lim, clk, _ = _limits(tmp_path)
    clk.w = DAY0 - DAY0 % 86400 + 86395  # five seconds before 00:00 UTC
    t = lim.admit("a.com", 443, LIM)
    t.charge(900, False)
    clk.w += 10  # midnight passes under a live tunnel (the monotonic clock barely moves)
    assert t.charge(500, False) == ""  # the new day counts from zero
    t.close()
    path = tmp_path / "egress" / "c.budget.json"
    assert json.loads(path.read_text())["down"] == 500
    for junk in ("not json", "[]", '{"day": "2023-11-14"}', '{"day":"x","down":"a"}'):
        path.write_text(junk)
        assert nl.used(str(path), DAY0) == {"down": 0, "up": 0}
    assert nl.used(str(tmp_path / "missing.json"), DAY0) == {"down": 0, "up": 0}
    assert nl.used(str(tmp_path / "missing.json"))["down"] == 0  # the real clock


def test_nl_10_live_tunnels_persist_every_few_seconds_and_a_dead_disk_is_not_fatal(tmp_path):
    lim, clk, _ = _limits(tmp_path)
    path = tmp_path / "egress" / "c.budget.json"
    t = lim.admit("a.com", 443, LIM)
    t.charge(10, False)
    assert not path.exists()  # not flushed per chunk
    clk.tick(nl.FLUSH_S)
    t.charge(10, False)
    assert json.loads(path.read_text())["down"] == 20
    t.close()
    blocked = tmp_path / "blocked"
    blocked.write_text("a file where a directory should be")
    bad = nl.Limits(str(blocked / "x" / "b.json"), "c", lambda r: None, clk.mono, clk.wall)
    t = bad.admit("a.com", 443, LIM)
    assert t.charge(5, False) == ""  # the write failed; traffic goes on
    t.close()


def test_nl_11_a_tunnel_is_cut_at_512_mib_and_after_an_hour(tmp_path):
    lim, clk, _ = _limits(tmp_path)
    big = {**LIM, "down": 1 << 40, "up": 1 << 40}
    t = lim.admit("a.com", 443, big)
    assert t.expired() == ""
    assert t.charge(nl.TUNNEL_BYTES, False) == ""
    why = t.charge(1, True)
    assert why.startswith("tunnel: more than 512") and (t.verdict, t.why) == ("CUT", why)
    t.close()
    t = lim.admit("b.com", 443, big)
    clk.tick(nl.TUNNEL_S - 1)
    assert t.charge(1, False) == ""
    clk.tick(1)
    assert t.charge(1, False).startswith("tunnel: open for 1 h")
    assert t.expired().startswith("tunnel: open for 1 h")
    t.close()


def test_nl_12_log_line_has_host_port_bytes_and_never_a_path(tmp_path):
    lim, clk, lines = _limits(tmp_path)
    t = lim.admit("Example.com/secret/token?k=v", 443, LIM)
    t.ip = "93.184.216.34"
    clk.tick(7)
    t.charge(11, False)
    t.charge(3, True)
    t.close()
    (rec,) = lines
    assert rec == {
        "ts_start": "2023-11-14T22:13:20Z",
        "ts_end": "2023-11-14T22:13:27Z",
        "cell": "c",
        "agent": "c",
        "kind": "CONNECT",
        "method": "TLS",
        "host": "example.com",
        "ip": "93.184.216.34",
        "port": 443,
        "bytes_up": 3,
        "bytes_down": 11,
        "verdict": "ALLOW",
        "why": "",
    }
    assert "secret" not in json.dumps(rec) and "token" not in json.dumps(rec)


def test_nl_13_idle_host_buckets_are_forgotten_past_the_cap(tmp_path, monkeypatch):
    lim, clk, _ = _limits(tmp_path)
    monkeypatch.setattr(nl, "MAX_HOSTS", 2)
    for i in range(3):
        lim.admit(f"s{i}.com", 1, LIM).close()
    assert len(lim._hosts) == 3  # none is full again yet: all are remembered
    clk.tick(120)  # a minute of refill: every bucket is full again
    lim.admit("new.com", 1, LIM).close()
    assert set(lim._hosts) == {"new.com"}


def test_nl_14_a_stored_rate_of_zero_admits_nothing_and_does_not_crash(tmp_path):
    lim, _, _ = _limits(tmp_path)
    for key in ("rate", "hostrate"):
        t = lim.admit("a.com", 443, {**LIM, key: 0})
        assert (t.code, t.retry) == (429, 60)
