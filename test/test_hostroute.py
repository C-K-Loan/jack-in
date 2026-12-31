"""HRT: a message reaches the host it was addressed to, over a link nobody else loses.

One regression per finding of the cluster sweep (2026-12-25, B1..B10). Every ssh here is a fake:
a stub script on CCT_SSH or a patched `remote.run`; HOME and CCT_DIR are the sandbox's.
"""

import dataclasses
import json
import os
import socket
import subprocess
import threading

import pytest

from cct import cli, cluster, errors, remote, remotels, where


def _cfg(iso, **env):
    return dataclasses.replace(iso.cfg, env={**iso.cfg.env, **env})


def _hosts(cfg, text):
    os.makedirs(cfg.cct_dir, exist_ok=True)
    with open(remote.hosts_file(cfg), "w") as fh:
        fh.write(text)
    return cfg


def _answers(monkeypatch, table):
    """{host: names} for the fan-out; a host absent from the table does not answer."""
    asked = []
    monkeypatch.setattr(cluster, "_query_names", lambda _c, h: asked.append(h) or table.get(h))
    return asked


class _World:
    def __init__(self, mapped=()):
        self.mapped = mapped

    def has_live(self, _name):
        return False

    def mapping(self, name):
        return {"name": name} if name in self.mapped else None


def _row(host, **over):
    return {"name": "foo", "host": host, "state": "idle", "mtime": 4990.0, "live": True, **over}


def _db(monkeypatch, *rows):
    """The central DB's rows for the name, with the replica fresh."""
    monkeypatch.setattr(remotels, "remote_agents", lambda *_a, **_k: [dict(r) for r in rows])
    monkeypatch.setattr(remotels, "_host_live", lambda *_a: None)


# ── B1: a bounce is not a miss ──────────────────────────────────────────────
@pytest.fixture
def sends(iso, monkeypatch):
    """`cct send foo` on a host whose cache puts foo on hostb; every hop answers rc 3."""
    cfg = _hosts(iso.cfg, "hostb\nhostc\nhostd\n")
    cluster.write_slice(cfg, "hostb", ["foo"])
    hops = []
    monkeypatch.setattr(remote, "send", lambda _c, host, *_a, **_k: hops.append(host) or 3)
    return cfg, hops


def test_hrt_01_a_bounced_send_never_goes_to_another_hosts_session(sends, monkeypatch):
    cfg, hops = sends
    _answers(monkeypatch, {"hostb": ["foo"], "hostc": ["foo"], "hostd": []})
    with pytest.raises(errors.CctError) as e:
        cli.cmd_send(cfg, ["foo", "hello"])
    assert hops == ["hostb"], "the message was typed into a different agent of the same name"
    assert e.value.exit_code == errors.EXIT_FAILED
    assert "hostb:foo" in str(e.value) and "hostc:foo" in str(e.value)
    assert "hostd" not in str(e.value) and "still lists it" in str(e.value)


def test_hrt_01b_a_silent_first_host_keeps_its_claim(sends, monkeypatch):
    cfg, hops = sends
    _answers(monkeypatch, {"hostc": ["foo"]})
    with pytest.raises(errors.CctError, match="does not answer now"):
        cli.cmd_send(cfg, ["foo", "hello"])
    assert hops == ["hostb"]


def test_hrt_01c_a_bounce_with_no_other_claimant_keeps_its_rc(sends, monkeypatch):
    cfg, hops = sends
    _answers(monkeypatch, {"hostb": ["foo"], "hostc": []})
    assert cli.cmd_send(cfg, ["foo", "hello"]) == 3
    assert hops == ["hostb"]


def test_hrt_01d_a_moved_name_is_still_retried_once_and_a_tie_is_refused(sends, monkeypatch):
    cfg, hops = sends
    _db(monkeypatch, _row("hostc", fleet="f"), _row("hostb", fleet="f"))
    monkeypatch.setattr(where, "locate", lambda *_a: where.Where("here"))
    _answers(monkeypatch, {"hostb": [], "hostc": ["foo"]})
    assert cli.cmd_send(cfg, ["foo", "hello"]) == 3
    assert hops == ["hostb", "hostc"]
    _answers(monkeypatch, {"hostb": [], "hostc": ["foo"], "hostd": ["foo"]})
    with pytest.raises(errors.CctError, match="claimed by 2 hosts"):
        cluster.reroute_after_miss(cfg, "foo", "hostb")
    assert cluster.reroute_after_miss(cfg, "foo", "elsewhere") is None  # not a host of ours


# ── B2: a 255 over a live master leaves the master alone ────────────────────
@pytest.fixture
def master(iso, tmp_path):
    """A listening control socket for hostb and a fake ssh: every hop ends 255, `-O check` = rc."""
    log = tmp_path / "ssh.log"
    alive = tmp_path / "alive"
    exe = tmp_path / "fakessh"
    exe.write_text(
        f'#!/bin/sh\necho "$@" >> {log}\n'
        f'case "$*" in *"-O check"*) [ -e {alive} ]; exit $?;; esac\nexit 255\n'
    )
    exe.chmod(0o755)
    cfg = _cfg(iso, CCT_SSH_MUX="on", CCT_SSH=str(exe))
    sock = remote._mux_path(cfg, "hostb")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock)
    srv.listen(8)
    yield cfg, sock, alive, log.read_text
    srv.close()


def test_hrt_02_a_255_over_a_live_master_does_not_close_it(master, monkeypatch):
    cfg, sock, alive, log = master
    alive.touch()
    assert remote.run(cfg, "hostb", ["peek", "a"]).returncode == 255
    assert "-O check" in log() and "-O exit" not in log(), "every other session on it just died"
    assert os.path.exists(sock)
    assert log().count("cct peek") == 1, "a hop can have side effects: never repeated here"
    # the attach loop drops through the same rule
    codes = [255, 0]
    monkeypatch.setattr(remote, "_ssh_child", lambda _argv: codes.pop(0))
    monkeypatch.setattr(remote, "_nap", lambda _s: None)
    monkeypatch.setattr(remote, "_term_reset", lambda: None)
    assert remote.attach(cfg, "hostb", "foo") == 0
    assert "-O exit" not in log() and os.path.exists(sock)


def test_hrt_02b_a_master_that_no_longer_answers_is_closed(master, monkeypatch):
    cfg, sock, _alive, log = master
    monkeypatch.setattr(remote, "_MUX_DROP_WAIT", 0.05)
    assert remote.run(cfg, "hostb", ["peek", "a"]).returncode == 255
    assert log().index("-O check") < log().index("-O exit")
    assert not os.path.exists(sock)


def test_hrt_02d_no_private_socket_dir_means_no_master_to_drop(master, monkeypatch, tmp_path):
    cfg, sock, _alive, log = master
    monkeypatch.setattr(remote, "_MUX_DROP_WAIT", 0.05)
    blocker = tmp_path / "file"
    blocker.write_text("x")
    (tmp_path / "ssh.log").write_text("")
    with monkeypatch.context() as m:
        m.setattr(remote, "_MUX_PATH_MAX", 10_000)  # never the /tmp fallback here
        remote.drop_master(dataclasses.replace(cfg, cct_dir=str(blocker)), "hostb")
    assert log() == "" and os.path.exists(sock), "ssh was asked about a socket nobody has"
    remote.drop_master(cfg, "hostb")  # the same call with a dir: the dead master goes
    assert "-O exit" in log() and not os.path.exists(sock)


def test_hrt_02c_the_shared_helper_reads_an_ssh_that_cannot_run_as_dead(tmp_path):
    from cct import sshlink

    sock = tmp_path / "s"
    assert sshlink.link_ok([str(tmp_path / "no-ssh")], "hostb", str(sock)) is False
    assert sshlink.drop([str(tmp_path / "no-ssh")], "hostb", str(sock)) is True


# ── B3: a peer's display label becomes an address only through the hosts file ─
@pytest.fixture
def replica(iso, monkeypatch):
    """locate() over given replica rows; the hosts asked for tmux truth are recorded."""
    rows, asked = [], []
    monkeypatch.setattr(remotels, "peer_claims", lambda *_a, **_k: [dict(r) for r in rows])
    monkeypatch.setattr(remotels, "_host_live", lambda _c, host, _n: asked.append(host))
    return iso.cfg, rows, asked


def test_hrt_03_a_label_is_resolved_to_its_alias(replica, capsys):
    cfg, rows, asked = replica
    _hosts(cfg, "hostc\nhostb label=boxb label=boxb.lan\n")
    rows.append(_row("boxb"))
    w = where.locate(cfg, _World(mapped=("foo",)), "foo")
    assert (w.host, w.why) == ("hostb", "live on hostb (boxb)")
    assert asked == ["hostb"], "the liveness hop took the label"
    assert where.reroute(cfg, _World(), "foo") == "hostb:foo"
    assert "live on hostb (boxb)" in capsys.readouterr().err
    # two labels of one machine are one place, not a tie
    rows.append(_row("boxb.lan"))
    assert where.locate(cfg, _World(), "foo").host == "hostb"


@pytest.mark.parametrize("hosts", ["", "hostb\n"])
def test_hrt_03b_an_unknown_label_is_refused_and_never_reaches_ssh(replica, hosts):
    cfg, rows, asked = replica
    _hosts(cfg, hosts)
    rows.append(_row("boxb"))
    with pytest.raises(errors.CctError, match="label=boxb") as e:
        where.locate(cfg, _World(mapped=("foo",)), "foo")
    assert "no ssh alias" in str(e.value) and asked == []
    rows[0]["live"] = False
    with pytest.raises(errors.CctError, match="mapped on 'boxb'"):
        where.locate(cfg, _World(), "foo")
    # dormant there, a record here: the record here wins without needing the address
    assert where.locate(cfg, _World(mapped=("foo",)), "foo").kind == "here"


# ── B4: the hosts file ──────────────────────────────────────────────────────
def test_hrt_04_comments_and_duplicates_are_not_hosts(iso, monkeypatch):
    cfg = _hosts(iso.cfg, "hostb  # the server\n  # indented\n\nhostc\nhostc\nhostb label=\n")
    assert remote.list_hosts(cfg) == ["hostb", "hostc"]
    asked = _answers(monkeypatch, {"hostc": ["foo"]})
    assert cluster.route(cfg, "foo") == "hostc"
    assert sorted(asked) == ["hostb", "hostc"]


def test_hrt_04b_two_aliases_of_one_machine_are_one_claim(iso, monkeypatch):
    cfg = _hosts(iso.cfg, "hostb label=boxb\nhostb-vpn label=boxb\n")
    assert remote.list_hosts(cfg) == ["hostb", "hostb-vpn"]
    _answers(monkeypatch, {"hostb": ["foo"], "hostb-vpn": ["foo"]})
    assert cluster.route(cfg, "foo") == "hostb"
    # undeclared, two hosts with equal answers may be two machines: still refused
    _hosts(cfg, "hostb\nhostb-vpn\n")
    cluster.fan_out(cfg)
    with pytest.raises(errors.CctError, match="label="):
        cluster.route(cfg, "foo")


# ── B5: `cct hosts check` says what is wrong ────────────────────────────────
def _check(iso, monkeypatch, table, **env):
    """hosts_check over {host: (rc, stdout, stderr) | exception}; returns (rc, output)."""
    import io

    cfg = _hosts(_cfg(iso, **env), "".join(f"{h}\n" for h in table if not h.startswith("alt")))

    def run(_cfg, host, _args, **_k):
        got = table[host]
        if isinstance(got, Exception):
            raise got
        return subprocess.CompletedProcess([], *got)

    monkeypatch.setattr(remote, "run", run)
    out = io.StringIO()
    return remote.hosts_check(cfg, out=out), out.getvalue()


def test_hrt_05_refused_mismatch_and_ok_are_told_apart(iso, monkeypatch):
    from cct.version import CONTRACT

    def peer(contract):
        return (0, json.dumps({"name": "cct", "version": "1.1.0", "contract": contract}), "")

    rc, text = _check(
        iso,
        monkeypatch,
        {
            "good": peer(CONTRACT),
            "other": peer("999"),
            "nokey": (255, "", "user@nokey: Permission denied (publickey)."),
            "down": (255, "", "connect timed out"),
            "stuck": errors.CctError("no answer"),
            "banner": (0, "cct 1.0-dev\n", ""),
            "foreign": (0, "cct: Rel. 8.2.1\n", ""),
            "bare": (127, "", ""),
            "altwin": (1, "", ""),
        },
        CCT_HOST_FALLBACK="nokey:altwin=windows",
    )
    lines = {ln.split()[1]: ln for ln in text.splitlines()}
    assert rc == 3 and list(lines) == [
        *("good", "other", "nokey", "down", "stuck", "banner", "foreign", "bare")
    ]  # file order
    assert f"ok         good  (cct 1.1.0, contract {CONTRACT})" in lines["good"]
    assert "contract-mismatch" in lines["other"] and "999" in lines["other"]
    assert "refused" in lines["nokey"] and "Permission denied" in lines["nokey"]
    assert "ok         banner  (cct 1.0-dev" in lines["banner"]
    assert "impostor banner: 'cct: Rel. 8.2.1'" in lines["foreign"]
    assert lines["bare"].strip() == "no-cct     bare"
    assert "calls itself" not in text
    assert "unreachable" in lines["down"] and "wedged" in lines["stuck"]


def test_hrt_05d_hosts_check_prints_no_control_codes_a_peer_sent(iso, monkeypatch):
    from cct.version import CONTRACT

    def peer(contract, host):
        info = {"name": "cct", "version": "1.1.0\x1b[2J", "contract": contract, "host": host}
        return (0, json.dumps(info), "")

    table = {"good": peer(CONTRACT, "bo\x1b]0;x\x07x"), "other": peer("9\x1b[31m", "other")}
    rc, text = _check(iso, monkeypatch, table)
    assert rc == 3 and "\x1b" not in text and "\x07" not in text
    assert "label=bo]0;xx" in text and "contract 9[31m" in text and "cct 1.1.0[2J" in text


def test_hrt_05b_another_host_key_with_an_answering_fallback_is_the_other_os(iso, monkeypatch):
    table = {"dual": (255, "", "Host key verification failed."), "altwin": (1, "", "")}
    rc, text = _check(iso, monkeypatch, table, CCT_HOST_FALLBACK="dual:altwin=windows")
    assert rc == 0 and "up         dual  (windows, no agents)" in text


def test_hrt_05c_hosts_are_probed_at_the_same_time(iso, monkeypatch):
    """Both probes must be in flight together: each waits for the other, none for a clock."""
    both = threading.Barrier(2, timeout=10)
    cfg = _hosts(iso.cfg, "hostb\nhostc\n")

    def run(_cfg, _host, _args, **_k):
        both.wait()
        return subprocess.CompletedProcess([], 255, "", "")

    monkeypatch.setattr(remote, "run", run)
    assert remote.hosts_check(cfg) == 3


# ── B6: the primary's answer is checked before it routes anything ───────────
@pytest.mark.parametrize(
    "bad",
    [
        {"name": "foo", "host": "hostb"},
        {"name": "other", "host": "hostb", "state": "idle", "mtime": 1.0},
        {"name": "foo", "host": 7, "state": "idle", "mtime": 1.0},
        {"name": "foo", "host": "hostb", "state": None, "mtime": 1.0},
        {"name": "foo", "host": "hostb", "state": "idle", "mtime": "x"},
    ],
)
def test_hrt_06_a_malformed_primary_answer_falls_back_to_the_replica(iso, monkeypatch, bad):
    reply = subprocess.CompletedProcess([], 0, json.dumps([bad]), "")
    monkeypatch.setattr(remote, "run", lambda *_a, **_k: reply)
    monkeypatch.setattr(remotels, "_stale", lambda _c: True)
    monkeypatch.setattr(remotels, "remote_agents", lambda _c, name: [_row("hostc", name=name)])
    assert [p["host"] for p in remotels.peer_claims(iso.cfg, "foo", now=5000.0)] == ["hostc"]


# ── B7: this host is never a peer of itself ─────────────────────────────────
def test_hrt_07_an_old_slice_of_this_host_routes_nothing(iso, monkeypatch):
    cfg = _hosts(_cfg(iso, CCT_HOST_ALIASES="selfie,boxs"), "selfie\nhostb\nalso-me label=boxs\n")
    cluster.write_slice(cfg, "selfie", ["foo"])
    asked = _answers(monkeypatch, {"selfie": ["foo"], "also-me": ["foo"], "hostb": []})
    assert cluster.route(cfg, "foo") is None
    assert asked == ["hostb"], "asked itself over ssh"
    assert cluster.claims(cfg, "foo") == []
    assert list(cluster.fan_out(cfg)) == ["hostb"]
    assert cluster.reroute_after_miss(cfg, "foo", "hostb") is None


# ── B8, B9, B10 ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("raw", "want"), [("0", 1), ("-1", 1), ("1", 1), ("2", 2), ("9", 3), ("x", 3)]
)
def test_hrt_08_the_connect_timeout_is_always_one_to_three_seconds(iso, raw, want):
    argv = remote.ssh_argv(_cfg(iso, CCT_SSH_CONNECT_TIMEOUT=raw), "hostb", ["ls"])
    assert f"ConnectTimeout={want}" in argv


@pytest.mark.parametrize("ent", [{"at": "x"}, {"at": [1]}, "junk"])
def test_hrt_09_a_bad_probe_cache_field_is_a_miss(iso, ent):
    cfg = _cfg(iso, CCT_REMOTE_PROBE_TTL="600")
    if isinstance(ent, dict):
        ent = {"contract": "1", "version": "1.1.0", "features": ["f"], **ent}
    path = remote._probe_path(cfg)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        json.dump({"hostb": ent}, fh)
    assert remote._probe_cached(cfg, "hostb") is None
    assert remote.cached_peer_has(cfg, "hostb", "f") is False
    remote._PEER_FEATURES["hostc"] = ["f"]
    remote._probe_store(cfg, "hostc", ("1", "1.1.0", True))
    assert remote.cached_peer_has(cfg, "hostc", "f") is True
    assert remote._probe_cached(cfg, "hostc") == ("1", "1.1.0", True)
    with open(path) as fh:
        assert set(json.load(fh)) == {"hostb", "hostc"}


def test_hrt_10_a_slice_that_cannot_be_written_does_not_lose_the_route(iso, monkeypatch):
    cfg = _hosts(iso.cfg, "hostb\nhostc\n")
    _answers(monkeypatch, {"hostb": [], "hostc": ["foo"]})

    def full(*_a):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(cluster, "write_slice", full)
    assert cluster.route(cfg, "foo") == "hostc"


# ── smaller note 2 ───────────────────────────────────────────────────
def test_hrt_11_a_pull_that_never_started_does_not_block_the_next(iso, monkeypatch):
    from cct import lifecycle

    monkeypatch.setattr(remotels, "_stale", lambda _c: True)

    def fail(*_a):
        raise OSError("no fork")

    monkeypatch.setattr(lifecycle, "_spawn_detached", fail)
    assert remotels.kick_pull(iso.cfg) is False
    started = []
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *a: started.append(a))
    assert remotels.kick_pull(iso.cfg) is True and len(started) == 1


# ── review of #1599: a name is not an identity ──────────────────────────────
@pytest.fixture
def hush(iso, monkeypatch):
    """The fleet `hush` is private; every hop is recorded and answers rc 0."""
    from cct import privacy

    cfg = _hosts(iso.cfg, "hostb\nhostc\n")
    monkeypatch.setattr(privacy, "private_fleets", lambda _c: frozenset({"hush"}))
    hops = []
    monkeypatch.setattr(remote, "send", lambda _c, host, *_a, **_k: hops.append(host) or 0)
    return cfg, hops


def _mapped(iso, fleet):
    name = iso.name("foo")
    iso.write_mapping(name, uuid="u-1", cwd=iso.env["HOME"], fleet=fleet)
    return name


@pytest.mark.parametrize(
    ("mine", "theirs", "goes"),
    [
        ("hush", "open", False),
        ("hush", "", False),
        ("open", "hush", False),
        ("", "hush", False),
        ("open", "other", False),
        ("hush", "hush", True),
        ("open", "open", True),
        ("open", "", True),
        ("", "open", True),
    ],
)
def test_hrt_12_a_bare_name_leaves_only_for_the_same_agent(
    iso, hush, monkeypatch, mine, theirs, goes
):
    cfg, hops = hush
    name = _mapped(iso, mine)
    _db(monkeypatch, _row("hostb", name=name, fleet=theirs))
    monkeypatch.setattr(remotels, "is_live", lambda _e, _t: True)
    if goes:
        assert cli.cmd_send(cfg, [name, "text"]) == 0
        assert hops == ["hostb"]
        return
    with pytest.raises(errors.CctError, match="same agent") as e:
        cli.cmd_send(cfg, [name, "text"])
    assert hops == [] and e.value.exit_code == errors.EXIT_FAILED
    assert f"hostb:{name}" in str(e.value) and f"{cfg.host_label}:{name}" in str(e.value)


def test_hrt_12b_an_archived_private_name_never_follows_a_slice(iso, hush, monkeypatch):
    cfg, hops = hush
    monkeypatch.setattr(where.mapping, "load_archived", lambda *_a: {"fleet": "hush"})
    _db(monkeypatch)
    cluster.write_slice(cfg, "hostb", ["foo"])
    with pytest.raises(errors.CctError, match="fleet is not known"):
        cli.cmd_send(cfg, ["foo", "text"])
    assert hops == []


@pytest.mark.parametrize(
    "rows",
    [
        [_row("hostb", fleet="hush")],
        [_row("hostb", fleet="hush"), _row("hostc", fleet="open", live=False, state="done")],
        [],
    ],
)
def test_hrt_12c_the_retry_needs_the_same_fleet_on_record(hush, monkeypatch, rows):
    cfg, _hops = hush
    _db(monkeypatch, *rows)
    _answers(monkeypatch, {"hostb": [], "hostc": ["foo"]})
    with pytest.raises(errors.CctError, match="same fleet") as e:
        cluster.reroute_after_miss(cfg, "foo", "hostb")
    assert "hostb" in str(e.value) and "hostc:foo" in str(e.value)


def test_hrt_12d_this_host_colon_name_means_the_one_here(iso, hush, monkeypatch):
    cfg, _hops = hush
    monkeypatch.setattr(where, "locate", lambda *_a: pytest.fail("a pinned name was routed"))
    here = []
    from cct import messaging

    monkeypatch.setattr(messaging, "send", lambda _c, _w, name, *_a, **_k: here.append(name) or 3)
    assert cli.cmd_send(cfg, [f"{cfg.host_label}:foo", "text"]) == 3
    assert here == ["foo"]
    assert cli._relay(cfg, f"{cfg.host_label}:foo", str.lower, "peek", "{}") == (None, "foo")
    sa = cli.parse_spawn_args([f"{cfg.host_label}:foo"])
    assert cli._attach_addr(cfg, sa) is None
    assert (sa.positionals, sa.host) == (["foo"], cli.HOST_HERE)


@pytest.mark.parametrize("text", ["hostc label=hostb\nhostb\n", "hostb\nhostc label=hostb\n"])
def test_hrt_13_a_label_never_takes_over_another_hosts_alias(iso, monkeypatch, text):
    cfg = _hosts(iso.cfg, text)
    assert remote.alias_for(cfg, "hostb") == "hostb"
    assert remote.parse_addr(cfg, "hostb:foo") == ("hostb", "foo")
    asked = _answers(monkeypatch, {"hostb": ["foo"], "hostc": ["foo"]})
    for routing in (lambda: cluster.route(cfg, "foo"), lambda: remote.alias_for(cfg, "boxc")):
        with pytest.raises(errors.CctError, match="gives 'hostc' the label 'hostb'"):
            routing()
    assert asked == []


def test_hrt_13b_hosts_check_reports_a_clash_and_a_wrong_label(iso, monkeypatch, capsys):
    from cct.version import version_json

    calls_itself = {"hostb": "boxb", "hostc": "boxc", "hostd": "boxd", "hoste": "hoste"}
    cfg = _hosts(iso.cfg, "hostb label=boxb\nhostc label=boxb\nhostd\nhoste\nhostf label=hoste\n")
    monkeypatch.setattr(
        remote,
        "run",
        lambda _c, h, _a, **_k: subprocess.CompletedProcess(
            [], 0, version_json(calls_itself.get(h, "")), ""
        ),
    )
    assert remote.hosts_check(cfg) == 3
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("  label-clash hostf") and "'hoste'" in lines[0]
    assert "  ok         hostb" in lines[1] and "calls itself" not in lines[1]
    assert "label-mismatch hostc" in lines[2] and "calls itself boxc, not boxb" in lines[2]
    assert "  ok         hostd" in lines[3] and "add `label=boxd`" in lines[3]
    assert "calls itself" not in lines[4] + lines[5]


def test_hrt_14_a_typed_address_to_an_unlisted_host_is_refused_before_ssh(iso, monkeypatch):
    cfg = _hosts(iso.cfg, "hostb label=boxb\n")
    hops = []
    monkeypatch.setattr(remote, "send", lambda _c, host, *_a, **_k: hops.append(host) or 0)
    with pytest.raises(errors.CctError, match="'hostx' is not a listed host") as e:
        cli.cmd_send(cfg, ["hostx:foo", "text"])
    assert hops == [] and remote.hosts_file(cfg) in str(e.value)
    # the label a message origin carries reaches the listed host, in both spellings
    assert cli.cmd_send(cfg, ["boxb:foo", "text"]) == 0
    assert cli.cmd_send(cfg, ["foo@boxb", "text"]) == 0
    assert cli.cmd_send(cfg, ["boxb@foo", "text"]) == 0
    assert hops == ["hostb"] * 3
    # with nothing listed there is no list to check against: ssh is the judge, as for --host
    _hosts(cfg, "")
    assert remote.parse_addr(cfg, "hostx:foo") == ("hostx", "foo")


def test_hrt_14b_set_fleet_takes_a_label_and_refuses_an_unlisted_host(iso, monkeypatch, capsys):
    cfg = _hosts(iso.cfg, "hostb label=boxb\n")
    peer = {"features": ["set-fleet"]}
    hops = []

    def run(_cfg, host, args, **_k):
        hops.append((host, args))
        out = json.dumps(peer) if "--version" in args else "relabelled\n"
        return subprocess.CompletedProcess([], 0, out, "")

    monkeypatch.setattr(remote, "run", run)
    with pytest.raises(errors.CctError, match="'hostx' is not a listed host"):
        cli.cmd_set_fleet(cfg, ["hostx:foo", "ghost"])
    assert hops == [], "an unlisted host was asked over ssh"
    assert cli.cmd_set_fleet(cfg, ["boxb:foo", "ghost"]) == 0
    assert "relabelled" in capsys.readouterr().out
    assert hops == [("hostb", ["--version", "--json"]), ("hostb", ["set-fleet", "foo", "ghost"])]
    # an older peer would spawn an agent called 'set-fleet': only the question was sent
    peer["features"] = []
    hops.clear()
    with pytest.raises(errors.CctError, match="'hostb' does not advertise set-fleet"):
        cli.cmd_set_fleet(cfg, ["boxb:foo", "ghost"])
    assert hops == [("hostb", ["--version", "--json"])]


def test_hrt_15_a_profile_spelling_of_a_listed_host_counts_as_listed(iso, monkeypatch, capsys):
    from cct.version import version_json

    # the lab's shape: host-b is listed, people type host-a; host-d is only a label of host-c
    spellings = " host-a = host-b ,host-e=host-d,host-x=nowhere,me=selfie,host-c=host-b,junk"
    cfg = _cfg(iso, CCT_DASH_HOST_ALIASES=spellings, CCT_HOST_ALIASES="selfie")
    _hosts(cfg, "host-b\nhost-c label=host-d\n")
    hops = []
    monkeypatch.setattr(remote, "send", lambda _c, host, *_a, **_k: hops.append(host) or 0)
    for typed in ("host-a:foo", "foo@host-a", "host-e:foo", "host-c:foo"):  # a listed alias wins
        assert cli.cmd_send(cfg, [typed, "text"]) == 0
    assert hops == ["host-b", "host-b", "host-c", "host-c"]
    for typed in ("host-x:foo", "junk:foo"):  # it names no listed host
        with pytest.raises(errors.CctError, match=r"is not a listed host.*CCT_DASH_HOST_ALIASES"):
            cli.cmd_send(cfg, [typed, "text"])
    assert len(hops) == 4
    assert remote.strip_self(cfg, "me:foo") == "foo"  # a spelling of this machine is this machine
    # `hosts check` does not ask for a label the profile already gives
    says = {"host-b": "host-a", "host-c": "host-d"}
    monkeypatch.setattr(
        remote,
        "run",
        lambda _c, h, _a, **_k: subprocess.CompletedProcess([], 0, version_json(says[h]), ""),
    )
    capsys.readouterr()
    assert remote.hosts_check(cfg) == 0
    assert "calls itself" not in capsys.readouterr().out


@pytest.mark.parametrize("line", ["host-b", "host-c label=host-b"])
def test_hrt_16_a_spelling_never_turns_a_listed_host_into_this_one(iso, monkeypatch, capsys, line):
    from cct.version import version_json

    cfg = _cfg(iso, CCT_HOST_ALIASES="host-a", CCT_DASH_HOST_ALIASES="host-b=host-a,me=host-a")
    _hosts(cfg, line + "\n")
    there = line.split()[0]
    monkeypatch.setattr(remote, "_SPELLINGS_SAID", set())
    hops = []
    monkeypatch.setattr(remote, "send", lambda _c, host, *_a, **_k: hops.append(host) or 0)
    for typed in ("host-b:foo", "foo@host-b"):
        assert cli.cmd_send(cfg, [typed, "text"]) == 0
    assert hops == [there, there]
    assert remote.peer_hosts(cfg) == [there]  # it stays a peer
    assert "me" in remote.self_labels(cfg)  # a spelling nobody else lists still means this host
    said = "profile alias host-b ignored: the hosts file names another machine"
    assert capsys.readouterr().err.count(said) == 1
    monkeypatch.setattr(
        remote,
        "run",
        lambda *_a, **_k: subprocess.CompletedProcess([], 0, version_json("host-b"), ""),
    )
    assert remote.hosts_check(cfg) == 0
    assert capsys.readouterr().out.count(said) == 1


def test_hrt_16b_a_line_that_already_names_this_machine_keeps_its_spelling(
    iso, monkeypatch, capsys
):
    cfg = _cfg(iso, CCT_HOST_ALIASES="host-a", CCT_DASH_HOST_ALIASES="host-b=host-a")
    _hosts(cfg, "host-b label=host-a\nhost-c\n")
    monkeypatch.setattr(remote, "_SPELLINGS_SAID", set())
    assert remote.strip_self(cfg, "host-b:foo") == "foo"
    assert remote.peer_hosts(cfg) == ["host-c"]
    assert "ignored" not in capsys.readouterr().err
